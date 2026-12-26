"""A04 站点结果与图片缓存策略离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_cache_policy.py
只使用临时目录、合成视频、本地 JPEG 和模拟站点；不访问网络。
"""
import hashlib
import io
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID
from javsp.core import events as event_mod
from javsp.file import scan_movies
from javsp.storage import cache as cache_mod
from javsp.storage import db as storage_db
from javsp.web.exceptions import MovieNotFoundError


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Cfg()
    for owner, name, value in [
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'manual', False),
        (cfg.scanner, 'only_ids', []),
        (cfg.scanner, 'input_directory', tmp_path),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'hard_link', False),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.translator, 'engine', None),
        (cfg.other, 'workers', 1),
        (cfg.network, 'retry', 1),
        (cfg.storage, 'cache_enabled', False),
        (cfg.storage, 'cache_refresh', False),
        (cfg.storage, 'state_dir', None),
        (cfg.storage, 'cache_max_mib', 2048),
    ]:
        monkeypatch.setitem(vars(owner), name, value)
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal', [CrawlerID.javbus])
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    state = SimpleNamespace(
        root=tmp_path, parser_calls=[], download_calls=[], parse_hook=None,
        clock=[1_700_000_000.0])
    state.default_fill = lambda info: _default_fill(info)
    state.make_jpeg = _make_jpeg_factory(state)

    def parse_data(info):
        code = info.dvdid or info.cid
        state.parser_calls.append(code)
        if state.parse_hook is not None:
            state.parse_hook(info)
        else:
            state.default_fill(info)

    monkeypatch.setitem(sys.modules, 'javsp.web.javbus', SimpleNamespace(parse_data=parse_data))

    def fake_download(url, dest):
        state.download_calls.append(url)
        if 'bad' in url:
            data = b'not-an-image'
        else:
            data = state.make_jpeg(url)
        Path(dest).write_bytes(data)
        return {'total': len(data), 'elapsed': 0.0, 'rate': 0.0}

    monkeypatch.setattr(main, 'download', fake_download)
    monkeypatch.setenv('JAVSP_EVENTS_FILE', str(tmp_path / 'events.jsonl'))
    main.reset_crawler_stats()
    try:
        yield state
    finally:
        main.reset_crawler_stats()


def _default_fill(info):
    code = info.dvdid or info.cid
    info.title = f'Title {code}'
    info.actress = ['Actor']
    info.cover = f'https://bench.invalid/cover/{code}.jpg'
    info.genre = ['Drama']
    info.plot = f'Plot {code}'


def _make_jpeg_factory(state):
    cache = {}

    def make_jpeg(url):
        data = cache.get(url)
        if data is None:
            seed = int(hashlib.sha256(url.encode('utf-8')).hexdigest()[:6], 16)
            color = ((seed >> 16) & 0xFF, (seed >> 8) & 0xFF, seed & 0xFF)
            buf = io.BytesIO()
            Image.new('RGB', (64, 40), color).save(buf, format='JPEG')
            data = buf.getvalue()
            cache[url] = data
        return data
    return make_jpeg


def _make_store(state, path=None, max_bytes=None, force_refresh=False, clock=None):
    state_dir = path or (state.root / 'state')
    db = storage_db.open_cache_database(state_dir=state_dir)
    db.prepare()
    clk = clock if clock is not None else (lambda: state.clock[0])
    return db, cache_mod.CacheStore(db, max_bytes=max_bytes, force_refresh=force_refresh, clock=clk)


def _prepare_run(root, codes, label):
    run_dir = Path(root) / label
    for code in codes:
        folder = run_dir / '输入' / code
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f'{code}.mp4').write_bytes(f'{code}|bench\n'.encode('utf-8') * 8)
    return run_dir


def _run(run_dir, events=None):
    old = os.getcwd()
    os.chdir(run_dir)
    try:
        movies = scan_movies(str(run_dir))
        return main.RunNormalMode(movies, events=events)
    finally:
        os.chdir(old)


