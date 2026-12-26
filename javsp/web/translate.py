"""网页翻译接口"""
# 由于翻译服务不走代理，而且需要自己的错误处理机制，因此不通过base.py来管理网络请求
import os
import re
import sys
import json
import time
import threading
from pathlib import Path
from typing import Union
import uuid
import random
import logging
from pydantic_core import Url
import requests
from hashlib import md5


__all__ = ['translate', 'translate_movie_info']


from javsp.config import BaiduTranslateEngine, BingTranslateEngine, Cfg, ClaudeTranslateEngine, GoogleTranslateEngine, OpenAITranslateEngine, SakuraTranslateEngine, TranslateEngine
from javsp.datatype import MovieInfo
from javsp.web.base import read_proxy
from javsp.services import translation as translation_service


logger = logging.getLogger(__name__)


def _describe_engine(engine) -> str:
    """生成不含密钥等敏感信息的引擎描述，用于错误日志"""
    name = getattr(engine, 'name', 'unknown')
    model = getattr(engine, 'model', None)
    return f'{name}({model})' if model else str(name)


_ACTRESS_CACHE_LOCK = threading.Lock()
_ACTRESS_PROMPT = (
    '请把下面的日本AV女优日文名翻译成中文圈通用译名（简体中文），不要保留假名，不要解释。'
    '参考示例：相沢みなみ→相泽南，明里つむぎ→明里紬，三上悠亜→三上悠亚，'
    'ひなたまりん→日向真凛，河北彩花→河北彩花。只输出中文译名：')
_ACTRESS_FALLBACK_PROMPTS = [
    '请把下面的日本女优名翻译成简体中文，假名部分请音译成汉字，不要保留假名，不要解释。'
    '例如：一宮るい→一宫瑠衣，七沢みあ→七泽美亚，青空ひかり→青空光，中山ふみか→中山文香。只输出译名：',
    '将下面的日文姓名译成简体中文（汉字转简体，假名按读音写成常用汉字），只输出译名：',
]
_KANA_RE = re.compile(r'[\u3040-\u30ff]')
_alias_candidates = None
_curated_zh = None


def _load_curated_zh() -> dict:
    """人工校对过的女优名中文映射（data/actress_zh_extra.json）"""
    global _curated_zh
    if _curated_zh is not None:
        return _curated_zh
    mapping = {}
    try:
        path = _data_dir() / 'actress_zh_extra.json'
        if path.is_file():
            mapping = json.loads(path.read_text(encoding='utf-8'))
    except Exception as e:
        logger.debug(f'读取女优名校对着色表失败: {e}')
    _curated_zh = mapping
    return mapping


def _data_dir() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent / 'data'
    return Path(__file__).resolve().parent.parent.parent / 'data'


def _actress_cache_path() -> Path:
    return _data_dir() / 'actress_zh.json'


def _load_alias_candidates() -> dict:
    """从 data/actress_alias.json 中整理出每个日文名对应的中文别名候选"""
    global _alias_candidates
    if _alias_candidates is not None:
        return _alias_candidates
    candidates = {}
    try:
        alias_path = _data_dir() / 'actress_alias.json'
        if alias_path.is_file():
            alias = json.loads(alias_path.read_text(encoding='utf-8'))
            for fixed_name, names in alias.items():
                ordered = list(names)
                if fixed_name not in ordered:
                    ordered.append(fixed_name)
                zh = [n for n in ordered
                      if n and n != fixed_name and not _KANA_RE.search(n) and re.search(r'[\u4e00-\u9fff]', n)]
                if zh:
                    for n in ordered:
                        candidates.setdefault(n, zh)
    except Exception as e:
        logger.debug(f'读取女优别名表失败: {e}')
    _alias_candidates = candidates
    return candidates


def _load_actress_cache() -> dict:
    path = _actress_cache_path()
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding='utf-8'))
    except Exception as e:
        logger.debug(f'读取女优名翻译缓存失败: {e}')
    return {}


def _save_actress_cache(cache: dict):
    path = _actress_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception as e:
        logger.debug(f'保存女优名翻译缓存失败: {e}')


def _clean_name_translation(text: str) -> str:
    text = (text or '').strip()
    if not text:
        return ''
    text = text.splitlines()[0].strip()
    text = text.strip('"\'“”‘’《》 ')
    text = re.sub(r'[。.]+$', '', text).strip()
    return text


