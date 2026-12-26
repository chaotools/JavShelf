"""A06 极速 / 均衡 / 精细抓取策略离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_crawl_strategy.py
只使用模拟站点、临时目录和本地数据；不访问网络。
"""
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import requests
from pydantic_extra_types.pendulum_dt import Duration

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID
from javsp.crawler import strategy as strategy_mod
from javsp.datatype import Movie


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Cfg()
    monkeypatch.setitem(vars(cfg.crawler), 'strategy', 'full')
    monkeypatch.setitem(vars(cfg.network), 'retry', 1)
    monkeypatch.setitem(vars(cfg.network), 'timeout', Duration(seconds=5))
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal', [CrawlerID.javbus, CrawlerID.javdb])
    main.reset_crawler_stats()
    strategy_mod.reset_metrics()
    yield cfg
    main.reset_crawler_stats()
    strategy_mod.reset_metrics()


def _parse_fixture(monkeypatch, site, parser):
    monkeypatch.setitem(sys.modules, 'javsp.web.' + site, SimpleNamespace(parse_data=parser))


def _fill(info, title=None, cover=None, **fields):
    code = info.dvdid or info.cid
    info.title = title if title is not None else f'Title {code}'
    if cover is not None:
        info.cover = cover
    for key, value in fields.items():
        setattr(info, key, value)


def test_build_plan_modes_and_static_order():
    sites = ['javbus', 'javdb', 'javlib', 'jav321']
    full = strategy_mod.build_plan(sites, 'full')
    assert full.strategy == 'full'
    assert full.primary == tuple(sites)
    assert full.supplemental == ()
    fast = strategy_mod.build_plan(sites, 'fast')
    assert fast.primary == ('javbus',)
    assert fast.supplemental == ('javdb', 'javlib', 'jav321')
    balanced = strategy_mod.build_plan(sites, 'balanced')
    assert balanced.primary == ('javbus', 'javdb')
    assert balanced.supplemental == ('javlib', 'jav321')
    assert strategy_mod.build_plan(sites, 'fast', id_type='fc2').strategy == 'full'
    assert strategy_mod.build_plan(sites, 'fast', id_type='fc2').primary == tuple(sites)
    assert strategy_mod.normalize_strategy('bogus') == 'full'
    assert strategy_mod.build_plan([], 'fast').primary == ()


def test_metrics_need_samples_and_prefer_quality():
    metrics = strategy_mod.SiteMetrics()
    # 单次最快返回不能改变静态顺序
    metrics.record('javdb', 'success', elapsed_ms=1,
                   fields=['title', 'cover', 'plot', 'actress', 'score'])
    assert metrics.rank_sites(['javbus', 'javdb']) == ['javbus', 'javdb']

    for _ in range(3):
        metrics.record('javbus', 'success', elapsed_ms=10, fields=['title', 'cover'])
        metrics.record('javdb', 'success', elapsed_ms=300,
                       fields=['title', 'cover', 'plot', 'actress', 'score'])
    assert metrics.rank_sites(['javbus', 'javdb']) == ['javdb', 'javbus']

    failing = strategy_mod.SiteMetrics()
    for _ in range(3):
        failing.record('javbus', 'success', elapsed_ms=10, fields=['title', 'cover'])
        failing.record('javdb', 'network_error', elapsed_ms=10)
    assert failing.rank_sites(['javbus', 'javdb']) == ['javbus', 'javdb']

    # 样本不足时按静态字段能力表选择补抓站点
    assert strategy_mod.select_supplemental(['javdb', 'jav321'], {'plot'}) == ('jav321',)
    assert strategy_mod.select_supplemental(['javlib', 'javdb'], {'score'}) == ('javlib',)
    assert strategy_mod.select_supplemental(['javbus'], {'cover'}) == ('javbus',)
    # 样本充足的指标也参与覆盖排序
    metrics_plot = strategy_mod.SiteMetrics()
    for _ in range(3):
        metrics_plot.record('javdb', 'success', elapsed_ms=10, fields=['title', 'cover'])
        metrics_plot.record('jav321', 'success', elapsed_ms=20, fields=['title', 'cover', 'plot'])
    assert metrics_plot.order_supplemental(['javdb', 'jav321'], {'plot'}) == ('jav321',)


def test_full_strategy_keeps_all_sites_and_priority(sandbox, monkeypatch):
    calls = []

    def bus(info):
        calls.append('javbus')
        _fill(info, title='Bus', cover='https://x/bus.jpg')

    def db(info):
        calls.append('javdb')
        _fill(info, title='DB', cover='https://x/db.jpg')

    monkeypatch.setitem(vars(sandbox.crawler.selection), 'normal',
                        [CrawlerID.javbus, CrawlerID.javdb, CrawlerID.javlib])
    _parse_fixture(monkeypatch, 'javbus', bus)
    _parse_fixture(monkeypatch, 'javdb', db)
    _parse_fixture(monkeypatch, 'javlib', lambda info: calls.append('javlib'))
    result = main.parallel_crawler(Movie('ABC-123'))
    assert sorted(calls) == ['javbus', 'javdb', 'javlib']
    assert list(result.keys()) == ['javbus', 'javdb', 'javlib']
    assert result['javbus'].title == 'Bus' and result['javdb'].title == 'DB'
    movie = Movie('ABC-123')
    assert main.info_summary(movie, result)
    assert movie.info.title == 'Bus'
    assert strategy_mod.global_metrics().sample_count('javbus') == 1