def _tree_hashes(root):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


@pytest.fixture
def active_store(sandbox):
    db, store = _make_store(sandbox)
    previous = cache_mod.activate_cache(store)
    try:
        yield db, store
    finally:
        cache_mod.deactivate_cache(previous)
        db.close()


def test_site_cache_key_policy():
    base = cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-123', 'v1', 'zh-CN', 'acct')
    assert base == cache_mod.make_site_cache_key('javbus', 'dvdid', ' abc-123 ', 'v1', 'zh-CN', 'acct')
    variants = [
        cache_mod.make_site_cache_key('javdb', 'dvdid', 'ABC-123', 'v1', 'zh-CN', 'acct'),
        cache_mod.make_site_cache_key('javbus', 'cid', 'ABC-123', 'v1', 'zh-CN', 'acct'),
        cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-124', 'v1', 'zh-CN', 'acct'),
        cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-123', 'v2', 'zh-CN', 'acct'),
        cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-123', 'v1', 'en', 'acct'),
        cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-123', 'v1', 'zh-CN', 'other'),
    ]
    assert all(key != base for key in variants)
    assert cache_mod.normalize_query_value('dvdid', ' abc-123 ') == 'ABC-123'
    assert cache_mod.normalize_query_value('cid', ' ABC00123 ') == 'abc00123'
    img = cache_mod.make_image_cache_key('https://x/cover.jpg', 'original', '')
    assert img == cache_mod.make_image_cache_key('https://x/cover.jpg', 'original', '')
    assert img != cache_mod.make_image_cache_key('https://x/cover.jpg', 'cropped', '')
    assert img != cache_mod.make_image_cache_key('https://x/cover.jpg', 'original', 'v2')
    assert cache_mod.site_parser_version(SimpleNamespace(PARSER_VERSION='9')) == '9'


def test_site_cache_roundtrip_copies_and_group_expiry(sandbox):
    db, store = _make_store(sandbox)
    try:
        clock = sandbox.clock
        t0 = clock[0]
        key = cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-101')
        fields = {'title': 'T', 'plot': 'P', 'score': '8.5', 'actress': ['A']}
        assert store.site_get(key) is None
        assert store.site_put(key, 'ok', fields) is True
        fields['title'] = 'mutated-after-put'
        first = store.site_get(key)
        assert first['kind'] == 'ok' and first['fields']['title'] == 'T'
        assert first['expires']['base'] == t0 + cache_mod.BASE_TTL_SECONDS
        assert first['expires']['plot'] == t0 + cache_mod.PLOT_TTL_SECONDS
        assert first['expires']['score'] == t0 + cache_mod.SCORE_TTL_SECONDS
        first['fields']['title'] = 'mutated-after-get'
        assert store.site_get(key)['fields']['title'] == 'T'

        clock[0] = t0 + cache_mod.SCORE_TTL_SECONDS + 1
        assert store.site_get(key) is None

        base_key = cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-102')
        clock[0] = t0
        assert store.site_put(base_key, 'ok', {'title': 'Only'})
        clock[0] = t0 + cache_mod.BASE_TTL_SECONDS - 1
        assert store.site_get(base_key)['kind'] == 'ok'
        clock[0] = t0 + cache_mod.BASE_TTL_SECONDS
        assert store.site_get(base_key) is None

        stats = store.stats()
        assert stats['site_write'] == 2
        assert stats['site_hit'] == 3
        assert stats['site_miss'] == 3
    finally:
        db.close()