def _translate_one_actress(name: str, engine) -> str:
    """翻译单个女优名：优先用人工校对表，其次翻译模型，结果仍含假名时回退到内置别名表"""
    curated = _load_curated_zh().get(name)
    if curated:
        return curated

    def _ask(prompt):
        with translation_service.translation_context(field='actress_name'):
            result = translate(name, engine, prompt=prompt)
        if 'trans' not in result:
            raise RuntimeError(result.get('error', '未知翻译错误'))
        return _clean_name_translation(result['trans'])

    prompt = _ACTRESS_PROMPT if getattr(engine, 'name', '') == 'sakura' else None
    translated = ''
    try:
        translated = _ask(prompt)
    except Exception as e:
        logger.debug(f'翻译女优名失败: {name}: {e}')
    if translated and not _KANA_RE.search(translated):
        return translated
    # 结果仍含假名或翻译失败：尝试内置别名表里的中文名
    alias_zh = _load_alias_candidates().get(name)
    if alias_zh:
        return alias_zh[0]
    # 最后再尝试更偏音译的提示词
    for fallback_prompt in _ACTRESS_FALLBACK_PROMPTS:
        try:
            retry = _ask(fallback_prompt)
            if retry and not _KANA_RE.search(retry):
                return retry
        except Exception as e:
            logger.debug(f'音译女优名失败: {name}: {e}')
    return translated or name


def _translate_actress_key(key: str, engine) -> str:
    """翻译女优名（支持"女优A,女优B"这种合并写法，逐个人名翻译）"""
    parts = re.split(r'([,，、])', key)
    if len(parts) == 1:
        return _translate_one_actress(key, engine)
    out = []
    for part in parts:
        if part in (',', '，', '、'):
            out.append(',')
        elif part.strip():
            out.append(_translate_one_actress(part.strip(), engine))
    return ''.join(out)


def get_actress_translation_cache() -> dict:
    """返回女优名中文翻译缓存（原名 -> 中文名）"""
    with _ACTRESS_CACHE_LOCK:
        return dict(_load_actress_cache())


def translate_actress_names(names, engine) -> dict:
    """把女优名翻译成中文并缓存，返回 {原名: 中文名}；翻译失败的保留原名"""
    mapping = {}
    if engine is None:
        return mapping
    with _ACTRESS_CACHE_LOCK:
        cache = _load_actress_cache()
    curated = _load_curated_zh()
    pending = []
    seen = set()
    for name in names:
        if not name:
            continue
        key = name.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        # 人工校对表优先于自动翻译缓存
        if curated.get(key):
            mapping[name] = curated[key]
        elif cache.get(key):
            mapping[name] = cache[key]
        else:
            pending.append(name)
    new_entries = {}
    for name in pending:
        key = name.strip()
        translated = _translate_actress_key(key, engine)
        if not translated:
            translated = key
        mapping[name] = translated
        if translated != key:
            new_entries[key] = translated
    if new_entries:
        with _ACTRESS_CACHE_LOCK:
            latest = _load_actress_cache()
            changed = False
            for key, value in new_entries.items():
                if latest.get(key) != value:
                    latest[key] = value
                    changed = True
            if changed:
                _save_actress_cache(latest)
    return mapping


def _record_translation_review(info, field, result):
    """把译文复核原因写入条目（随 movie.json 持久化）并写入结构化事件。"""
    if not isinstance(result, dict):
        return
    flag = result.get('quality_flag')
    if not flag:
        return
    issues = list(result.get('quality_issues') or [])
    reviews = dict(getattr(info, 'translation_review', None) or {})
    reviews[str(field)] = {
        'quality_flag': flag,
        'issues': issues,
        'source': result.get('orig'),
        'value': result.get('trans'),
    }
    setattr(info, 'translation_review', reviews)
    try:
        from javsp.core import events as event_mod
        event_log = event_mod.current_log()
        if event_log is not None:
            event_log.emit(stage='translate', event='translation_quality_review',
                           status=flag, field=str(field),
                           quality_flag=flag, issues=','.join(issues))
    except Exception:
        pass


