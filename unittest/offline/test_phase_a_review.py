"""JavSP 阶段 A 补充回归。仓库根目录执行 python -m pytest -q unittest/offline/test_phase_a_review.py -ra
使用默认配置、临时文件、真实 SQLite 和模拟站点。不会请求外部网站或启动模型。
"""
import importlib
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID, MovieInfoField, UseJavDBCover
from javsp.core.events import EventLog
from javsp.crawler.strategy import SiteMetrics
from javsp.datatype import Movie
from javsp.services import translation as ts
from javsp.storage.cache import CacheStore, site_result_scope
from javsp.storage.db import open_cache_database

tr = importlib.import_module("javsp.web.translate")


@pytest.fixture
def store(tmp_path):
    db = open_cache_database(state_dir=tmp_path / "state").prepare()
    try:
        yield CacheStore(db)
    finally:
        db.close()


def change(mp, obj, **fields):
    for key, value in fields.items():
        mp.setitem(vars(obj), key, value)


@pytest.fixture(autouse=True)
def clean_run(monkeypatch):
    cfg = Cfg()
    main.reset_crawler_stats()
    main.crawl_strategy.reset_metrics()
    change(monkeypatch, cfg.network, retry=1)
    change(monkeypatch, cfg.crawler, normalize_actress_name=False)
    monkeypatch.delenv("JAVSP_FORCE_TRANSLATE", raising=False)
    yield
    main.reset_crawler_stats()
    main.crawl_strategy.reset_metrics()


def install(mp, strategy, **parsers):
    cfg = Cfg().crawler
    change(mp, cfg, strategy=strategy)
    change(mp, cfg.selection, normal=[CrawlerID(k) for k in parsers])
    for key, parser in parsers.items():
        mp.setitem(sys.modules, "javsp.web." + key, SimpleNamespace(parse_data=parser))


def valid(info):
    info.title = "Example"
    info.cover = "https://example.invalid/good.jpg"


def test_connections_bounded_across_finished_waves(monkeypatch, store):
    install(monkeypatch, "full", javbus=valid, javdb=valid)
    for i in range(16):
        result = main.parallel_crawler(Movie(f"ABC-{100+i}"), cache=store)
        assert len(result) == 2
    # 允许少量常驻连接，防止按已完成线程数线性增长。换用连接池时同步更新此观测点。
    assert len(store.db._connections) <= 8


@pytest.mark.parametrize("operation", ["cleanup", "refresh_all"])
def test_cache_maintenance_preserves_unrelated_files(store, operation):
    other = store.state_dir / "images" / "personal" / "notes.txt"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"unrelated")
    getattr(store, operation)()
    assert other.exists() and other.read_bytes() == b"unrelated"


def test_utf8_translation_capacity(store):
    store.max_bytes = 120
    store.translation_put("k", "あ" * 40, {"trans": "文" * 40})
    size = store.db.connection().execute(
        "SELECT COALESCE(SUM(LENGTH(CAST(source_text AS BLOB)) + "
        "LENGTH(CAST(translated_text AS BLOB))),0) FROM translations"
    ).fetchone()[0]
    assert size <= store.max_bytes


def test_fc2_mirrors_do_not_share_results(tmp_path, monkeypatch):
    cfg = Cfg()
    scopes = []
    for name in ["mirror1", "mirror2"]:
        folder = tmp_path / name
        folder.mkdir()
        change(monkeypatch, cfg.crawler, fc2fan_local_path=folder)
        scopes.append(site_result_scope("fc2fan", cfg))
    assert scopes[0] != scopes[1]


def test_transient_cache_hit_does_not_trip_site_breaker(monkeypatch, store):
    calls = []
    def parse(info):
        calls.append(info.dvdid)
        if info.dvdid == "ABC-123":
            raise requests.ReadTimeout("temporary")
        valid(info)
    install(monkeypatch, "full", javbus=parse)
    for _ in range(3):
        assert not main.parallel_crawler(Movie("ABC-123"), cache=store)
    assert calls == ["ABC-123"]
    result = main.parallel_crawler(Movie("ABC-456"), cache=store)
    assert "javbus" in result and calls[-1] == "ABC-456"


def test_failed_refresh_keeps_unexpired_good_result(monkeypatch, store):
    install(monkeypatch, "full", javbus=valid)
    assert main.parallel_crawler(Movie("ABC-123"), cache=store)
    def offline(info):
        raise requests.ReadTimeout("temporary")
    install(monkeypatch, "full", javbus=offline)
    store.force_refresh = True
    main.parallel_crawler(Movie("ABC-123"), cache=store)
    store.force_refresh = False
    result = main.parallel_crawler(Movie("ABC-123"), cache=store)
    assert "javbus" in result and result["javbus"].title == "Example"