def test_site_cache_not_found_and_transient_failure_ttl(sandbox):
    db, store = _make_store(sandbox)
    try:
        clock = sandbox.clock
        key_nf = cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-201')
        assert store.site_put(key_nf, 'not_found')
        assert store.site_get(key_nf)['kind'] == 'not_found'
        clock[0] += cache_mod.NOT_FOUND_TTL_SECONDS + 1
        assert store.site_get(key_nf) is None

        key_err = cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-202')
        assert store.site_put(key_err, 'error', status='network_error', error_type='ConnectionError')
        rec = store.site_get(key_err)
        assert rec['kind'] == 'error'
        assert rec['status'] == 'network_error' and rec['error_type'] == 'ConnectionError'
        clock[0] += cache_mod.TRANSIENT_TTL_SECONDS + 1
        assert store.site_get(key_err) is None
        stats = store.stats()
        assert stats['site_not_found_hit'] == 1
        assert stats['site_error_hit'] == 1
    finally:
        db.close()


def test_site_cache_corrupt_entry_is_treated_as_miss_and_removed(sandbox):
    db, store = _make_store(sandbox)
    try:
        key = cache_mod.make_site_cache_key('javbus', 'dvdid', 'ABC-301')
        assert store.site_put(key, 'ok', {'title': 'T'})
        with db.write() as writer:
            writer.execute('UPDATE site_cache SET value = ? WHERE cache_key = ?', ('{broken', key))
        assert store.site_get(key) is None
        count = db.connection().execute(
            'SELECT COUNT(*) FROM site_cache WHERE cache_key = ?', (key,)).fetchone()[0]
        assert count == 0
    finally:
        db.close()


def test_image_cache_verification_content_reuse_and_refresh(sandbox):
    db, store = _make_store(sandbox)
    try:
        key1 = cache_mod.make_image_cache_key('https://x/cover/a.jpg', 'original')
        key2 = cache_mod.make_image_cache_key('https://x/cover/b.jpg', 'original')
        data = b'fake-jpeg-bytes-A'
        path = store.image_put(key1, data, ext='.jpg')
        assert path is not None and path.is_file() and path.read_bytes() == data
        assert store.image_get(key1) == path

        # 相同内容不同来源复用同一内容文件
        assert store.image_put(key2, data, ext='.jpg') == path
        assert store.refresh_image(key1) is True
        assert store.image_get(key1) is None
        assert path.is_file()
        assert store.image_get(key2) == path

        # 文件损坏时读取校验失败并清理
        path.write_bytes(b'corrupted')
        assert store.image_get(key2) is None
        assert not path.exists()
        assert db.connection().execute('SELECT COUNT(*) FROM image_index').fetchone()[0] == 0

        assert store.image_put(key2, data, ext='.jpg') is not None
        assert store.image_get(key2) is not None
        stats = store.stats()
        assert stats['image_write'] == 3
        assert stats['image_hit'] == 3
        assert stats['image_miss'] == 2
    finally:
        db.close()


