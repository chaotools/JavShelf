"""有界分阶段流水线（C05）。

- 阶段输入输出显式：每个阶段函数接收 PipelineTask 与 PipelineContext，返回新的载荷。
- 默认串行（每阶段 1 工作者、队列容量 1 也保持顺序）；可设置阶段工作者与有界队列。
- 每任务只有一次终态；取消/超时/队列满时快速收敛，不留下幽灵任务。
- 提供暂停、恢复、取消、超时和队列长度事件；动作进入提交区仍需先到可恢复边界（由调用方保证）。
"""
from __future__ import annotations

import contextlib
import queue
import threading
import time
from dataclasses import dataclass, field

from javsp.core.events import EventLog
from javsp.core.transaction import CancelToken, TaskCancelled


@dataclass
class PipelineTask:
    task_id: str
    payload: object
    state: str = 'queued'
    terminal_status: str | None = None
    result: object = None
    error: str | None = None
    error_type: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    stage: str | None = None
    stages: list[str] = field(default_factory=list)


class PipelineContext:
    """阶段函数可见的执行上下文：取消令牌、截止时间和可取消等待。"""

    def __init__(self, cancel_token: CancelToken, stage_name: str, timeout=None,
                 deadline=None, pause_gate=None):
        self.cancel_token = cancel_token
        self.stage_name = stage_name
        self.timeout = timeout
        self.deadline = deadline
        self._pause_gate = pause_gate

    def check_cancelled(self):
        self.cancel_token.raise_if_cancelled()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError(f'任务阶段超时: {self.stage_name}')
        if self._pause_gate is not None:
            self._pause_gate.wait_if_paused(self.cancel_token)

    def sleep(self, seconds):
        """可被取消/超时打断的等待（慢站点/慢磁盘测试与阶段等待使用）。"""
        seconds = max(0.0, float(seconds or 0.0))
        self.check_cancelled()
        deadline = time.monotonic() + seconds
        while True:
            self.check_cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            wait = min(remaining, 0.05)
            if self.cancel_token.wait(wait):
                self.cancel_token.raise_if_cancelled()


class PauseGate:
    def __init__(self):
        self._event = threading.Event()
        self._event.set()  # set 表示运行中
        self._lock = threading.Lock()

    def pause(self):
        with self._lock:
            self._event.clear()

    def resume(self):
        with self._lock:
            self._event.set()

    @property
    def paused(self) -> bool:
        return not self._event.is_set()

    def wait_if_paused(self, cancel_token: CancelToken | None = None):
        while not self._event.is_set():
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            self._event.wait(0.05)


@dataclass
class Stage:
    name: str
    func: object
    workers: int = 1
    queue_size: int = 0  # 0 表示使用流水线默认容量

    def worker_count(self) -> int:
        return max(1, int(self.workers or 1))


