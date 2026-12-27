"""预览计划生成与统一增量修复执行器（B03/B05）。

计划生成只读取媒体目录，把比较结果、动作依赖、路径映射与冲突写入 library.db。
字段保护规则：
- 人工锁定字段（field_state.locked=1）永不覆盖；
- 上次程序写入值被外部改动（当前磁盘值 != field_state.value）视为人工修改，保留并记冲突；
- 首次接管旧库时非空未知来源值视为受保护：隐式动作（重建 NFO 等）保留并记冲突，
  仅在用户明确选择该字段的动作中允许覆盖并记录提示。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

from PIL import Image

from javsp.core import plan as plan_mod
from javsp.image import valid_pic
from javsp.library.fileid import (
    fingerprint_file,
    normalize_path,
    path_key,
    sha256_file,
)
from javsp.library.index import _cfg_or_default, list_items, sync_library_index, update_item_paths
from javsp.library.naming import expected_layout, layout_paths
from javsp.nfo import patch_nfo_text, read_nfo_fields
from javsp.storage import jobs as jobs_mod

logger = logging.getLogger('javsp.library.repair')

ACTION_FILL_FANARTS = 'fill_fanarts'
ACTION_UPDATE_ACTOR_THUMBS = 'update_actor_thumbs'
ACTION_UPDATE_FIELDS = 'update_fields'
ACTION_UPDATE_SCORE_GENRE = 'update_score_genre'
ACTION_RETRANSLATE = 'retranslate'
ACTION_REDOWNLOAD_COVER = 'redownload_cover'
ACTION_RECROP_POSTER = 'recrop_poster'
ACTION_REBUILD_NFO = 'rebuild_nfo'
ACTION_RENAME = 'rename'

ALL_ACTION_TYPES = (
    ACTION_UPDATE_FIELDS,
    ACTION_UPDATE_SCORE_GENRE,
    ACTION_UPDATE_ACTOR_THUMBS,
    ACTION_REBUILD_NFO,
    ACTION_RETRANSLATE,
    ACTION_FILL_FANARTS,
    ACTION_RECROP_POSTER,
    ACTION_REDOWNLOAD_COVER,
    ACTION_RENAME,
)
DEFAULT_ACTION_TYPES = (
    ACTION_FILL_FANARTS,
    ACTION_UPDATE_ACTOR_THUMBS,
    ACTION_REBUILD_NFO,
    ACTION_RENAME,
)

ALIASES = {
    'fanart': ACTION_FILL_FANARTS,
    'fanarts': ACTION_FILL_FANARTS,
    'fill_fanarts': ACTION_FILL_FANARTS,
    'thumb': ACTION_UPDATE_ACTOR_THUMBS,
    'thumbs': ACTION_UPDATE_ACTOR_THUMBS,
    'actor_thumbs': ACTION_UPDATE_ACTOR_THUMBS,
    'avatar': ACTION_UPDATE_ACTOR_THUMBS,
    'avatars': ACTION_UPDATE_ACTOR_THUMBS,
    'update_actor_thumbs': ACTION_UPDATE_ACTOR_THUMBS,
    'field': ACTION_UPDATE_FIELDS,
    'fields': ACTION_UPDATE_FIELDS,
    'update_fields': ACTION_UPDATE_FIELDS,
    'score': ACTION_UPDATE_SCORE_GENRE,
    'genre': ACTION_UPDATE_SCORE_GENRE,
    'score_genre': ACTION_UPDATE_SCORE_GENRE,
    'update_score_genre': ACTION_UPDATE_SCORE_GENRE,
    'retranslate': ACTION_RETRANSLATE,
    'translate': ACTION_RETRANSLATE,
    'nfo': ACTION_REBUILD_NFO,
    'rebuild_nfo': ACTION_REBUILD_NFO,
    'rename': ACTION_RENAME,
    'rename_only': ACTION_RENAME,
    'cover': ACTION_REDOWNLOAD_COVER,
    'redownload_cover': ACTION_REDOWNLOAD_COVER,
    'recrop': ACTION_RECROP_POSTER,
    'recrop_poster': ACTION_RECROP_POSTER,
}

ALL_FIELD_TOKENS = {
    'title', 'plot', 'score', 'genre', 'actress', 'ori_title', 'duration',
    'director', 'producer', 'publish_date', 'preview_video', 'serial',
    'dvdid', 'cid', 'tag',
}
_FIELD_ALIASES = {
    'originaltitle': 'ori_title',
    'rating': 'score',
    'runtime': 'duration',
    'studio': 'producer',
    'premiered': 'publish_date',
    'trailer': 'preview_video',
    'genre_norm': 'genre',
    'tags': 'tag',
    'actors': 'actress',
}
_NFO_FIELD_KEYS = {
    'title': 'title', 'ori_title': 'ori_title', 'score': 'score', 'plot': 'plot',
    'duration': 'duration', 'director': 'director', 'producer': 'producer',
    'publish_date': 'publish_date', 'preview_video': 'preview_video', 'serial': 'serial',
    'dvdid': 'dvdid', 'cid': 'cid', 'genre': 'genre', 'tag': 'tag', 'actress': 'actress',
}
_MULTI_FIELDS = {'genre', 'tag', 'actress'}
_KANA_RE = re.compile(r'[\u3040-\u30ff]')
_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')


class MaintenanceError(RuntimeError):
    pass


class ActionPreconditionError(MaintenanceError):
    pass


class RecoveryConflictError(MaintenanceError):
    pass


def _now(clock=None):
    return int(clock() if clock is not None else time.time())


def _canonical_field(field):
    field = _FIELD_ALIASES.get(field, field)
    if field in ('genre_norm', 'genre'):
        return 'genre'
    return field


def _json_text(data):
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _read_json_sidecar(path):
    if not path or not os.path.exists(path):
        return None, None
    try:
        with open(path, 'rt', encoding='utf-8') as f:
            text = f.read()
    except OSError:
        return None, None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    return data, text


def _read_nfo_sidecar(path):
    if not path or not os.path.exists(path):
        return None, '', {}
    try:
        with open(path, 'rt', encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return None, '', {}
    try:
        fields = read_nfo_fields(text)
    except Exception:
        return None, text, {}
    return text, text, fields


def actor_thumb_map_from_metadata(data):
    """根据 movie.json 构建 演员名 -> DMM 头像链接 的映射。"""
    if not isinstance(data, dict):
        return {}
    src = data.get('sources')
    if not isinstance(src, dict):
        src = {}
    jav321 = src.get('jav321')
    dmm = {}
    if isinstance(jav321, dict) and isinstance(jav321.get('actress_pics'), dict):
        dmm = dict(jav321['actress_pics'])
    actress_pics = data.get('actress_pics')
    if not isinstance(actress_pics, dict):
        actress_pics = {}
    for name, url in actress_pics.items():
        if isinstance(url, str) and 'pics.dmm.co.jp' in url and name not in dmm:
            dmm[name] = url
    if not dmm:
        return {}
    url_to_name = {}
    for site_data in src.values():
        if not isinstance(site_data, dict):
            continue
        pics = site_data.get('actress_pics')
        if isinstance(pics, dict):
            for name, url in pics.items():
                if isinstance(url, str) and url:
                    url_to_name.setdefault(url, name)
    result = dict(dmm)
    for cn_name, url in actress_pics.items():
        if cn_name in result:
            continue
        jp_name = url_to_name.get(url)
        if jp_name and jp_name in dmm:
            result[cn_name] = dmm[jp_name]
    # sources 中中文/日文名匹配兜底
    for site_data in src.values():
        if not isinstance(site_data, dict):
            continue
        pics = site_data.get('actress_pics')
        if not isinstance(pics, dict):
            continue
        for name, url in pics.items():
            if isinstance(url, str) and 'pics.dmm.co.jp' in url and name in actress_pics:
                result.setdefault(name, url)
    return result


def _parse_selection(selected, fields, cfg, explicit_fields_flag=False):
    """把 --only/selected 解析成 {action_type: {'fields': set|None, 'explicit_fields': bool}}。

    无法识别的 token 作为条目过滤词返回。
    """
    tokens = []
    if selected is None:
        return (
            {t: {'fields': None, 'explicit_fields': False} for t in DEFAULT_ACTION_TYPES},
            [],
        )
    raw_items = [selected] if isinstance(selected, str) else list(selected)
    for raw_item in raw_items:
        if raw_item is None:
            continue
        text = str(raw_item).strip().replace('，', ',').replace('；', ';')
        if not text:
            continue
        for chunk in re.split(r'[\s;]+', text):
            chunk = chunk.strip()
            if not chunk:
                continue
            if (':' in chunk or '=' in chunk) or ',' not in chunk:
                tokens.append(chunk)
            else:
                tokens.extend(p for p in chunk.split(',') if p.strip())

    explicit_field_values = []
    if fields:
        if isinstance(fields, str):
            explicit_field_values = [f.strip() for f in fields.replace('，', ',').split(',') if f.strip()]
        else:
            explicit_field_values = [str(f).strip() for f in fields if str(f).strip()]

    result = {}
    item_filters = []

    def _enable(action_type, field_set=None, explicit=False):
        entry = result.setdefault(action_type, {'fields': set(), 'explicit_fields': False})
        if explicit:
            entry['explicit_fields'] = True
        if field_set:
            entry['fields'].update(field_set)

    for token in tokens:
        base, sep, rest = token.partition(':')
        if not sep:
            base, sep, rest = token.partition('=')
        base_l = base.strip().lower()
        rest_fields = []
        if rest:
            rest_fields = [_canonical_field(f) for f in rest.replace('，', ',').split(',') if f.strip()]
        if base_l in ALIASES:
            atype = ALIASES[base_l]
            if atype == ACTION_UPDATE_SCORE_GENRE and base_l in ('score', 'genre'):
                _enable(atype, {base_l}, True)
            elif base_l == 'poster':
                # handled by special key below
                _enable('poster', rest_fields or None, bool(rest_fields))
            elif rest_fields:
                _enable(atype, rest_fields, True)
            else:
                _enable(atype, None, False)
            continue
        if base_l == 'poster':
            _enable('poster', rest_fields or None, bool(rest_fields) or True)
            continue
        if base_l in ALL_FIELD_TOKENS or base_l in _FIELD_ALIASES:
            field = _canonical_field(base_l)
            if field in ('title', 'plot'):
                _enable(ACTION_RETRANSLATE, {field}, True)
            elif field in ('score', 'genre'):
                _enable(ACTION_UPDATE_SCORE_GENRE, {field}, True)
            else:
                _enable(ACTION_UPDATE_FIELDS, {field}, True)
            continue
        item_filters.append(token)

    if explicit_field_values:
        canon = {_canonical_field(f) for f in explicit_field_values}
        targets = [t for t in (
            ACTION_UPDATE_FIELDS, ACTION_UPDATE_SCORE_GENRE, ACTION_RETRANSLATE
        ) if t in result]
        if not targets:
            targets = [ACTION_UPDATE_FIELDS]
            _enable(ACTION_UPDATE_FIELDS, None, True)
        for t in targets:
            if t in result:
                result[t]['fields'].update(canon)
                result[t]['explicit_fields'] = True
    if 'poster' in result:
        result.pop('poster')
        fanart_ok = False
        # 由调用方根据条目实际 fanart 是否存在决定 recrop/redownload；
        # 这里用特殊标记让两个动作都可按需生成。
        _enable(ACTION_RECROP_POSTER, None, True)
        _enable(ACTION_REDOWNLOAD_COVER, None, True)
        result.setdefault(ACTION_RECROP_POSTER, {})['poster_fallback'] = True
        result.setdefault(ACTION_REDOWNLOAD_COVER, {})['poster_fallback'] = True
    return result, item_filters


def _resolve_items(items, filter_tokens):
    if not filter_tokens:
        return list(items)
    tokens = []
    for raw in filter_tokens:
        for part in str(raw).replace('，', ',').split(','):
            part = part.strip().lower()
            if part and part not in tokens:
                tokens.append(part)
    selected = []
    selected_ids = set()
    resolved_tokens = set()
    for token in tokens:
        strong_matches = []
        weak_matches = []
        for item in items:
            item_id = str(item.get('item_id') or '').lower()
            work_id = str(item.get('work_id') or '').lower()
            if token in (item_id, work_id):
                strong_matches.append(item)
                continue
            folder_name = os.path.basename(item.get('dir_path') or '').lower()
            folder_match = re.match(r'^\[([^\]]+)\]', folder_name)
            folder_id = folder_match.group(1).lower() if folder_match else ''
            aliases = {
                str(item.get('dvdid') or '').lower(),
                str(item.get('cid') or '').lower(),
                folder_id,
                folder_name,
            }
            if token in aliases:
                weak_matches.append(item)
        matches = strong_matches or weak_matches
        if not matches:
            raise MaintenanceError(f'未找到库内目标 ID: {token}')
        if not strong_matches and len(matches) > 1:
            raise MaintenanceError(
                f'目标 ID "{token}" 对应多个版本，拒绝误重试；请使用库内 item_id 指定版本')
        resolved_tokens.add(token)
        for item in matches:
            if item.get('item_id') not in selected_ids:
                selected.append(item)
                selected_ids.add(item.get('item_id'))
    return selected

def _state_value(state, field):
    value = state.get('value') if isinstance(state, dict) else None
    if field in _MULTI_FIELDS and isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _values_equal(a, b):
    def _norm(v):
        if v is None:
            return ''
        if isinstance(v, list):
            return [str(x).strip() for x in v]
        if isinstance(v, dict):
            return {str(k): v for k, v in sorted(v.items(), key=lambda kv: str(kv[0]))}
        return str(v).strip()
    return _norm(a) == _norm(b)


def _nonempty(value):
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return bool(value)
    return True


def _proposed_nfo_value(metadata, field, cfg, root, title_override=False):
    field = _canonical_field(field)
    if field == 'title':
        if metadata.get('nfo_title') and not title_override:
            return metadata.get('nfo_title')
        if metadata.get('title') or metadata.get('dvdid') or metadata.get('cid'):
            try:
                return expected_layout(metadata, cfg, root)['nfo_title']
            except Exception:
                return metadata.get('title')
        return metadata.get('title')
    if field == 'ori_title':
        return metadata.get('ori_title')
    if field == 'score':
        return metadata.get('score')
    if field == 'plot':
        return metadata.get('plot')
    if field == 'duration':
        return metadata.get('duration')
    if field == 'director':
        return metadata.get('director')
    if field == 'producer':
        return metadata.get('producer')
    if field == 'publish_date':
        return metadata.get('publish_date')
    if field == 'preview_video':
        return metadata.get('preview_video')
    if field == 'serial':
        return metadata.get('serial')
    if field == 'dvdid':
        return metadata.get('dvdid')
    if field == 'cid':
        return metadata.get('cid')
    if field == 'genre':
        value = metadata.get('genre_norm') or metadata.get('genre') or []
        return list(value) if isinstance(value, (list, tuple)) else [value] if value else []
    if field == 'tag':
        value = metadata.get('tag') or metadata.get('tags') or []
        return list(value) if isinstance(value, (list, tuple)) else [value] if value else []
    if field == 'actress':
        value = metadata.get('actress') or []
        return list(value) if isinstance(value, (list, tuple)) else [value] if value else []
    return metadata.get(field)


def _proposed_json_value(metadata, field):
    field = _canonical_field(field)
    if field == 'genre':
        return metadata.get('genre_norm') or metadata.get('genre')
    if field == 'tag':
        return metadata.get('tag') or metadata.get('tags')
    if field == 'actress':
        return metadata.get('actress')
    return metadata.get(field)


def _current_nfo_value(nfo_fields, field):
    field = _canonical_field(field)
    if not nfo_fields:
        return None
    if field == 'genre':
        return list(nfo_fields.get('genre') or [])
    if field == 'tag':
        return list(nfo_fields.get('tag') or [])
    if field == 'actress':
        return list(nfo_fields.get('actress') or [])
    return nfo_fields.get(field)


def _patch_metadata_json(metadata, changes):
    updated = copy.deepcopy(metadata)
    for key, value in changes.items():
        updated[key] = copy.deepcopy(value)
    # 保持 movie.json 中 title -> nfo_title 同步更新
    if 'title' in changes and 'nfo_title' not in changes:
        updated.pop('nfo_title', None)
    return updated


def _check_field_protection(field, state, current_json, current_nfo, *, explicit,
                            allow_protected):
    """返回 (allowed, protection_status, conflict_dict_or_None, warning_or_None)。"""
    current_any = current_json if _nonempty(current_json) else current_nfo
    if state:
        locked = bool(state.get('locked'))
        if locked:
            return False, 'locked', {
                'field': field, 'reason': 'locked_field', 'current': current_json if _nonempty(current_json) else current_nfo,
                'saved': _state_value(state, field),
            }, None
        saved = _state_value(state, field)
        if state.get('origin') == 'program' and not _values_equal(saved, current_json if _nonempty(current_json) else current_nfo):
            return False, 'manual_changed', {
                'field': field, 'reason': 'manual_change_since_last_write',
                'saved': saved,
                'current': current_json if _nonempty(current_json) else current_nfo,
            }, None
        if state.get('origin') == 'protected' and _nonempty(current_any) and not explicit and not allow_protected:
            return False, 'protected_unknown', {
                'field': field, 'reason': 'protected_unknown_source',
                'current': current_any,
            }, None
        if state.get('origin') == 'protected' and _nonempty(current_any) and (explicit or allow_protected):
            return True, 'protected_override', None, {
                'field': field, 'reason': 'protected_unknown_source_overridden',
                'current': current_any,
            }
        return True, 'writable', None, None
    if _nonempty(current_any):
        if explicit or allow_protected:
            return True, 'protected_override', None, {
                'field': field, 'reason': 'first_takeover_value_overridden',
                'current': current_any,
            }
        return False, 'protected_unknown', {
            'field': field, 'reason': 'first_takeover_protected_value',
            'current': current_any,
        }, None
    return True, 'writable', None, None


def _estimate_action(action_type, operations, fields_count=0):
    if action_type == ACTION_FILL_FANARTS:
        requests = len(operations)
        return requests, {'min_seconds': round(0.2 * requests, 2),
                          'max_seconds': round(5.0 * requests, 2)}, 'medium'
    if action_type == ACTION_RETRANSLATE:
        return 1, {'min_seconds': 0.5, 'max_seconds': 20.0}, 'medium'
    if action_type == ACTION_REDOWNLOAD_COVER:
        requests = max(1, len(operations[0].get('urls') or [])) if operations else 1
        return requests, {'min_seconds': 0.5, 'max_seconds': round(10.0 * requests, 2)}, 'medium'
    if action_type == ACTION_RECROP_POSTER:
        return 0, {'min_seconds': 0.1, 'max_seconds': 2.0}, 'low'
    if action_type == ACTION_RENAME:
        return 0, {'min_seconds': 0.05, 'max_seconds': 1.0}, 'medium'
    if action_type == ACTION_UPDATE_ACTOR_THUMBS:
        return 0, {'min_seconds': 0.05, 'max_seconds': 0.5}, 'low'
    return 0, {'min_seconds': 0.05, 'max_seconds': 0.5}, 'low'


def _input_expectation(path):
    if os.path.exists(path) and os.path.isfile(path):
        try:
            return {'exists': True, 'sha256': sha256_file(path), 'size': os.path.getsize(path)}
        except OSError:
            return {'exists': False, 'sha256': None, 'size': None}
    return {'exists': False, 'sha256': None, 'size': None}


def _files_in_dir(dir_path):
    result = []
    for dirpath, dirnames, filenames in os.walk(dir_path):
        for name in sorted(filenames):
            result.append(normalize_path(os.path.join(dirpath, name)))
    return sorted(result)


def _dumps_for_action(action):
    plan_id = action.pop('_plan_id', '')
    discriminator = action.pop('_discriminator', '')
    action['action_id'] = plan_mod.action_id_for(
        plan_id, action.get('item_id'), action.get('type'), discriminator)
    requests, time_range, risk = _estimate_action(
        action.get('type'), action.get('operations') or [], len(action.get('fields') or []))
    action.setdefault('depends_on', [])
    action['estimated_requests'] = requests
    action['estimated_time'] = time_range
    action['risk'] = risk
    action['reversible'] = bool(action.get('reversible', True))
    return action


def _change_final_matches(change):
    change_type = change.get('change_type')
    expected = change.get('expected') or {}
    if change_type in ('create', 'update'):
        target = change.get('target_path') or change.get('path')
        if not target:
            return False
        if expected.get('exists') is False:
            return not os.path.exists(target)
        if not os.path.isfile(target):
            return False
        try:
            if expected.get('size') is not None and os.path.getsize(target) != int(expected['size']):
                return False
            if expected.get('sha256') and sha256_file(target) != expected['sha256']:
                return False
        except OSError:
            return False
        return True
    if change_type == 'rename_dir':
        target = change.get('target_path')
        files = expected.get('files') or []
        if not target or not os.path.isdir(target):
            return False
        for entry in files:
            dst = entry.get('dst')
            if not dst or not os.path.isfile(dst):
                return False
            try:
                if entry.get('size') is not None and os.path.getsize(dst) != int(entry['size']):
                    return False
                if entry.get('sha256') and sha256_file(dst) != entry['sha256']:
                    return False
            except OSError:
                return False
        return True
    if change_type == 'rename_file':
        target = change.get('target_path')
        if not target or not os.path.isfile(target):
            return False
        try:
            if expected.get('size') is not None and os.path.getsize(target) != int(expected['size']):
                return False
            if expected.get('sha256') and sha256_file(target) != expected['sha256']:
                return False
        except OSError:
            return False
        return True
    if change_type == 'delete':
        target = change.get('target_path') or change.get('path')
        return bool(target) and not os.path.exists(target)
    return False



def create_plan(db, root, cfg=None, *, selected=None, fields=None, item_filters=None,
                proposed=None, allow_protected=False, clock=None, plan_id=None,
                sync=True, kind='repair'):
    """生成预览计划并保存到 library.db，不修改媒体目录。"""
    cfg = _cfg_or_default(cfg)
    now = _now(clock)
    if plan_id is None:
        plan_id = plan_mod.new_plan_id('p')
    if sync:
        sync_result = sync_library_index(db, root, cfg=cfg, clock=clock)
        if not sync_result.get('available'):
            raise MaintenanceError(
                f'媒体库不可用，已保留原索引并拒绝生成计划: {root}')
    items = list_items(db, root=root)
    selection, selection_filters = _parse_selection(selected, fields, cfg)
    all_filters = list(item_filters or []) + selection_filters
    target_items = _resolve_items(items, all_filters)
    proposed = proposed or {}

    plan = {
        'plan_id': plan_id,
        'version': plan_mod.PLAN_VERSION,
        'kind': kind,
        'root': normalize_path(root),
        'created_at': now,
        'updated_at': now,
        'status': 'ready',
        'config_hash': plan_mod.get_config_hash(cfg),
        'selected': {
            'tokens': selected if isinstance(selected, list) else ([selected] if selected else []),
            'actions': sorted(selection.keys()),
            'fields': fields,
            'allow_protected': bool(allow_protected),
        },
        'actions': [],
        'conflicts': [],
        'warnings': [],
        'guards': [],
        'preconditions': {},
        'result': None,
    }
    states_by_item = jobs_mod.get_field_states(db)
    precondition_paths = set()
    guard_specs = []

    # Jellyfin 命名模板：同一目录多个版本共用 movie.nfo 且元数据不一致时先反馈冲突
    shared_nfo_conflicts = {}
    try:
        from javsp.library import naming as _naming_mod
        if _naming_mod.naming_profile(cfg) == 'jellyfin' and 'rename' in selection:
            _groups = {}
            for _item in target_items:
                _meta = _item.get('metadata') or {}
                if not _meta and _item.get('metadata_json'):
                    try:
                        _meta = json.loads(_item['metadata_json'])
                    except (TypeError, ValueError):
                        _meta = {}
                _layout = _naming_mod.expected_layout(_meta, cfg, root)
                _dir = normalize_path(_layout['dir'])
                _groups.setdefault(path_key(_dir), []).append({
                    'item_id': _item.get('item_id'), 'dir': _dir,
                    'label': _item.get('dvdid') or _item.get('cid') or _item.get('item_id'),
                    'signature': _naming_mod.nfo_signature(_meta),
                })
            for _key, _entries in _groups.items():
                if len(_entries) <= 1:
                    continue
                if len({e['signature'] for e in _entries}) > 1:
                    _nfo = normalize_path(os.path.join(_entries[0]['dir'], 'movie.nfo'))
                    _conflict = {
                        'type': 'shared_nfo_conflict', 'path': _nfo,
                        'versions': [e['label'] for e in _entries],
                        'reason': '同一目录多个版本共用 movie.nfo 且元数据不一致，需人工确认或拆分目录',
                    }
                    for _entry in _entries:
                        shared_nfo_conflicts[_entry['item_id']] = _conflict
                    plan['conflicts'].append(_conflict)
    except Exception:
        shared_nfo_conflicts = {}

    def _add_global_conflict(conflict):
        plan['conflicts'].append(conflict)

    def _make_action(item, action_type, *, fields_diffs, operations, paths,
                     conflicts=None, warnings=None, explicit_fields=None,
                     input_checks=None, guards=None, reversible=True,
                     discriminator='', depends_on=None, field_updates=None,
                     request_metadata=None):
        action = {
            'item_id': item.get('item_id'),
            'work_id': item.get('work_id'),
            'type': action_type,
            'depends_on': depends_on or [],
            'fields': fields_diffs or [],
            'operations': operations or [],
            'paths': paths or [],
            'conflicts': conflicts or [],
            'warnings': warnings or [],
            'explicit_fields': sorted(explicit_fields or []),
            'input_checks': input_checks or [],
            'guards': guards or [],
            'reversible': reversible,
            'field_updates': field_updates or {},
            'metadata': request_metadata or {},
            '_plan_id': plan_id,
            '_discriminator': discriminator,
        }
        _dumps_for_action(action)
        return action

    for item in target_items:
        item_id = item['item_id']
        dir_path = normalize_path(item.get('dir_path') or root)
        nfo_path = normalize_path(item.get('nfo_file') or os.path.join(dir_path, 'movie.nfo'))
        json_path = normalize_path(item.get('json_file') or os.path.join(dir_path, 'movie.json'))
        poster_path = normalize_path(item.get('poster_file') or os.path.join(dir_path, 'poster.jpg'))
        fanart_path = normalize_path(item.get('fanart_file') or os.path.join(dir_path, 'fanart.jpg'))
        parts = [normalize_path(p['path']) for p in item.get('parts') or []]
        core_paths = [nfo_path, json_path, poster_path, fanart_path] + parts
        for p in core_paths:
            if p and not os.path.isdir(p):
                precondition_paths.add(p)

        disk_metadata, disk_json_text = _read_json_sidecar(json_path)
        metadata_current = disk_metadata if isinstance(disk_metadata, dict) else copy.deepcopy(item.get('metadata') or {})
        json_exists = bool(disk_json_text is not None)
        nfo_text, _, nfo_fields = _read_nfo_sidecar(nfo_path)
        nfo_exists = bool(nfo_text is not None)
        if nfo_text is None:
            nfo_text = ''
        overrides = proposed.get(item_id) or {}
        desired_metadata = copy.deepcopy(metadata_current)
        desired_metadata.update(copy.deepcopy(overrides or {}))
        states = states_by_item.get(item_id, {})
        v_nfo_text = nfo_text
        v_nfo_fields = copy.deepcopy(nfo_fields or {})
        v_json_data = copy.deepcopy(metadata_current)
        v_json_text = disk_json_text if json_exists else None
        v_json_exists = json_exists
        last_nfo_action = None
        last_json_action = None
        retranslate_actions = []
        item_actions = []
        title_overridden_until = 'title' in overrides

        def _current_json_for(field):
            return _proposed_json_value(v_json_data, field)

        def _sync_virtual_json(changes):
            nonlocal v_json_data, v_json_text, v_json_exists
            v_json_data = _patch_metadata_json(v_json_data, changes)
            v_json_text = _json_text(v_json_data)
            v_json_exists = True

        def _field_conflict(field, protection, current_json, current_nfo, proposed_val):
            return {
                'field': field,
                'reason': protection,
                'current': current_json if _nonempty(current_json) else current_nfo,
                'proposed': proposed_val,
                'item_id': item_id,
                'path': json_path if os.path.exists(json_path) else nfo_path,
            }

        def _build_field_changes(selected_fields, action_type, *, explicit_fields, allow_override):
            nonlocal v_nfo_text, v_nfo_fields, title_overridden_until, desired_metadata
            nfo_changes = {}
            json_changes = {}
            diffs = []
            conflicts = []
            warnings = []
            field_updates = {}
            explicit_flag = bool(explicit_fields)
            for field in selected_fields:
                field = _canonical_field(field)
                if field not in _NFO_FIELD_KEYS:
                    continue
                proposed_nfo = _proposed_nfo_value(
                    desired_metadata, field, cfg, root,
                    title_override=('title' in overrides and title_overridden_until))
                proposed_json = _proposed_json_value(desired_metadata, field)
                if field == 'title':
                    proposed_json = desired_metadata.get('title')
                if not _nonempty(proposed_nfo) and not _nonempty(proposed_json):
                    continue
                current_nfo = _current_nfo_value(v_nfo_fields, field)
                current_json = _proposed_json_value(v_json_data, field)
                # 对于 title，比较 JSON 的 title 而非 nfo_title
                if field == 'title':
                    current_json = v_json_data.get('title')
                nfo_diff = not _values_equal(current_nfo, proposed_nfo)
                json_diff = not _values_equal(current_json, proposed_json)
                if field == 'genre':
                    if _values_equal(current_json, proposed_json) and v_json_data.get('genre_norm') is not None:
                        json_diff = not _values_equal(v_json_data.get('genre_norm'), proposed_json)
                if not nfo_diff and not json_diff:
                    continue
                current_for_protect = current_json if _nonempty(current_json) else current_nfo
                state = states.get(field)
                if (not _nonempty(current_nfo) and _values_equal(proposed_json, current_json)
                        and not (state and state.get('locked'))):
                    allowed, protection, conflict, warning = True, 'fill', None, None
                else:
                    allow = explicit_flag or explicit_fields or allow_override or allow_protected
                    allowed, protection, conflict, warning = _check_field_protection(
                        field, state, current_json, current_nfo,
                        explicit=allow, allow_protected=allow_protected)
                if not allowed:
                    conflicts.append(conflict or _field_conflict(
                        field, protection, current_for_protect, current_nfo, proposed_json))
                    continue
                if warning:
                    warnings.append(warning)
                diff = {
                    'field': field,
                    'current': current_for_protect,
                    'proposed': proposed_json if _nonempty(proposed_json) else proposed_nfo,
                    'nfo_current': current_nfo,
                    'nfo_proposed': proposed_nfo,
                    'status': 'change',
                    'protection': protection,
                }
                diffs.append(diff)
                if nfo_diff and _nonempty(proposed_nfo):
                    nfo_changes[field] = proposed_nfo
                elif nfo_diff and not _nonempty(proposed_nfo):
                    # 显式清空字段
                    nfo_changes[field] = None
                if json_diff:
                    if field == 'genre':
                        json_changes['genre'] = proposed_json
                        if 'genre_norm' in v_json_data or 'genre_norm' in desired_metadata:
                            json_changes['genre_norm'] = proposed_json
                    else:
                        json_changes[field] = proposed_json
                    if field == 'title':
                        new_nfo_title = proposed_nfo
                        if new_nfo_title:
                            json_changes['nfo_title'] = new_nfo_title
                field_updates[field] = proposed_json if _nonempty(proposed_json) else proposed_nfo
            return nfo_changes, json_changes, diffs, conflicts, warnings, field_updates

        def _apply_nfo_json_changes(action_type, nfo_changes, json_changes, diffs,
                                    conflicts, warnings, field_updates, discriminator=''):
            nonlocal v_nfo_text, v_nfo_fields, v_json_data, v_json_text, v_json_exists
            nonlocal last_nfo_action, last_json_action, title_overridden_until, desired_metadata
            if not nfo_changes and not json_changes:
                return None
            new_nfo_text = v_nfo_text
            nfo_changed = False
            if nfo_changes:
                actor_thumbs = None
                if 'actress' in nfo_changes:
                    actor_thumbs = _actor_thumb_map(v_json_data)
                new_nfo_text, nfo_changed, _ = patch_nfo_text(
                    v_nfo_text, nfo_changes, actor_thumb_updates=actor_thumbs)
            new_json_text = v_json_text
            json_changed = False
            if json_changes:
                new_v_json = _patch_metadata_json(v_json_data, json_changes)
                new_json_text = _json_text(new_v_json)
                json_changed = not (v_json_exists and v_json_text == new_json_text)

            operations = []
            paths = []
            input_checks = []
            guards = []
            depends = []
            if nfo_changed:
                operations.append({
                    'op': 'write_text', 'path': nfo_path, 'content': new_nfo_text,
                    'role': 'nfo', 'overwrite': True,
                })
                paths.append({'path': nfo_path, 'change': 'update' if nfo_exists else 'create'})
                if last_nfo_action is not None:
                    depends.append(last_nfo_action)
                    input_checks.append({'path': nfo_path, 'defer_to_action': last_nfo_action})
                else:
                    input_checks.append({'path': nfo_path, **_input_expectation(nfo_path)})
                guards.append({'path': nfo_path, 'kind': 'file', 'exists': nfo_exists})
            if json_changed:
                operations.append({
                    'op': 'write_text', 'path': json_path, 'content': new_json_text,
                    'role': 'json', 'overwrite': True,
                })
                paths.append({'path': json_path, 'change': 'update' if json_exists else 'create'})
                if last_json_action is not None:
                    depends.append(last_json_action)
                    input_checks.append({'path': json_path, 'defer_to_action': last_json_action})
                else:
                    input_checks.append({'path': json_path, **_input_expectation(json_path)})
                guards.append({'path': json_path, 'kind': 'file', 'exists': json_exists})
            if not operations:
                return None
            action = _make_action(
                item, action_type, fields_diffs=diffs, operations=operations, paths=paths,
                conflicts=conflicts, warnings=warnings,
                explicit_fields=set(diffs_field for diffs_field in field_updates),
                input_checks=input_checks, guards=guards,
                discriminator=discriminator, depends_on=sorted(set(depends)),
                field_updates=field_updates)
            if nfo_changed:
                v_nfo_text = new_nfo_text
                try:
                    v_nfo_fields = read_nfo_fields(v_nfo_text)
                except Exception:
                    v_nfo_fields = v_nfo_fields
                last_nfo_action = action['action_id']
            if json_changed:
                v_json_text = new_json_text
                v_json_data = _patch_metadata_json(v_json_data, json_changes)
                desired_metadata = _patch_metadata_json(desired_metadata, json_changes)
                v_json_exists = True
                last_json_action = action['action_id']
            if 'title' in field_updates:
                title_overridden_until = False
            item_actions.append(action)
            return action

        selection_for_item = selection
        # 1. update_fields / 2. update_score_genre
        for action_type in (ACTION_UPDATE_FIELDS, ACTION_UPDATE_SCORE_GENRE):
            cfg_sel = selection_for_item.get(action_type)
            if not cfg_sel:
                continue
            explicit_fields = cfg_sel.get('explicit_fields') and cfg_sel.get('fields')
            if explicit_fields:
                chosen_fields = sorted(cfg_sel['fields'])
            else:
                chosen_fields = [k for k in _NFO_FIELD_KEYS]
            nfo_ch, json_ch, diffs, conflicts, warnings, field_updates = _build_field_changes(
                chosen_fields, action_type, explicit_fields=bool(explicit_fields),
                allow_override=False)
            plan['conflicts'].extend(copy.deepcopy(conflicts))
            _apply_nfo_json_changes(
                action_type, nfo_ch, json_ch, diffs, conflicts, warnings, field_updates)

        # 3. update_actor_thumbs
        if ACTION_UPDATE_ACTOR_THUMBS in selection_for_item:
            thumb_map = _actor_thumb_map(desired_metadata)
            if thumb_map and v_nfo_fields:
                changed_thumbs = {}
                diffs = []
                conflicts = []
                for name in v_nfo_fields.get('actress') or []:
                    new_url = thumb_map.get(name)
                    if not new_url:
                        continue
                    cur_url = (v_nfo_fields.get('actress_pics') or {}).get(name)
                    if cur_url == new_url:
                        continue
                    allowed, protection, conflict, warning = _check_field_protection(
                        'actress_pics', states.get('actress_pics'), None, cur_url,
                        explicit=True, allow_protected=allow_protected)
                    if not allowed:
                        conflicts.append(conflict or {'field': 'actress_pics', 'reason': protection,
                                                      'item_id': item_id})
                        continue
                    changed_thumbs[name] = new_url
                    diffs.append({
                        'field': f'actor_thumb:{name}',
                        'current': cur_url,
                        'proposed': new_url,
                        'status': 'change',
                        'protection': protection,
                    })
                if changed_thumbs:
                    new_nfo_text, changed, _ = patch_nfo_text(
                        v_nfo_text, {}, actor_thumb_updates=changed_thumbs)
                    if changed:
                        new_fields = read_nfo_fields(new_nfo_text)
                        action = _make_action(
                            item, ACTION_UPDATE_ACTOR_THUMBS, fields_diffs=diffs,
                            operations=[{'op': 'write_text', 'path': nfo_path,
                                         'content': new_nfo_text, 'role': 'nfo',
                                         'overwrite': True}],
                            paths=[{'path': nfo_path, 'change': 'update'}],
                            conflicts=conflicts,
                            input_checks=[{'path': nfo_path, **( {'defer_to_action': last_nfo_action}
                                                               if last_nfo_action else
                                                               _input_expectation(nfo_path))}],
                            guards=[{'path': nfo_path, 'kind': 'file', 'exists': nfo_exists}],
                            depends_on=[last_nfo_action] if last_nfo_action else [],
                            field_updates={'actress_pics': new_fields.get('actress_pics') or {}},
                            discriminator='thumbs')
                        v_nfo_text = new_nfo_text
                        v_nfo_fields = new_fields
                        last_nfo_action = action['action_id']
                        item_actions.append(action)
                if conflicts:
                    plan['conflicts'].extend(copy.deepcopy(conflicts))

        # 4. rebuild_nfo
        if ACTION_REBUILD_NFO in selection_for_item:
            chosen_fields = [k for k in _NFO_FIELD_KEYS]
            nfo_changes = {}
            diffs = []
            conflicts = []
            warnings = []
            field_updates = {}
            for field in chosen_fields:
                proposed_nfo = _proposed_nfo_value(desired_metadata, field, cfg, root,
                                                   title_override=title_overridden_until)
                if field == 'tag' and not desired_metadata.get('tag') and not desired_metadata.get('tags'):
                    continue
                if not _nonempty(proposed_nfo):
                    continue
                current_nfo = _current_nfo_value(v_nfo_fields, field)
                if _values_equal(current_nfo, proposed_nfo):
                    continue
                current_json = _proposed_json_value(v_json_data, field)
                if field == 'title':
                    current_json = v_json_data.get('title')
                proposed_json = _proposed_json_value(desired_metadata, field)
                if field == 'title':
                    proposed_json = desired_metadata.get('title')
                state = states.get(field)
                if (not _nonempty(current_nfo) and _values_equal(proposed_json, current_json)
                        and not (state and state.get('locked'))):
                    allowed, protection, conflict, warning = True, 'fill', None, None
                else:
                    allowed, protection, conflict, warning = _check_field_protection(
                        field, state, current_json, current_nfo,
                        explicit=False, allow_protected=allow_protected)
                if not allowed:
                    conflicts.append(conflict or {'field': field, 'reason': protection,
                                                  'item_id': item_id})
                    continue
                if warning:
                    warnings.append(warning)
                nfo_changes[field] = proposed_nfo
                diffs.append({
                    'field': field, 'current': current_nfo, 'proposed': proposed_nfo,
                    'status': 'change', 'protection': protection,
                })
                field_updates[field] = _proposed_json_value(desired_metadata, field)
            if not nfo_exists and not nfo_changes and desired_metadata:
                # 缺失 NFO 时至少写入元数据中可用的已知字段
                for field in chosen_fields:
                    val = _proposed_nfo_value(desired_metadata, field, cfg, root)
                    if _nonempty(val):
                        nfo_changes[field] = val
                        diffs.append({'field': field, 'current': None, 'proposed': val,
                                      'status': 'change', 'protection': 'writable'})
                        field_updates[field] = _proposed_json_value(desired_metadata, field)
            if nfo_changes:
                actor_thumbs = _actor_thumb_map(desired_metadata) if 'actress' in nfo_changes else None
                new_nfo_text, changed, _ = patch_nfo_text(
                    v_nfo_text, nfo_changes, actor_thumb_updates=actor_thumbs)
                if changed:
                    action = _make_action(
                        item, ACTION_REBUILD_NFO, fields_diffs=diffs,
                        operations=[{'op': 'write_text', 'path': nfo_path,
                                     'content': new_nfo_text, 'role': 'nfo',
                                     'overwrite': True}],
                        paths=[{'path': nfo_path, 'change': 'update' if nfo_exists else 'create'}],
                        conflicts=conflicts, warnings=warnings,
                        input_checks=[{'path': nfo_path, **( {'defer_to_action': last_nfo_action}
                                                           if last_nfo_action else
                                                           _input_expectation(nfo_path))}],
                        guards=[{'path': nfo_path, 'kind': 'file', 'exists': nfo_exists}],
                        depends_on=[last_nfo_action] if last_nfo_action else [],
                        field_updates=field_updates, discriminator='nfo')
                    v_nfo_text = new_nfo_text
                    v_nfo_fields = read_nfo_fields(new_nfo_text)
                    last_nfo_action = action['action_id']
                    item_actions.append(action)
            if conflicts:
                plan['conflicts'].extend(copy.deepcopy(conflicts))

        # 5. retranslate（每个字段一个动作，便于中断后不重跑已完成翻译）
        if ACTION_RETRANSLATE in selection_for_item:
            cfg_sel = selection_for_item[ACTION_RETRANSLATE]
            if cfg_sel.get('fields'):
                rt_fields = [f for f in ('title', 'plot') if f in cfg_sel['fields']]
                explicit_rt = True
            else:
                t_fields = getattr(cfg.translator, 'fields', None)
                rt_fields = []
                if t_fields is not None:
                    if getattr(t_fields, 'title', False):
                        rt_fields.append('title')
                    if getattr(t_fields, 'plot', False):
                        rt_fields.append('plot')
                explicit_rt = False
            engine = getattr(cfg.translator, 'engine', None)
            if rt_fields and engine is None:
                conflict = {'field': 'retranslate', 'reason': 'translator_not_configured',
                            'item_id': item_id}
                plan['conflicts'].append(conflict)
                plan['warnings'].append({
                    'item_id': item_id, 'reason': 'translator_not_configured',
                    'message': '未配置翻译引擎，跳过重译动作',
                })
            for field in rt_fields if engine is not None else []:
                source = v_json_data.get(f'ori_{field}') or v_json_data.get(field)
                if not _nonempty(source):
                    continue
                current_val = v_json_data.get(field)
                allowed, protection, conflict, warning = _check_field_protection(
                    field, states.get(field), current_val,
                    _current_nfo_value(v_nfo_fields, field),
                    explicit=explicit_rt or allow_protected, allow_protected=allow_protected)
                if not allowed:
                    c = conflict or {'field': field, 'reason': protection, 'item_id': item_id}
                    plan['conflicts'].append(copy.deepcopy(c))
                    continue
                warnings = [warning] if warning else []
                input_checks = []
                depends = []
                for path_, state_text, prev_action in (
                    (nfo_path, v_nfo_text, retranslate_actions[-1]['action_id']
                     if retranslate_actions else last_nfo_action),
                    (json_path, v_json_text, retranslate_actions[-1]['action_id']
                     if retranslate_actions else last_json_action),
                ):
                    if prev_action:
                        input_checks.append({'path': path_, 'defer_to_action': prev_action})
                        depends.append(prev_action)
                    elif not state_text and not os.path.exists(path_):
                        input_checks.append({'path': path_, 'exists': False, 'sha256': None})
                    else:
                        input_checks.append({'path': path_, **_input_expectation(path_)})
                action = _make_action(
                    item, ACTION_RETRANSLATE,
                    fields_diffs=[{
                        'field': field, 'current': current_val, 'proposed': None,
                        'proposed_pending': True, 'source': source,
                        'status': 'pending', 'protection': protection,
                    }],
                    operations=[{
                        'op': 'retranslate', 'field': field, 'source': source,
                        'nfo_path': nfo_path, 'json_path': json_path,
                        'nfo_exists': nfo_exists or bool(v_nfo_text),
                        'json_exists': v_json_exists,
                        'cfg_root': normalize_path(root),
                    }],
                    paths=[
                        {'path': nfo_path, 'change': 'update' if (nfo_exists or v_nfo_text) else 'create'},
                        {'path': json_path, 'change': 'update' if v_json_exists else 'create'},
                    ],
                    warnings=warnings,
                    explicit_fields={field} if explicit_rt else set(),
                    input_checks=input_checks,
                    guards=[
                        {'path': nfo_path, 'kind': 'file', 'exists': nfo_exists or bool(v_nfo_text)},
                        {'path': json_path, 'kind': 'file', 'exists': v_json_exists},
                    ],
                    depends_on=sorted(set(depends)),
                    field_updates={}, discriminator=f'retranslate:{field}',
                    request_metadata={'field': field, 'source': source})
                retranslate_actions.append(action)
                item_actions.append(action)
                # 后续重译动作需要以前一个重译动作的输出为输入，虚拟状态未知
                last_nfo_action = action['action_id']
                last_json_action = action['action_id']

        def _has_valid_fanart():
            extra_dir = os.path.join(dir_path, 'extrafanart')
            if not os.path.isdir(extra_dir):
                return False
            try:
                for name in os.listdir(extra_dir):
                    if os.path.splitext(name)[1].lower() in _IMAGE_EXTS:
                        if valid_pic(os.path.join(extra_dir, name)):
                            return True
            except OSError:
                return False
            return False

        # 6. fill_fanarts
        if ACTION_FILL_FANARTS in selection_for_item and not _has_valid_fanart():
            pics = v_json_data.get('preview_pics') or []
            if isinstance(pics, list):
                pics = [p for p in pics if isinstance(p, str) and p.strip()]
            else:
                pics = []
            operations = []
            paths = []
            guards = []
            if last_json_action:
                input_checks = [{'path': json_path, 'defer_to_action': last_json_action}]
            elif os.path.exists(json_path):
                input_checks = [{'path': json_path, **_input_expectation(json_path)}]
            else:
                input_checks = []
            for index, url in enumerate(pics):
                ext = os.path.splitext(url.split('?')[0])[1] or '.jpg'
                if ext.lower() not in _IMAGE_EXTS:
                    ext = '.jpg'
                target = normalize_path(os.path.join(dir_path, 'extrafanart', f'{index}{ext}'))
                if os.path.exists(target) and valid_pic(target):
                    continue
                overwrite = os.path.exists(target)
                if overwrite:
                    precondition_paths.add(target)
                operations.append({
                    'op': 'download_image', 'url': url, 'target_path': target,
                    'index': index, 'overwrite': overwrite,
                })
                paths.append({'path': target, 'change': 'update' if overwrite else 'create'})
            if operations:
                action = _make_action(
                    item, ACTION_FILL_FANARTS, fields_diffs=[],
                    operations=operations, paths=paths,
                    input_checks=input_checks,
                    discriminator='fanart')
                item_actions.append(action)
            elif not pics:
                plan['warnings'].append({
                    'item_id': item_id, 'reason': 'no_preview_pics',
                    'message': 'movie.json 中没有可用的剧照链接，跳过补剧照',
                })
        elif ACTION_FILL_FANARTS in selection_for_item and _has_valid_fanart():
            pass

        # 7. recrop / redownload poster
        fanart_valid = False
        if os.path.isfile(fanart_path):
            try:
                fanart_valid = valid_pic(fanart_path)
            except Exception:
                fanart_valid = False
        if ACTION_RECROP_POSTER in selection_for_item:
            if fanart_valid:
                action = _make_action(
                    item, ACTION_RECROP_POSTER, fields_diffs=[],
                    operations=[{
                        'op': 'recrop_poster', 'fanart_path': fanart_path,
                        'poster_path': poster_path,
                        'metadata': {
                            'uncensored': v_json_data.get('uncensored'),
                            'data_src': item.get('data_src') or 'normal',
                            'label': str(v_json_data.get('label') or (item.get('dvdid') or item.get('cid') or '')),
                            'hard_sub': bool(v_json_data.get('hard_sub')),
                        },
                    }],
                    paths=[{'path': poster_path,
                            'change': 'update' if os.path.exists(poster_path) else 'create'}],
                    input_checks=([{'path': fanart_path, **_input_expectation(fanart_path)}]
                                  + ([{'path': json_path, 'defer_to_action': last_json_action}]
                                     if last_json_action else [])),
                    guards=[{'path': poster_path, 'kind': 'file',
                             'exists': os.path.exists(poster_path)}],
                    discriminator='recrop')
                item_actions.append(action)
            elif selection_for_item[ACTION_RECROP_POSTER].get('poster_fallback'):
                plan['warnings'].append({
                    'item_id': item_id, 'reason': 'fanart_missing',
                    'message': '本地 fanart 原图缺失，海报动作改用下载封面',
                })
            else:
                plan['conflicts'].append({
                    'item_id': item_id, 'field': 'poster', 'reason': 'fanart_missing',
                    'path': fanart_path,
                })
        if ACTION_REDOWNLOAD_COVER in selection_for_item:
            cfg_sel = selection_for_item[ACTION_REDOWNLOAD_COVER]
            fanart_broken_or_missing = not fanart_valid
            if fanart_valid and cfg_sel.get('poster_fallback'):
                # 原图存在时已生成重裁动作，不再额外下载
                pass
            else:
                urls = []
                for key in ('big_covers', 'covers'):
                    val = v_json_data.get(key)
                    if isinstance(val, list):
                        for url in val:
                            if isinstance(url, str) and url.strip() and url not in urls:
                                urls.append(url)
                if v_json_data.get('big_cover') and v_json_data['big_cover'] not in urls:
                    urls.append(v_json_data['big_cover'])
                if v_json_data.get('cover') and v_json_data['cover'] not in urls:
                    urls.append(v_json_data['cover'])
                if urls:
                    action = _make_action(
                        item, ACTION_REDOWNLOAD_COVER, fields_diffs=[],
                        operations=[{
                            'op': 'redownload_cover', 'urls': urls,
                            'fanart_path': fanart_path, 'poster_path': poster_path,
                            'metadata': {
                                'uncensored': v_json_data.get('uncensored'),
                                'data_src': item.get('data_src') or 'normal',
                                'label': str(v_json_data.get('label') or (item.get('dvdid') or item.get('cid') or '')),
                                'hard_sub': bool(v_json_data.get('hard_sub')),
                            },
                        }],
                        paths=[
                            {'path': fanart_path, 'change': 'update' if os.path.exists(fanart_path) else 'create'},
                            {'path': poster_path, 'change': 'update' if os.path.exists(poster_path) else 'create'},
                        ],
                        input_checks=([{'path': json_path, **_input_expectation(json_path)}] if os.path.exists(json_path) and not last_json_action else
                                      ([{'path': json_path, 'defer_to_action': last_json_action}]
                                       if last_json_action else [])),
                        guards=[
                            {'path': fanart_path, 'kind': 'file', 'exists': os.path.exists(fanart_path)},
                            {'path': poster_path, 'kind': 'file', 'exists': os.path.exists(poster_path)},
                        ],
                        discriminator='cover')
                    item_actions.append(action)
                else:
                    plan['conflicts'].append({
                        'item_id': item_id, 'field': 'poster',
                        'reason': 'cover_url_missing', 'path': json_path,
                    })

        # 8. rename（仅使用已有元数据和模板，不调用模型）
        if item_id in shared_nfo_conflicts and ACTION_RENAME in selection_for_item:
            plan['conflicts'].append({**shared_nfo_conflicts[item_id], 'item_id': item_id})
        if ACTION_RENAME in selection_for_item and item_id not in shared_nfo_conflicts:
            item_for_layout = {
                'dir_path': dir_path,
                'metadata': v_json_data,
                'metadata_json': _json_text(v_json_data),
                'parts': [{'path': p} for p in parts],
            }
            info = layout_paths(item_for_layout, cfg, root)
            expected_dir = normalize_path(info['expected_dir'])
            expected_video_names = info['expected_video_names']
            current_names = [os.path.basename(p) for p in parts]
            dir_changed = path_key(dir_path) != path_key(expected_dir)
            video_changed = (bool(parts) and expected_video_names and
                             [n.lower() for n in current_names] !=
                             [n.lower() for n in expected_video_names])
            if dir_changed or video_changed:
                touched_paths = set()
                for prev_action in item_actions:
                    for prev_op in prev_action.get('operations') or []:
                        for key in ('path', 'target_path', 'nfo_path', 'json_path'):
                            value = prev_op.get(key)
                            if value:
                                touched_paths.add(path_key(value))
                operations = []
                paths = []
                input_checks = []
                guards = []
                ename_changed = False
                src_files = _files_in_dir(dir_path) if os.path.isdir(dir_path) else []
                file_mappings = []
                if dir_changed:
                    for src in src_files:
                        rel = os.path.relpath(src, dir_path)
                        dst = normalize_path(os.path.join(expected_dir, rel))
                        fp = fingerprint_file(src)
                        file_mappings.append({
                            'src': src, 'dst': dst, 'sha256': fp.get('sha256'),
                            'size': fp.get('size'), 'file_key': fp.get('file_key'),
                            'rel': rel.replace(os.sep, '/'),
                            'check_content': path_key(src) not in touched_paths,
                        })
                        paths.append({'src': src, 'dst': dst, 'kind': 'file', 'change': 'rename'})
                    operations.append({
                        'op': 'rename_dir', 'src': dir_path, 'dst': expected_dir,
                        'files': file_mappings,
                    })
                    paths.insert(0, {'src': dir_path, 'dst': expected_dir,
                                     'kind': 'directory', 'change': 'rename'})
                    guards.append({'path': dir_path, 'kind': 'dir', 'exists': True})
                    guards.append({'path': expected_dir, 'kind': 'dir', 'exists': False})
                    input_checks.append({'path': dir_path, 'kind': 'dir', 'exists': True})
                    input_checks.append({'path': expected_dir, 'kind': 'dir', 'exists': False})
                    if video_changed:
                        # 目录内视频文件改名（在目录移动后按新目录路径重命名）
                        for idx, src in enumerate(parts):
                            ext = os.path.splitext(src)[1]
                            new_name = expected_video_names[idx] if idx < len(expected_video_names) else os.path.basename(src)
                            src_after_dir = normalize_path(os.path.join(expected_dir, os.path.basename(src)))
                            dst_after = normalize_path(os.path.join(expected_dir, new_name))
                            if path_key(src_after_dir) == path_key(dst_after):
                                continue
                            operations.append({
                                'op': 'rename_file', 'src': src_after_dir, 'dst': dst_after,
                                'after_operation': len(operations) - 1,
                            })
                            paths.append({'src': src_after_dir, 'dst': dst_after,
                                          'kind': 'file', 'change': 'rename'})
                            guards.append({'path': dst_after, 'kind': 'file', 'exists': False})
                            input_checks.append({'path': dst_after, 'kind': 'file', 'exists': False})
                        ename_changed = True
                else:
                    for idx, src in enumerate(parts):
                        ext = os.path.splitext(src)[1]
                        new_name = expected_video_names[idx] if idx < len(expected_video_names) else os.path.basename(src)
                        if new_name == os.path.basename(src):
                            continue
                        dst = normalize_path(os.path.join(dir_path, new_name))
                        operations.append({'op': 'rename_file', 'src': src, 'dst': dst})
                        paths.append({'src': src, 'dst': dst, 'kind': 'file', 'change': 'rename'})
                        guards.append({'path': dst, 'kind': 'file', 'exists': False})
                        input_checks.append({'path': src, 'kind': 'file', 'exists': True})
                        input_checks.append({'path': dst, 'kind': 'file', 'exists': False})
                        fp = fingerprint_file(src)
                        precondition_paths.add(src)
                if operations:
                    # 视频文件也要纳入计划快照，替换源视频会触发过期
                    for p in parts:
                        precondition_paths.add(p)
                    for f in file_mappings:
                        precondition_paths.add(f['src'])
                    diff_fields = []
                    if dir_changed:
                        diff_fields.append({
                            'field': 'path', 'current': dir_path, 'proposed': expected_dir,
                            'status': 'change', 'protection': 'writable',
                        })
                    if video_changed:
                        for idx, (cur, exp) in enumerate(zip(current_names, expected_video_names)):
                            if cur != exp:
                                diff_fields.append({
                                    'field': f'video_name:{idx}', 'current': cur,
                                    'proposed': exp, 'status': 'change',
                                    'protection': 'writable',
                                })
                    action = _make_action(
                        item, ACTION_RENAME, fields_diffs=diff_fields,
                        operations=operations, paths=paths,
                        input_checks=input_checks, guards=guards,
                        discriminator='rename')
                    item_actions.append(action)

        if item_actions:
            # 同一条目内按动作顺序建立隐式依赖
            previous = None
            for action in item_actions:
                if previous is not None and previous not in action['depends_on']:
                    action['depends_on'].append(previous)
                # 计算动作级输入快照（来自虚拟或实际状态）
                previous = action['action_id']
            plan['actions'].extend(item_actions)

    # 收集计划级守卫与文件快照
    for action in plan['actions']:
        for g in action.get('guards') or []:
            guard_specs.append((g['path'], g.get('exists', False)))
        for p in action.get('paths') or []:
            for key in ('path', 'src', 'dst'):
                value = p.get(key)
                if not value:
                    continue
                if os.path.isdir(value):
                    continue
                precondition_paths.add(normalize_path(value))
        for op in action.get('operations') or []:
            for key in ('path', 'target_path', 'src', 'dst', 'fanart_path', 'poster_path', 'nfo_path', 'json_path'):
                value = op.get(key)
                if value and not os.path.isdir(value):
                    precondition_paths.add(normalize_path(value))
            for f in op.get('files') or []:
                if f.get('src') and not os.path.isdir(f['src']):
                    precondition_paths.add(normalize_path(f['src']))
                if f.get('dst') and not os.path.isdir(f['dst']):
                    precondition_paths.add(normalize_path(f['dst']))
    # 所有目标条目的核心文件都纳入快照，保证手改 NFO/替换源视频后计划过期
    for item in target_items:
        paths = [item.get('nfo_file'), item.get('json_file'), item.get('poster_file'),
                 item.get('fanart_file')]
        paths.extend(p['path'] for p in item.get('parts') or [] if p.get('path'))
        for p in paths:
            if p and not os.path.isdir(p):
                precondition_paths.add(normalize_path(p))
    plan['guards'] = plan_mod.make_guards(guard_specs)
    plan['preconditions'] = plan_mod.fingerprint_paths(precondition_paths)
    plan_mod.refresh_plan_summary(plan)
    # 计划级冲突去重
    unique_conflicts = []
    seen_conflicts = set()
    for c in plan['conflicts']:
        key = (c.get('item_id'), c.get('field'), c.get('reason'), str(c.get('current'))[:80])
        if key in seen_conflicts:
            continue
        seen_conflicts.add(key)
        unique_conflicts.append(c)
    plan['conflicts'] = unique_conflicts
    plan_mod.refresh_plan_summary(plan)
    plan_mod.save_plan(db, plan, kind=kind, now=now)
    return plan


def _actor_thumb_map(metadata):
    return actor_thumb_map_from_metadata(metadata)


# ---------- 执行器辅助：NFO/JSON 更新与封面裁剪 ----------

def _metadata_changes_for_retranslate(current_metadata, field, translated, source):
    updated = copy.deepcopy(current_metadata)
    updated[field] = translated
    ori_key = f'ori_{field}'
    if not updated.get(ori_key):
        updated[ori_key] = source
    return updated


def _build_new_nfo_for_retranslate(current_nfo_text, field, translated, source, metadata,
                                   cfg, root):
    if field == 'title':
        nfo_title = None
        try:
            nfo_title = expected_layout(metadata, cfg, root)['nfo_title']
        except Exception:
            nfo_title = translated
        changes = {
            'title': nfo_title or translated,
            'ori_title': metadata.get('ori_title') or source,
        }
        return patch_nfo_text(current_nfo_text, changes)[0], nfo_title or translated
    if field == 'plot':
        return patch_nfo_text(current_nfo_text, {'plot': translated})[0], translated
    return current_nfo_text, None


def _build_new_json_for_retranslate(current_json_text, current_metadata, field, translated,
                                    source, cfg, root):
    metadata = _metadata_changes_for_retranslate(current_metadata, field, translated, source)
    if field == 'title':
        try:
            metadata['nfo_title'] = expected_layout(metadata, cfg, root)['nfo_title']
        except Exception:
            pass
    return _json_text(metadata), metadata


def _default_download_image(url, dest_path):
    from javsp.web.base import download
    info = download(url, dest_path)
    return info


download_image = _default_download_image


def _apply_crop_and_labels(fanart_path, metadata, cfg):
    from javsp.cropper import get_cropper, report_crop_outcome
    from javsp.lib import resource_path
    from javsp.image import add_label_to_poster, LabelPostion
    image = Image.open(fanart_path)
    label = str(metadata.get('label') or '')
    uncensored = bool(metadata.get('uncensored'))
    data_src = metadata.get('data_src') or 'normal'
    use_crop_engine = None
    if uncensored or data_src == 'fc2':
        use_crop_engine = cfg.summarizer.cover.crop.engine
    else:
        for pattern in cfg.summarizer.cover.crop.on_id_pattern:
            try:
                if re.match(pattern, label.upper()):
                    use_crop_engine = cfg.summarizer.cover.crop.engine
                    break
            except re.error:
                continue
    cropper = get_cropper(use_crop_engine)
    cropped, crop_report = cropper.crop_report(image)
    report_crop_outcome(crop_report, logger)
    if getattr(cfg.summarizer.cover, 'add_label', False):
        if metadata.get('hard_sub'):
            mark = Image.open(os.path.abspath(resource_path('image/sub_mark.png')))
            cropped = add_label_to_poster(cropped, mark, LabelPostion.BOTTOM_RIGHT)
        if uncensored:
            mark = Image.open(os.path.abspath(resource_path('image/unc_mark.png')))
            cropped = add_label_to_poster(cropped, mark, LabelPostion.BOTTOM_LEFT)
    if cropped.mode != 'RGB':
        rgba = cropped.convert('RGBA')
        background = Image.new('RGB', rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[3])
        cropped = background
    return cropped


def _call_translate(field, source, metadata, cfg, translator_fn=None):
    if translator_fn is not None:
        result = translator_fn(field, source, metadata, cfg)
        if isinstance(result, str):
            return {'trans': result}
        return result or {}
    from javsp.web import translate as translate_mod
    from javsp.services import translation as translation_service
    engine = getattr(cfg.translator, 'engine', None)
    if engine is None:
        return {'error': 'translator_not_configured'}
    actress = metadata.get('actress') if isinstance(metadata.get('actress'), list) else []
    with translation_service.translation_context(
            field=field, context=actress, force_translate=True):
        return translate_mod.translate(source, engine, actress)



def apply_plan(*args, **kwargs):
    from javsp.library.executor import apply_plan as _impl
    return _impl(*args, **kwargs)


def apply_saved_plan(*args, **kwargs):
    from javsp.library.executor import apply_saved_plan as _impl
    return _impl(*args, **kwargs)


build_plan = create_plan
execute_plan = apply_plan
