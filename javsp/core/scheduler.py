"""有界并发调度、站点请求配额与每库提交锁（C05）。

只提供通用的并发原语，不依赖具体抓取/整理实现；流水线（pipeline.py）与
抓取器/提交区共享这些限制，避免全局无界线程或同库并发提交。
"""
from __future__ import annotations

import contextlib
import threading
import time

from javsp.core.transaction import CancelToken, TaskCancelled


class SiteLimiter:
    """按站点限制同时进行的请求数量；limit<=0 表示不限制。"""

    def __init__(self, default_limit: int = 0):
        self.default_limit = max(0, int(default_limit or 0))
        self._lock = threading.Lock()
        self._semaphores = {}
        self._limits = {}

    def configure(self, site_limits=None, default_limit=None):
        with self._lock:
            if default_limit is not None:
                self.default_limit = max(0, int(default_limit or 0))
            for site, limit in (site_limits or {}).items():
                self._limits[str(site)] = max(0, int(limit or 0))
                self._semaphores.pop(str(site), None)

    def _semaphore_for(self, site):
        site = str(site)
        limit = self._limits.get(site, self.default_limit)
        if limit <= 0:
            return None, 0
        with self._lock:
            sem = self._semaphores.get(site)
            if sem is None:
                sem = threading.BoundedSemaphore(limit)
                self._semaphores[site] = sem
            return sem, limit

    @contextlib.contextmanager
    def slot(self, site, cancel_token: CancelToken | None = None):
        sem, _limit = self._semaphore_for(site)
        if sem is None:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            yield
            return
        acquired = False
        while not acquired:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            acquired = sem.acquire(timeout=0.05)
        try:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            yield
        finally:
            sem.release()


_library_commit_locks = {}
_library_commit_guard = threading.Lock()


def library_commit_lock(root):
    """返回每个库根目录唯一的提交锁，保证同一库提交区串行。"""
    key = str(root or '').replace('/', '\\').lower() if False else str(root or '').casefold()
    with _library_commit_guard:
        lock = _library_commit_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _library_commit_locks[key] = lock
        return lock


@contextlib.contextmanager
def commit_slot(root, cancel_token: CancelToken | None = None):
    """进入每库唯一提交区；取消时在等待期间直接退出，不产生半提交。"""
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    lock = library_commit_lock(root)
    acquired = lock.acquire(timeout=0)
    while not acquired:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        acquired = lock.acquire(timeout=0.05)
    try:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        yield
    finally:
        lock.release()


_default_site_limiter = SiteLimiter()


def site_limiter() -> SiteLimiter:
    return _default_site_limiter


def configure_from_config(cfg, limiter: SiteLimiter | None = None):
    """从配置读取每站并发上限（other.max_site_concurrency，缺省 0 不限制）。"""
    limit = 0
    try:
        limit = int(getattr(cfg.other, 'max_site_concurrency', 0) or 0)
    except Exception:
        limit = 0
    target = limiter or _default_site_limiter
    target.configure(default_limit=limit)
    return target


class EventThrottle:
    """按最小间隔合并队列长度事件，避免高频事件淹没日志。"""

    def __init__(self, min_interval=0.0):
        self.min_interval = max(0.0, float(min_interval or 0.0))
        self._last = 0.0
        self._lock = threading.Lock()

    def ready(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if now - self._last < self.min_interval:
                return False
            self._last = now
            return True
