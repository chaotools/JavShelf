"""任务标识与结构化事件（A02）。

- 标识：`run_id`（批次）、`item_id`（一个媒体版本）、`job_id`（一次处理）、
  `part_id`（有序分片）、`work_id`（由带类型编号生成的稳定作品标识）。
- 事件：UTF-8 JSONL，每行一个对象，`seq` 按批次从 1 单调递增；
  消费端可用 `(run_id, seq)` 去重。所有写入经由单个 EventLog（线程安全），
  `run`/`scan`/`job`/`crawl`/`summary`/`translate`/`download`/`process`/`commit` 阶段。
- 事件只包含标识、阶段、状态、耗时、计数与异常类型名，不包含密钥、URL、文件路径或正文。
- 事件文件默认写到启动目录的 `JavShelf.events.jsonl`，可用环境变量 `JAVSHELF_EVENTS_FILE` 覆盖；
  事件文件打开或写入失败时停用文件输出，不影响正常整理流程与结果。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from javsp.lib import product_env

EVENT_VERSION = 1
EVENT_FILENAME = 'JavShelf.events.jsonl'
EVENT_STAGES = ('run', 'scan', 'job', 'crawl', 'summary', 'translate', 'download', 'process',
                'commit', 'pipeline')
TERMINAL_STATUSES = ('succeeded', 'partial', 'failed', 'cancelled')
_UNKNOWN_IDS = {'', '无法识别番号'}

logger = logging.getLogger('javsp.core.events')


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def new_run_id() -> str:
    return 'r' + uuid.uuid4().hex[:16]


def new_item_id() -> str:
    return 'i' + uuid.uuid4().hex[:16]


def new_job_id() -> str:
    return 'j' + uuid.uuid4().hex[:16]


def new_part_id() -> str:
    return 'p' + uuid.uuid4().hex[:16]


def typed_movie_key(movie):
    """返回影片的带类型编号 (id_type, normalized)，无可靠编号时返回 None。

    dvdid 与 cid 使用不同类型前缀，即使文本相同也不会被当作同一作品。
    """
    data_src = getattr(movie, 'data_src', 'normal') or 'normal'
    cid = getattr(movie, 'cid', None)
    dvdid = getattr(movie, 'dvdid', None)
    cid_text = str(cid).strip() if cid is not None else ''
    dvdid_text = str(dvdid).strip() if dvdid is not None else ''
    if dvdid_text in _UNKNOWN_IDS:
        dvdid_text = ''
    if data_src == 'cid' and cid_text:
        return ('cid', cid_text.lower())
    if dvdid_text:
        return ('dvdid', dvdid_text.upper())
    if cid_text:
        return ('cid', cid_text.lower())
    return None


def make_work_id(id_type: str, value: str) -> str:
    digest = hashlib.sha256(f'{id_type}:{value}'.encode('utf-8')).hexdigest()[:16]
    return 'w' + digest


def work_id_for_movie(movie):
    key = typed_movie_key(movie)
    return make_work_id(*key) if key else None


def ensure_movie_identity(movie, run_id: str | None = None):
    """为影片补齐稳定标识：item_id、part_ids、work_id（无可靠编号时为 None）。

    已存在的 item_id 与长度匹配的 part_ids 会保留，因此文件改名后仍沿用原 ID。
    """
    if not getattr(movie, 'item_id', None):
        movie.item_id = new_item_id()
    files = list(getattr(movie, 'files', None) or [])
    part_ids = getattr(movie, 'part_ids', None)
    if not isinstance(part_ids, list) or len(part_ids) != len(files) or not all(part_ids):
        movie.part_ids = [new_part_id() for _ in files]
    movie.work_id = work_id_for_movie(movie)
    if run_id is not None:
        movie.run_id = run_id
    return movie


def assign_job_identity(movie, run_id: str):
    """为本次批次中的一次处理分配 job_id，并补齐版本标识。"""
    ensure_movie_identity(movie, run_id)
    movie.job_id = new_job_id()
    if not getattr(movie, 'attempt', None):
        movie.attempt = 1
    return movie


def attempt_of(movie) -> int:
    try:
        return int(getattr(movie, 'attempt', 1) or 1)
    except (TypeError, ValueError):
        return 1


def movie_event_fields(movie) -> dict:
    fields = {}
    for name in ('job_id', 'item_id', 'work_id'):
        value = getattr(movie, name, None)
        if value is not None:
            fields[name] = value
    return fields


def default_event_path() -> Path:
    override = product_env('EVENTS_FILE')
    if override:
        return Path(override)
    return Path.cwd() / EVENT_FILENAME


class EventLog:
    """单写入器事件日志：线程安全分配 seq、记录内存事件并按行写入 JSONL。

    传入 path=None 时只保留内存事件；文件写入失败时置 file_failed=True 并停用文件输出。
    """

    def __init__(self, run_id: str | None = None, path=None):
        self.run_id = run_id or new_run_id()
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._events = []
        self._seq = 0
        self._file = None
        self._file_failed = False
        self._closed = False
        self._run_started = False
        self._run_finished = False
        self._run_started_at = None

    @property
    def events(self) -> list:
        with self._lock:
            return [dict(event) for event in self._events]

    @property
    def file_failed(self) -> bool:
        with self._lock:
            return self._file_failed

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def emit(self, *, stage, event, status=None, job_id=None, item_id=None, work_id=None,
             attempt=None, elapsed_ms=None, cache=None, **fields):
        try:
            with self._lock:
                if self._closed:
                    return None
                return self._emit_locked(
                    stage=stage, event=event, status=status, job_id=job_id, item_id=item_id,
                    work_id=work_id, attempt=attempt, elapsed_ms=elapsed_ms, cache=cache, fields=fields)
        except Exception as e:
            # 事件记录永远不应影响主流程
            logger.warning('事件记录失败，已忽略本次事件: %s', type(e).__name__)
            return None

    def _emit_locked(self, *, stage, event, status=None, job_id=None, item_id=None, work_id=None,
                     attempt=None, elapsed_ms=None, cache=None, fields=None):
        self._seq += 1
        record = {'v': EVENT_VERSION, 'run_id': self.run_id, 'seq': self._seq}
        if job_id is not None:
            record['job_id'] = job_id
        if item_id is not None:
            record['item_id'] = item_id
        if work_id is not None:
            record['work_id'] = work_id
        record['stage'] = stage
        record['event'] = event
        if attempt is not None:
            record['attempt'] = int(attempt)
        if elapsed_ms is not None:
            record['elapsed_ms'] = round(float(elapsed_ms), 3)
        if cache is not None:
            record['cache'] = cache
        if status is not None:
            record['status'] = status
        for key, value in (fields or {}).items():
            if value is not None:
                record[key] = value
        record['time_utc'] = _utc_now()
        self._events.append(record)
        self._write_line(record)
        return record

    def _write_line(self, record):
        if self.path is None or self._file_failed:
            return
        try:
            if self._file is None:
                parent = self.path.parent
                if str(parent):
                    os.makedirs(parent, exist_ok=True)
                self._file = open(self.path, 'a', encoding='utf-8', newline='\n')
            line = json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n'
            self._file.write(line)
            self._file.flush()
        except Exception as e:
            self._file_failed = True
            try:
                if self._file is not None:
                    self._file.close()
            except Exception:
                pass
            self._file = None
            logger.warning(
                '事件文件写入失败，已停用事件文件输出（不影响正常整理）: %s (%s)',
                self.path, type(e).__name__)

    def start_run(self, movies_total=None):
        with self._lock:
            if self._closed or self._run_started:
                return None
            self._run_started = True
            self._run_started_at = time.perf_counter()
            fields = {'movies_total': movies_total} if movies_total is not None else {}
            return self._emit_locked(
                stage='run', event='run_started', status='running', fields=fields)

    def finish_run(self, status='succeeded', **fields):
        with self._lock:
            if self._closed or self._run_finished:
                return None
            self._run_finished = True
            elapsed_ms = None
            if self._run_started_at is not None:
                elapsed_ms = (time.perf_counter() - self._run_started_at) * 1000.0
            return self._emit_locked(
                stage='run', event='run_finished', status=status,
                elapsed_ms=elapsed_ms, fields=fields)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self._file is not None:
                    self._file.close()
            except Exception:
                pass
            self._file = None


def new_event_log(run_id: str | None = None) -> EventLog:
    """创建默认事件日志（写入启动目录的 JavShelf.events.jsonl 或 JAVSHELF_EVENTS_FILE）。"""
    return EventLog(run_id=run_id, path=default_event_path())


_active_log = None
import contextvars as _contextvars
_log_context_var = _contextvars.ContextVar('javsp_event_log', default=None)


def activate_log(log):
    """设置当前批次的进程内事件日志，返回之前的值用于恢复。"""
    global _active_log
    previous = _active_log
    _active_log = log
    return previous


def deactivate_log(previous):
    global _active_log
    _active_log = previous


def current_log():
    override = _log_context_var.get()
    if override is not None:
        return override
    return _active_log


def bind_log(log):
    return _log_context_var.set(log)


def reset_log(token):
    _log_context_var.reset(token)


def emit_job(log, movie, event, status=None, **fields):
    if log is None:
        return None
    payload = movie_event_fields(movie)
    payload.setdefault('attempt', attempt_of(movie))
    return log.emit(stage='job', event=event, status=status, **payload, **fields)


def emit_stage(log, movie, stage, started_at, status, **fields):
    if log is None:
        return None
    elapsed_ms = (time.perf_counter() - started_at) * 1000.0
    payload = movie_event_fields(movie)
    payload.setdefault('attempt', attempt_of(movie))
    return log.emit(stage=stage, event='stage_finished', status=status,
                    elapsed_ms=elapsed_ms, **payload, **fields)


def emit_site(log, movie, site, event, status, attempt, elapsed_ms=None, error_type=None,
              cache=None):
    if log is None:
        return None
    payload = movie_event_fields(movie)
    return log.emit(stage='crawl', event=event, status=status, site=site,
                    attempt=attempt, elapsed_ms=elapsed_ms, error_type=error_type,
                    cache=cache, **payload)


def emit_scan_finished(log, started_at, status, movies_recognized=None, files_failed=None,
                       error_type=None):
    if log is None:
        return None
    fields = {}
    if movies_recognized is not None:
        fields['movies_recognized'] = movies_recognized
    if files_failed is not None:
        fields['files_failed'] = files_failed
    if error_type is not None:
        fields['error_type'] = error_type
    elapsed_ms = (time.perf_counter() - started_at) * 1000.0
    return log.emit(stage='scan', event='stage_finished', status=status,
                    elapsed_ms=elapsed_ms, **fields)


def emit_warning(log, movie, stage, warning, **fields):
    if log is None:
        return None
    payload = movie_event_fields(movie)
    payload.setdefault('attempt', attempt_of(movie))
    return log.emit(stage=stage, event='warning', status='warning', warning=warning,
                    **payload, **fields)
