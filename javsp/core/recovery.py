"""中断恢复、断点续作、失败重试与安全撤销（B06）。

- 重启/重试前核对文件变更意图与磁盘现状：磁盘已匹配期望 → 补记完成，不再重复写入；
  未开始 → 保留为可续作；部分完成 → 只补未完成项；目标被替换/证据不足 → 进入人工核对。
- 撤销先做逆向预览并检查备份有效期与目标身份；目标被外部替换或备份过期会明确拒绝。
- 撤销本身作为新的计划、运行与动作写入历史。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from javsp.core import plan as plan_mod
from javsp.core.transaction import CommitJournal
from javsp.library.fileid import fingerprint_file, normalize_path, path_key, sha256_file
from javsp.library.index import list_items, sync_library_index
from javsp.library import repair as repair_mod
from javsp.storage import jobs as jobs_mod

logger = logging.getLogger('javsp.core.recovery')

_COMPLETED_ACTION_STATUSES = jobs_mod.COMMITTED_ACTION_STATUSES
_REVIEW_STATUSES = ('needs_review', 'recovery_required')


def _now(clock=None):
    return int(clock() if clock is not None else time.time())


def _action_content_from_changes(changes):
    content = {}
    for change in changes:
        ct = change.get('change_type')
        target = change.get('target_path') or change.get('path')
        expected = change.get('expected') or {}
        if ct in ('create', 'update'):
            if target and os.path.isfile(target):
                fp = fingerprint_file(target)
                content[normalize_path(target)] = {
                    'exists': True, 'sha256': fp.get('sha256'), 'size': fp.get('size')}
            elif target and expected.get('sha256'):
                content[normalize_path(target)] = {
                    'exists': True, 'sha256': expected.get('sha256'), 'size': expected.get('size')}
        elif ct == 'rename_file':
            if target and os.path.isfile(target):
                fp = fingerprint_file(target)
                content[normalize_path(target)] = {
                    'exists': True, 'sha256': fp.get('sha256'), 'size': fp.get('size')}
        elif ct == 'rename_dir':
            for entry in expected.get('files') or []:
                dst = entry.get('dst')
                if dst and os.path.isfile(dst):
                    fp = fingerprint_file(dst)
                    content[normalize_path(dst)] = {
                        'exists': True, 'sha256': fp.get('sha256'), 'size': fp.get('size')}
        elif ct == 'delete':
            if target:
                content[normalize_path(target)] = {'exists': False, 'sha256': None, 'size': None}
    return content


def _rename_identity_matches(row):
    """发布后核对文件身份/大小/修改时间/可用摘要，区分同盘移动、硬链接与跨盘复制。"""
    target = row.get('target_path')
    if not target or not os.path.isfile(target):
        return False
    expected = row.get('expected') or {}
    before = row.get('before') or {}
    after = row.get('after') or {}
    try:
        fp = fingerprint_file(target)
    except OSError:
        return False
    if not fp.get('exists'):
        return False
    size = expected.get('size')
    if size is None and after.get('size') is not None:
        size = after.get('size')
    if size is None and before.get('size') is not None:
        size = before.get('size')
    if size is not None and fp.get('size') != int(size):
        return False
    if after:
        if after.get('file_key') and fp.get('file_key') != after.get('file_key'):
            return False
        if after.get('mtime_ns') is not None and fp.get('mtime_ns') != after.get('mtime_ns'):
            return False
        if after.get('sha256'):
            return fp.get('sha256') == after.get('sha256')
        if expected.get('sha256'):
            return fp.get('sha256') == expected.get('sha256')
        # 大文件无全量摘要：发布后记录的物理身份、大小与修改时间需同时可核对
        return bool(after.get('file_key') and fp.get('file_key') == after.get('file_key')
                    and after.get('mtime_ns') is not None)
    if before:
        before_key = before.get('file_key')
        current_key = fp.get('file_key')
        if before_key and current_key:
            if before_key == current_key:
                # 同盘移动/硬链接：物理身份不变，但仍须核对大小、修改时间与可用摘要，
                # 防止发布后、记账前对同一 inode 的原地改写被当成已验证文件。
                if before.get('mtime_ns') is None:
                    return False
                if fp.get('mtime_ns') != before.get('mtime_ns'):
                    return False
                if before.get('sha256'):
                    return fp.get('sha256') == before.get('sha256')
                if expected.get('sha256'):
                    return fp.get('sha256') == expected.get('sha256')
                return True
            # 跨盘复制：身份改变，需大小、修改时间与可用摘要均一致；缺少摘要时不确认
            if before.get('mtime_ns') is None or fp.get('mtime_ns') != before.get('mtime_ns'):
                return False
            if expected.get('mtime_ns') is not None and fp.get('mtime_ns') != expected.get('mtime_ns'):
                return False
            if before.get('sha256') and fp.get('sha256') is not None:
                return fp.get('sha256') == before.get('sha256')
            if expected.get('sha256') and fp.get('sha256') is not None:
                return fp.get('sha256') == expected.get('sha256')
            return False
        if before.get('sha256') and fp.get('sha256') is not None:
            return fp.get('sha256') == before.get('sha256')
    if expected.get('sha256'):
        return fp.get('sha256') == expected.get('sha256')
    return False


def _classify_change(change):
    row = dict(change)
    ct = row.get('change_type')
    expected = row.get('expected') or {}
    before = row.get('before') or {}
    status = row.get('status')
    matches_final = repair_mod._change_final_matches(row)
    if matches_final and ct == 'rename_file':
        matches_final = _rename_identity_matches(row)
    if status in ('published', 'committed'):
        return 'completed' if matches_final else 'uncertain'
    if status == 'intent':
        if matches_final:
            # 还需区分“尚未开始但源/目标本身就相同”的情况
            if ct in ('create', 'update'):
                if before.get('exists') and before.get('sha256') == expected.get('sha256'):
                    return 'completed'
                return 'completed'
            if ct in ('rename_file', 'rename_dir', 'delete'):
                return 'completed'
            return 'completed'
        if ct == 'rename_dir':
            src = row.get('path')
            dst = row.get('target_path')
            if src and os.path.isdir(src) and dst and not os.path.exists(dst):
                return 'not_started'
            return 'uncertain'
        if ct == 'rename_file':
            src = row.get('path')
            dst = row.get('target_path')
            if src and os.path.exists(src) and dst and not os.path.exists(dst):
                return 'not_started'
            return 'uncertain'
        if ct == 'delete':
            target = row.get('target_path') or row.get('path')
            if target and os.path.isfile(target):
                fp = fingerprint_file(target)
                if not before or not before.get('sha256') or fp.get('sha256') == before.get('sha256'):
                    return 'not_started'
            return 'uncertain'
        target = row.get('target_path') or row.get('path')
        if before.get('exists'):
            cur = fingerprint_file(target)
            if cur.get('exists') and (
                    not before.get('sha256') or cur.get('sha256') == before.get('sha256')) and (
                    before.get('size') is None or cur.get('size') == before.get('size')):
                return 'not_started'
            return 'uncertain'
        if target and not os.path.exists(target):
            return 'not_started'
        return 'uncertain'
    if status in ('failed', 'pending', 'not_started', 'interrupted'):
        return 'not_started'
    return 'uncertain'


def reconcile_library(db, root=None, cfg=None, *, clock=None):
    """核对未决动作与磁盘现状，返回 completed / unexecuted / needs_review 列表。"""
    now = _now(clock)
    recovered_rename = False
    with db.write() as conn:
        actions = [dict(row) for row in conn.execute('SELECT * FROM actions').fetchall()]
        plan_rows = [dict(row) for row in conn.execute('SELECT * FROM plans').fetchall()]
        plans_by_id = {}
        for row in plan_rows:
            try:
                plans_by_id[row['plan_id']] = json.loads(row['plan_json'])
            except (TypeError, ValueError):
                plans_by_id[row['plan_id']] = {}
    plans_by_id = {k: {**v, 'status': v.get('status')} for k, v in plans_by_id.items()}

    for action in actions:
        action_id = action['action_id']
        status = action['status']
        if status in _COMPLETED_ACTION_STATUSES or status in _REVIEW_STATUSES:
            # 已进入人工复核的动作禁用自动确认，重复对账保持现场与结论不变
            continue
        rows = jobs_mod.list_file_changes(db, action_id=action_id)
        if not rows:
            if status in ('running', 'translating', 'pending', 'queued'):
                jobs_mod.upsert_action(
                    db, action_id, action_type=action['action_type'], status='pending',
                    attempt=max(1, int(action.get('attempt') or 1)),
                    checkpoint=action.get('checkpoint'), now=now)
            continue
        classes = {row['seq']: _classify_change(row) for row in rows}
        values = list(classes.values())
        if all(v == 'completed' for v in values):
            content = _action_content_from_changes(rows)
            after = {'content': content, 'recovered': True, 'paths': [
                {'path': k, 'sha256': v.get('sha256'), 'size': v.get('size')}
                for k, v in content.items()]}
            try:
                with db.write() as conn:
                    for row in rows:
                        conn.execute(
                            'UPDATE file_changes SET status = ?, updated_at = ? WHERE change_id = ?',
                            ('committed', now, row['change_id']))
                    conn.execute(
                        'UPDATE actions SET status = ?, committed_at = COALESCE(committed_at, ?), '
                        'after_json = ?, error = NULL, updated_at = ? WHERE action_id = ?',
                        ('committed', now, jobs_mod._dump(after), now, action_id))
                    run_id = action.get('run_id')
                    if run_id and conn.execute(
                            'SELECT 1 FROM runs WHERE run_id = ?', (run_id,)).fetchone():
                        jobs_mod.append_event(
                            conn, run_id, 'commit', 'action_recovered_committed', 'ok',
                            job_id=action.get('job_id'), item_id=action.get('item_id'),
                            payload={'action_id': action_id, 'changes': len(rows)})
            except Exception as e:
                logger.warning('补记已完成动作失败: %s', e)
            if action['action_type'] == repair_mod.ACTION_RENAME:
                recovered_rename = True
        elif any(v == 'uncertain' for v in values):
            uncertain_paths = []
            for row in rows:
                if classes.get(row['seq']) == 'uncertain':
                    path = row.get('target_path') or row.get('path')
                    if path and path not in uncertain_paths:
                        uncertain_paths.append(path)
            error_text = 'recovery_uncertain: 磁盘状态与提交意图不一致'
            if uncertain_paths:
                error_text += ': ' + '; '.join(str(p) for p in uncertain_paths)
            with db.write() as conn:
                conn.execute(
                    'UPDATE actions SET status = ?, error = ?, updated_at = ? WHERE action_id = ?',
                    ('needs_review', error_text, now, action_id))
                run_id = action.get('run_id')
                if run_id and conn.execute(
                        'SELECT 1 FROM runs WHERE run_id = ?', (run_id,)).fetchone():
                    jobs_mod.append_event(
                        conn, run_id, 'commit', 'action_needs_review', 'needs_review',
                        job_id=action.get('job_id'), item_id=action.get('item_id'),
                        payload={'action_id': action_id, 'paths': uncertain_paths})
        elif any(v == 'completed' for v in values):
            # 部分文件已发布：保留已完成文件，剩余部分可在续作时补完
            with db.write() as conn:
                for row in rows:
                    if classes.get(row['seq']) == 'completed':
                        conn.execute(
                            'UPDATE file_changes SET status = ?, updated_at = ? WHERE change_id = ?',
                            ('published', now, row['change_id']))
                conn.execute(
                    'UPDATE actions SET status = ?, updated_at = ? WHERE action_id = ?',
                    ('partial', now, action_id))
        else:
            with db.write() as conn:
                conn.execute(
                    'UPDATE actions SET status = ?, updated_at = ? WHERE action_id = ?',
                    ('pending', now, action_id))

    # 根据计划动作与条目更新 job 状态
    jobs = jobs_mod.list_jobs(db, limit=1000)
    for job in jobs:
        if job['status'] in ('succeeded', 'cancelled', 'undone'):
            continue
        plan = plans_by_id.get(job.get('plan_id')) or {}
        plan_actions = [a for a in (plan.get('actions') or [])
                        if a.get('item_id') == job.get('item_id')]
        if not plan_actions:
            # 没有计划动作时仅依据该 job 的动作记录
            plan_actions = [{'action_id': a['action_id'], 'type': a['action_type']}
                            for a in jobs_mod.list_actions(db, job_id=job['job_id'])]
        statuses = []
        for action_def in plan_actions:
            row = jobs_mod.get_action(db, action_def.get('action_id'))
            statuses.append(row.get('status') if row else 'not_started')
        if not statuses:
            if job['status'] in ('running', 'pending', 'queued'):
                jobs_mod.upsert_job(
                    db, job['job_id'], run_id=job.get('run_id'), plan_id=job.get('plan_id'),
                    item_id=job.get('item_id'), work_id=job.get('work_id'), kind=job.get('kind'),
                    status='interrupted', attempt=job.get('attempt'), now=now)
            continue
        if all(s in _COMPLETED_ACTION_STATUSES for s in statuses):
            jobs_mod.upsert_job(
                db, job['job_id'], run_id=job.get('run_id'), plan_id=job.get('plan_id'),
                item_id=job.get('item_id'), work_id=job.get('work_id'), kind=job.get('kind'),
                status='succeeded', attempt=job.get('attempt'), now=now, finished=True)
            # 计划若全部动作已完成则同步为 applied
            if plan.get('plan_id'):
                plan_row = db.connection().execute(
                    'SELECT status FROM plans WHERE plan_id = ?', (plan['plan_id'],)).fetchone()
                if plan_row and plan_row['status'] not in ('applied', 'undone', 'stale', 'cancelled'):
                    all_actions = [a['action_id'] for a in plan.get('actions') or []]
                    if all((jobs_mod.get_action(db, aid) or {}).get('status') in
                           _COMPLETED_ACTION_STATUSES for aid in all_actions):
                        plan_mod.update_plan_status(
                            db, plan['plan_id'], 'applied',
                            result={'recovered': True, 'actions_committed': len(all_actions),
                                    'actions_total': len(all_actions)},
                            applied_at=now, now=now)
        elif any(s in _REVIEW_STATUSES for s in statuses):
            jobs_mod.upsert_job(
                db, job['job_id'], run_id=job.get('run_id'), plan_id=job.get('plan_id'),
                item_id=job.get('item_id'), work_id=job.get('work_id'), kind=job.get('kind'),
                status='recovery_required', attempt=job.get('attempt'), now=now)
        elif any(s == 'partial' for s in statuses) or (
                any(s in _COMPLETED_ACTION_STATUSES for s in statuses) and
                any(s not in _COMPLETED_ACTION_STATUSES for s in statuses)):
            jobs_mod.upsert_job(
                db, job['job_id'], run_id=job.get('run_id'), plan_id=job.get('plan_id'),
                item_id=job.get('item_id'), work_id=job.get('work_id'), kind=job.get('kind'),
                status='interrupted', attempt=job.get('attempt'), now=now)
        else:
            if job['status'] in ('running', 'pending', 'queued', 'partial'):
                jobs_mod.upsert_job(
                    db, job['job_id'], run_id=job.get('run_id'), plan_id=job.get('plan_id'),
                    item_id=job.get('item_id'), work_id=job.get('work_id'), kind=job.get('kind'),
                    status='interrupted', attempt=job.get('attempt'), now=now)

    if recovered_rename and root:
        try:
            if os.path.isdir(root):
                sync_library_index(db, root, cfg=cfg, clock=clock)
        except Exception as e:
            logger.warning('恢复重命名后同步索引失败: %s', e)

    return _build_recovery_view(db)


def _build_recovery_view(db):
    completed = []
    unexecuted = []
    needs_review = []
    seen_actions = set()
    all_actions = jobs_mod.list_actions(db, limit=1000)
    for action in all_actions:
        seen_actions.add(action['action_id'])
        entry = {
            'action_id': action['action_id'],
            'job_id': action.get('job_id'),
            'item_id': action.get('item_id'),
            'work_id': action.get('work_id'),
            'type': action.get('action_type'),
            'status': action.get('status'),
            'attempt': action.get('attempt'),
            'error': action.get('error'),
            'after': action.get('after'),
        }
        if action.get('status') in _COMPLETED_ACTION_STATUSES:
            completed.append(entry)
        elif action.get('status') in _REVIEW_STATUSES:
            review_paths = []
            try:
                for change in jobs_mod.list_file_changes(db, action_id=action['action_id']):
                    path = change.get('target_path') or change.get('path')
                    if path and path not in review_paths:
                        review_paths.append(path)
            except Exception:
                review_paths = []
            entry['paths'] = review_paths
            needs_review.append(entry)
        elif action.get('status') in ('pending', 'not_started', 'interrupted', 'partial', 'failed'):
            unexecuted.append(entry)
        else:
            unexecuted.append(entry)
    # 计划里尚未创建动作记录的项（例如首次动作前中断）
    plans = jobs_mod.list_plans(db, limit=200)
    plan_map = {}
    for plan_entry in plans:
        plan_map[plan_entry['plan_id']] = plan_entry
        if plan_entry['status'] in ('applied', 'undone', 'stale', 'cancelled', 'blocked'):
            continue
        plan = plan_entry.get('plan') or {}
        for action in plan.get('actions') or []:
            aid = action.get('action_id')
            if aid in seen_actions:
                continue
            if jobs_mod.get_action(db, aid) is not None:
                continue
            unexecuted.append({
                'action_id': aid,
                'job_id': None,
                'item_id': action.get('item_id'),
                'work_id': action.get('work_id'),
                'type': action.get('type'),
                'status': 'not_started',
                'attempt': 0,
                'error': None,
                'plan_id': plan_entry['plan_id'],
            })
    jobs = jobs_mod.list_jobs(db, limit=200)
    job_entries = []
    for job in jobs:
        job_entries.append({
            'job_id': job['job_id'],
            'plan_id': job.get('plan_id'),
            'item_id': job.get('item_id'),
            'work_id': job.get('work_id'),
            'status': job['status'],
            'attempt': job['attempt'],
            'error': job.get('error'),
        })
        if job['status'] in _REVIEW_STATUSES:
            needs_review.append({
                'job_id': job['job_id'], 'type': 'job', 'status': job['status'],
                'item_id': job.get('item_id'), 'plan_id': job.get('plan_id'),
                'error': job.get('error'),
            })
        elif job['status'] in ('interrupted', 'pending', 'queued', 'failed'):
            unexecuted.append({
                'job_id': job['job_id'], 'type': 'job', 'status': job['status'],
                'item_id': job.get('item_id'), 'plan_id': job.get('plan_id'),
                'error': job.get('error'),
            })
        elif job['status'] == 'succeeded':
            completed.append({
                'job_id': job['job_id'], 'type': 'job', 'status': job['status'],
                'item_id': job.get('item_id'), 'plan_id': job.get('plan_id'),
            })
    return {
        'completed': completed,
        'unexecuted': unexecuted,
        'needs_review': needs_review,
        'jobs': job_entries,
        'plans': [
            {'plan_id': p['plan_id'], 'status': p['status'], 'kind': p['kind'],
             'root': p['root'], 'updated_at': p['updated_at'], 'summary': p.get('summary')}
            for p in plans
        ],
    }


def recovery_status(db, root=None, cfg=None, clock=None):
    return reconcile_library(db, root=root, cfg=cfg, clock=clock)


def list_history(db, limit=50):
    return jobs_mod.get_history(db, limit=limit)


def _find_resume_plan(db, plan_id=None):
    if plan_id:
        return plan_mod.load_plan(db, plan_id)
    plans = jobs_mod.list_plans(db, limit=100)
    related_plan_ids = set()
    try:
        conn = db.connection()
        for row in conn.execute('SELECT DISTINCT plan_id FROM jobs WHERE plan_id IS NOT NULL').fetchall():
            related_plan_ids.add(row['plan_id'])
        try:
            for row in conn.execute(
                    'SELECT DISTINCT plan_id FROM runs WHERE plan_id IS NOT NULL').fetchall():
                related_plan_ids.add(row['plan_id'])
        except Exception:
            pass
    except Exception:
        pass
    candidates = []
    for entry in plans:
        status = entry['status']
        if status in ('stale', 'cancelled', 'blocked', 'undone'):
            continue
        if status in ('partial', 'failed'):
            priority = 3
        elif status == 'applied':
            priority = 1
        elif entry['plan_id'] in related_plan_ids:
            priority = 2
        else:
            # 没有任何任务/动作记录的预览计划不自动续作
            continue
        candidates.append((priority, entry.get('updated_at') or 0,
                           entry.get('created_at') or 0, entry['plan_id']))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return plan_mod.load_plan(db, candidates[0][3])

def resume_plan(db, cfg=None, plan_id=None, *, root=None, clock=None, failpoint=None,
                downloader=None, translator_fn=None, runtime=None):
    """按版本和动作恢复中断/失败的计划，仅补做未完成动作。"""
    cfg = cfg or repair_mod._cfg_or_default()
    view = reconcile_library(db, root=root, cfg=cfg, clock=clock)
    plan = _find_resume_plan(db, plan_id)
    if plan is None:
        return {
            'ok': True, 'status': 'nothing_to_resume', 'plan_id': None,
            'already_applied': False, 'recovery': view,
            'errors': [], 'actions_total': 0, 'actions_committed': 0,
        }
    if plan.get('status') in ('stale', 'cancelled', 'blocked', 'undone'):
        return {
            'ok': False, 'status': plan.get('status'), 'plan_id': plan['plan_id'],
            'already_applied': False, 'recovery': view,
            'errors': [{'error': f'计划状态为 {plan.get("status")}，拒绝恢复'}],
        }
    if plan.get('status') == 'applied':
        return {
            'ok': True, 'status': 'applied', 'plan_id': plan['plan_id'],
            'already_applied': True, 'recovery': view,
            'errors': [], 'actions_total': len(plan.get('actions') or []),
            'actions_committed': len(plan.get('actions') or []),
            'actions_failed': 0, 'results': [],
        }
    plan_actions = plan.get('actions') or []
    plan_action_ids = [a['action_id'] for a in plan_actions]
    review_actions = []
    for aid in plan_action_ids:
        row = jobs_mod.get_action(db, aid)
        if row and row.get('status') in _REVIEW_STATUSES:
            review_actions.append(row)
    if review_actions:
        return {
            'ok': False, 'status': 'recovery_required', 'plan_id': plan['plan_id'],
            'already_applied': False, 'recovery': view,
            'needs_review': [{'action_id': r['action_id'], 'item_id': r.get('item_id'),
                              'type': r.get('action_type'), 'error': r.get('error')}
                             for r in review_actions],
            'errors': [{'error': '存在需人工核对的未决提交，暂停自动续作'}],
        }
    if root is None:
        root = plan.get('root')
    result = repair_mod.apply_plan(
        db, plan, cfg, clock=clock, failpoint=failpoint, downloader=downloader,
        translator_fn=translator_fn, runtime=runtime, resume=True,
        skip_snapshot_check=True)
    result['recovery_before'] = {
        'completed': len(view.get('completed') or []),
        'unexecuted': len(view.get('unexecuted') or []),
        'needs_review': len(view.get('needs_review') or []),
    }
    result['recovery_after'] = _build_recovery_view(db)
    return result


# ---------- 安全撤销 ----------

def _change_after_matches(row, target_path=None):
    expected = row.get('expected') or {}
    after = row.get('after') or {}
    target = target_path or row.get('target_path') or row.get('path')
    if not target or not os.path.isfile(target):
        return False, 'target_missing'
    try:
        current_sha = sha256_file(target)
        current_size = os.path.getsize(target)
    except OSError:
        return False, 'target_unreadable'
    ref_sha = after.get('sha256') or expected.get('sha256')
    ref_size = after.get('size') if after.get('size') is not None else expected.get('size')
    if ref_sha and current_sha != ref_sha:
        return False, 'target_replaced'
    if ref_size is not None and current_size != int(ref_size):
        return False, 'target_replaced'
    # 如果记录了发布后的物理身份，替换后即使内容相同也拒绝撤销（同内容外部替换）
    if after.get('file_key') and fingerprint_file(target).get('file_key') not in (None, after.get('file_key')):
        return False, 'target_replaced'
    return True, None


def preview_undo(db, plan_id, *, clock=None):
    """生成逆向撤销预览；只读，不修改媒体目录。"""
    now = _now(clock)
    plan = plan_mod.load_plan(db, plan_id)
    if plan.get('status') in ('stale', 'cancelled', 'blocked'):
        return {
            'ok': False, 'undoable': False, 'status': 'blocked',
            'plan_id': plan_id, 'conflicts': [
                {'reason': 'plan_status', 'status': plan.get('status')}],
            'changes': [], 'undo_plan': None, 'undo_plan_id': None,
        }
    if plan.get('status') == 'undone':
        return {
            'ok': False, 'undoable': False, 'status': 'blocked',
            'plan_id': plan_id, 'conflicts': [{'reason': 'already_undone'}],
            'changes': [], 'undo_plan': None, 'undo_plan_id': None,
        }
    plan_actions = plan.get('actions') or []
    conflicts = []
    undo_actions = []
    preview_changes = []
    seen_change_paths = set()
    path_remaps = []  # (recorded_path, current_path) 由后处理的重命名动作产生
    initial_paths = set()

    def _map_to_current(path):
        if not path:
            return path
        current = normalize_path(path)
        for _ in range(8):
            changed = False
            current_key = path_key(current)
            for old_prefix, new_prefix in path_remaps:
                old_key = path_key(old_prefix)
                if current_key == old_key:
                    current = normalize_path(new_prefix)
                    changed = True
                    break
                if current_key.startswith(old_key + os.sep):
                    rel = os.path.relpath(current, old_prefix)
                    current = normalize_path(os.path.join(new_prefix, rel))
                    changed = True
                    break
            if not changed:
                break
        return current

    def _add_initial_file(path):
        if path and os.path.isfile(path):
            initial_paths.add(normalize_path(path))

    # 逆序收集所有已提交动作的文件变更
    original_actions_reversed = list(reversed(plan_actions))
    for orig_action in original_actions_reversed:
        action_id = orig_action.get('action_id')
        action_row = jobs_mod.get_action(db, action_id)
        if not action_row or action_row.get('status') not in _COMPLETED_ACTION_STATUSES:
            continue
        rows = jobs_mod.list_file_changes(db, action_id=action_id, status='committed')
        if not rows:
            rows = [r for r in jobs_mod.list_file_changes(db, action_id=action_id)
                    if r.get('status') in ('committed', 'published')]
        if not rows:
            continue
        reverse_ops = []
        reverse_paths = []
        for row in reversed(rows):
            ct = row.get('change_type')
            expected = row.get('expected') or {}
            before = row.get('before') or {}
            target = row.get('target_path') or row.get('path')
            if ct in ('create', 'update'):
                current_target = _map_to_current(target)
                target_key = path_key(current_target) if current_target else None
                superseded = bool(target_key and target_key in seen_change_paths)
                if target_key:
                    seen_change_paths.add(target_key)
                if os.path.isfile(current_target):
                    _add_initial_file(current_target)
                if not superseded:
                    ok, reason = _change_after_matches(row, current_target)
                    if not ok:
                        conflicts.append({
                            'reason': reason, 'path': target, 'action_id': action_id,
                            'change_id': row['change_id'],
                        })
                        continue
                if ct == 'update' or before.get('exists'):
                    backup_path = expected.get('backup_path') or row.get('backup_path')
                    backup_expires = expected.get('backup_expires_at')
                    if backup_expires is None:
                        backup_expires = row.get('backup_expires_at')
                    if not backup_path or not os.path.isfile(backup_path):
                        conflicts.append({
                            'reason': 'backup_missing', 'path': target,
                            'backup_path': backup_path, 'action_id': action_id,
                            'change_id': row['change_id'],
                        })
                        continue
                    if backup_expires is not None and now >= int(backup_expires):
                        conflicts.append({
                            'reason': 'backup_expired', 'path': target,
                            'backup_path': backup_path,
                            'backup_expires_at': backup_expires,
                            'action_id': action_id, 'change_id': row['change_id'],
                        })
                        continue
                    backup_sha = expected.get('backup_sha256')
                    if backup_sha:
                        try:
                            actual_backup_sha = sha256_file(backup_path)
                        except OSError:
                            actual_backup_sha = None
                        if actual_backup_sha != backup_sha:
                            conflicts.append({
                                'reason': 'backup_corrupt', 'path': target,
                                'backup_path': backup_path, 'action_id': action_id,
                                'change_id': row['change_id'],
                            })
                            continue
                    reverse_ops.append({
                        'op': 'restore_backup', 'target_path': target,
                        'backup_path': backup_path, 'backup_sha256': backup_sha,
                        'backup_expires_at': backup_expires,
                    })
                    reverse_paths.append({'path': target, 'change': 'restore'})
                    preview_changes.append({
                        'change_id': row['change_id'], 'change_type': ct,
                        'path': target, 'reverse': 'restore_backup',
                        'backup_path': backup_path,
                    })
                else:
                    reverse_ops.append({
                        'op': 'delete_file', 'target_path': target,
                        'expected_sha256': expected.get('sha256'),
                    })
                    reverse_paths.append({'path': target, 'change': 'delete'})
                    preview_changes.append({
                        'change_id': row['change_id'], 'change_type': ct,
                        'path': target, 'reverse': 'delete',
                    })
            elif ct == 'rename_file':
                src = row.get('path')
                dst = row.get('target_path')
                current_src = _map_to_current(src)
                current_dst = _map_to_current(dst)
                ok, reason = _change_after_matches(row, current_dst)
                if not ok:
                    conflicts.append({
                        'reason': reason, 'path': dst, 'action_id': action_id,
                        'change_id': row['change_id'],
                    })
                    continue
                if os.path.exists(current_src):
                    conflicts.append({
                        'reason': 'destination_occupied', 'path': src,
                        'action_id': action_id, 'change_id': row['change_id'],
                    })
                    continue
                _add_initial_file(current_dst)
                reverse_ops.append({
                    'op': 'rename_file', 'src': current_dst, 'dst': current_src,
                })
                reverse_paths.append({'src': dst, 'dst': src, 'kind': 'file', 'change': 'rename'})
                preview_changes.append({
                    'change_id': row['change_id'], 'change_type': ct,
                    'path': dst, 'reverse': 'rename_file', 'dst': src,
                })
                path_remaps.append((src, dst))
            elif ct == 'rename_dir':
                src = row.get('path')
                dst = row.get('target_path')
                files = expected.get('files') or []
                bad = None
                if not os.path.isdir(dst):
                    bad = 'target_missing'
                else:
                    for entry in files:
                        dst_f = entry.get('dst')
                        if not dst_f:
                            bad = 'target_missing'
                            break
                        current_dst_f = _map_to_current(dst_f)
                        if not os.path.isfile(current_dst_f):
                            bad = 'target_missing'
                            break
                        _add_initial_file(current_dst_f)
                        try:
                            if entry.get('sha256') and sha256_file(current_dst_f) != entry['sha256']:
                                bad = 'target_replaced'
                                break
                        except OSError:
                            bad = 'target_unreadable'
                            break
                if bad:
                    conflicts.append({
                        'reason': bad, 'path': dst, 'action_id': action_id,
                        'change_id': row['change_id'],
                    })
                    continue
                if os.path.exists(src):
                    conflicts.append({
                        'reason': 'destination_occupied', 'path': src,
                        'action_id': action_id, 'change_id': row['change_id'],
                    })
                    continue
                reverse_files = []
                listed_current = set()
                for entry in files:
                    dst_f = entry.get('dst')
                    rel = os.path.relpath(dst_f, dst)
                    src_after = normalize_path(os.path.join(src, rel))
                    current_dst_f = _map_to_current(dst_f)
                    listed_current.add(path_key(current_dst_f))
                    try:
                        actual_sha = sha256_file(current_dst_f)
                        actual_size = os.path.getsize(current_dst_f)
                    except OSError:
                        actual_sha, actual_size = entry.get('sha256'), entry.get('size')
                    reverse_files.append({
                        'src': normalize_path(dst_f), 'dst': src_after,
                        'sha256': actual_sha, 'size': actual_size,
                        'check_content': True,
                    })
                # 目录内额外文件（如计划中后续补图生成的文件）也随目录一起撤回
                for dirpath, _dirnames, filenames in os.walk(dst):
                    for name in sorted(filenames):
                        actual = normalize_path(os.path.join(dirpath, name))
                        if path_key(actual) in listed_current:
                            continue
                        rel = os.path.relpath(actual, dst)
                        try:
                            actual_sha = sha256_file(actual)
                            actual_size = os.path.getsize(actual)
                        except OSError:
                            continue
                        _add_initial_file(actual)
                        reverse_files.append({
                            'src': normalize_path(os.path.join(dst, rel)),
                            'dst': normalize_path(os.path.join(src, rel)),
                            'sha256': actual_sha, 'size': actual_size,
                            'check_content': True,
                        })
                reverse_ops.append({
                    'op': 'rename_dir', 'src': normalize_path(dst), 'dst': normalize_path(src),
                    'files': reverse_files,
                })
                reverse_paths.append({'src': dst, 'dst': src, 'kind': 'directory',
                                      'change': 'rename'})
                for entry in reverse_files:
                    reverse_paths.append({'src': entry['src'], 'dst': entry['dst'],
                                          'kind': 'file', 'change': 'rename'})
                preview_changes.append({
                    'change_id': row['change_id'], 'change_type': ct,
                    'path': dst, 'reverse': 'rename_dir', 'dst': src,
                })
                path_remaps.append((src, dst))
            elif ct == 'delete':
                # 删除动作的撤销：从备份恢复
                target = row.get('path')
                current_target = _map_to_current(target)
                backup_path = expected.get('backup_path') or row.get('backup_path')
                if not os.path.exists(current_target):
                    backup_expires = expected.get('backup_expires_at')
                    if backup_expires is None:
                        backup_expires = row.get('backup_expires_at')
                    if not backup_path or not os.path.isfile(backup_path):
                        conflicts.append({'reason': 'backup_missing', 'path': target,
                                          'action_id': action_id, 'change_id': row['change_id']})
                        continue
                    if backup_expires is not None and now >= int(backup_expires):
                        conflicts.append({'reason': 'backup_expired', 'path': target,
                                          'backup_path': backup_path,
                                          'backup_expires_at': backup_expires,
                                          'action_id': action_id, 'change_id': row['change_id']})
                        continue
                    reverse_ops.append({
                        'op': 'restore_backup', 'target_path': target,
                        'backup_path': backup_path,
                        'backup_sha256': expected.get('backup_sha256'),
                        'backup_expires_at': backup_expires,
                    })
                    reverse_paths.append({'path': target, 'change': 'restore'})
                    preview_changes.append({'change_id': row['change_id'],
                                            'change_type': ct, 'path': target,
                                            'reverse': 'restore_backup'})
                else:
                    conflicts.append({'reason': 'restore_target_exists', 'path': target,
                                      'action_id': action_id, 'change_id': row['change_id']})
        if reverse_ops:
            undo_action_id = 'u-' + hashlib_sha(
                f'{plan_id}|{action_id}|undo')[0:20]
            undo_actions.append({
                'action_id': undo_action_id,
                'item_id': orig_action.get('item_id'),
                'work_id': orig_action.get('work_id'),
                'type': 'undo',
                'original_action_id': action_id,
                'depends_on': [],
                'fields': [{
                    'field': 'undo',
                    'current': [c['path'] for c in preview_changes[-len(reverse_ops):]],
                    'proposed': 'restore',
                    'status': 'reverse',
                    'protection': 'writable',
                }],
                'operations': reverse_ops,
                'paths': reverse_paths,
                'conflicts': [],
                'warnings': [],
                'explicit_fields': [],
                'input_checks': [],
                'guards': [],
                'reversible': False,
                'field_updates': {},
                'metadata': {},
                'estimated_requests': 0,
                'estimated_time': {'min_seconds': 0.05,
                                   'max_seconds': round(0.5 * len(reverse_ops), 2)},
                'risk': 'medium',
            })
    undo_plan_id = plan_mod.new_plan_id('u')
    undoable = bool(undo_actions) and not conflicts
    # 计划级快照
    paths = set(initial_paths)
    guards = []
    for action in undo_actions:
        for op in action['operations']:
            for key in ('path', 'target_path', 'src', 'dst'):
                value = op.get(key)
                if value and os.path.isfile(value):
                    paths.add(normalize_path(value))
                elif value and not os.path.exists(value):
                    paths.add(normalize_path(value))
            if op.get('op') in ('rename_dir',):
                guards.append({'path': op['dst'], 'kind': 'dir', 'exists': False})
                guards.append({'path': op['src'], 'kind': 'dir', 'exists': True})
                for entry in op.get('files') or []:
                    if os.path.isfile(entry['src']):
                        paths.add(normalize_path(entry['src']))
                    paths.add(normalize_path(entry['dst']))
    undo_plan = {
        'plan_id': undo_plan_id,
        'version': plan_mod.PLAN_VERSION,
        'kind': 'undo',
        'update_kind': 'undo',
        'undo_of': plan_id,
        'root': plan.get('root'),
        'created_at': now,
        'updated_at': now,
        'status': 'ready' if undoable else 'blocked',
        'config_hash': None,
        'selected': {'tokens': ['undo'], 'actions': ['undo'], 'fields': None,
                     'allow_protected': False},
        'actions': undo_actions,
        'conflicts': conflicts,
        'warnings': [],
        'guards': plan_mod.make_guards([(g['path'], g['exists']) for g in guards]),
        'preconditions': plan_mod.fingerprint_paths(paths) if undoable else {},
        'result': None,
    }
    plan_mod.refresh_plan_summary(undo_plan)
    return {
        'ok': undoable,
        'undoable': undoable,
        'status': 'ready' if undoable else 'blocked',
        'plan_id': plan_id,
        'undo_plan': undo_plan,
        'undo_plan_id': undo_plan_id,
        'conflicts': conflicts,
        'reasons': conflicts,
        'changes': preview_changes,
        'summary': undo_plan.get('summary'),
    }


def hashlib_sha(text):
    import hashlib
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def undo_plan(db, plan_id, cfg=None, *, root=None, dry_run=False, clock=None, failpoint=None,
              downloader=None, translator_fn=None, runtime=None):
    """撤销已应用计划；失败时保留原样并记录历史。"""
    cfg = cfg or repair_mod._cfg_or_default()
    preview = preview_undo(db, plan_id, clock=clock)
    if dry_run:
        return preview
    if not preview.get('undoable'):
        preview['ok'] = False
        preview['applied'] = False
        try:
            run_id = jobs_mod.create_run(db, 'undo', preview.get('undo_plan', {}).get('root'),
                                         plan_id, clock=clock)
            jobs_mod.finish_run(db, run_id, 'blocked',
                                {'undo_of': plan_id, 'conflicts': preview.get('conflicts')},
                                clock=clock)
            preview['run_id'] = run_id
        except Exception:
            pass
        return preview
    undo_plan_obj = preview['undo_plan']
    if root:
        undo_plan_obj['root'] = normalize_path(root)
    plan_mod.save_plan(db, undo_plan_obj, kind='undo', undo_of=plan_id)
    # 撤销运行开始前重新做一次快照校验（预览与执行之间若外部变化会拒绝）
    result = repair_mod.apply_plan(
        db, undo_plan_obj, cfg, clock=clock, failpoint=failpoint,
        downloader=downloader, translator_fn=translator_fn, runtime=runtime,
        run_kind='undo')
    result['undo_plan_id'] = undo_plan_obj['plan_id']
    result['undo_of'] = plan_id
    result['preview'] = {k: preview.get(k) for k in
                         ('status', 'undoable', 'conflicts', 'changes', 'summary')}
    if result.get('ok') and result.get('status') == 'applied':
        try:
            original_plan = plan_mod.load_plan(db, plan_id)
            undo_action_ids = {
                a.get('original_action_id') for a in undo_plan_obj.get('actions') or []
                if a.get('original_action_id')
            }
            with db.write() as conn:
                for orig_action in original_plan.get('actions') or []:
                    if orig_action.get('action_id') not in undo_action_ids:
                        continue
                    item_id = orig_action.get('item_id')
                    if not item_id:
                        continue
                    fields = set((orig_action.get('field_updates') or {}).keys())
                    for diff in orig_action.get('fields') or []:
                        fname = diff.get('field')
                        if not fname or fname in ('path', 'undo') or fname.startswith(
                                ('video_name:', 'actor_thumb:')):
                            continue
                        fields.add(fname)
                    for field in fields:
                        conn.execute(
                            'DELETE FROM field_state WHERE item_id = ? AND field = ? AND locked = 0',
                            (item_id, field))
            plan_mod.update_plan_status(
                db, plan_id, 'undone',
                result={'undone_by': undo_plan_obj['plan_id'],
                        'undo_run_id': result.get('run_id')},
                now=plan_mod.now_ts(clock))
        except Exception as e:
            logger.warning('更新撤销后的字段状态/计划状态失败: %s', e)
    return result


# ---------- 旧失败列表兼容 ----------

def load_legacy_failures(path):
    """读取旧 GUI 失败列表文件（失败列表.json），返回记录列表。"""
    if not path or not os.path.isfile(path):
        return []
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    items = data.get('items') if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    result = []
    for item in items:
        if isinstance(item, dict):
            result.append(dict(item))
        elif isinstance(item, str):
            result.append({'id': item})
    return result


def resolve_legacy_failures(db, records):
    """把旧失败记录映射到库内版本 ID；同号多版本无法区分时标为 ambiguous 不误重试。"""
    items = list_items(db)
    matched = []
    ambiguous = []
    unresolved = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        item_id = record.get('item_id')
        if item_id:
            if any(i.get('item_id') == item_id for i in items):
                matched.append(item_id)
            else:
                unresolved.append(record)
            continue
        wanted = str(record.get('id') or record.get('dvdid') or record.get('cid') or '').strip().upper()
        if not wanted:
            unresolved.append(record)
            continue
        candidates = []
        for item in items:
            values = {str(item.get('dvdid') or '').upper(), str(item.get('cid') or '').upper(),
                      str(item.get('filename_id') or '').upper(),
                      str(item.get('metadata_id') or '').upper()}
            if wanted in values:
                candidates.append(item['item_id'])
        if len(candidates) == 1:
            matched.append(candidates[0])
        elif len(candidates) > 1:
            ambiguous.append({'record': record, 'candidates': candidates})
        else:
            unresolved.append(record)
    return {'items': sorted(set(matched)), 'ambiguous': ambiguous, 'unresolved': unresolved}


preview_reverse = preview_undo
undo = undo_plan