class Pipeline:
    """按阶段串联任务；每个阶段有独立有界队列与工作线程。"""

    def __init__(self, stages, *, max_queue=8, cancel_token=None, timeout=None,
                 event_log=None, pause_gate=None, max_tasks=None, throttle_interval=0.0):
        if not stages:
            raise ValueError('流水线至少需要一个阶段')
        self.stages = list(stages)
        self.max_queue = max(1, int(max_queue or 1))
        self.cancel_token = cancel_token or CancelToken()
        self.timeout = None if timeout is None else max(0.0, float(timeout))
        self.event_log = event_log
        self.pause_gate = pause_gate or PauseGate()
        self._throttle_interval = max(0.0, float(throttle_interval or 0.0))
        self._last_depth_emit = 0.0
        self._lock = threading.RLock()
        self._tasks = []
        self._terminal_count = 0
        self._stage_terminals = {}
        self._emit_lock = threading.Lock()

    # ---------- 控制与事件 ----------

    def pause(self):
        self.pause_gate.pause()
        self._emit('pipeline_paused', stage='pipeline', status='paused')

    def resume(self):
        self.pause_gate.resume()
        self._emit('pipeline_resumed', stage='pipeline', status='running')

    def cancel(self):
        self.cancel_token.cancel()
        self._emit('pipeline_cancelled', stage='pipeline', status='cancelled')

    def _emit(self, event, **fields):
        log = self.event_log
        if log is None:
            return None
        # 事件日志失败永不影响流水线
        try:
            payload = {k: v for k, v in fields.items() if v is not None}
            # EventLog 的 stage 固定为 pipeline；阶段名另存，避免参数重复
            if 'stage' in payload:
                payload['pipeline_stage'] = payload.pop('stage')
            return log.emit(stage='pipeline', event=event, **payload)
        except Exception:
            return None

    def _emit_depth(self, stage_name, depth, capacity):
        now = time.monotonic()
        with self._emit_lock:
            if now - self._last_depth_emit < self._throttle_interval:
                return
            self._last_depth_emit = now
        self._emit('queue_depth', stage=stage_name, queue_depth=int(depth),
                   queue_capacity=int(capacity))

    @staticmethod
    def _task_fields(task):
        return {
            'task_id': task.task_id,
            'stage': task.stage or 'pipeline',
            'status': task.terminal_status or task.state,
        }

    def _emit_task(self, event, task, **extra):
        fields = self._task_fields(task)
        fields.update({k: v for k, v in extra.items() if v is not None})
        return self._emit(event, **fields)

    def _finalize(self, task: PipelineTask, status: str, error=None, error_type=None):
        with self._lock:
            if task.terminal_status is not None:
                return False
            task.terminal_status = status
            task.state = status
            task.finished_at = time.time()
            if error is not None:
                task.error = str(error)
                task.error_type = error_type or type(error).__name__
            self._terminal_count += 1
        self._emit_task('task_finished', task)
        return True

    def _mark_running(self, task, stage_name):
        with self._lock:
            if task.terminal_status is not None:
                return False
            task.state = f'stage:{stage_name}'
            task.stage = stage_name
            task.started_at = task.started_at or time.time()
            task.stages.append(stage_name)
        return True

    def terminal_counts(self):
        with self._lock:
            counts = {}
            for task in self._tasks:
                status = task.terminal_status or task.state
                counts[status] = counts.get(status, 0) + 1
            return counts

    def terminal_task_count(self):
        with self._lock:
            return self._terminal_count

    # ---------- 执行 ----------

    def _check_cancelled(self, task):
        if self.cancel_token.is_cancelled():
            self._finalize(task, 'cancelled', '任务已取消', 'TaskCancelled')
            return True
        with self._lock:
            if task.terminal_status is not None:
                return True
        return False

    def _run_worker(self, stage_index, stage: Stage, in_q, out_q, stage_done):
        queue_size = stage.queue_size or self.max_queue
        next_done = stage_done[stage_index + 1] if stage_index + 1 < len(stage_done) else None
        while True:
            try:
                task = in_q.get(timeout=0.05)
            except queue.Empty:
                if stage_done[stage_index].is_set() and in_q.empty():
                    break
                continue
            try:
                with self._lock:
                    depth = in_q.qsize()
                self._emit_depth(stage.name, depth, queue_size)
                if self._check_cancelled(task):
                    continue
                try:
                    self.pause_gate.wait_if_paused(self.cancel_token)
                except TaskCancelled:
                    self._finalize(task, 'cancelled', '任务已取消', 'TaskCancelled')
                    continue
                if not self._mark_running(task, stage.name):
                    continue
                self._emit_task('stage_started', task)
                deadline = None
                if self.timeout is not None:
                    deadline = time.monotonic() + self.timeout
                stage_ctx = PipelineContext(
                    self.cancel_token, stage.name, timeout=self.timeout,
                    deadline=deadline, pause_gate=self.pause_gate)
                started = time.perf_counter()
                try:
                    stage_ctx.check_cancelled()
                    returned = stage.func(task, stage_ctx)
                    if returned is not None:
                        task.payload = returned
                    stage_ctx.check_cancelled()
                except TaskCancelled as e:
                    self._emit_task('stage_finished', task, status='cancelled',
                                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                    error_type='TaskCancelled')
                    self._finalize(task, 'cancelled', e, 'TaskCancelled')
                    continue
                except TimeoutError as e:
                    self._emit_task('stage_finished', task, status='timeout',
                                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                    error_type='TimeoutError')
                    self._finalize(task, 'failed', e, 'TimeoutError')
                    continue
                except Exception as e:
                    self._emit_task('stage_finished', task, status='failed',
                                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                    error_type=type(e).__name__)
                    self._finalize(task, 'failed', e, type(e).__name__)
                    continue
                self._emit_task('stage_finished', task, status='ok',
                                elapsed_ms=(time.perf_counter() - started) * 1000.0)
                is_last = stage_index == len(self.stages) - 1
                if is_last:
                    with self._lock:
                        if task.terminal_status is None:
                            task.result = task.payload
                    self._finalize(task, 'succeeded')
                else:
                    self._enqueue_next(stage_index + 1, stage, task, out_q)
            finally:
                in_q.task_done()
        if next_done is not None:
            with self._lock:
                remaining = self._stage_remaining.get(stage_index, 0) - 1
                self._stage_remaining[stage_index] = remaining
                if remaining <= 0:
                    next_done.set()

    def _enqueue_next(self, next_index, current_stage, task, out_q):
        while True:
            if self.cancel_token.is_cancelled():
                self._finalize(task, 'cancelled', '任务已取消', 'TaskCancelled')
                return
            try:
                out_q.put(task, timeout=0.05)
                return
            except queue.Full:
                self._emit('queue_full', stage=current_stage.name,
                           queue_capacity=self.max_queue)
                continue

    def run(self, items):
        """执行流水线并返回按输入顺序排列的 PipelineTask 列表。"""
        if isinstance(items, dict):
            raw = list(items.items())
            tasks = [PipelineTask(str(k), v) for k, v in raw]
        else:
            tasks = []
            for index, item in enumerate(items or []):
                if isinstance(item, PipelineTask):
                    tasks.append(item)
                else:
                    tasks.append(PipelineTask(str(index), item))
        with self._lock:
            self._tasks = tasks
            self._stage_remaining = {
                index: stage.worker_count() for index, stage in enumerate(self.stages)}
        stages = self.stages
        queues = []
        for stage in stages:
            size = max(1, int(stage.queue_size or self.max_queue))
            queues.append(queue.Queue(maxsize=size))
        input_q = queues[0]
        stage_done = [threading.Event() for _ in stages]
        worker_threads = []
        for index, stage in enumerate(stages):
            in_q = queues[index]
            out_q = queues[index + 1] if index + 1 < len(stages) else None
            for worker_no in range(stage.worker_count()):
                thread = threading.Thread(
                    target=self._run_worker, name=f'pipeline-{stage.name}-{worker_no}',
                    args=(index, stage, in_q, out_q, stage_done), daemon=True)
                thread.start()
                worker_threads.append(thread)
        # 输入阶段完成标记：仅当所有输入任务都已投递/取消后才允许阶段退出
        all_input_fed = False
        try:
            for task in tasks:
                if task.terminal_status is not None:
                    continue
                while True:
                    if self.cancel_token.is_cancelled():
                        self._finalize(task, 'cancelled', '任务已取消', 'TaskCancelled')
                        break
                    try:
                        input_q.put(task, timeout=0.05)
                        self._emit_depth(stages[0].name, input_q.qsize(), self.max_queue)
                        break
                    except queue.Full:
                        self._emit('queue_full', stage=stages[0].name,
                                   queue_capacity=self.max_queue)
                        continue
            all_input_fed = True
        finally:
            if not all_input_fed:
                for task in tasks:
                    if task.terminal_status is None:
                        self._finalize(task, 'cancelled' if self.cancel_token.is_cancelled() else 'failed',
                                       '流水线输入中止', 'PipelineIncomplete')
            stage_done[0].set()
        for thread in worker_threads:
            thread.join()
        with self._lock:
            for task in self._tasks:
                if task.terminal_status is None:
                    self._finalize(task,
                                   'cancelled' if self.cancel_token.is_cancelled() else 'failed',
                                   '流水线结束时任务未完成', 'PipelineIncomplete')
            return list(self._tasks)


def run_pipeline(items, stages, *, max_queue=8, cancel_token=None, timeout=None,
                 event_log=None, pause_gate=None, throttle_interval=0.0):
    """便捷函数：运行一次分阶段有界流水线。"""
    pipeline = Pipeline(
        stages, max_queue=max_queue, cancel_token=cancel_token, timeout=timeout,
        event_log=event_log, pause_gate=pause_gate, throttle_interval=throttle_interval)
    return pipeline, pipeline.run(items)