def translate_movie_info(info: MovieInfo):
    """根据配置翻译影片信息（翻译失败时保留原文，不阻断整理流程）"""
    # 翻译标题（javdb 等站点也可能预先给出原始标题 ori_title，不能据此判断已翻译）
    if info.title and Cfg().translator.fields.title:
        with translation_service.translation_context(field='title', context=list(info.actress or [])):
            result = translate(info.title, Cfg().translator.engine, info.actress)
        if result.get('skipped'):
            logger.debug('跳过翻译标题（纯中文内容）: ' + str(result.get('skipped')))
        elif result.get('trans'):
            if not info.ori_title:
                info.ori_title = info.title
                # 如果有的话，附加断句信息
                if 'orig_break' in result:
                    setattr(info, 'ori_title_break', result['orig_break'])
            info.title = result['trans']
            if 'trans_break' in result:
                setattr(info, 'title_break', result['trans_break'])
            _record_translation_review(info, 'title', result)
        else:
            logger.warning('翻译标题时出错，保留原文: ' + result.get('error', '翻译结果为空'))
    # 翻译简介
    if info.plot and Cfg().translator.fields.plot:
        with translation_service.translation_context(field='plot', context=list(info.actress or [])):
            result = translate(info.plot, Cfg().translator.engine, info.actress)
        if result.get('skipped'):
            logger.debug('跳过翻译简介（纯中文内容）: ' + str(result.get('skipped')))
        elif result.get('trans'):
            # 只有翻译过plot的影片才可能需要ori_plot属性，因此在运行时动态添加，而不添加到类型定义里
            setattr(info, 'ori_plot', info.plot)
            info.plot = result['trans']
            _record_translation_review(info, 'plot', result)
        else:
            logger.warning('翻译简介时出错，保留原文: ' + result.get('error', '翻译结果为空'))
    # 翻译女优名（用于生成的中文目录名和NFO演员名）
    if getattr(Cfg().translator.fields, 'actress', False) and info.actress:
        try:
            mapping = translate_actress_names(info.actress, Cfg().translator.engine)
            if mapping:
                info.actress = [mapping.get(i, i) for i in info.actress]
                if info.actress_pics:
                    info.actress_pics = {mapping.get(k, k): v for k, v in info.actress_pics.items()}
        except Exception as e:
            logger.warning(f'翻译女优名时出错，保留原文: {e}')
    return True

def translate(texts, engine: Union[
        BaiduTranslateEngine,
        BingTranslateEngine,
        ClaudeTranslateEngine,
        OpenAITranslateEngine,
        SakuraTranslateEngine,
        None
    ], actress=[], prompt=None):
    """
    翻译入口（带缓存与并发请求合并）：对错误进行处理并且统一返回格式

    Returns:
        dict: 翻译正常: {'trans': '译文', 'orig_break':['原句1', ...], 'trans_break': ['译句1', ...]}
              仅在能判断分句时有breaks字段，子句末尾可能有换行符\n
              翻译出错: {'error': 'baidu: 54000: PARAM_FROM_TO_OR_Q_EMPTY'}
    """
    if engine is None:
        return {'trans': texts, 'orig': texts}
    return translation_service.translate_cached(
        texts, engine, actress=actress, prompt=prompt,
        dispatch=lambda payload_text: _translate_engine(payload_text, engine, actress, prompt))


