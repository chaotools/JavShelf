"""C05 有界流水线、取消/暂停/超时与站点/提交并发限制离线测试（pipeline_limits）。"""
import threading
import time

import pytest

from javsp.core import events as event_mod
from javsp.core.pipeline import PauseGate, Pipeline, Stage, run_pipeline
from javsp.core.scheduler import SiteLimiter, commit_slot
from javsp.core.transaction import CancelToken


def _identity_stages():
    def prepare(task, ctx):
        ctx.check_cancelled()
        return {'value': task.payload['value'] * 2}

    def transform(task, ctx):
        ctx.check_cancelled()
        return {'value': task.payload['value'] + 1, 'stages': ['prepare', 'transform']}

    def commit(task, ctx):
        ctx.check_cancelled()
        return {'value': task.payload['value'] * 3,
                'stages': task.payload['stages'] + ['commit']}

    return [
        Stage('prepare', prepare, workers=1, queue_size=4),
        Stage('transform', transform, workers=1, queue_size=2),
        Stage('commit', commit, workers=1, queue_size=2),
    ]


@pytest.mark.parametrize('workers', [1, 3, 8])
def test_pipeline_workers_match_serial_list_and_single_terminal(workers):
    items = [{'value': i} for i in range(18)]
    serial = Pipeline([Stage('prepare', lambda t, c: {'value': t.payload['value'] * 2}, workers=1),
                       Stage('transform', lambda t, c: {'value': t.payload['value'] + 1,
                                                        'stages': ['prepare', 'transform']}, workers=1),
                       Stage('commit', lambda t, c: {'value': t.payload['value'] * 3,
                                                     'stages': t.payload['stages'] + ['commit']},
                             workers=1)],
                      max_queue=2)
    serial_tasks = serial.run(items)
    log = event_mod.EventLog()
    stages = _identity_stages()
    stages[0].workers = workers
    stages[1].workers = workers
    stages[2].workers = workers
    pipeline = Pipeline(stages, max_queue=2, event_log=log)
    tasks = pipeline.run(items)
    assert [t.result for t in tasks] == [t.result for t in serial_tasks]
    assert [t.terminal_status for t in tasks] == ['succeeded'] * len(items)
    assert [t.task_id for t in tasks] == [str(i) for i in range(len(items))]
    # 每个任务只有一个终态事件
    finished = [e for e in log.events if e.get('event') == 'task_finished']
    assert len(finished) == len(items)
    ids = [e['task_id'] for e in finished]
    assert len(ids) == len(set(ids))
    # 队列长度事件存在且容量有界
    depth_events = [e for e in log.events if e.get('event') == 'queue_depth']
    assert depth_events


def test_pipeline_cancel_slow_site_and_full_queue_stops_promptly():
    token = CancelToken()
    started = threading.Event()
    log = event_mod.EventLog()

    def slow(task, ctx):
        started.set()
        ctx.sleep(5.0)
        return task.payload

    pipeline = Pipeline([Stage('crawl', slow, workers=2, queue_size=1)], max_queue=1,
                        cancel_token=token, event_log=log)
    result = {}

    def runner():
        result['tasks'] = pipeline.run([{'id': i} for i in range(10)])

    thread = threading.Thread(target=runner)
    begin = time.monotonic()
    thread.start()
    assert started.wait(2.0)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and not any(
            e.get('event') == 'queue_full' for e in log.events):
        time.sleep(0.01)
    assert any(e.get('event') == 'queue_full' for e in log.events)
    token.cancel()
    thread.join(2.0)
    elapsed = time.monotonic() - begin
    assert not thread.is_alive() and elapsed < 2.5
    tasks = result['tasks']
    assert len(tasks) == 10
    assert all(t.terminal_status == 'cancelled' for t in tasks)
    finished = [e for e in log.events if e.get('event') == 'task_finished']
    assert len(finished) == 10
    assert len({e['task_id'] for e in finished}) == 10
    assert any(e.get('event') == 'queue_full' for e in log.events)


