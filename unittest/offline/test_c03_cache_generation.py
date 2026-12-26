"""C03 缓存代际/迟到结果隔离、失败刷新与配置顺序离线测试（cache_generation）。"""
import sys
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
import requests

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID
from javsp.crawler.strategy import SiteMetrics
from javsp.datatype import Movie, MovieInfo
from javsp.storage import cache as cache_mod
from javsp.storage import db as storage_db


def _change(mp, obj, **fields):
    for key, value in fields.items():
        mp.setitem(vars(obj), key, value)


def _valid(info):
    info.title = 'Example'
    info.cover = 'https://example.invalid/good.jpg'


@pytest.fixture
def store(tmp_path, monkeypatch):
    cfg = Cfg()
    _change(monkeypatch, cfg.network, retry=1)
    _change(monkeypatch, cfg.crawler, normalize_actress_name=False)
    monkeypatch.delenv('JAVSP_FORCE_TRANSLATE', raising=False)
    main.reset_crawler_stats()
    db = storage_db.open_cache_database(state_dir=tmp_path / 'state')
    db.prepare()
    cache = cache_mod.CacheStore(db)
    try:
        yield db, cache
    finally:
        main.reset_crawler_stats()
        db.close()


def _install(mp, strategy, parsers, cfg):
    _change(mp, cfg.crawler, strategy=strategy)
    _change(mp, cfg.crawler.selection, normal=[CrawlerID(k) for k in parsers])
    for key, parser in parsers.items():
        mp.setitem(sys.modules, 'javsp.web.' + key, SimpleNamespace(parse_data=parser))


def test_fc2fan_mirror_paths_have_distinct_scopes(tmp_path, monkeypatch):
    cfg = Cfg()
    scopes = []
    for name in ('mirror1', 'mirror2'):
        folder = tmp_path / name
        folder.mkdir()
        _change(monkeypatch, cfg.crawler, fc2fan_local_path=folder)
        scopes.append(cache_mod.site_result_scope('fc2fan', cfg))
    assert scopes[0] != scopes[1]
    # 相同镜像路径作用域稳定
    _change(monkeypatch, cfg.crawler, fc2fan_local_path=tmp_path / 'mirror1')
    assert cache_mod.site_result_scope('fc2fan', cfg) == scopes[0]


def test_transient_cache_hit_does_not_trip_breaker(store, monkeypatch):
    db, cache = store
    cfg = Cfg()
    calls = []

    def parse(info):
        calls.append(info.dvdid)
        if info.dvdid == 'ABC-123':
            raise requests.ReadTimeout('temporary')
        _valid(info)

    _install(monkeypatch, 'full', {'javbus': parse}, cfg)
    for _ in range(3):
        assert not main.parallel_crawler(Movie('ABC-123'), cache=cache)
    assert calls == ['ABC-123']
    result = main.parallel_crawler(Movie('ABC-456'), cache=cache)
    assert 'javbus' in result and calls[-1] == 'ABC-456'


def test_failed_refresh_keeps_unexpired_good_result(store, monkeypatch):
    db, cache = store
    cfg = Cfg()
    _install(monkeypatch, 'full', {'javbus': _valid}, cfg)
    assert main.parallel_crawler(Movie('ABC-123'), cache=cache)

    def offline(info):
        raise requests.ReadTimeout('temporary')

    _install(monkeypatch, 'full', {'javbus': offline}, cfg)
    cache.force_refresh = True
    assert not main.parallel_crawler(Movie('ABC-123'), cache=cache)
    cache.force_refresh = False
    result = main.parallel_crawler(Movie('ABC-123'), cache=cache)
    assert 'javbus' in result and result['javbus'].title == 'Example'


def test_stale_worker_cannot_overwrite_fresh_cache(store, monkeypatch):
    db, cache = store
    cfg = Cfg()
    first, release = threading.Event(), threading.Event()
    workers = []

    def parse(info):
        _valid(info)
        if not first.is_set():
            workers.append(threading.current_thread())
            first.set()
            assert release.wait(6)
            info.title = 'obsolete'
        else:
            info.title = 'fresh'

    _install(monkeypatch, 'full', {'javbus': parse}, cfg)
    _change(monkeypatch, cfg.network, timeout=timedelta(seconds=0.25))
    try:
        assert not main.parallel_crawler(Movie('ABC-123'), cache=cache)
        assert first.is_set()
        _change(monkeypatch, cfg.network, timeout=timedelta(seconds=4))
        assert main.parallel_crawler(Movie('ABC-123'), cache=cache)['javbus'].title == 'fresh'
    finally:
        release.set()
        if workers:
            workers[0].join(3)
    assert main.parallel_crawler(Movie('ABC-123'), cache=cache)['javbus'].title == 'fresh'


def test_merge_order_follows_config_priority_even_after_scheduling_rank(monkeypatch):
    cfg = Cfg()
    _change(monkeypatch, cfg.crawler, strategy='balanced')
    _change(monkeypatch, cfg.crawler.selection, normal=[CrawlerID.javbus, CrawlerID.javdb])
    calls = []

    def bus(info):
        calls.append('javbus')
        info.title, info.cover = 'Bus', 'https://x/bus.jpg'
        info.actress, info.plot, info.score = ['A'], 'Plot', '8.0'

    def db(info):
        calls.append('javdb')
        info.title, info.cover = 'DB', 'https://x/db.jpg'
        info.actress, info.plot, info.score = ['B'], 'Plot', '9.0'

    _install(monkeypatch, 'balanced', {'javbus': bus, 'javdb': db}, cfg)
    metrics = SiteMetrics()
    for _ in range(4):
        metrics.record('javbus', 'success', elapsed_ms=200, fields=['title', 'cover'])
        metrics.record('javdb', 'success', elapsed_ms=5,
                       fields=['title', 'cover', 'plot', 'actress', 'score'])
    assert metrics.rank_sites(['javbus', 'javdb']) == ['javdb', 'javbus']
    result = main.parallel_crawler(Movie('ABC-123'), strategy_metrics=metrics)
    assert list(result.keys()) == ['javbus', 'javdb']
    movie = Movie('ABC-123')
    assert main.info_summary(movie, result)
    assert movie.info.title == 'Bus' and movie.info.score == '8.0'