def test_fast_supplements_missing_cover_without_fetching_all(sandbox, monkeypatch):
    monkeypatch.setitem(vars(sandbox.crawler), 'strategy', 'fast')
    monkeypatch.setitem(vars(sandbox.crawler.selection), 'normal',
                        [CrawlerID.javbus, CrawlerID.javdb, CrawlerID.javlib])
    calls = []

    def bus(info):
        calls.append('javbus')
        time.sleep(0.08)
        _fill(info, title='Bus')  # 缺少必填 cover

    def db(info):
        calls.append('javdb')
        _fill(info, title='DB', cover='https://x/db.jpg')

    _parse_fixture(monkeypatch, 'javbus', bus)
    _parse_fixture(monkeypatch, 'javdb', db)
    _parse_fixture(monkeypatch, 'javlib', lambda info: calls.append('javlib'))

    result = main.parallel_crawler(Movie('ABC-123'))
    assert sorted(calls) == ['javbus', 'javdb']
    assert 'javlib' not in calls
    assert list(result.keys()) == ['javbus', 'javdb']
    movie = Movie('ABC-123')
    assert main.info_summary(movie, result)
    assert movie.info.title == 'Bus'
    assert movie.info.cover == 'https://x/db.jpg'


def test_fast_falls_back_when_primary_fails(sandbox, monkeypatch):
    monkeypatch.setitem(vars(sandbox.crawler), 'strategy', 'fast')
    monkeypatch.setitem(vars(sandbox.crawler.selection), 'normal',
                        [CrawlerID.javbus, CrawlerID.javdb, CrawlerID.javlib])
    calls = []

    def bus(info):
        calls.append('javbus')
        raise requests.ConnectionError('primary down')

    def db(info):
        calls.append('javdb')
        _fill(info, title='DB', cover='https://x/db.jpg')

    _parse_fixture(monkeypatch, 'javbus', bus)
    _parse_fixture(monkeypatch, 'javdb', db)
    _parse_fixture(monkeypatch, 'javlib', lambda info: calls.append('javlib'))

    result = main.parallel_crawler(Movie('ABC-123'))
    assert sorted(calls) == ['javbus', 'javdb']
    assert list(result.keys()) == ['javdb']
    movie = Movie('ABC-123')
    assert main.info_summary(movie, result)
    assert movie.info.title == 'DB'


def test_balanced_fills_missing_fields_without_all_sites(sandbox, monkeypatch):
    monkeypatch.setitem(vars(sandbox.crawler), 'strategy', 'balanced')
    monkeypatch.setitem(vars(sandbox.crawler.selection), 'normal',
                        [CrawlerID.javbus, CrawlerID.javdb, CrawlerID.javlib, CrawlerID.jav321])
    calls = []

    def bus(info):
        calls.append('javbus')
        _fill(info, title='Bus', cover='https://x/bus.jpg', actress=['A'], genre=['G'])

    def db(info):
        calls.append('javdb')
        _fill(info, title='DB', cover='https://x/db.jpg', actress=['B'],
              genre=['G'], score='8.0')

    def lib(info):
        calls.append('javlib')
        _fill(info, title='Lib', cover='https://x/lib.jpg', score='7.0')

    def j321(info):
        calls.append('jav321')
        _fill(info, title='J321', cover='https://x/j321.jpg', actress=['C'],
              plot='J321 plot', score='8.5')

    _parse_fixture(monkeypatch, 'javbus', bus)
    _parse_fixture(monkeypatch, 'javdb', db)
    _parse_fixture(monkeypatch, 'javlib', lib)
    _parse_fixture(monkeypatch, 'jav321', j321)

    result = main.parallel_crawler(Movie('ABC-123'))
    assert sorted(calls) == ['jav321', 'javbus', 'javdb']
    assert 'javlib' not in calls
    assert list(result.keys()) == ['javbus', 'javdb', 'jav321']
    movie = Movie('ABC-123')
    assert main.info_summary(movie, result)
    assert movie.info.title == 'Bus'
    assert movie.info.plot == 'J321 plot'
    assert movie.info.score == '8.0'
    assert movie.info.cover == 'https://x/bus.jpg'


