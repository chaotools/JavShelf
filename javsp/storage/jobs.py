"""持久任务历史、动作记录、字段状态与事件存储（B03/B04/B06）。"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from javsp.core.events import new_run_id

logger = logging.getLogger('javsp.storage.jobs')

TERMINAL_JOB_STATUSES = ('succeeded', 'failed', 'partial', 'cancelled', 'undone')
REVIEW_JOB_STATUSES = ('recovery_required', 'needs_review')
RETRYABLE_ACTION_STATUSES = ('pending', 'not_started', 'interrupted', 'failed')
COMMITTED_ACTION_STATUSES = ('committed', 'succeeded')


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _now(now=None):
    return int(time.time() if now is None else now)


def _dump(value):
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _load(value, default=None):
    if value in (None, ''):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _row_dict(row):
    return dict(row) if row is not None else None


def append_event(conn, run_id, stage, event, status=None, job_id=None, item_id=None,
                 payload=None, time_utc=None):
    """在调用方已开启的事务内追加事件（seq 按 run_id 单调递增）。"""
    row = conn.execute(
        'SELECT COALESCE(MAX(seq), 0) AS seq FROM events WHERE run_id = ?', (run_id,)).fetchone()
    seq = int(row['seq'] if row is not None else 0) + 1
    conn.execute(
        'INSERT INTO events (run_id, seq, job_id, item_id, stage, event, status, '
        'payload_json, time_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (run_id, seq, job_id, item_id, stage, event, status, _dump(payload) or '{}',
         time_utc or utc_now_iso()))
    return seq


def list_events(db, run_id=None, limit=None):
    conn = db.connection()
    if run_id is not None:
        rows = conn.execute(
            'SELECT * FROM events WHERE run_id = ? ORDER BY seq', (run_id,)).fetchall()
    else:
        rows = conn.execute(
            'SELECT * FROM events ORDER BY event_id DESC LIMIT ?',
            (int(limit) if limit else 1000,)).fetchall()
    events = []
    for row in rows:
        item = dict(row)
        item['payload'] = _load(item.pop('payload_json'), {})
        events.append(item)
    if run_id is None:
        events.reverse()
    return events


def create_run(db, kind, root=None, plan_id=None, config_hash=None, now=None, run_id=None):
    now = _now(now)
    run_id = run_id or new_run_id()
    with db.write() as conn:
        existing = conn.execute(
            'SELECT run_id FROM runs WHERE run_id = ?', (run_id,)).fetchone()
        if existing is not None:
            conn.execute(
                'UPDATE runs SET kind = ?, root = COALESCE(?, root), plan_id = COALESCE(?, plan_id), '
                'status = ?, config_hash = COALESCE(?, config_hash), started_at = COALESCE(started_at, ?) '
                'WHERE run_id = ?',
                (kind, root, plan_id, 'running', config_hash, now, run_id))
            return run_id
        conn.execute(
            'INSERT INTO runs (run_id, kind, root, plan_id, status, config_hash, started_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (run_id, kind, root, plan_id, 'running', config_hash, now))
        append_event(conn, run_id, 'run', 'run_started', 'running',
                     payload={'kind': kind, 'plan_id': plan_id})
    return run_id


def finish_run(db, run_id, status, summary=None, now=None, event_payload=None):
    now = _now(now)
    with db.write() as conn:
        conn.execute(
            'UPDATE runs SET status = ?, finished_at = ?, summary_json = ? WHERE run_id = ?',
            (status, now, _dump(summary), run_id))
        append_event(conn, run_id, 'run', 'run_finished', status,
                     payload=event_payload or summary or {})


def get_run(db, run_id):
    row = db.connection().execute('SELECT * FROM runs WHERE run_id = ?', (run_id,)).fetchone()
    item = _row_dict(row)
    if item:
        item['summary'] = _load(item.pop('summary_json'), None)
    return item


def list_runs(db, limit=100):
    rows = db.connection().execute(
        'SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?', (int(limit),)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item['summary'] = _load(item.pop('summary_json'), None)
        result.append(item)
    return result


def upsert_job(db, job_id, *, run_id=None, plan_id=None, item_id=None, work_id=None, kind=None,
               status='pending', attempt=None, checkpoint=None, error=None, now=None,
               finished=False, conn=None):
    now = _now(now)

    def _do(connection):
        existing = connection.execute(
            'SELECT * FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
        if existing is None:
            connection.execute(
                'INSERT INTO jobs (job_id, run_id, plan_id, item_id, work_id, kind, status, '
                'attempt, checkpoint_json, error, created_at, updated_at, finished_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (job_id, run_id, plan_id, item_id, work_id, kind, status,
                 int(attempt or 1), _dump(checkpoint), error, now, now, now if finished else None))
        else:
            new_attempt = int(existing['attempt'] if attempt is None else attempt)
            connection.execute(
                'UPDATE jobs SET run_id = COALESCE(?, run_id), plan_id = COALESCE(?, plan_id), '
                'item_id = COALESCE(?, item_id), work_id = COALESCE(?, work_id), '
                'kind = COALESCE(?, kind), status = ?, attempt = ?, '
                'checkpoint_json = COALESCE(?, checkpoint_json), error = ?, '
                'updated_at = ?, finished_at = ? WHERE job_id = ?',
                (run_id, plan_id, item_id, work_id, kind, status, new_attempt,
                 _dump(checkpoint), error, now,
                 now if finished else None, job_id))

    if conn is not None:
        _do(conn)
    else:
        with db.write() as writer:
            _do(writer)
    return get_job(db, job_id) if conn is None else None


def get_job(db, job_id):
    row = db.connection().execute('SELECT * FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    item = _row_dict(row)
    if item:
        item['checkpoint'] = _load(item.pop('checkpoint_json'), {})
    return item


def list_jobs(db, status=None, plan_id=None, limit=500):
    sql = 'SELECT * FROM jobs'
    clauses = []
    params = []
    if status is not None:
        clauses.append('status = ?')
        params.append(status)
    if plan_id is not None:
        clauses.append('plan_id = ?')
        params.append(plan_id)
    if clauses:
        sql += ' WHERE ' + ' AND '.join(clauses)
    sql += ' ORDER BY updated_at DESC, rowid DESC LIMIT ?'
    params.append(int(limit))
    rows = db.connection().execute(sql, params).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item['checkpoint'] = _load(item.pop('checkpoint_json'), {})
        result.append(item)
    return result


def upsert_action(db, action_id, *, job_id=None, run_id=None, item_id=None, work_id=None,
                  action_type, idempotency_key=None, status='pending', attempt=None,
                  checkpoint=None, before=None, after=None, intent_at=None, committed_at=None,
                  error=None, now=None, conn=None):
    now = _now(now)

    def _do(connection):
        existing = connection.execute(
            'SELECT * FROM actions WHERE action_id = ?', (action_id,)).fetchone()
        if existing is None:
            connection.execute(
                'INSERT INTO actions (action_id, job_id, run_id, item_id, work_id, action_type, '
                'idempotency_key, status, attempt, checkpoint_json, intent_at, committed_at, '
                'before_json, after_json, error, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (action_id, job_id, run_id, item_id, work_id, action_type, idempotency_key,
                 status, int(attempt or 0), _dump(checkpoint), intent_at, committed_at,
                 _dump(before), _dump(after), error, now, now))
        else:
            new_attempt = int(existing['attempt'] if attempt is None else attempt)
            connection.execute(
                'UPDATE actions SET job_id = COALESCE(?, job_id), run_id = COALESCE(?, run_id), '
                'item_id = COALESCE(?, item_id), work_id = COALESCE(?, work_id), '
                'action_type = ?, idempotency_key = COALESCE(?, idempotency_key), '
                'status = ?, attempt = ?, checkpoint_json = COALESCE(?, checkpoint_json), '
                'intent_at = COALESCE(?, intent_at), committed_at = COALESCE(?, committed_at), '
                'before_json = COALESCE(?, before_json), after_json = COALESCE(?, after_json), '
                'error = ?, updated_at = ? WHERE action_id = ?',
                (job_id, run_id, item_id, work_id, action_type, idempotency_key, status,
                 new_attempt, _dump(checkpoint), intent_at, committed_at, _dump(before),
                 _dump(after), error, now, action_id))

    if conn is not None:
        _do(conn)
    else:
        with db.write() as writer:
            _do(writer)
    return get_action(db, action_id) if conn is None else None


def get_action(db, action_id):
    row = db.connection().execute(
        'SELECT * FROM actions WHERE action_id = ?', (action_id,)).fetchone()
    item = _row_dict(row)
    if item:
        item['checkpoint'] = _load(item.pop('checkpoint_json'), {})
        item['before'] = _load(item.pop('before_json'), None)
        item['after'] = _load(item.pop('after_json'), None)
    return item


def list_actions(db, job_id=None, run_id=None, status=None, limit=1000):
    sql = 'SELECT * FROM actions'
    clauses = []
    params = []
    if job_id is not None:
        clauses.append('job_id = ?')
        params.append(job_id)
    if run_id is not None:
        clauses.append('run_id = ?')
        params.append(run_id)
    if status is not None:
        clauses.append('status = ?')
        params.append(status)
    if clauses:
        sql += ' WHERE ' + ' AND '.join(clauses)
    sql += ' ORDER BY created_at, rowid LIMIT ?'
    params.append(int(limit))
    rows = db.connection().execute(sql, params).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item['checkpoint'] = _load(item.pop('checkpoint_json'), {})
        item['before'] = _load(item.pop('before_json'), None)
        item['after'] = _load(item.pop('after_json'), None)
        result.append(item)
    return result


def update_action_checkpoint(db, action_id, checkpoint, conn=None, now=None):
    now = _now(now)

    def _do(connection):
        connection.execute(
            'UPDATE actions SET checkpoint_json = ?, updated_at = ? WHERE action_id = ?',
            (_dump(checkpoint), now, action_id))

    if conn is not None:
        _do(conn)
    else:
        with db.write() as writer:
            _do(writer)


def list_file_changes(db, action_id=None, job_id=None, status=None):
    sql = 'SELECT * FROM file_changes'
    clauses = []
    params = []
    if action_id is not None:
        clauses.append('action_id = ?')
        params.append(action_id)
    if job_id is not None:
        clauses.append('job_id = ?')
        params.append(job_id)
    if status is not None:
        clauses.append('status = ?')
        params.append(status)
    if clauses:
        sql += ' WHERE ' + ' AND '.join(clauses)
    sql += ' ORDER BY action_id, seq'
    rows = db.connection().execute(sql, params).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item['before'] = _load(item.pop('before_json'), None)
        item['expected'] = _load(item.pop('expected_json'), None)
        item['after'] = _load(item.pop('after_json'), None)
        result.append(item)
    return result


def get_field_states(db, item_id=None):
    conn = db.connection()
    if item_id is None:
        rows = conn.execute('SELECT * FROM field_state').fetchall()
    else:
        rows = conn.execute(
            'SELECT * FROM field_state WHERE item_id = ? ORDER BY field', (item_id,)).fetchall()
    result = {}
    for row in rows:
        item = dict(row)
        item['locked'] = bool(item['locked'])
        result.setdefault(item['item_id'], {})[item['field']] = item
    return result if item_id is None else result.get(item_id, {})


def set_field_state(db, item_id, field, value, origin='program', locked=None, now=None,
                    conn=None):
    now = _now(now)

    def _do(connection):
        existing = connection.execute(
            'SELECT * FROM field_state WHERE item_id = ? AND field = ?',
            (item_id, field)).fetchone()
        locked_value = int(bool(existing['locked'])) if existing is not None and locked is None \
            else int(bool(locked)) if locked is not None else 0
        connection.execute(
            'INSERT INTO field_state (item_id, field, value, origin, locked, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(item_id, field) DO UPDATE SET value = excluded.value, '
            'origin = excluded.origin, locked = excluded.locked, updated_at = excluded.updated_at',
            (item_id, field, _dump(value) if not isinstance(value, str) else value,
             origin, locked_value, now))

    if conn is not None:
        _do(conn)
    else:
        with db.write() as writer:
            _do(writer)


def lock_field(db, item_id, field, value=None, locked=True, now=None):
    now = _now(now)
    with db.write() as conn:
        existing = conn.execute(
            'SELECT * FROM field_state WHERE item_id = ? AND field = ?',
            (item_id, field)).fetchone()
        if value is None and existing is not None:
            value = existing['value']
        if value is None:
            value = ''
        if not isinstance(value, str):
            value = _dump(value)
        conn.execute(
            'INSERT INTO field_state (item_id, field, value, origin, locked, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(item_id, field) DO UPDATE SET value = excluded.value, '
            'origin = excluded.origin, locked = excluded.locked, updated_at = excluded.updated_at',
            (item_id, field, value, 'manual', 1 if locked else 0, now))


def list_plans(db, limit=100, status=None):
    sql = 'SELECT * FROM plans'
    params = []
    if status:
        sql += ' WHERE status = ?'
        params.append(status)
    sql += ' ORDER BY created_at DESC, rowid DESC LIMIT ?'
    params.append(int(limit))
    rows = db.connection().execute(sql, params).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        plan = _load(item.pop('plan_json'), {})
        result.append({
            'plan_id': item['plan_id'],
            'version': item['version'],
            'kind': item['kind'],
            'root': item['root'],
            'status': item['status'],
            'created_at': item['created_at'],
            'updated_at': item['updated_at'],
            'applied_at': item.get('applied_at'),
            'config_hash': item.get('config_hash'),
            'undo_of': item.get('undo_of'),
            'result': _load(item.get('result_json'), None),
            'summary': (plan or {}).get('summary') or {},
            'actions': (plan or {}).get('actions') or [],
            'conflicts': (plan or {}).get('conflicts') or [],
            'plan': plan,
        })
    return result


def get_history(db, limit=50):
    """汇总最近运行、计划、任务与动作历史，供 CLI/GUI 展示。"""
    limit = int(limit)
    plans = list_plans(db, limit=limit)
    runs = list_runs(db, limit=limit)
    jobs = list_jobs(db, limit=limit)
    actions = []
    conn = db.connection()
    rows = conn.execute(
        'SELECT * FROM actions ORDER BY updated_at DESC, rowid DESC LIMIT ?', (limit,)).fetchall()
    for row in rows:
        item = dict(row)
        item['checkpoint'] = _load(item.pop('checkpoint_json'), {})
        item['before'] = _load(item.pop('before_json'), None)
        item['after'] = _load(item.pop('after_json'), None)
        actions.append(item)
    return {
        'runs': runs,
        'plans': plans,
        'jobs': jobs,
        'actions': actions,
    }
