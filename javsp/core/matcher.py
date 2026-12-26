"""字段择优、编号冲突拦截与字段决策证据（C07）。

- 调度排名（strategy.SiteMetrics）只决定站点请求顺序，不改变最终字段优先级；
  最终合并始终按配置站点顺序进行。
- 每个字段保留候选来源、实际值与选择理由以及规则版本，供体检/回看与后续 Jellyfin 同步核对。
- 编号是移动文件的前提：站点返回与目标影片不一致的明确编号时拦截该结果，不自动移动文件。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time

MATCHER_RULE_VERSION = '1'

_FIELD_REASON_SPECIAL = {
    'genre': 'special_priority:javdb',
    'preview_pics': 'special_priority:javdb',
    'actress_pics': 'special_priority:jav321',
}
_SKIP_FIELDS = {
    'success', '_event_log', 'title_break', 'ori_title_break', 'covers', 'big_covers',
    'field_decisions', 'translation_review',
}
_NORM_RE = re.compile(r'[^0-9A-Za-z]+')


def normalize_id(kind: str, value) -> str:
    if value is None:
        return ''
    text = _NORM_RE.sub('', str(value).strip())
    if kind == 'cid':
        return text.lower()
    return text.upper()


def find_id_conflict(requested, result):
    """返回编号冲突说明；无冲突或缺少编号证据时返回 None。"""
    if requested is None or result is None:
        return None
    req_dvdid = normalize_id('dvdid', getattr(requested, 'dvdid', None))
    res_dvdid = normalize_id('dvdid', getattr(result, 'dvdid', None))
    req_cid = normalize_id('cid', getattr(requested, 'cid', None))
    res_cid = normalize_id('cid', getattr(result, 'cid', None))
    if req_dvdid and res_dvdid and req_dvdid != res_dvdid:
        return f'dvdid:{req_dvdid}->{res_dvdid}'
    data_src = getattr(requested, 'data_src', None) or getattr(result, 'data_src', None)
    # cid 仅在请求目标以 cid 为主或双方都有 cid 时校验；部分站点只返回 dvdid
    if req_cid and res_cid and req_cid != res_cid:
        if data_src == 'cid' or not req_dvdid or (req_dvdid and res_dvdid and req_dvdid == res_dvdid):
            return f'cid:{req_cid}->{res_cid}'
    return None


def _json_value(value):
    try:
        json.dumps(value, ensure_ascii=False)
        return copy.deepcopy(value)
    except (TypeError, ValueError):
        return str(value)


def _candidate_entries(all_info, field):
    candidates = []
    for source, info in (all_info or {}).items():
        if info is None:
            continue
        value = getattr(info, field, None)
        if value in (None, '', [], {}):
            continue
        candidates.append({'source': str(source), 'value': _json_value(value)})
    return candidates


def build_field_decisions(movie, all_info, final_info=None, cfg=None):
    """根据最终汇总结果生成逐字段决策记录（候选、选中来源、理由、规则版本）。"""
    if final_info is None:
        final_info = getattr(movie, 'info', None)
    if final_info is None:
        return []
    fields = []
    for name in dir(final_info):
        if name.startswith('_') or name in _SKIP_FIELDS:
            continue
        try:
            value = getattr(final_info, name)
        except Exception:
            continue
        if callable(value):
            continue
        fields.append(name)
    for extra in ('covers', 'big_covers'):
        if extra not in fields:
            try:
                if hasattr(final_info, extra):
                    fields.append(extra)
            except Exception:
                pass
    decisions = []
    for field in sorted(set(fields)):
        final_value = getattr(final_info, field, None)
        candidates = _candidate_entries(all_info, field)
        if field in ('covers', 'big_covers'):
            # 封面候选顺序由合并规则生成，单独补充来源图
            candidates = [
                {'source': str(src), 'value': _json_value(getattr(info, 'cover', None) if field == 'covers'
                                                           else getattr(info, 'big_cover', None))}
                for src, info in (all_info or {}).items()
                if getattr(info, 'cover' if field == 'covers' else 'big_cover', None)
            ]
        chosen_source = None
        if field == 'actress_pics' and isinstance(final_value, dict):
            # 该字段按演员合并，记录任一来源即可；优先首个包含值的来源
            for candidate in candidates:
                if candidate['source']:
                    chosen_source = candidate['source']
                    break
        else:
            for candidate in candidates:
                if candidate['value'] == final_value:
                    chosen_source = candidate['source']
                    break
                if field == 'covers' and isinstance(final_value, list) and candidate['value'] in final_value:
                    chosen_source = candidate['source']
                    break
                if field == 'big_covers' and isinstance(final_value, list) and candidate['value'] in final_value:
                    chosen_source = candidate['source']
                    break
        reason = _FIELD_REASON_SPECIAL.get(field, 'config_priority_first_nonempty')
        if field == 'cover':
            reason = 'cover_policy:javdb'
        elif field in ('covers', 'big_covers'):
            reason = 'cover_policy:collect_in_priority_order'
        elif field == 'actress_pics':
            reason = 'merge_special_priority_and_union'
        elif field in ('dvdid', 'cid'):
            reason = 'identity_evidence_respect_site_avid' if cfg is None else 'identity_evidence'
        if not candidates and final_value in (None, '', [], {}):
            continue
        decisions.append({
            'field': field,
            'chosen_source': chosen_source,
            'value': _json_value(final_value),
            'candidates': candidates,
            'reasons': [reason],
            'rule_version': MATCHER_RULE_VERSION,
        })
    return decisions


def decision_id_for(item_id, field, rule_version=MATCHER_RULE_VERSION):
    raw = f'{item_id or ""}|{field}|{rule_version}'
    return 'fd-' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]


def persist_field_decisions(db, item_id, decisions, now=None):
    """把字段决策证据写入 library.db 的 field_decisions（同 item/field 更新）。"""
    if db is None or not item_id:
        return 0
    now = int(time.time() if now is None else now)
    written = 0
    with db.write() as conn:
        for decision in decisions or []:
            field = decision.get('field')
            if not field:
                continue
            did = decision_id_for(item_id, field, decision.get('rule_version', MATCHER_RULE_VERSION))
            conn.execute(
                'INSERT INTO field_decisions (decision_id, item_id, field, chosen_source, '
                'value_json, candidates_json, reasons_json, rule_version, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(decision_id) DO UPDATE SET chosen_source = excluded.chosen_source, '
                'value_json = excluded.value_json, candidates_json = excluded.candidates_json, '
                'reasons_json = excluded.reasons_json, rule_version = excluded.rule_version, '
                'updated_at = excluded.updated_at',
                (did, item_id, field, decision.get('chosen_source'),
                 json.dumps(decision.get('value'), ensure_ascii=False, default=str),
                 json.dumps(decision.get('candidates') or [], ensure_ascii=False, default=str),
                 json.dumps(decision.get('reasons') or [], ensure_ascii=False, default=str),
                 str(decision.get('rule_version', MATCHER_RULE_VERSION)), now, now))
            written += 1
    return written


def list_field_decisions(db, item_id=None):
    conn = db.connection()
    if item_id is None:
        rows = conn.execute('SELECT * FROM field_decisions ORDER BY item_id, field').fetchall()
    else:
        rows = conn.execute(
            'SELECT * FROM field_decisions WHERE item_id = ? ORDER BY field', (item_id,)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        for key in ('value_json', 'candidates_json', 'reasons_json'):
            try:
                item[key.replace('_json', '')] = json.loads(item.pop(key) or 'null')
            except (TypeError, ValueError):
                item[key.replace('_json', '')] = None
        result.append(item)
    return result