def test_balanced_stops_when_target_fields_complete(sandbox, monkeypatch):
    monkeypatch.setitem(vars(sandbox.crawler), 'strategy', 'balanced')
    monkeypatch.setitem(vars(sandbox.crawler.selection), 'normal',
                        [CrawlerID.javbus, CrawlerID.javdb, CrawlerID.javlib])
    calls = []
    for site in ('javbus', 'javdb'):
        def parser(info, _site=site):
            calls.append(_site)
            _fill(info, title=_site, cover=f'https://x/{_site}.jpg',
                  actress=['A'], plot='Plot', score='8.0')
        _parse_fixture(monkeypatch, site, parser)
    _parse_fixture(monkeypatch, 'javlib', lambda info: calls.append('javlib'))

    result = main.parallel_crawler(Movie('ABC-123'))
    assert sorted(calls) == ['javbus', 'javdb']
    assert list(result.keys()) == ['javbus', 'javdb']


def test_slow_site_does_not_reset_total_timeout(sandbox, monkeypatch):
    monkeypatch.setitem(vars(sandbox.crawler), 'strategy', 'fast')
    monkeypatch.setitem(vars(sandbox.network), 'retry', 1)
    monkeypatch.setitem(vars(sandbox.network), 'timeout', Duration(seconds=0.25))
    monkeypatch.setitem(vars(sandbox.crawler.selection), 'normal',
                        [CrawlerID.javbus, CrawlerID.javdb])
    calls = []
    started = threading.Event()
    release = threading.Event()

    def slow(info):
        calls.append('javbus')
        started.set()
        release.wait(3.0)

    def fast(info):
        calls.append('javdb')
        _fill(info, title='DB', cover='https://x/db.jpg')

    _parse_fixture(monkeypatch, 'javbus', slow)
    _parse_fixture(monkeypatch, 'javdb', fast)
    begin = time.monotonic()
    try:
        result = main.parallel_crawler(Movie('ABC-123'))
        elapsed = time.monotonic() - begin
        assert started.is_set()
        assert 'javdb' not in calls
        assert result == {}
        assert elapsed < 0.8
    finally:
        release.set()
        time.sleep(0.05)


@pytest.mark.parametrize('strategy', ['full', 'balanced'])
def test_out_of_order_returns_keep_fixed_priority(sandbox, monkeypatch, strategy):
    monkeypatch.setitem(vars(sandbox.crawler), 'strategy', strategy)
    monkeypatch.setitem(vars(sandbox.crawler.selection), 'normal',
                        [CrawlerID.javbus, CrawlerID.javdb, CrawlerID.javlib])

    def bus(info):
        time.sleep(0.1)
        _fill(info, title='Bus', cover='https://x/bus.jpg',
              actress=['A'], plot='Plot', score='8.0')

    def db(info):
        _fill(info, title='DB', cover='https://x/db.jpg',
              actress=['B'], plot='Plot', score='7.0')

    def lib(info):
        _fill(info, title='Lib', cover='https://x/lib.jpg',
              actress=['C'], plot='Plot', score='6.0')

    _parse_fixture(monkeypatch, 'javbus', bus)
    _parse_fixture(monkeypatch, 'javdb', db)
    _parse_fixture(monkeypatch, 'javlib', lib)
    result = main.parallel_crawler(Movie('ABC-123'))
    expected = ['javbus', 'javdb', 'javlib'] if strategy == 'full' else ['javbus', 'javdb']
    assert list(result.keys()) == expected
    movie = Movie('ABC-123')
    assert main.info_summary(movie, result)
    assert movie.info.title == 'Bus'


def test_non_normal_id_defaults_to_full_plan(sandbox, monkeypatch):
    monkeypatch.setitem(vars(sandbox.crawler), 'strategy', 'fast')
    monkeypatch.setitem(vars(sandbox.crawler.selection), 'fc2',
                        [CrawlerID.avsox, CrawlerID.javdb])
    calls = []
    for site in ('avsox', 'javdb'):
        def parser(info, _site=site):
            calls.append(_site)
            _fill(info, title=_site, cover=f'https://x/{_site}.jpg')
        _parse_fixture(monkeypatch, site, parser)
    movie = Movie('FC2-123')
    movie.data_src = 'fc2'
    result = main.parallel_crawler(movie)
    assert sorted(calls) == ['avsox', 'javdb']
    assert list(result.keys()) == ['avsox', 'javdb']


def test_unselected_site_is_never_scheduled(sandbox, monkeypatch):
    monkeypatch.setitem(vars(sandbox.crawler), 'strategy', 'balanced')
    monkeypatch.setitem(vars(sandbox.crawler.selection), 'normal', [CrawlerID.javbus])
    calls = []
    _parse_fixture(monkeypatch, 'javbus',
                   lambda info: (calls.append('javbus'),
                                 _fill(info, title='Bus', cover='https://x/bus.jpg')))
    _parse_fixture(monkeypatch, 'javdb', lambda info: calls.append('javdb'))
    _parse_fixture(monkeypatch, 'javlib', lambda info: calls.append('javlib'))
    result = main.parallel_crawler(Movie('ABC-123'))
    assert calls == ['javbus']
    assert list(result.keys()) == ['javbus']