def test_cache_capacity_eviction_cleanup_and_config(sandbox):
    db, store = _make_store(sandbox, max_bytes=None)
    try:
        clock = sandbox.clock
        key1 = cache_mod.make_site_cache_key('javbus', 'dvdid', 'EV-1')
        key2 = cache_mod.make_site_cache_key('javbus', 'dvdid', 'EV-2')
        key3 = cache_mod.make_site_cache_key('javbus', 'dvdid', 'EV-3')
        store.site_put(key1, 'ok', {'title': 'A' * 120})
        store.site_put(key2, 'ok', {'title': 'B' * 120})
        usage = store.usage_bytes()
        store.max_bytes = usage
        clock[0] += 5
        assert store.site_get(key1)['kind'] == 'ok'  # 更新 key1 最近使用时间
        clock[0] += 5
        store.site_put(key3, 'ok', {'title': 'C' * 10})
        assert store.usage_bytes() <= store.max_bytes
        assert store.site_get(key2) is None
        assert store.site_get(key1)['kind'] == 'ok'
        assert store.site_get(key3)['kind'] == 'ok'
        assert store.stats()['evictions'] >= 1

        # 过期清理与孤儿文件清理
        clock[0] += 1
        nf_key = cache_mod.make_site_cache_key('javbus', 'dvdid', 'EV-4')
        store.site_put(nf_key, 'not_found')
        orphan = Path(store.state_dir) / 'images' / 'orphan.jpg'
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b'orphan')
        clock[0] += cache_mod.NOT_FOUND_TTL_SECONDS + 1
        counts = store.cleanup()
        assert counts['site'] >= 1 and counts['orphan_files'] >= 1
        assert not orphan.exists()
        assert store.stats()['cleanup_removed'] >= 2

        # 图片容量淘汰同时删除无引用文件
        db2, store2 = _make_store(
            sandbox, path=sandbox.root / 'state2', max_bytes=None)
        try:
            payload_a = b'a' * 256
            payload_b = b'b' * 256
            img_a = cache_mod.make_image_cache_key('https://x/a.jpg')
            img_b = cache_mod.make_image_cache_key('https://x/b.jpg')
            path_a = store2.image_put(img_a, payload_a, ext='.jpg')
            assert path_a is not None
            store2.max_bytes = len(payload_a)
            path_b = store2.image_put(img_b, payload_b, ext='.jpg')
            assert path_b is not None and path_a != path_b and not path_a.exists()
            assert store2.image_get(img_a) is None
            assert store2.image_get(img_b) == path_b
        finally:
            db2.close()

        config = SimpleNamespace(cache_max_mib=2, cache_refresh=True)
        made = cache_mod.create_cache_store(db, config)
        assert made.max_bytes == 2 * 1024 * 1024
        assert made.force_refresh is True
    finally:
        db.close()


def test_second_run_uses_site_and_image_cache(sandbox, active_store):
    db, store = active_store
    run1 = _prepare_run(sandbox.root, ['ABC-101', 'ABC-102'], 'run1')
    completed1 = _run(run1)
    assert len(completed1) == 2
    assert sorted(sandbox.parser_calls) == ['ABC-101', 'ABC-102']
    assert len(sandbox.download_calls) == 2
    tree1 = _tree_hashes(run1 / '#整理完成')

    run2 = _prepare_run(sandbox.root, ['ABC-101', 'ABC-102'], 'run2')
    completed2 = _run(run2)
    assert len(completed2) == 2
    assert sorted(sandbox.parser_calls) == ['ABC-101', 'ABC-102']
    assert len(sandbox.download_calls) == 2
    assert _tree_hashes(run2 / '#整理完成') == tree1

    stats = store.stats()
    assert stats['site_hit'] == 2 and stats['site_miss'] == 2
    assert stats['image_hit'] == 2 and stats['image_miss'] == 2
    assert stats['site_write'] == 2 and stats['image_write'] == 2
    assert stats['errors'] == 0


def test_naming_rule_change_keeps_site_cache(sandbox, active_store, monkeypatch):
    db, store = active_store
    run1 = _prepare_run(sandbox.root, ['ABC-101'], 'run1')
    assert len(_run(run1)) == 1
    assert len(sandbox.parser_calls) == 1 and len(sandbox.download_calls) == 1
    rows_before = db.connection().execute('SELECT COUNT(*) FROM site_cache').fetchone()[0]
    assert rows_before == 1

    cfg = Cfg()
    monkeypatch.setitem(vars(cfg.summarizer.path), 'output_folder_pattern',
                        '#整理完成2/{actress}/[{num}] {title}')
    monkeypatch.setitem(vars(cfg.summarizer.path), 'basename_pattern', 'renamed-{num}')
    store.cleanup()
    rows_after_cleanup = db.connection().execute('SELECT COUNT(*) FROM site_cache').fetchone()[0]
    assert rows_after_cleanup == 1

    run2 = _prepare_run(sandbox.root, ['ABC-101'], 'run2')
    assert len(_run(run2)) == 1
    assert len(sandbox.parser_calls) == 1
    assert len(sandbox.download_calls) == 1
    assert (run2 / '#整理完成2').is_dir()
    assert db.connection().execute('SELECT COUNT(*) FROM site_cache').fetchone()[0] == 1
    assert store.stats()['site_hit'] == 1