def _translate_engine(texts, engine: Union[
        BaiduTranslateEngine,
        BingTranslateEngine,
        ClaudeTranslateEngine,
        OpenAITranslateEngine,
        SakuraTranslateEngine,
        None
    ], actress=[], prompt=None):
    """实际调用各翻译引擎，统一返回格式。"""
    rtn = {}
    err_msg = ''
    if engine is None:
        return {'trans': texts}
    if engine.name == 'baidu':
        try:
            result = baidu_translate(texts, engine.app_id, engine.api_key)
            if 'error_code' not in result:
                # 百度翻译的结果中的组表示的是按换行符分隔的不同段落，而不是句子
                paragraphs = [i['dst'] for i in result['trans_result']]
                rtn = {'trans': '\n'.join(paragraphs)}
            else:
                err_msg = "{}: {}: {}".format(_describe_engine(engine), result['error_code'], result['error_msg'])
        except Exception as e:
            err_msg = "{}: {}: Exception: {}".format(_describe_engine(engine), -2, repr(e))
    elif engine.name == 'bing':
        try:
            # 使用动态词典保护原文中的女优名，防止翻译后认不出来
            for i in actress:
                texts = texts.replace(i, f'<mstrans:dictionary translation="{i}">{i}</mstrans:dictionary>')
            result = bing_translate(texts, api_key=engine.api_key)
            if 'error' not in result:
                sentLen = result[0]['translations'][0]['sentLen']
                orig_break, trans_break = [], []
                # 对原文进行断句
                remaining = texts
                for i in sentLen['srcSentLen']:
                    orig_break.append(remaining[:i])
                    remaining = remaining[i:]
                # 对译文进行断句
                remaining = result[0]['translations'][0]['text']
                for i in sentLen['transSentLen']:
                    # Bing会在译文的每个句尾添加一个空格，这并不符合中文的标点习惯，所以去掉这个空格
                    trans_break.append(remaining[:i].rstrip(' '))
                    remaining = remaining[i:]
                trans = ''.join(trans_break)
                rtn = {'trans': trans, 'orig_break': orig_break, 'trans_break': trans_break}
            else:
                err_msg = "{}: {}: {}".format(_describe_engine(engine), result['error']['code'], result['error']['message'])
        except Exception as e:
            err_msg = "{}: {}: Exception: {}".format(_describe_engine(engine), -2, repr(e))
    elif engine.name == 'claude':
        try:
            result = claude_translate(texts, engine.api_key)
            if 'error_code' not in result:
                rtn = {'trans': result}
            else:
                err_msg = "{}: {}: {}".format(_describe_engine(engine), result['error_code'], result['error_msg'])
        except Exception as e:
            err_msg = "{}: {}: Exception: {}".format(_describe_engine(engine), -2, repr(e))
    elif engine.name == 'openai':
        try:
            result = openai_translate(texts, engine.url, engine.api_key, engine.model)
            if 'error_code' not in result:
                rtn = {'trans': result}
            else:
                err_msg = "{}: {}: {}".format(_describe_engine(engine), result['error_code'], result['error_msg'])
        except Exception as e:
            err_msg = "{}: {}: Exception: {}".format(_describe_engine(engine), -2, repr(e))
    elif engine.name == 'sakura':
        try:
            result = sakura_translate(texts, engine.url, engine.model, prompt=prompt)
            if 'error_code' not in result:
                rtn = {'trans': result}
            else:
                err_msg = "{}: {}: {}".format(_describe_engine(engine), result['error_code'], result['error_msg'])
        except Exception as e:
            err_msg = "{}: {}: Exception: {}".format(_describe_engine(engine), -2, repr(e))
    elif engine.name == 'google':
        try:
            result = google_trans(texts)
            # 经测试，翻译成功时会带有'sentences'字段；失败时不带，也没有故障码
            if 'sentences' in result:
                # Google会对句子分组，完整的译文需要自行拼接
                orig_break = [i['orig'] for i in result['sentences']]
                trans_break = [i['trans'] for i in result['sentences']]
                trans = ''.join(trans_break)
                rtn = {'trans': trans, 'orig_break': orig_break, 'trans_break': trans_break}
            else:
                err_msg = "{}: {}: {}".format(_describe_engine(engine), result['error_code'], result['error_msg'])
        except Exception as e:
            err_msg = "{}: {}: Exception: {}".format(_describe_engine(engine), -2, repr(e))
    else:
        return {'trans': texts}

    if rtn == {}:
        rtn['error'] = err_msg

    return rtn

def baidu_translate(texts, app_id, api_key, to='zh'):
    """使用百度翻译文本（默认翻译为简体中文）"""
    api_url = "https://api.fanyi.baidu.com/api/trans/vip/translate"
    headers = {'Content-Type': 'application/x-www-form-urlencoded'}
    salt = random.randint(0, 0x7FFFFFFF)
    sign_input = app_id + texts + str(salt) + api_key
    sign = md5(sign_input.encode('utf-8')).hexdigest()
    payload = {'appid': app_id, 'q': texts, 'from': 'auto', 'to': to, 'salt': salt, 'sign': sign}
    # 由于百度标准版限制QPS为1，连续翻译标题和简介会超限，因此需要添加延时
    now = time.perf_counter()
    last_access = getattr(baidu_translate, '_last_access', -1)
    wait = 1.0 - (now - last_access)
    if wait > 0:
        time.sleep(wait)
    r = requests.post(api_url, params=payload, headers=headers, timeout=30)
    result = r.json()
    baidu_translate._last_access = time.perf_counter()
    return result


