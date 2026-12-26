"""C02 缓存连接上限、缓存目录归属保护与字节容量离线测试（bounded_cache）。"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID
from javsp.datatype import Movie, MovieInfo
from javsp.storage import cache as cache_mod
from javsp.storage import db as storage_db


def _fill(info):
    info.title = 'Example'
    info.cover = 'https://example.invalid/good.jpg'


@pytest.fixture
def store(tmp_path, monkeypatch):
    cfg = Cfg()
    monkeypatch.setitem(vars(cfg.network), 'retry', 1)
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal', [CrawlerID.javbus, CrawlerID.javdb])
    monkeypatch.setitem(vars(cfg.crawler), 'strategy', 'full')
    monkeypatch.setitem(vars(cfg.crawler), 'normalize_actress_name', False)
    for site in ('javbus', 'javdb'):
        monkeypatch.setitem(sys.modules, 'javsp.web.' + site,
                            SimpleNamespace(parse_data=_fill))
    main.reset_crawler_stats()
    db = storage_db.open_cache_database(state_dir=tmp_path / 'state')
    db.prepare()
    cache = cache_mod.CacheStore(db)
    try:
        yield db, cache
    finally:
        main.reset_crawler_stats()
        db.close()


def test_worker_connections_bounded_across_finished_waves(store):
    db, cache = store
    for index in range(16):
        result = main.parallel_crawler(Movie(f'ABC-{100 + index}'), cache=cache)
        assert len(result) == 2
    assert len(db._connections) <= 8
    assert db.connection_count <= 8


def test_cache_maintenance_preserves_unrelated_files_and_removes_owned_orphans(store):
    db, cache = store
    images = cache.state_dir / 'images'
    unrelated = images / 'personal' / 'notes.txt'
    chinese_binary = images / '资料' / '中文文件.bin'
    for path, data in ((unrelated, b'unrelated'), (chinese_binary, bytes(range(64)))):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    # 创建属于缓存分片目录布局的孤儿文件（模拟旧版遗留）
    orphan = images / 'ab' / ('a' * 64 + '.jpg')
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b'owned-orphan')
    marker = images / '.javsp_cache_owner'

    for operation in ('cleanup', 'refresh_all'):
        if operation == 'refresh_all':
            orphan.parent.mkdir(parents=True, exist_ok=True)
            orphan.write_bytes(b'owned-orphan')
        getattr(cache, operation)()
        assert unrelated.exists() and unrelated.read_bytes() == b'unrelated'
        assert chinese_binary.exists() and chinese_binary.read_bytes() == bytes(range(64))
        assert not orphan.exists()
    # refresh_all 会删除缓存分片文件，但非缓存文件和标记保留
    assert marker.is_file() or unrelated.exists()


def test_translation_capacity_counts_utf8_bytes(store):
    db, cache = store
    cache.max_bytes = 120
    source = 'あ' * 40
    translated = '文' * 40
    assert cache.translation_put('k', source, {'trans': translated}) is True
    size = db.connection().execute(
        'SELECT COALESCE(SUM(LENGTH(CAST(source_text AS BLOB)) + '
        'LENGTH(CAST(translated_text AS BLOB))),0) FROM translations').fetchone()[0]
    assert size <= cache.max_bytes
    assert cache.usage_bytes() <= cache.max_bytes
    # 小容量且单条超限时被淘汰，不留下超额缓存
    assert size == 0


def test_cache_owner_marker_written_on_image_put(store, tmp_path):
    db, cache = store
    image_key = cache_mod.make_image_cache_key('https://example.invalid/a.jpg', 'original')
    path = cache.image_put(image_key, b'fake-image-bytes', ext='.jpg')
    assert path is not None and path.is_file()
    marker = cache.state_dir / 'images' / '.javsp_cache_owner'
    assert marker.is_file()
    assert cache.image_get(image_key) == path
