"""C07 字段择优、编号冲突拦截、封面回退与字段决策证据离线测试（matcher_fallback）。"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID, MovieInfoField, UseJavDBCover
from javsp.core import matcher as matcher_mod
from javsp.datatype import Movie, MovieInfo
from javsp.storage import db as storage_db


def _change(mp, obj, **fields):
    for key, value in fields.items():
        mp.setitem(vars(obj), key, value)


def _valid(info):
    info.title = 'Example'
    info.cover = 'https://example.invalid/good.jpg'


@pytest.fixture(autouse=True)
def clean_run(monkeypatch):
    cfg = Cfg()
    main.reset_crawler_stats()
    main.crawl_strategy.reset_metrics()
    _change(monkeypatch, cfg.network, retry=1)
    _change(monkeypatch, cfg.crawler, normalize_actress_name=False,
            required_keys=[MovieInfoField.title, MovieInfoField.cover])
    _change(monkeypatch, cfg.crawler, use_javdb_cover=UseJavDBCover.fallback)
    monkeypatch.delenv('JAVSP_FORCE_TRANSLATE', raising=False)
    yield
    main.reset_crawler_stats()
    main.crawl_strategy.reset_metrics()


def _install(mp, strategy, **parsers):
    cfg = Cfg()
    _change(mp, cfg.crawler, strategy=strategy)
    _change(mp, cfg.crawler.selection, normal=[CrawlerID(k) for k in parsers])
    for key, parser in parsers.items():
        mp.setitem(sys.modules, 'javsp.web.' + key, SimpleNamespace(parse_data=parser))


@pytest.mark.parametrize('strategy', ['full', 'fast', 'balanced'])
def test_required_director_falls_back_to_other_site(strategy, monkeypatch, tmp_path):
    def with_director(info):
        _valid(info)
        info.director = 'Director'

    _install(monkeypatch, strategy, airav=_valid, avsox=_valid, javbus=with_director)
    cfg = Cfg()
    _change(monkeypatch, cfg.crawler, required_keys=[
        MovieInfoField.title, MovieInfoField.cover, MovieInfoField.director])
    movie = Movie('ABC-123')
    result = main.parallel_crawler(movie)
    assert main.info_summary(movie, result)
    assert movie.info.director == 'Director'
    decisions = {d['field']: d for d in movie.field_decisions}
    assert decisions['director']['chosen_source'] == 'javbus'
    assert decisions['director']['rule_version'] == matcher_mod.MATCHER_RULE_VERSION
    assert decisions['director']['candidates']
    reasons = decisions['director']['reasons']
    assert reasons


def test_disabled_javdb_cover_does_not_end_fast_search(monkeypatch):
    _install(monkeypatch, 'fast', javdb=_valid,
             javbus=lambda info: setattr(info, 'cover', 'allowed.jpg'))
    cfg = Cfg()
    _change(monkeypatch, cfg.crawler, use_javdb_cover=UseJavDBCover.no)
    movie = Movie('ABC-123')
    result = main.parallel_crawler(movie)
    assert main.info_summary(movie, result)
    assert 'allowed.jpg' in movie.info.covers
    assert movie.info.cover == 'allowed.jpg'


@pytest.mark.parametrize('strategy', ['full', 'fast', 'balanced'])
def test_retry_other_site_when_cover_unusable(monkeypatch, tmp_path, strategy):
    def bad(info):
        _valid(info)
        info.cover = 'https://example.invalid/gone.jpg'
        info.plot, info.score, info.actress = 'plot', '8.00', ['Actor']

    def download(url, path):
        if url.endswith('gone.jpg'):
            raise requests.HTTPError('expired image')
        Image.new('RGB', (120, 80), 'white').save(path, format='JPEG')
        return {'elapsed': 1, 'rate': 1}

    _install(monkeypatch, strategy, airav=bad, avsox=bad, javbus=_valid)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, 'download', download)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    cfg = Cfg()
    _change(monkeypatch, cfg.translator, engine=None)
    movie = Movie('ABC-123')
    src = tmp_path / 'ABC-123.mp4'
    src.write_bytes(b'video')
    movie.files = [str(src)]
    processed = main.RunNormalMode([movie])
    assert processed and main.valid_pic(processed[0].poster_file)
    assert any(d['field'] == 'cover' for d in getattr(processed[0], 'field_decisions', []))


def test_wrong_id_result_is_intercepted_and_never_auto_moved(monkeypatch, tmp_path):
    def wrong(info):
        info.dvdid = 'XYZ-999'
        _valid(info)

    def good(info):
        info.title, info.cover = 'Good', 'https://example.invalid/good.jpg'

    _install(monkeypatch, 'full', javbus=wrong, javdb=good)
    movie = Movie('ABC-123')
    result = main.parallel_crawler(movie)
    assert 'javbus' not in result
    assert 'javdb' in result
    assert main.info_summary(movie, result)
    assert movie.info.dvdid == 'ABC-123'

    # 唯一站点返回错号：整理失败且不移动任何文件
    _install(monkeypatch, 'full', javbus=wrong)
    monkeypatch.chdir(tmp_path)
    src_dir = tmp_path / '输入' / 'ABC-123'
    src_dir.mkdir(parents=True)
    src = src_dir / 'ABC-123.mp4'
    src.write_bytes(b'video')
    movie2 = Movie('ABC-123')
    movie2.files = [str(src)]
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    cfg = Cfg()
    _change(monkeypatch, cfg.translator, engine=None)
    processed = main.RunNormalMode([movie2])
    assert processed == []
    assert src.exists()


def test_field_decisions_persist_candidates_reasons_and_rule_version(tmp_path):
    db = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    try:
        movie = Movie('ABC-123')
        info_a = MovieInfo(movie)
        info_a.title, info_a.cover, info_a.actress = 'Bus', 'https://x/bus.jpg', ['A']
        info_b = MovieInfo(movie)
        info_b.title, info_b.cover, info_b.plot = 'DB', 'https://x/db.jpg', 'Plot'
        all_info = {'javbus': info_a, 'javdb': info_b}
        assert main.info_summary(movie, all_info)
        decisions = matcher_mod.build_field_decisions(movie, all_info, movie.info, cfg=Cfg())
        field_map = {d['field']: d for d in decisions}
        assert field_map['title']['chosen_source'] == 'javbus'
        assert field_map['title']['value'] == 'Bus'
        assert {c['source'] for c in field_map['title']['candidates']} == {'javbus', 'javdb'}
        assert field_map['plot']['chosen_source'] == 'javdb'
        assert field_map['plot']['rule_version'] == matcher_mod.MATCHER_RULE_VERSION
        written = matcher_mod.persist_field_decisions(db, 'item-1', decisions)
        assert written == len(decisions)
        saved = {d['field']: d for d in matcher_mod.list_field_decisions(db, 'item-1')}
        assert saved['title']['chosen_source'] == 'javbus'
        assert saved['title']['rule_version'] == matcher_mod.MATCHER_RULE_VERSION
        assert saved['title']['candidates']
        assert saved['title']['reasons']
        # 再次写入更新同一字段记录，不重复堆积
        matcher_mod.persist_field_decisions(db, 'item-1', decisions)
        assert len(matcher_mod.list_field_decisions(db, 'item-1')) == len(decisions)
    finally:
        db.close()