def test_expired_entry_only_refetches_affected_movie(sandbox, active_store):
    db, store = active_store
    def hook(info):
        sandbox.default_fill(info)
        if info.dvdid == 'ABC-102':
            info.score = '8.0'
    sandbox.parse_hook = hook
    run1 = _prepare_run(sandbox.root, ['ABC-101', 'ABC-102'], 'run1')
    assert len(_run(run1)) == 2
    assert sorted(sandbox.parser_calls) == ['ABC-101', 'ABC-102']

    sandbox.clock[0] += cache_mod.SCORE_TTL_SECONDS + 1
    run2 = _prepare_run(sandbox.root, ['ABC-101', 'ABC-102'], 'run2')
    assert len(_run(run2)) == 2
    assert len(sandbox.parser_calls) == 3
    assert sandbox.parser_calls[-1] == 'ABC-102'
    stats = store.stats()
    assert stats['site_hit'] == 1
    assert stats['site_miss'] == 3


def test_corrupt_image_only_redownloads_affected_movie(sandbox, active_store):
    db, store = active_store
    run1 = _prepare_run(sandbox.root, ['ABC-101', 'ABC-102'], 'run1')
    assert len(_run(run1)) == 2
    assert len(sandbox.download_calls) == 2

    key = cache_mod.make_image_cache_key('https://bench.invalid/cover/ABC-101.jpg', 'original')
    row = db.connection().execute(
        'SELECT rel_path FROM image_index WHERE cache_key = ?', (key,)).fetchone()
    assert row is not None
    cached_file = Path(store.state_dir) / row['rel_path']
    cached_file.write_bytes(b'corrupted-image')

    run2 = _prepare_run(sandbox.root, ['ABC-101', 'ABC-102'], 'run2')
    assert len(_run(run2)) == 2
    assert len(sandbox.parser_calls) == 2
    assert len(sandbox.download_calls) == 3
    assert sandbox.download_calls[-1].endswith('ABC-101.jpg')
    stats = store.stats()
    assert stats['image_hit'] == 1
    assert stats['image_miss'] == 3


def test_targeted_refresh_and_force_refresh(sandbox, active_store):
    db, store = active_store
    run1 = _prepare_run(sandbox.root, ['ABC-101', 'ABC-102'], 'run1')
    assert len(_run(run1)) == 2
    key102 = cache_mod.make_site_cache_key(
        'javbus', 'dvdid', 'ABC-102',
        parser_version='1', language=cache_mod.site_language(),
        account_scope=cache_mod.site_result_scope('javbus'))
    assert store.refresh_site(key102) is True
    assert store.refresh_site(key102) is False

    run2 = _prepare_run(sandbox.root, ['ABC-101', 'ABC-102'], 'run2')
    assert len(_run(run2)) == 2
    assert len(sandbox.parser_calls) == 3
    assert sandbox.parser_calls[-1] == 'ABC-102'

    key101 = cache_mod.make_site_cache_key(
        'javbus', 'dvdid', 'ABC-101',
        parser_version='1', language=cache_mod.site_language(),
        account_scope=cache_mod.site_result_scope('javbus'))
    forced = cache_mod.CacheStore(db, force_refresh=True)
    assert forced.site_get(key101) is None
    assert forced.stats()['site_miss'] == 1
    img_key = cache_mod.make_image_cache_key('https://bench.invalid/cover/ABC-101.jpg', 'original')
    assert forced.image_get(img_key) is None
    assert forced.image_put(img_key, sandbox.make_jpeg('https://bench.invalid/cover/ABC-101.jpg'),
                            ext='.jpg') is not None
    assert forced.site_put(key101, 'ok', {'title': 'Refreshed'})
    assert store.site_get(key101)['fields']['title'] == 'Refreshed'