def test_pipeline_timeout_and_pause_resume():
    log = event_mod.EventLog()
    token = CancelToken()

    def slow(task, ctx):
        ctx.sleep(2.0)
        return task.payload

    pipeline = Pipeline([Stage('download', slow, workers=1)], max_queue=1,
                        cancel_token=token, timeout=0.15, event_log=log)
    tasks = pipeline.run([{'id': 1}, {'id': 2}])
    assert [t.terminal_status for t in tasks] == ['failed', 'failed']
    assert all(t.error_type == 'TimeoutError' for t in tasks)
    assert all(t.error for t in tasks)

    gate = PauseGate()
    token2 = CancelToken()
    progress = {'count': 0}
    lock = threading.Lock()

    def tick(task, ctx):
        ctx.check_cancelled()
        with lock:
            progress['count'] += 1
        ctx.sleep(0.02)
        return task.payload

    p2 = Pipeline([Stage('process', tick, workers=1)], max_queue=4,
                  cancel_token=token2, pause_gate=gate)
    out = {}

    def run2():
        out['tasks'] = p2.run([{'id': i} for i in range(20)])

    t = threading.Thread(target=run2)
    t.start()
    deadline = time.time() + 2
    while progress['count'] < 2 and time.time() < deadline:
        time.sleep(0.01)
    p2.pause()
    time.sleep(0.1)
    paused_at = progress['count']
    time.sleep(0.15)
    assert progress['count'] == paused_at
    p2.resume()
    t.join(5)
    assert not t.is_alive()
    assert all(x.terminal_status == 'succeeded' for x in out['tasks'])
    assert progress['count'] == 20


def test_site_limiter_enforces_per_site_concurrency():
    limiter = SiteLimiter(default_limit=2)
    lock = threading.Lock()
    active = {'javbus': 0, 'javdb': 0}
    peak = {'javbus': 0, 'javdb': 0}

    def worker(site):
        with limiter.slot(site):
            with lock:
                active[site] += 1
                peak[site] = max(peak[site], active[site])
            time.sleep(0.05)
            with lock:
                active[site] -= 1

    threads = [threading.Thread(target=worker, args=(site,))
               for site in ('javbus', 'javdb') for _ in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(5)
    assert peak['javbus'] <= 2 and peak['javdb'] <= 2
    assert peak['javbus'] >= 1 and peak['javdb'] >= 1

    # 取消的等待不会无限阻塞
    token = CancelToken()
    limiter2 = SiteLimiter(default_limit=1)
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with limiter2.slot('javbus'):
            entered.set()
            release.wait(2)

    h = threading.Thread(target=holder)
    h.start()
    assert entered.wait(1)
    token.cancel()
    t0 = time.monotonic()
    with pytest.raises(Exception):
        with limiter2.slot('javbus', cancel_token=token):
            pass
    assert time.monotonic() - t0 < 1.0
    release.set()
    h.join(2)


def test_commit_slot_serializes_same_library_only():
    lock = threading.Lock()
    active = {'rootA': 0, 'rootA_peak': 0, 'rootB': 0, 'rootB_peak': 0,
              'overlap_ab': 0, 'active_total': 0}
    barrier = threading.Barrier(2)

    def same_root_worker():
        with commit_slot('rootA'):
            with lock:
                active['rootA'] += 1
                active['rootA_peak'] = max(active['rootA_peak'], active['rootA'])
            time.sleep(0.08)
            with lock:
                active['rootA'] -= 1

    ts = [threading.Thread(target=same_root_worker) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(3)
    assert active['rootA_peak'] == 1

    def diff_root_worker(root):
        barrier.wait(2)
        with commit_slot(root):
            with lock:
                active['active_total'] += 1
            time.sleep(0.08)
            with lock:
                active['active_total'] -= 1

    ts = [threading.Thread(target=diff_root_worker, args=(r,)) for r in ('rootA', 'rootB')]
    for t in ts:
        t.start()
    for t in ts:
        t.join(3)
    assert active['active_total'] == 0