def test_stale_worker_cannot_overwrite_fresh_cache(monkeypatch, store):
    from datetime import timedelta
    first, release = threading.Event(), threading.Event()
    workers = []
    def parse(info):
        valid(info)
        if not first.is_set():
            workers.append(threading.current_thread())
            first.set()
            assert release.wait(6)
            info.title = "obsolete"
        else:
            info.title = "fresh"
    install(monkeypatch, "full", javbus=parse)
    change(monkeypatch, Cfg().network, timeout=timedelta(seconds=0.25))
    try:
        assert not main.parallel_crawler(Movie("ABC-123"), cache=store)
        assert first.is_set()
        change(monkeypatch, Cfg().network, timeout=timedelta(seconds=4))
        assert main.parallel_crawler(Movie("ABC-123"), cache=store)["javbus"].title == "fresh"
    finally:
        release.set()
        if workers:
            workers[0].join(3)
    assert main.parallel_crawler(Movie("ABC-123"), cache=store)["javbus"].title == "fresh"


@pytest.mark.parametrize("strategy", ["full", "fast", "balanced"])
def test_required_director_can_use_javbus(strategy, monkeypatch):
    def with_director(info):
        valid(info)
        info.director = "Director"
    install(monkeypatch, strategy, airav=valid, avsox=valid, javbus=with_director)
    change(monkeypatch, Cfg().crawler, required_keys=[
        MovieInfoField.title, MovieInfoField.cover, MovieInfoField.director])
    movie = Movie("ABC-123")
    result = main.parallel_crawler(movie, strategy_metrics=SiteMetrics())
    assert main.info_summary(movie, result)
    assert movie.info.director == "Director"


@pytest.mark.parametrize("strategy", ["full", "fast", "balanced"])
def test_retry_other_site_when_cover_unusable(monkeypatch, tmp_path, strategy):
    def bad(info):
        valid(info)
        info.cover = "https://example.invalid/gone.jpg"
        info.plot, info.score, info.actress = "plot", "8.00", ["Actor"]
    def download(url, path):
        if url.endswith("gone.jpg"):
            raise requests.HTTPError("expired image")
        Image.new("RGB", (120, 80), "white").save(path, format="JPEG")
        return {"elapsed": 1, "rate": 1}
    install(monkeypatch, strategy, airav=bad, avsox=bad, javbus=valid)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "download", download)
    monkeypatch.setattr(main.time, "sleep", lambda _: None)
    change(monkeypatch, Cfg().translator, engine=None)
    movie = Movie("ABC-123")
    src = tmp_path / "ABC-123.mp4"
    src.write_bytes(b"video")
    movie.files = [str(src)]
    processed = main.RunNormalMode([movie], events=EventLog())
    assert processed and main.valid_pic(processed[0].poster_file)


def test_disabled_cover_does_not_end_fast_search(monkeypatch):
    install(monkeypatch, "fast", javdb=valid, javbus=lambda i: setattr(i, "cover", "allowed.jpg"))
    change(monkeypatch, Cfg().crawler, use_javdb_cover=UseJavDBCover.no)
    movie = Movie("ABC-123")
    result = main.parallel_crawler(movie)
    assert main.info_summary(movie, result)
    assert "allowed.jpg" in movie.info.covers


@pytest.mark.parametrize("limit", [1, 3])
def test_sakura_limit_is_used_by_real_translation_entry(monkeypatch, limit):
    cfg = Cfg()
    change(monkeypatch, cfg.translation_runtime, max_inflight=limit)
    engine = SimpleNamespace(name="sakura", model="test", url="http://127.0.0.1")
    lock, gate, release = threading.Lock(), threading.Barrier(3), threading.Event()
    peak = active = 0
    def fake_sakura(text, *args, **kwargs):
        nonlocal peak, active
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 3:
                release.set()
        release.wait(0.4)
        with lock:
            active -= 1
        return "译文"
    monkeypatch.setattr(tr, "sakura_translate", fake_sakura)
    def translate(i):
        gate.wait(4)
        return tr.translate(f"テスト{i}", engine)["trans"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(translate, range(3))) == ["译文"] * 3
    assert 1 <= peak <= limit


def test_glossary_term_missing_in_translation_is_flagged(monkeypatch):
    monkeypatch.setattr(ts, "load_glossary", lambda: {"山田": "固定译名"})
    result = ts.translate_cached("山田です", SimpleNamespace(name="sakura"),
                                 dispatch=lambda text: {"trans": "你好"})
    assert "固定译名" in result.get("trans", "") or result.get("quality_flag") == "needs_review" or "error" in result


def test_translation_review_is_visible_beyond_logger(tmp_path, monkeypatch):
    install(monkeypatch, "full", javbus=lambda i: (
        valid(i), setattr(i, "title", "テストのタイトル")))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.time, "sleep", lambda _: None)
    monkeypatch.setattr(tr, "sakura_translate", lambda *a, **k: "重复。" * 5)
    change(monkeypatch, Cfg().translator, engine=SimpleNamespace(
        name="sakura", model="test", url="http://127.0.0.1"))
    def download(url, path):
        Image.new("RGB", (120, 80), "white").save(path, format="JPEG")
        return {"elapsed": 1, "rate": 1}
    monkeypatch.setattr(main, "download", download)
    movie = Movie("ABC-123")
    src = tmp_path / "ABC-123.mp4"
    src.write_bytes(b"video")
    movie.files = [str(src)]
    events = EventLog()
    assert main.RunNormalMode([movie], events=events)
    sidecar = Path(movie.nfo_file).with_suffix(".json").read_text(encoding="utf8")
    assert "needs_review" in sidecar or "needs_review" in str(events.events) or movie.info.title == "テストのタイトル"
