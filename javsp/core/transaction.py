"""提交意图、文件发布记账与恢复用的原子文件操作（B04）。

写盘协议：暂存并校验 → 持久记录提交意图（同事务写事件）→ 逐项发布并记账
→ 验证最终结果 → 标记动作/任务完成。任何在正式目标发布前失败的情况都不会
触碰媒体文件；发布后数据库确认前中断时，恢复流程可用期望内容摘要核对补记。
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from javsp.library.fileid import (
    fingerprint_file,
    normalize_path,
    path_key,
    sha256_file,
)
from javsp.storage import jobs as jobs_mod
from javsp.storage.db import DatabaseError

logger = logging.getLogger('javsp.core.transaction')

FAILPOINT_ENV = 'JAVSP_MAINTENANCE_FAILPOINT'
DEFAULT_RETENTION_DAYS = 14


class JournalError(RuntimeError):
    """日志/提交意图写入失败，调用方应在触碰正式目标前安全停止。"""


class InsufficientSpaceError(RuntimeError):
    """可用磁盘空间不足，停止在写入媒体目录之前。"""


class SimulatedInterruption(RuntimeError):
    """测试/演练使用的模拟中断（模拟断电或强制退出）。"""

    def __init__(self, point, context=None):
        super().__init__(f'模拟中断: {point}')
        self.point = point
        self.context = context or {}


def _now(now=None):
    return int(time.time() if now is None else now)


class TaskCancelled(RuntimeError):
    """任务被暂停/取消时由取消令牌抛出。"""

    def __init__(self, message='任务已取消'):
        super().__init__(message)


class CancelToken:
    """线程安全的取消令牌：传递到任务上下文，提交/抓取等边界主动检查。"""

    def __init__(self, cancelled: bool = False):
        self._event = threading.Event()
        if cancelled:
            self._event.set()

    def cancel(self):
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def reset(self):
        self._event.clear()

    def wait(self, timeout=None) -> bool:
        return self._event.wait(timeout)

    def raise_if_cancelled(self):
        if self._event.is_set():
            raise TaskCancelled()


@dataclass(frozen=True)
class TaskContext:
    """不可变的单任务上下文：库根、配置、运行 ID、缓存、事件、取消令牌与状态库。

    普通 CLI/GUI 旧入口仍可离线运行；显式任务使用同一上下文对象执行普通整理、
    维护、撤销和恢复，避免依赖进程级工作目录与全局活动状态互相串扰。
    """

    root: str
    config: Any
    run_id: str
    state_dir: Path
    cache: Any = None
    events: Any = None
    cancel_token: CancelToken = field(default_factory=CancelToken)
    db: Any = None
    clock: Any = None
    failpoint: Any = None
    commit_hook: Any = None
    owns_db: bool = False
    crop_report_keys: set = field(default_factory=set, compare=False, repr=False)
    crop_report_lock: threading.Lock = field(default_factory=threading.Lock, compare=False, repr=False)

    def close(self):
        with self.crop_report_lock:
            self.crop_report_keys.clear()
        if self.owns_db and self.db is not None:
            try:
                self.db.close()
            except Exception:
                pass

    def check_cancelled(self):
        self.cancel_token.raise_if_cancelled()

    def with_changes(self, **changes):
        data = {f.name: getattr(self, f.name) for f in self.__dataclass_fields__.values()}
        data.update(changes)
        return TaskContext(**data)


_CURRENT_TASK = contextvars.ContextVar('javsp_task_context', default=None)


def current_task():
    return _CURRENT_TASK.get()


def current_task_root():
    task = _CURRENT_TASK.get()
    return task.root if task is not None else None


def create_task_context(root=None, cfg=None, run_id=None, events=None, cache=None,
                        cancel_token=None, state_dir=None, db=None, clock=None,
                        failpoint=None, commit_hook=None, with_db=False):
    """创建任务上下文；with_db=True 时打开/迁移指定状态目录的 library.db。"""
    from javsp.config import Cfg
    from javsp.storage import db as storage_db
    cfg = cfg or Cfg()
    configured_root = getattr(getattr(cfg, 'scanner', None), 'input_directory', None)
    root_path = normalize_path(root or configured_root or os.getcwd())
    if state_dir is None:
        state_dir = storage_db.resolve_state_dir(getattr(cfg, 'storage', None))
    state_path = Path(storage_db.resolve_state_dir(
        type('StateCfg', (), {'state_dir': str(state_dir)})()))
    owns_db = False
    if db is None and with_db:
        db = storage_db.prepare_library_database(
            getattr(cfg, 'storage', None), state_dir=state_path)
        owns_db = True
    if run_id is None:
        run_id = getattr(events, 'run_id', None) or 'r' + uuid.uuid4().hex[:16]
    if cache is None:
        try:
            from javsp.storage import cache as cache_mod
            cache = cache_mod.current_cache()
        except Exception:
            cache = None
    return TaskContext(
        root=root_path, config=cfg, run_id=str(run_id), state_dir=state_path,
        cache=cache, events=events, cancel_token=cancel_token or CancelToken(),
        db=db, clock=clock, failpoint=failpoint, commit_hook=commit_hook,
        owns_db=owns_db)


@contextlib.contextmanager
def task_scope(task: TaskContext):
    """在块内绑定任务上下文（配置、缓存、事件日志和任务根）。"""
    from javsp.config import bind_config, reset_config
    from javsp.storage import cache as cache_mod
    from javsp.core import events as event_mod
    tokens = []
    tokens.append(('task', _CURRENT_TASK.set(task), None))
    tokens.append(('cfg', bind_config(task.config), reset_config))
    if task.cache is not None:
        tokens.append(('cache', cache_mod.bind_cache(task.cache), cache_mod.reset_cache))
    if task.events is not None:
        tokens.append(('log', event_mod.bind_log(task.events), event_mod.reset_log))
    try:
        yield task
    finally:
        for _name, token, reset in reversed(tokens):
            try:
                (reset or _CURRENT_TASK.reset)(token)
            except Exception:
                pass


def copy_context_snapshot():
    return contextvars.copy_context()


class CommitJournal:
    def __init__(self, db, state_dir, *, clock=None, failpoint=None,
                 retention_days=DEFAULT_RETENTION_DAYS):
        self.db = db
        self.state_dir = Path(state_dir)
        self._clock = clock or time.time
        self._failpoint = failpoint
        self.retention_days = max(0, int(retention_days or 0))

    def now(self):
        return int(self._clock())

    @property
    def staging_root(self):
        return self.state_dir / 'staging'

    @property
    def backup_root(self):
        return self.state_dir / 'backups' / 'plans'

    def backup_expiry(self, now=None):
        now = self.now() if now is None else int(now)
        return now + self.retention_days * 86400

    def trigger_failpoint(self, name, context=None, index=None):
        context = dict(context or {})
        candidates = [name]
        if index is not None:
            candidates.append(f'{name}:{index}')
        env_value = os.environ.get(FAILPOINT_ENV, '').strip()
        if env_value and (env_value == name or env_value in candidates):
            raise SimulatedInterruption(env_value, context)
        if self._failpoint is not None:
            result = self._failpoint(name, context)
            if result is True:
                raise SimulatedInterruption(name, context)

    # ---------- 暂存与备份 ----------

    def action_stage_dir(self, plan_id, action_id):
        safe_plan = str(plan_id or 'plan').replace('/', '_').replace('\\', '_')
        safe_action = str(action_id or 'action').replace('/', '_').replace('\\', '_')
        path = self.staging_root / safe_plan / safe_action
        path.mkdir(parents=True, exist_ok=True)
        return path

    def stage_bytes(self, plan_id, action_id, seq, filename, content: bytes):
        stage_dir = self.action_stage_dir(plan_id, action_id)
        name = f'{int(seq):02d}_{os.path.basename(filename) or "file"}'
        path = stage_dir / name
        if isinstance(content, str):
            content = content.encode('utf-8')
        path.write_bytes(content)
        return {
            'path': str(path),
            'sha256': sha256_file(path),
            'size': path.stat().st_size,
        }

    def stage_text(self, plan_id, action_id, seq, filename, text: str):
        return self.stage_bytes(plan_id, action_id, seq, filename, text.encode('utf-8'))

    def create_backup(self, target_path, plan_id, action_id, seq):
        """为将被覆盖/删除的现有文件创建前置副本，返回备份元数据。"""
        if not os.path.exists(target_path):
            return None
        backup_dir = self.backup_root / str(plan_id) / str(action_id)
        backup_dir.mkdir(parents=True, exist_ok=True)
        name = f'{int(seq):02d}_{os.path.basename(target_path)}'
        backup_path = backup_dir / name
        tmp_path = backup_dir / f'.tmp_{name}_{os.getpid()}'
        shutil.copy2(target_path, tmp_path)
        os.replace(tmp_path, backup_path)
        created_at = self.now()
        expires_at = self.backup_expiry(created_at)
        return {
            'backup_path': normalize_path(backup_path),
            'backup_sha256': sha256_file(backup_path),
            'backup_size': os.path.getsize(backup_path),
            'backup_created_at': created_at,
            'backup_expires_at': expires_at,
        }

    def cleanup_staging(self, plan_id, action_id=None):
        base = self.staging_root / str(plan_id)
        target = base / str(action_id) if action_id else base
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        try:
            if base.exists() and not any(base.iterdir()):
                base.rmdir()
        except OSError:
            pass

    # ---------- 提交日志 ----------

    def record_intent(self, action, job_id, run_id, changes):
        """先记录动作意图与所有文件变更，再允许发布正式目标。"""
        action_id = action['action_id']
        item_id = action.get('item_id')
        work_id = action.get('work_id')
        action_type = action.get('type') or action.get('action_type') or 'unknown'
        before = action.get('before')
        self.trigger_failpoint('before_intent', {'action_id': action_id, 'run_id': run_id})
        now = self.now()
        try:
            with self.db.write() as conn:
                existing = conn.execute(
                    'SELECT * FROM actions WHERE action_id = ?', (action_id,)).fetchone()
                if existing is None:
                    attempt = 1
                elif existing['intent_at'] is None and existing['status'] in (
                        'running', 'translating', 'pending'):
                    attempt = max(1, int(existing['attempt'] or 1))
                else:
                    attempt = int(existing['attempt'] or 0) + 1
                if existing is None:
                    conn.execute(
                        'INSERT INTO actions (action_id, job_id, run_id, item_id, work_id, '
                        'action_type, idempotency_key, status, attempt, checkpoint_json, '
                        'intent_at, before_json, created_at, updated_at) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (action_id, job_id, run_id, item_id, work_id, action_type,
                         action.get('idempotency_key'), 'intent', attempt, '{}',
                         now, jobs_mod._dump(before), now, now))
                else:
                    conn.execute(
                        'UPDATE actions SET job_id = ?, run_id = ?, item_id = ?, work_id = ?, '
                        'action_type = ?, status = ?, attempt = ?, intent_at = ?, '
                        'before_json = COALESCE(?, before_json), error = NULL, '
                        'updated_at = ? WHERE action_id = ?',
                        (job_id, run_id, item_id, work_id, action_type, 'intent',
                         attempt, now, jobs_mod._dump(before), now, action_id))
                for change in changes:
                    change_id = change['change_id']
                    old = conn.execute(
                        'SELECT status FROM file_changes WHERE change_id = ?',
                        (change_id,)).fetchone()
                    if old is not None and old['status'] in ('published', 'committed'):
                        continue
                    conn.execute(
                        'INSERT INTO file_changes (change_id, action_id, job_id, item_id, path, '
                        'target_path, change_type, before_json, expected_json, after_json, '
                        'backup_path, backup_expires_at, status, seq, created_at, updated_at) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                        'ON CONFLICT(change_id) DO UPDATE SET '
                        'job_id = excluded.job_id, path = excluded.path, '
                        'target_path = excluded.target_path, change_type = excluded.change_type, '
                        'before_json = excluded.before_json, expected_json = excluded.expected_json, '
                        'backup_path = excluded.backup_path, '
                        'backup_expires_at = excluded.backup_expires_at, status = excluded.status, '
                        'seq = excluded.seq, updated_at = excluded.updated_at',
                        (change_id, action_id, job_id, item_id, change['path'],
                         change.get('target_path'), change['change_type'],
                         jobs_mod._dump(change.get('before')),
                         jobs_mod._dump(change.get('expected')),
                         None, change.get('backup_path'), change.get('backup_expires_at'),
                         'intent', int(change.get('seq', 0)), now, now))
                jobs_mod.append_event(
                    conn, run_id, 'commit', 'action_intent', 'intent', job_id=job_id,
                    item_id=item_id,
                    payload={'action_id': action_id, 'action_type': action_type,
                             'changes': len(changes), 'attempt': attempt})
        except DatabaseError as e:
            raise JournalError(f'记录提交意图失败，已停止写入: {e}') from e
        except Exception as e:
            if isinstance(e, SimulatedInterruption):
                raise
            raise JournalError(f'记录提交意图失败，已停止写入: {e}') from e

    def record_file_published(self, action_id, change_id, run_id, job_id=None, item_id=None,
                              after=None, index=None, path=None):
        self.trigger_failpoint('after_publish', {
            'action_id': action_id, 'change_id': change_id, 'path': path,
        }, index=index)
        now = self.now()
        try:
            with self.db.write() as conn:
                conn.execute(
                    'UPDATE file_changes SET status = ?, after_json = ?, updated_at = ? '
                    'WHERE change_id = ?',
                    ('published', jobs_mod._dump(after), now, change_id))
                jobs_mod.append_event(
                    conn, run_id, 'commit', 'file_published', 'ok', job_id=job_id,
                    item_id=item_id,
                    payload={'action_id': action_id, 'change_id': change_id,
                             'path': path, 'after_sha256': (after or {}).get('sha256')})
        except DatabaseError as e:
            raise JournalError(f'发布后记账失败，等待恢复核对: {e}') from e

    def record_action_committed(self, action_id, run_id, job_id=None, item_id=None,
                                after=None, result=None, changes=None, field_updates=None):
        self.trigger_failpoint('before_confirm', {'action_id': action_id, 'run_id': run_id})
        now = self.now()
        try:
            with self.db.write() as conn:
                conn.execute(
                    'UPDATE actions SET status = ?, committed_at = ?, after_json = ?, '
                    'checkpoint_json = ?, error = NULL, updated_at = ? WHERE action_id = ?',
                    ('committed', now, jobs_mod._dump(after), jobs_mod._dump(result),
                     now, action_id))
                if changes:
                    for change_id in changes:
                        conn.execute(
                            'UPDATE file_changes SET status = ?, updated_at = ? '
                            'WHERE change_id = ?', ('committed', now, change_id))
                if item_id and field_updates:
                    for field, value in field_updates.items():
                        stored = value if isinstance(value, str) else (
                            None if value is None else jobs_mod._dump(value))
                        conn.execute(
                            'INSERT INTO field_state (item_id, field, value, origin, locked, updated_at) '
                            'VALUES (?, ?, ?, ?, 0, ?) '
                            'ON CONFLICT(item_id, field) DO UPDATE SET value = excluded.value, '
                            'origin = excluded.origin, updated_at = excluded.updated_at',
                            (item_id, field, stored, 'program', now))
                jobs_mod.append_event(
                    conn, run_id, 'commit', 'action_committed', 'ok', job_id=job_id,
                    item_id=item_id, payload={'action_id': action_id, 'result': result or {}})
        except DatabaseError as e:
            raise JournalError(f'确认动作完成失败，等待恢复核对: {e}') from e

    def record_action_failed(self, action_id, run_id, job_id=None, item_id=None,
                             error=None, status='failed', checkpoint=None):
        now = self.now()
        try:
            with self.db.write() as conn:
                fields = ['status = ?', 'error = ?', 'updated_at = ?']
                values = [status, str(error)[:1000] if error else None, now]
                if checkpoint is not None:
                    fields.append('checkpoint_json = ?')
                    values.append(jobs_mod._dump(checkpoint))
                values.append(action_id)
                conn.execute(
                    f'UPDATE actions SET {", ".join(fields)} WHERE action_id = ?', values)
                jobs_mod.append_event(
                    conn, run_id, 'commit', 'action_failed', status, job_id=job_id,
                    item_id=item_id,
                    payload={'action_id': action_id, 'error_type': type(error).__name__ if isinstance(error, BaseException) else None,
                             'error': str(error)[:300] if error else None})
        except Exception as e:
            logger.warning('记录动作失败状态出错: %s', type(e).__name__)


# ---------- 磁盘与文件操作 ----------

def nearest_existing_parent(path):
    cur = os.path.abspath(path)
    while cur and not os.path.exists(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return cur or os.path.abspath('.')


def check_free_space(target_paths, required_bytes=0, min_free_bytes=0):
    """在写入任何正式目标前检查目标卷可用空间；不足时抛出 InsufficientSpaceError。"""
    checked = set()
    paths = [target_paths] if isinstance(target_paths, (str, os.PathLike)) else list(target_paths)
    for path in paths:
        parent = nearest_existing_parent(path)
        try:
            key = path_key(parent)
            if key in checked:
                continue
            checked.add(key)
            usage = shutil.disk_usage(parent)
        except OSError as e:
            raise InsufficientSpaceError(f'无法读取磁盘剩余空间: {parent} ({e})') from e
        if usage.free < int(required_bytes) + int(min_free_bytes):
            raise InsufficientSpaceError(
                f'磁盘可用空间不足: {parent} 可用 {usage.free} 字节，'
                f'需要 {int(required_bytes)} + 保留 {int(min_free_bytes)} 字节')


def _publish_no_overwrite(staged_path, target_path):
    if os.path.exists(target_path):
        raise FileExistsError(f'目标文件已存在，拒绝覆盖: {target_path}')
    target_dir = os.path.dirname(os.path.abspath(target_path)) or '.'
    os.makedirs(target_dir, exist_ok=True)
    try:
        os.link(staged_path, target_path)
    except FileExistsError:
        raise FileExistsError(f'目标文件已存在，拒绝覆盖: {target_path}')
    except OSError:
        if os.name == 'nt':
            os.rename(staged_path, target_path)
            return
        fd = os.open(target_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            with os.fdopen(fd, 'wb') as out_fp, open(staged_path, 'rb') as in_fp:
                shutil.copyfileobj(in_fp, out_fp)
        except BaseException:
            try:
                os.remove(target_path)
            except OSError:
                pass
            raise
        try:
            os.remove(staged_path)
        except OSError:
            pass
        return
    try:
        os.remove(staged_path)
    except OSError:
        pass


def publish_staged_file(staged_path, target_path, *, overwrite=False):
    """把暂存文件发布到正式路径。overwrite=True 时使用同目录临时文件原子替换。"""
    abs_target = normalize_path(target_path)
    if not overwrite:
        _publish_no_overwrite(staged_path, abs_target)
        return fingerprint_file(abs_target)
    target_dir = os.path.dirname(abs_target) or '.'
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.javsp_tmp_', dir=target_dir)
    os.close(fd)
    try:
        shutil.copy2(staged_path, tmp_path)
        if sha256_file(tmp_path) != sha256_file(staged_path):
            raise OSError(f'暂存文件复制校验失败: {target_path}')
        os.replace(tmp_path, abs_target)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return fingerprint_file(abs_target)


def restore_backup_file(backup_path, target_path):
    """原子恢复备份到目标路径；调用前必须已完成身份与过期检查。"""
    abs_target = normalize_path(target_path)
    target_dir = os.path.dirname(abs_target) or '.'
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.javsp_tmp_', dir=target_dir)
    os.close(fd)
    try:
        shutil.copy2(backup_path, tmp_path)
        if sha256_file(tmp_path) != sha256_file(backup_path):
            raise OSError(f'备份恢复校验失败: {backup_path}')
        os.replace(tmp_path, abs_target)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return fingerprint_file(abs_target)


def rename_path_no_overwrite(src, dst):
    """重命名文件或目录，目标已存在时拒绝覆盖。"""
    abs_src = normalize_path(src)
    abs_dst = normalize_path(dst)
    if os.path.exists(abs_dst):
        raise FileExistsError(f'目标路径已存在，拒绝覆盖: {abs_dst}')
    if not os.path.exists(abs_src):
        raise FileNotFoundError(f'源路径不存在: {abs_src}')
    if os.path.isdir(abs_src):
        os.makedirs(os.path.dirname(abs_dst) or '.', exist_ok=True)
        try:
            os.rename(abs_src, abs_dst)
        except OSError as e:
            if getattr(e, 'errno', None) == 18:  # EXDEV
                raise OSError(f'跨卷重命名不支持，请先确认后再执行: {abs_src} -> {abs_dst}') from e
            raise
    else:
        from javsp.datatype import move_file_no_overwrite
        move_file_no_overwrite(abs_src, abs_dst)


def remove_file_verified(path, expected=None):
    """仅当文件仍匹配预期身份/摘要时删除；返回是否删除。"""
    abs_path = normalize_path(path)
    if not os.path.exists(abs_path):
        return True
    if expected:
        current = fingerprint_file(abs_path)
        if expected.get('sha256') and current.get('sha256') != expected.get('sha256'):
            raise RuntimeError(f'目标文件已被外部替换，拒绝删除: {abs_path}')
        if (expected.get('file_key') and current.get('file_key') != expected.get('file_key')
                and not expected.get('sha256')):
            raise RuntimeError(f'目标文件身份已变化，拒绝删除: {abs_path}')
    os.remove(abs_path)
    return True


def cleanup_empty_parents(path, stop_at):
    cur = os.path.dirname(os.path.abspath(path))
    stop = os.path.abspath(stop_at)
    while cur and (cur == stop or cur.startswith(stop + os.sep)):
        if cur == stop:
            break
        try:
            if os.path.isdir(cur) and not os.listdir(cur):
                os.rmdir(cur)
            else:
                break
        except OSError:
            break
        cur = os.path.dirname(cur)


def file_change_record(action_id, seq, *, path, target_path=None, change_type,
                       before=None, expected=None, backup=None, stage=None):
    change = {
        'change_id': f'{action_id}:{int(seq)}',
        'seq': int(seq),
        'path': normalize_path(path) if path else None,
        'target_path': normalize_path(target_path) if target_path else None,
        'change_type': change_type,
        'before': before,
        'expected': expected,
        'backup_path': (backup or {}).get('backup_path'),
        'backup_expires_at': (backup or {}).get('backup_expires_at'),
        'stage': stage,
    }
    if backup:
        change['expected'] = dict(expected or {})
        change['expected'].update({
            'backup_path': backup.get('backup_path'),
            'backup_sha256': backup.get('backup_sha256'),
            'backup_size': backup.get('backup_size'),
            'backup_created_at': backup.get('backup_created_at'),
            'backup_expires_at': backup.get('backup_expires_at'),
        })
    if stage:
        change['expected'] = dict(expected or {})
        change['expected'].update({'staged_path': stage.get('path')})
    return change
