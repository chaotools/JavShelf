"""预览计划、前置条件快照与字段/文件差异校验（B03）。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid

from javsp.library.fileid import fingerprint_file, fingerprints_equal, normalize_path, path_key

logger = logging.getLogger('javsp.core.plan')

PLAN_VERSION = 1
PLAN_STATUSES = (
    'preview', 'ready', 'applied', 'partial', 'stale', 'blocked',
    'cancelled', 'failed', 'undone',
)


class PlanError(RuntimeError):
    pass


class PlanNotFoundError(PlanError):
    pass


class PlanStaleError(PlanError):
    def __init__(self, message, reasons=None):
        super().__init__(message)
        self.reasons = reasons or []


def now_ts(clock=None):
    return int(clock() if clock is not None else time.time())


def new_plan_id(prefix='p'):
    return f'{prefix}-{uuid.uuid4().hex[:12]}'


def _to_plain(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_to_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _to_plain(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    return str(value)


def get_config_hash(cfg):
    """对影响计划结果的配置生成摘要（不含密钥/凭证）。"""
    if cfg is None:
        from javsp.config import Cfg
        cfg = Cfg()
    summarizer = getattr(cfg, 'summarizer', None)
    translator = getattr(cfg, 'translator', None)
    maintenance = getattr(cfg, 'maintenance', None)

    def _get(obj, name, default=None):
        return getattr(obj, name, default) if obj is not None else default

    engine = _get(translator, 'engine')
    engine_info = None
    if engine is not None:
        engine_info = {
            'name': str(_get(engine, 'name', '') or ''),
            'model': str(_get(engine, 'model', '') or ''),
            'url': str(_get(engine, 'url', '') or ''),
        }
    fields = _get(translator, 'fields')
    payload = {
        'summarizer': {
            'move_files': _get(summarizer, 'move_files'),
            'default': _to_plain(vars(_get(summarizer, 'default'))) if _get(summarizer, 'default') else None,
            'censor_options_representation': _get(summarizer, 'censor_options_representation'),
            'path': _to_plain(vars(_get(summarizer, 'path'))) if _get(summarizer, 'path') else None,
            'title': _to_plain(vars(_get(summarizer, 'title'))) if _get(summarizer, 'title') else None,
            'nfo': _to_plain(vars(_get(summarizer, 'nfo'))) if _get(summarizer, 'nfo') else None,
            'cover': _to_plain(vars(_get(summarizer, 'cover'))) if _get(summarizer, 'cover') else None,
            'fanart': _to_plain(vars(_get(summarizer, 'fanart'))) if _get(summarizer, 'fanart') else None,
            'extra_fanarts': _to_plain(vars(_get(summarizer, 'extra_fanarts')))
            if _get(summarizer, 'extra_fanarts') else None,
        },
        'translator': {
            'engine': engine_info,
            'fields': {
                'title': _get(fields, 'title', False),
                'plot': _get(fields, 'plot', False),
                'actress': _get(fields, 'actress', False),
            } if fields is not None else None,
        },
        'maintenance': {
            'backup_retention_days': _get(maintenance, 'backup_retention_days'),
            'min_free_mib': _get(maintenance, 'min_free_mib'),
        },
    }
    raw = json.dumps(_to_plain(payload), ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                     default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def fingerprint_paths(paths, hash_limit=None):
    """生成路径到指纹的快照（不存在的路径也记录 exists=False）。"""
    from javsp.library.fileid import DEFAULT_HASH_LIMIT
    limit = DEFAULT_HASH_LIMIT if hash_limit is None else hash_limit
    result = {}
    for path in sorted({normalize_path(p) for p in paths if p}):
        result[path] = fingerprint_file(path, hash_limit=limit)
    return result


def make_guards(paths):
    """记录目录/文件的存在性前置条件。"""
    guards = []
    seen = set()
    for path, expected_exists in paths:
        abs_path = normalize_path(path)
        key = path_key(abs_path)
        if key in seen:
            continue
        seen.add(key)
        kind = 'dir' if os.path.isdir(abs_path) else 'file'
        guards.append({
            'path': abs_path,
            'kind': kind,
            'exists': bool(expected_exists),
        })
    return guards


def validate_guards(guards):
    reasons = []
    for guard in guards or []:
        path = guard.get('path')
        exists = os.path.exists(path)
        if bool(guard.get('exists')) != bool(exists):
            reasons.append({
                'type': 'path_guard_changed',
                'path': path,
                'expected_exists': bool(guard.get('exists')),
                'actual_exists': exists,
            })
        elif exists and guard.get('kind') == 'dir' and not os.path.isdir(path):
            reasons.append({
                'type': 'path_kind_changed',
                'path': path,
                'expected_kind': 'dir',
                'actual_kind': 'file',
            })
    return reasons


def validate_snapshot(preconditions, guards=None):
    """逐项比对计划生成时的文件快照，检测外部修改/替换。"""
    reasons = []
    for path, expected in (preconditions or {}).items():
        actual = fingerprint_file(path)
        if not fingerprints_equal(expected, actual):
            reasons.append({
                'type': 'file_changed',
                'path': path,
                'expected': {k: expected.get(k) for k in
                             ('exists', 'file_key', 'size', 'mtime_ns', 'sha256')},
                'actual': {k: actual.get(k) for k in
                           ('exists', 'file_key', 'size', 'mtime_ns', 'sha256')},
            })
    reasons.extend(validate_guards(guards))
    return {'ok': not reasons, 'reasons': reasons}


def save_plan(db, plan, *, kind=None, undo_of=None, now=None):
    now = now_ts() if now is None else int(now)
    plan.setdefault('version', PLAN_VERSION)
    plan.setdefault('created_at', now)
    plan['updated_at'] = now
    plan.setdefault('status', 'ready')
    plan.setdefault('kind', kind or 'repair')
    plan.setdefault('undo_of', undo_of)
    if kind:
        plan['kind'] = kind
    if undo_of:
        plan['undo_of'] = undo_of
    payload = json.dumps(plan, ensure_ascii=False, default=str)
    try:
        with db.write() as conn:
            existing = conn.execute(
                'SELECT plan_id FROM plans WHERE plan_id = ?', (plan['plan_id'],)).fetchone()
            if existing is None:
                conn.execute(
                    'INSERT INTO plans (plan_id, version, kind, root, status, created_at, '
                    'updated_at, config_hash, plan_json, result_json, applied_at, undo_of) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (plan['plan_id'], int(plan.get('version', PLAN_VERSION)),
                     plan.get('kind', 'repair'), str(plan.get('root') or ''),
                     plan.get('status', 'ready'), int(plan.get('created_at', now)),
                     now, plan.get('config_hash'), payload,
                     json.dumps(plan.get('result'), ensure_ascii=False, default=str)
                     if plan.get('result') is not None else None,
                     plan.get('applied_at'), plan.get('undo_of')))
            else:
                conn.execute(
                    'UPDATE plans SET version = ?, kind = ?, root = ?, status = ?, '
                    'updated_at = ?, config_hash = ?, plan_json = ?, result_json = ?, '
                    'applied_at = ?, undo_of = ? WHERE plan_id = ?',
                    (int(plan.get('version', PLAN_VERSION)), plan.get('kind', 'repair'),
                     str(plan.get('root') or ''), plan.get('status', 'ready'), now,
                     plan.get('config_hash'), payload,
                     json.dumps(plan.get('result'), ensure_ascii=False, default=str)
                     if plan.get('result') is not None else None,
                     plan.get('applied_at'), plan.get('undo_of'), plan['plan_id']))
    except Exception as e:
        raise PlanError(f'保存计划失败: {e}') from e
    return plan


def load_plan(db, plan_id):
    row = db.connection().execute(
        'SELECT * FROM plans WHERE plan_id = ?', (plan_id,)).fetchone()
    if row is None:
        raise PlanNotFoundError(f'计划不存在: {plan_id}')
    try:
        plan = json.loads(row['plan_json'])
    except (TypeError, ValueError) as e:
        raise PlanError(f'计划数据损坏: {plan_id}') from e
    plan['plan_id'] = row['plan_id']
    plan['status'] = row['status']
    plan['root'] = row['root']
    plan['kind'] = row['kind']
    plan['version'] = row['version']
    plan['created_at'] = row['created_at']
    plan['updated_at'] = row['updated_at']
    plan['config_hash'] = row['config_hash']
    plan['applied_at'] = row['applied_at']
    plan['undo_of'] = row['undo_of']
    if row['result_json'] is not None:
        try:
            plan['result'] = json.loads(row['result_json'])
        except (TypeError, ValueError):
            plan['result'] = None
    return plan


def update_plan_status(db, plan_id, status, result=None, applied_at=None, now=None):
    now = now_ts() if now is None else int(now)
    try:
        with db.write() as conn:
            row = conn.execute(
                'SELECT plan_json FROM plans WHERE plan_id = ?', (plan_id,)).fetchone()
            if row is None:
                raise PlanNotFoundError(f'计划不存在: {plan_id}')
            try:
                plan = json.loads(row['plan_json'])
            except (TypeError, ValueError):
                plan = {'plan_id': plan_id}
            plan['status'] = status
            plan['updated_at'] = now
            if result is not None:
                plan['result'] = result
            if applied_at is not None:
                plan['applied_at'] = applied_at
            conn.execute(
                'UPDATE plans SET status = ?, updated_at = ?, plan_json = ?, '
                'result_json = COALESCE(?, result_json), applied_at = COALESCE(?, applied_at) '
                'WHERE plan_id = ?',
                (status, now, json.dumps(plan, ensure_ascii=False, default=str),
                 json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
                 applied_at, plan_id))
            return plan
    except PlanNotFoundError:
        raise
    except Exception as e:
        raise PlanError(f'更新计划状态失败: {e}') from e


def validate_plan(plan, cfg=None, db=None, *, mark_stale=True):
    """执行前校验：计划状态、配置摘要、文件快照和路径守卫。"""
    status = plan.get('status')
    if status == 'applied':
        return {'ok': True, 'already_applied': True, 'stale': False, 'reasons': []}
    if status in ('stale', 'cancelled', 'blocked', 'undone'):
        return {
            'ok': False, 'already_applied': False, 'stale': status == 'stale',
            'reasons': [{'type': 'plan_status', 'status': status}],
        }
    reasons = []
    expected_hash = plan.get('config_hash')
    if expected_hash:
        try:
            actual_hash = get_config_hash(cfg)
        except Exception as e:
            reasons.append({'type': 'config_hash_error', 'error': type(e).__name__})
        else:
            if actual_hash != expected_hash:
                reasons.append({
                    'type': 'config_changed',
                    'expected': expected_hash,
                    'actual': actual_hash,
                })
    snapshot = validate_snapshot(plan.get('preconditions') or {}, plan.get('guards') or [])
    reasons.extend(snapshot['reasons'])
    if reasons:
        if mark_stale and db is not None and status not in ('stale',):
            try:
                update_plan_status(db, plan['plan_id'], 'stale',
                                   result={'stale_reasons': reasons})
            except Exception:
                pass
            plan['status'] = 'stale'
        return {'ok': False, 'already_applied': False, 'stale': True, 'reasons': reasons}
    return {'ok': True, 'already_applied': False, 'stale': False, 'reasons': []}


def action_id_for(plan_id, item_id, action_type, discriminator=''):
    raw = f'{plan_id}|{item_id or ""}|{action_type}|{discriminator}'
    return 'a-' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]


def summarize_plan(plan):
    actions = plan.get('actions') or []
    by_type = {}
    for action in actions:
        key = action.get('type') or 'unknown'
        by_type[key] = by_type.get(key, 0) + 1
    min_time = sum(float(a.get('estimated_time', {}).get('min_seconds', 0) or 0) for a in actions)
    max_time = sum(float(a.get('estimated_time', {}).get('max_seconds', 0) or 0) for a in actions)
    requests = sum(int(a.get('estimated_requests', 0) or 0) for a in actions)
    risks = sorted({a.get('risk', 'low') for a in actions})
    paths = []
    for action in actions:
        for path_info in action.get('paths') or []:
            paths.append(path_info.get('dst') or path_info.get('path'))
    return {
        'actions': len(actions),
        'by_type': by_type,
        'items': len({a.get('item_id') for a in actions if a.get('item_id')}),
        'estimated_requests': requests,
        'estimated_time': {
            'min_seconds': round(min_time, 2),
            'max_seconds': round(max_time, 2),
        },
        'risks': risks,
        'conflicts': len(plan.get('conflicts') or []),
        'warnings': len(plan.get('warnings') or []),
        'affected_paths': len({p for p in paths if p}),
    }


def refresh_plan_summary(plan):
    plan['summary'] = summarize_plan(plan)
    return plan


def plan_display_text(plan_or_summary):
    """供 CLI/GUI 展示的简要文本，含路径、字段、风险、请求数与耗时范围。"""
    if isinstance(plan_or_summary, dict) and 'actions' in plan_or_summary and 'summary' not in plan_or_summary:
        plan = plan_or_summary
        summary = summarize_plan(plan)
    else:
        plan = plan_or_summary
        summary = plan.get('summary') or summarize_plan(plan)
    lines = []
    if plan.get('plan_id'):
        lines.append(f"计划: {plan.get('plan_id')}  状态: {plan.get('status')}  根目录: {plan.get('root')}")
    lines.append(
        f"动作 {summary.get('actions', 0)} 个；预计请求 {summary.get('estimated_requests', 0)} 次；"
        f"预计耗时 {summary.get('estimated_time', {}).get('min_seconds', 0)}"
        f"–{summary.get('estimated_time', {}).get('max_seconds', 0)} 秒；"
        f"风险: {','.join(summary.get('risks') or ['无'])}")
    if summary.get('by_type'):
        lines.append('动作类型: ' + ', '.join(f'{k}={v}' for k, v in summary['by_type'].items()))
    if summary.get('conflicts'):
        lines.append(f"冲突/保护项: {summary['conflicts']} 个")
    for action in plan.get('actions') or []:
        atype = action.get('type')
        lines.append(f"- [{atype}] item={action.get('item_id')} 风险={action.get('risk')} "
                     f"预计请求={action.get('estimated_requests', 0)} "
                     f"耗时={action.get('estimated_time', {}).get('min_seconds', 0)}"
                     f"–{action.get('estimated_time', {}).get('max_seconds', 0)}s")
        for diff in action.get('fields') or []:
            current = diff.get('current')
            proposed = diff.get('proposed')
            lines.append(f"    字段 {diff.get('field')}: {current!r} -> {proposed!r} ({diff.get('status')})")
        for p in action.get('paths') or []:
            if p.get('dst'):
                lines.append(f"    路径: {p.get('src')} -> {p.get('dst')}")
            else:
                lines.append(f"    路径: {p.get('path')} ({p.get('change')})")
        for conflict in action.get('conflicts') or []:
            lines.append(f"    冲突: {conflict.get('field') or conflict.get('path')}: "
                         f"{conflict.get('reason')}")
    for conflict in plan.get('conflicts') or []:
        lines.append(f"冲突: {conflict.get('field') or conflict.get('path')}: {conflict.get('reason')}")
    for warning in plan.get('warnings') or []:
        lines.append(f"提示: {warning.get('message') or warning.get('reason')}")
    return '\n'.join(lines)
