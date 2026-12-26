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
import threading

from javsp.storage import cache as cache_mod

logger = logging.getLogger('javsp.services.translation')

PROMPT_VERSION = '1'
TARGET_LANGUAGE = 'zh-CN'
DEFAULT_WAIT_TIMEOUT = 180.0

_field_var = contextvars.ContextVar('javsp_translation_field', default='default')
_context_var = contextvars.ContextVar('javsp_translation_context', default=None)
_force_var = contextvars.ContextVar('javsp_translation_force_refresh', default=None)


@contextlib.contextmanager
def translation_context(field=None, context=None, force_refresh=None):
    """为当前线程上下文补充字段、演员上下文或强制刷新标记。"""
    tokens = []
    if field is not None:
        tokens.append((_field_var, _field_var.set(str(field))))
    if context is not None:
        if isinstance(context, (list, tuple, set)):
            context = list(context)
        tokens.append((_context_var, _context_var.set(context)))
    if force_refresh is not None:
        tokens.append((_force_var, _force_var.set(bool(force_refresh))))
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
    return os.environ.get('JAVSP_GLOSSARY_REVISION', '1')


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
    return os.environ.get('JAVSP_TRANSLATION_MODEL_VERSION', '')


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
                     force_refresh=None, cache=None, dispatch, wait_timeout=None,
                     glossary_revision=None, model_version=None, params=None):
    if engine is None:
        return {'trans': texts}
    if dispatch is None:
        raise ValueError('dispatch is required')
    if field is None:
        field = current_translation_field()
    if context is None:
        context = current_translation_context()
    if force_refresh is None:
        force_refresh = current_force_refresh()
    store = cache if cache is not None else cache_mod.current_cache()
    key = make_translation_cache_key(
        field=field, text=texts, engine=engine, prompt=prompt,
        glossary_revision=glossary_revision, context=context, params=params,
        model_version=model_version)
    forced = bool(force_refresh) or bool(store is not None and store.force_refresh)

    def execute():
        if store is not None and not forced:
            cached = store.translation_get(key)
            if cached is not None:
                return cached
        result = dispatch()
        if not isinstance(result, dict):
            if isinstance(result, str) and result.strip():
                result = {'trans': result}
            else:
                result = {'error': '翻译结果格式无效'}
        result_copy = copy.deepcopy(result)
        _maybe_store_translation(store, key, texts, result_copy)
        return result_copy

    return run_singleflight(key, execute, wait_timeout=wait_timeout)
