"""译文缓存与并发请求合并服务（A05）。

- 按字段、原文、目标语言、引擎与模型、提示词、词典版本、演员上下文和其他影响输出的参数
  生成缓存键；模型或作用域变化会重新翻译。
- 相同缓存键的并发请求只调用一次引擎，其余等待者共享结果；等待超时或执行失败时
  所有等待者都能退出；失败、空结果和回退原文不写入缓存。
- 写缓存前复制结果，返回独立副本；缓存不可用时退化为直接翻译，不阻断整理流程。
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path

from javsp.lib import product_env
from javsp.storage import cache as cache_mod

logger = logging.getLogger('javsp.services.translation')

PROMPT_VERSION = '1'
TARGET_LANGUAGE = 'zh-CN'
DEFAULT_WAIT_TIMEOUT = 180.0
DEFAULT_HEALTH_TIMEOUT = 0.6
DEFAULT_IDLE_MINUTES = 10
DEFAULT_MAX_INFLIGHT = 1

_field_var = contextvars.ContextVar('javsp_translation_field', default='default')
_context_var = contextvars.ContextVar('javsp_translation_context', default=None)
_force_var = contextvars.ContextVar('javsp_translation_force_refresh', default=None)
_force_translate_var = contextvars.ContextVar('javsp_translation_force_translate', default=None)

_KANA_RE = re.compile(r'[\u3040-\u30ff]')
_HAN_RE = re.compile(r'[\u4e00-\u9fff]')
_GLOSSARY_TOKEN_RE = re.compile(r'__\s*JAVSP_TERM_(\d+)\s*__', re.I)
_glossary_cache = {}


@contextlib.contextmanager
def translation_context(field=None, context=None, force_refresh=None, force_translate=None):
    """为当前线程上下文补充字段、演员上下文、强制刷新或强制翻译标记。"""
    tokens = []
    if field is not None:
        tokens.append((_field_var, _field_var.set(str(field))))
    if context is not None:
        if isinstance(context, (list, tuple, set)):
            context = list(context)
        tokens.append((_context_var, _context_var.set(context)))
    if force_refresh is not None:
        tokens.append((_force_var, _force_var.set(bool(force_refresh))))
    if force_translate is not None:
        tokens.append((_force_translate_var, _force_translate_var.set(bool(force_translate))))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def current_translation_field() -> str:
    return _field_var.get() or 'default'


def current_translation_context():
    return _context_var.get()


def current_force_refresh():
    return _force_var.get()


def current_force_translate():
    return _force_translate_var.get()


def is_pure_chinese_text(text) -> bool:
    """文本不含假名且字母部分全部为汉字时视为纯中文/汉字歧义内容。"""
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped or _KANA_RE.search(stripped):
        return False
    has_han = False
    for ch in stripped:
        if _HAN_RE.match(ch):
            has_han = True
        elif ch.isalpha():
            return False
    return has_han


def _glossary_path() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent / 'data' / 'actress_zh_extra.json'
    return Path(__file__).resolve().parents[2] / 'data' / 'actress_zh_extra.json'


def load_glossary() -> dict:
    """读取锁定术语词典（日文/原名 -> 固定中文译名）。"""
    path = _glossary_path()
    try:
        st = path.stat()
    except OSError:
        return {}
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _glossary_cache.get(key)
    if cached is not None:
        return dict(cached)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    terms = {
        str(k): str(v) for k, v in data.items()
        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
    }
    _glossary_cache.clear()
    _glossary_cache[key] = terms
    return dict(terms)


def protect_glossary(text, glossary=None):
    """把锁定术语替换为占位符，避免翻译引擎改写；返回(受保护文本, 占位符映射)。"""
    if not isinstance(text, str) or not text:
        return text, {}
    if glossary is None:
        glossary = load_glossary()
    if not glossary:
        return text, {}
    protected = text
    tokens = {}
    ordered = sorted(glossary.items(), key=lambda item: len(item[0]), reverse=True)
    for index, (source, target) in enumerate(ordered):
        if source not in protected:
            continue
        token = f'__JAVSP_TERM_{index}__'
        protected = protected.replace(source, token)
        tokens[token] = (source, target)
    return protected, tokens


def restore_glossary_value(value, tokens, side='target'):
    if not isinstance(value, str) or not tokens:
        return value

    def replacement(match):
        token = f'__JAVSP_TERM_{match.group(1)}__'
        entry = tokens.get(token)
        if not entry:
            return match.group(0)
        return entry[0] if side == 'source' else entry[1]

    return _GLOSSARY_TOKEN_RE.sub(replacement, value)


def _restore_glossary_in_result(result, tokens):
    if not isinstance(result, dict) or not tokens:
        return result
    for key, value in list(result.items()):
        side = 'source' if key.startswith('orig') else 'target'
        if isinstance(value, str):
            result[key] = restore_glossary_value(value, tokens, side=side)
        elif isinstance(value, list):
            result[key] = [
                restore_glossary_value(item, tokens, side=side) if isinstance(item, str) else item
                for item in value
            ]
    return result


def _has_missing_segments(source_text, translated, result):
    orig_break = result.get('orig_break') if isinstance(result, dict) else None
    trans_break = result.get('trans_break') if isinstance(result, dict) else None
    if isinstance(orig_break, list) and isinstance(trans_break, list):
        nonempty_orig = [item for item in orig_break if str(item).strip()]
        nonempty_trans = [item for item in trans_break if str(item).strip()]
        if len(nonempty_orig) > len(nonempty_trans):
            return True
    source_lines = [line for line in str(source_text or '').splitlines() if line.strip()]
    trans_lines = [line for line in str(translated or '').splitlines() if line.strip()]
    if len(source_lines) >= 2 and len(trans_lines) < len(source_lines):
        return True
    return False


def _has_abnormal_repetition(translated) -> bool:
    text = str(translated or '').strip()
    if not text:
        return False
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) >= 3 and len(set(lines)) <= len(lines) // 2:
        return True
    segments = [seg.strip() for seg in re.split(r'[。！？!?\n]', text) if seg.strip()]
    if len(segments) >= 4 and len(set(segments)) <= len(segments) // 2:
        return True
    if re.search(r'(.{2,12}?)\1{3,}', text):
        return True
    if re.search(r'(.)\1{7,}', text):
        return True
    return False


def evaluate_translation_quality(source_text, result, glossary_tokens=None):
    """检查译文质量，返回 (quality_flag, issues)。问题译文标记为 needs_review。"""
    translated = result.get('trans') if isinstance(result, dict) else None
    if not isinstance(translated, str) or not translated.strip():
        return 'needs_review', ['empty_output']
    issues = []
    if _has_missing_segments(source_text, translated, result):
        issues.append('missing_segments')
    if _has_abnormal_repetition(translated):
        issues.append('abnormal_repetition')
    if glossary_tokens:
        # 锁定术语被模型改写或占位符丢失时标记复核，不静默替换人工值
        translated_values = []
        if isinstance(result, dict):
            translated_values.append(str(result.get('trans') or ''))
            for key, value in result.items():
                if key != 'trans' and isinstance(value, str) and key.startswith('trans'):
                    translated_values.append(value)
        combined = '\n'.join(translated_values) if translated_values else str(translated)
        missing_terms = []
        for token, (source, target) in glossary_tokens.items():
            if target and target not in combined and token not in combined:
                missing_terms.append(source)
        if missing_terms:
            issues.append('glossary_term_missing')
        for token in glossary_tokens:
            if token in combined:
                issues.append('glossary_placeholder_unresolved')
                break
    if issues:
        return 'needs_review', issues
    return None, []


_dispatch_gate_lock = threading.Lock()
_dispatch_gates = {}


def _max_inflight():
    try:
        from javsp.config import Cfg
        limit = getattr(Cfg().translation_runtime, 'max_inflight', DEFAULT_MAX_INFLIGHT)
        return max(1, int(limit or 1))
    except Exception:
        return DEFAULT_MAX_INFLIGHT


class _DispatchGate:
    def __init__(self, limit):
        self.limit = max(1, int(limit or 1))
        self._semaphore = threading.BoundedSemaphore(self.limit)
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0

    @contextlib.contextmanager
    def slot(self):
        self._semaphore.acquire()
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            yield
        finally:
            with self._lock:
                self.active = max(0, self.active - 1)
            self._semaphore.release()


def dispatch_gate(limit=None):
    """返回按并发阈值共享的请求闸门（本地模型请求实际发出前获取）。"""
    limit = _max_inflight() if limit is None else max(1, int(limit or 1))
    with _dispatch_gate_lock:
        gate = _dispatch_gates.get(limit)
        if gate is None:
            gate = _DispatchGate(limit)
            _dispatch_gates[limit] = gate
        return gate


def dispatch_stats():
    """返回各并发阈值闸门的当前/峰值观测值。"""
    with _dispatch_gate_lock:
        return {
            str(limit): {'active': gate.active, 'peak': gate.peak, 'limit': gate.limit}
            for limit, gate in _dispatch_gates.items()
        }


def get_glossary_revision() -> str:
    try:
        from javsp.config import Cfg
        runtime = getattr(Cfg(), 'translation_runtime', None)
        if runtime is not None:
            value = getattr(runtime, 'glossary_revision', None)
            if value is not None:
                return str(value)
    except Exception:
        pass
    return product_env('GLOSSARY_REVISION', '1')


def get_model_version() -> str:
    try:
        from javsp.config import Cfg
        runtime = getattr(Cfg(), 'translation_runtime', None)
        if runtime is not None:
            value = getattr(runtime, 'model_version', None)
            if value:
                return str(value)
    except Exception:
        pass
    return product_env('TRANSLATION_MODEL_VERSION', '')


def _engine_fingerprint(engine) -> dict:
    """构造影响输出的引擎标识；不包含 api_key 等密钥。"""
    if engine is None:
        return {}
    url = getattr(engine, 'url', None)
    url_text = str(url) if url else ''
    return {
        'name': str(getattr(engine, 'name', '') or ''),
        'model': str(getattr(engine, 'model', '') or ''),
        'endpoint': hashlib.sha256(url_text.encode('utf-8')).hexdigest()[:16] if url_text else '',
    }


def make_translation_cache_key(*, field, text, engine, prompt=None, glossary_revision=None,
                               context=None, params=None, target_lang=TARGET_LANGUAGE,
                               model_version=None) -> str:
    if glossary_revision is None:
        glossary_revision = get_glossary_revision()
    if model_version is None:
        model_version = get_model_version()
    context_value = context
    if isinstance(context, (list, tuple, set)):
        context_value = list(context)
    payload = {
        'v': 1,
        'field': str(field or 'default'),
        'text': str(text if text is not None else ''),
        'target_lang': str(target_lang or TARGET_LANGUAGE),
        'engine': _engine_fingerprint(engine),
        'prompt': str(prompt) if prompt is not None else '',
        'prompt_version': PROMPT_VERSION,
        'glossary_revision': str(glossary_revision),
        'model_version': str(model_version or ''),
        'context': context_value,
        'params': params or {},
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    return 'tr:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()


class _Flight:
    def __init__(self):
        self.event = threading.Event()
        self.result = None
        self.error = None


_inflight_lock = threading.Lock()
_inflight = {}


def inflight_count() -> int:
    with _inflight_lock:
        return len(_inflight)


def _error_result(error):
    if isinstance(error, dict):
        return copy.deepcopy(error)
    name = type(error).__name__ if error is not None else 'Exception'
    return {'error': f'相同翻译请求失败: {name}'}


def run_singleflight(key, func, wait_timeout=None):
    """同键只执行一次 func，其余调用等待并共享结果；超时或失败时等待者都能退出。"""
    timeout = DEFAULT_WAIT_TIMEOUT if wait_timeout is None else float(wait_timeout)
    with _inflight_lock:
        flight = _inflight.get(key)
        if flight is None:
            flight = _Flight()
            _inflight[key] = flight
            owner = True
        else:
            owner = False
    if not owner:
        if not flight.event.wait(timeout):
            return {'error': '等待相同翻译请求超时'}
        if flight.error is not None:
            return _error_result(flight.error)
        return copy.deepcopy(flight.result)
    try:
        result = func()
    except BaseException as e:
        flight.error = e if isinstance(e, Exception) else type(e).__name__
        flight.event.set()
        with _inflight_lock:
            if _inflight.get(key) is flight:
                _inflight.pop(key, None)
        if isinstance(e, Exception):
            return {'error': f'翻译请求失败: {type(e).__name__}'}
        raise
    flight.result = copy.deepcopy(result)
    flight.event.set()
    with _inflight_lock:
        if _inflight.get(key) is flight:
            _inflight.pop(key, None)
    return copy.deepcopy(result)


def _maybe_store_translation(store, key, source_text, result) -> bool:
    if store is None or not isinstance(result, dict):
        return False
    if 'error' in result:
        return False
    translated = result.get('trans')
    if not isinstance(translated, str) or not translated.strip():
        return False
    if translated.strip() == str(source_text).strip():
        return False
    return bool(store.translation_put(key, source_text, result))


def translate_cached(texts, engine, actress=None, prompt=None, *, field=None, context=None,
                     force_refresh=None, force_translate=None, cache=None, dispatch,
                     wait_timeout=None, glossary_revision=None, model_version=None,
                     params=None):
    if engine is None:
        return {'trans': texts, 'orig': texts}
    if dispatch is None:
        raise ValueError('dispatch is required')
    if field is None:
        field = current_translation_field()
    if context is None:
        context = current_translation_context()
    if force_refresh is None:
        force_refresh = current_force_refresh()
    if force_translate is None:
        force_translate = current_force_translate()
        if force_translate is None:
            force_translate = product_env('FORCE_TRANSLATE', '').lower() in ('1', 'true', 'yes')
    manual_force = bool(force_refresh) or bool(force_translate)
    store = cache if cache is not None else cache_mod.current_cache()
    key = make_translation_cache_key(
        field=field, text=texts, engine=engine, prompt=prompt,
        glossary_revision=glossary_revision, context=context, params=params,
        model_version=model_version)
    forced = bool(force_refresh) or bool(store is not None and store.force_refresh)
    if not manual_force and is_pure_chinese_text(texts):
        if store is not None and not forced:
            cached = store.translation_get(key)
            if cached is not None:
                cached.setdefault('orig', texts)
                return cached
        logger.debug('跳过纯中文内容翻译: 字段=%s', field)
        return {'trans': texts, 'orig': texts, 'skipped': 'chinese'}

    def execute():
        if store is not None and not forced:
            cached = store.translation_get(key)
            if cached is not None:
                cached.setdefault('orig', texts)
                return cached
        protected_text, tokens = protect_glossary(texts)
        # 并发上限放在实际发出请求的位置：执行引擎调用的线程才占用名额
        with dispatch_gate().slot():
            result = dispatch(protected_text)
        if not isinstance(result, dict):
            if isinstance(result, str) and result.strip():
                result = {'trans': result}
            else:
                result = {'error': '翻译结果格式无效'}
        result_copy = copy.deepcopy(result)
        if 'error' not in result_copy:
            _restore_glossary_in_result(result_copy, tokens)
            result_copy['orig'] = texts
            quality_flag, issues = evaluate_translation_quality(
                texts, result_copy, glossary_tokens=tokens)
            if quality_flag:
                result_copy['quality_flag'] = quality_flag
                result_copy['quality_issues'] = issues
                logger.warning('译文质量待复核（%s）: 字段=%s', ','.join(issues), field)
        _maybe_store_translation(store, key, texts, result_copy)
        return result_copy

    return run_singleflight(key, execute, wait_timeout=wait_timeout)


def default_health_check(url='http://127.0.0.1:8080/health', timeout=DEFAULT_HEALTH_TIMEOUT):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200 and b'ok' in resp.read(64)
    except Exception:
        return False


class LocalTranslationService:
    """本地翻译模型服务生命周期：预热、健康检查、空闲释放和并发限制。

    仅停止本实例启动（owned）且无进行中任务的服务；外部已启动的服务由外部管理。
    """

    def __init__(self, *, health_check=None, start_process=None, stop_process=None,
                 clock=None, sleep=None, max_inflight=DEFAULT_MAX_INFLIGHT,
                 idle_minutes=DEFAULT_IDLE_MINUTES, prewarm_timeout=45.0):
        self._health_check = health_check or default_health_check
        self._start_process = start_process
        self._stop_process = stop_process
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self.max_inflight = max(1, int(max_inflight or 1))
        self.idle_minutes = max(0.0, float(
            idle_minutes if idle_minutes is not None else DEFAULT_IDLE_MINUTES))
        self.prewarm_timeout = float(prewarm_timeout)
        self._lock = threading.RLock()
        self._semaphore = threading.BoundedSemaphore(self.max_inflight)
        self._active = 0
        self._max_observed_active = 0
        self._owned_process = None
        self._ready = False
        self._last_activity = None
        self._started_at = None

    @property
    def owned_process(self):
        with self._lock:
            return self._owned_process

    @property
    def active_tasks(self) -> int:
        with self._lock:
            return self._active

    @property
    def max_observed_active(self) -> int:
        with self._lock:
            return self._max_observed_active

    @property
    def ready(self) -> bool:
        with self._lock:
            return self._ready

    @property
    def owned(self) -> bool:
        with self._lock:
            return self._owned_process is not None

    def is_healthy(self) -> bool:
        try:
            return bool(self._health_check())
        except Exception:
            return False

    def start_process(self):
        with self._lock:
            proc = self._owned_process
            if proc is not None and getattr(proc, 'poll', lambda: None)() is None:
                return proc
            if self._start_process is None:
                return None
            try:
                proc = self._start_process()
            except Exception:
                proc = None
            if proc is None:
                return None
            self._owned_process = proc
            self._ready = False
            self._started_at = self._clock()
            self._last_activity = self._started_at
            return proc

    def mark_ready(self):
        with self._lock:
            if self._owned_process is not None:
                self._ready = True
                self._last_activity = self._clock()

    def prewarm(self, timeout=None) -> bool:
        """健康检查；必要时启动本实例服务并等待就绪。外部已启动的服务不接管。"""
        if self.is_healthy():
            with self._lock:
                self._ready = True
                if self._last_activity is None:
                    self._last_activity = self._clock()
            return True
        proc = self.start_process()
        if proc is None:
            return False
        limit = self.prewarm_timeout if timeout is None else float(timeout)
        deadline = self._clock() + limit
        while self._clock() < deadline:
            if self.is_healthy():
                self.mark_ready()
                return True
            poll = getattr(proc, 'poll', None)
            if callable(poll) and poll() is not None:
                break
            self._sleep(0.2)
        self._stop_owned()
        return False

    @contextlib.contextmanager
    def task(self):
        """限制本地模型并发请求数并记录有任务进行中。"""
        self._semaphore.acquire()
        with self._lock:
            self._active += 1
            self._max_observed_active = max(self._max_observed_active, self._active)
            self._last_activity = self._clock()
        try:
            yield
        finally:
            with self._lock:
                self._active = max(0, self._active - 1)
                self._last_activity = self._clock()
            self._semaphore.release()

    def idle_expired(self, now=None) -> bool:
        with self._lock:
            if self._owned_process is None or self._active > 0 or not self._ready:
                return False
            current = self._clock() if now is None else float(now)
            last = self._last_activity if self._last_activity is not None else self._started_at
            if last is None:
                return False
            return (current - last) >= self.idle_minutes * 60.0

    def release_if_idle(self, now=None) -> bool:
        if not self.idle_expired(now):
            return False
        return self._stop_owned()

    def shutdown(self, force=False) -> bool:
        """退出时调用：只停止本实例启动且没有进行中任务的服务。"""
        with self._lock:
            if self._owned_process is None:
                return False
            if self._active > 0 and not force:
                return False
        return self._stop_owned()

    def _stop_owned(self) -> bool:
        with self._lock:
            proc = self._owned_process
            if proc is None:
                return False
            self._owned_process = None
            self._ready = False
            self._last_activity = None
            self._started_at = None
        try:
            if self._stop_process is not None:
                self._stop_process(proc)
                return True
            poll = getattr(proc, 'poll', lambda: None)
            if callable(poll) and poll() is None:
                terminate = getattr(proc, 'terminate', None)
                if callable(terminate):
                    terminate()
                    wait = getattr(proc, 'wait', None)
                    if callable(wait):
                        try:
                            wait(timeout=3)
                        except Exception:
                            kill = getattr(proc, 'kill', None)
                            if callable(kill):
                                kill()
            return True
        except Exception:
            return False