def test_not_found_and_network_error_cooldown_with_cache(sandbox, active_store):
    db, store = active_store
    def hook(info):
        if info.dvdid == 'ABC-104':
            raise MovieNotFoundError('bench', info.dvdid)
        if info.dvdid == 'ABC-106':
            raise requests.ConnectionError('network down')
    sandbox.parse_hook = hook

    run1 = _prepare_run(sandbox.root, ['ABC-104'], 'nf1')
    assert _run(run1) == []
    assert sandbox.parser_calls == ['ABC-104']
    run2 = _prepare_run(sandbox.root, ['ABC-104'], 'nf2')
    assert _run(run2) == []
    assert sandbox.parser_calls == ['ABC-104']
    sandbox.clock[0] += cache_mod.NOT_FOUND_TTL_SECONDS + 1
    run3 = _prepare_run(sandbox.root, ['ABC-104'], 'nf3')
    assert _run(run3) == []
    assert sandbox.parser_calls == ['ABC-104', 'ABC-104']

    sandbox.parser_calls.clear()
    sandbox.clock[0] += 10
    run4 = _prepare_run(sandbox.root, ['ABC-106'], 'ne1')
    assert _run(run4) == []
    assert sandbox.parser_calls == ['ABC-106']
    run5 = _prepare_run(sandbox.root, ['ABC-106'], 'ne2')
    assert _run(run5) == []
    assert sandbox.parser_calls == ['ABC-106']
    sandbox.clock[0] += cache_mod.TRANSIENT_TTL_SECONDS + 1
    run6 = _prepare_run(sandbox.root, ['ABC-106'], 'ne3')
    assert _run(run6) == []
    assert sandbox.parser_calls == ['ABC-106', 'ABC-106']
    stats = store.stats()
    assert stats['site_not_found_hit'] == 1
    assert stats['site_error_hit'] == 1


def test_cache_hit_events_report_cache_field(sandbox, active_store):
    db, store = active_store
    log1 = event_mod.EventLog()
    run1 = _prepare_run(sandbox.root, ['ABC-101'], 'run1')
    assert len(_run(run1, events=log1)) == 1
    miss = [e for e in log1.events if e['stage'] == 'crawl'
            and e['event'] == 'site_finished' and e.get('site') == 'javbus']
    assert miss and miss[-1].get('cache') == 'miss'

    log2 = event_mod.EventLog()
    run2 = _prepare_run(sandbox.root, ['ABC-101'], 'run2')
    assert len(_run(run2, events=log2)) == 1
    hit = [e for e in log2.events if e['stage'] == 'crawl'
           and e['event'] == 'site_finished' and e.get('site') == 'javbus']
    assert hit and hit[-1].get('cache') == 'hit'


def test_cache_store_error_degrades_without_breaking(sandbox, caplog):
    db_dir = sandbox.root / 'broken_state'
    db_path = db_dir / 'cache.db'

    class BrokenDB:
        path = db_path

        def connection(self):
            raise storage_db.DatabaseUnavailableError('simulated broken cache db')

        def write(self):
            raise storage_db.DatabaseUnavailableError('simulated broken cache db')

    store = cache_mod.CacheStore(BrokenDB())
    previous = cache_mod.activate_cache(store)
    caplog.set_level(logging.WARNING, logger='javsp.storage.cache')
    try:
        run1 = _prepare_run(sandbox.root, ['ABC-101'], 'run1')
        completed = _run(run1)
        assert len(completed) == 1
        assert sandbox.parser_calls == ['ABC-101']
        assert len(sandbox.download_calls) == 1
        assert store.available is False
        assert store.stats()['errors'] >= 2
        assert any('缓存操作失败' in record.message for record in caplog.records)
    finally:
        cache_mod.deactivate_cache(previous)