def bing_translate(texts, api_key, to='zh-Hans'):
    """使用Bing翻译文本（默认翻译为简体中文）"""
    api_url = "https://api.cognitive.microsofttranslator.com/translate"
    params = {'api-version': '3.0', 'to': to, 'includeSentenceLength': True}
    headers = {
        'Ocp-Apim-Subscription-Key': api_key,
        'Ocp-Apim-Subscription-Region': 'global',
        'Content-type': 'application/json',
        'X-ClientTraceId': str(uuid.uuid4())
    }
    body = [{'text': texts}]
    r = requests.post(api_url, params=params, headers=headers, json=body, timeout=30)
    result = r.json()
    return result


_google_trans_wait = 60
def google_trans(texts, to='zh_CN'):
    """使用Google翻译文本（默认翻译为简体中文）"""
    # API: https://www.jianshu.com/p/ce35d89c25c3
    # client参数的选择: https://github.com/lmk123/crx-selection-translate/issues/223#issue-184432017
    global _google_trans_wait
    url = f"https://translate.google.com.hk/translate_a/single?client=gtx&dt=t&dj=1&ie=UTF-8&sl=auto&tl={to}&q={texts}"
    proxies = read_proxy()
    r = requests.get(url, proxies=proxies, timeout=30)
    while r.status_code == 429:
        logger.warning(f"HTTP {r.status_code}: {r.reason}: Google翻译请求超限，将等待{_google_trans_wait}秒后重试")
        time.sleep(_google_trans_wait)
        r = requests.get(url, proxies=proxies, timeout=30)
        if r.status_code == 429:
            _google_trans_wait += random.randint(60, 90)
    if r.status_code == 200:
        result = r.json()
    else:
        result = {'error_code': r.status_code, 'error_msg': r.reason}
    time.sleep(4) # Google翻译的API有QPS限制，因此需要等待一段时间
    return result

def claude_translate(texts, api_key, to="zh_CN"):
    """使用Claude翻译文本（默认翻译为简体中文）"""
    api_url = "https://api.anthropic.com/v1/messages"
    headers = {
        "x-api-key": api_key,
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    data = {
        "model": "claude-3-haiku-20240307",
        "system": f"Translate the following Japanese paragraph into {to}, while leaving non-Japanese text, names, or text that does not look like Japanese untranslated. Reply with the translated text only, do not add any text that is not in the original content.",
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": texts}],
    }
    r = requests.post(api_url, headers=headers, json=data, timeout=30)
    if r.status_code == 200:
        result = r.json().get("content", [{}])[0].get("text", "").strip()
    else:
        result = {
            "error_code": r.status_code,
            "error_msg": r.json().get("error", {}).get("message", r.reason),
        }
    return result

def sakura_translate(texts, url: Url, model: str, prompt=None):
    """使用本地 SakuraLLM（通过 llama.cpp 的 OpenAI 兼容接口）翻译日文文本"""
    api_url = str(url)
    data = {
        "messages": [
            {"role": "user", "content": (prompt or '将下面的日文文本翻译成中文：') + texts},
        ],
        "model": model,
        "temperature": 0.1,
        "top_p": 0.3,
        "max_tokens": 1024,
        "stream": False,
    }
    r = requests.post(api_url, json=data, timeout=180)
    if r.status_code == 200:
        content = r.json().get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        # 兼容部分模型输出的思考内容
        content = re.sub(r"<think>.*?</think>\s*", "", content, flags=re.S).strip()
        return content
    try:
        err_msg = r.json().get("error", {}).get("message", r.reason)
    except Exception:
        err_msg = r.reason
    return {"error_code": r.status_code, "error_msg": err_msg}


def openai_translate(texts, url: Url, api_key: str, model: str, to="zh_CN"):
    """使用 OpenAI 翻译文本（默认翻译为简体中文）"""
    api_url = str(url)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    data = {
         "messages": [
           {
             "role": "system",
             "content": f"Translate the following Japanese paragraph into {to}, while leaving non-Japanese text, names, or text that does not look like Japanese untranslated. Reply with the translated text only, do not add any text that is not in the original content."
           },
           {
             "role": "user",
             "content": texts
           }
         ],
         "model": model,
         "temperature": 0,
         "max_tokens": 1024,
    }
    r = requests.post(api_url, headers=headers, json=data, timeout=30)
    if r.status_code == 200:
        if 'error' in r.json():
            result = {
                "error_code": r.status_code,
                "error_msg": r.json().get("error", {}).get("message", ""),
            }
        else:
            result = r.json().get("choices", [{}])[0].get("message", {}).get("content", "").strip()
    else:
        result = {
            "error_code": r.status_code,
            "error_msg": r.reason,
        }
    return result
