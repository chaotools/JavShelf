"""A03 SQLite 数据库与迁移离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_db_migrations.py
只使用临时目录、合成文件和模拟站点；不访问网络，不读取用户媒体目录。
"""
import hashlib
import logging
import os
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID
from javsp.storage import db as storage_db
from javsp.storage.migrations import (
    CACHE_LATEST_VERSION,
    CACHE_MIGRATIONS,
    LIBRARY_LATEST_VERSION,
)


def _insert_site_cache(conn, key, value='{"ok": true}'):
    conn.execute(
        'INSERT INTO site_cache (cache_key, data_version, value, created_at, last_used_at) '
        'VALUES (?, 1, ?, 1000, 1000)', (key, value))


def _migrate_v2_add_pin(conn):
    conn.execute('ALTER TABLE site_cache ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0')
    conn.execute('CREATE TABLE cache_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT)')


def test_empty_state_dir_creates_cache_database(tmp_path):
    state_dir = tmp_path / 'state' / 'JavSP'
    assert not state_dir.exists()
    cache = storage_db.open_cache_database(state_dir=state_dir)
    assert cache.path == state_dir / 'cache.db'
    cache.prepare()
    assert cache.path.is_file()
    assert cache.user_version() == CACHE_LATEST_VERSION
    conn = cache.connection()
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'site_cache', 'translations', 'image_index'} <= tables
    assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    cache.prepare()
    assert not (state_dir / 'backups').exists()
    cache.close()

    reopened = storage_db.open_cache_database(state_dir=state_dir)
    reopened.prepare()
    assert reopened.user_version() == CACHE_LATEST_VERSION
    reopened.close()


def test_storage_config_defaults_and_state_dir_resolution(tmp_path, monkeypatch):
    cfg = Cfg()
    assert cfg.storage.state_dir is None
    assert cfg.storage.cache_enabled is False
    assert cfg.storage.cache_max_mib == 2048

    monkeypatch.setattr(storage_db.sys, 'platform', 'win32')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'LocalAppData'))
    assert storage_db.default_state_dir() == tmp_path / 'LocalAppData' / 'JavShelf'

    monkeypatch.setattr(storage_db.sys, 'platform', 'linux')
    monkeypatch.setattr(storage_db, 'CONTAINER_STATE_DIR', str(tmp_path / 'no_container_state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'xdg'))
    assert storage_db.default_state_dir() == tmp_path / 'xdg' / 'JavShelf'

    container = tmp_path / 'container_state'
    container.mkdir()
    monkeypatch.setattr(storage_db, 'CONTAINER_STATE_DIR', str(container))
    assert storage_db.default_state_dir() == container

    explicit = SimpleNamespace(state_dir=tmp_path / 'explicit')
    assert storage_db.resolve_state_dir(explicit) == Path(
        os.path.abspath(str(tmp_path / 'explicit')))


def test_upgrade_creates_verified_backup_and_preserves_data(tmp_path):
    state_dir = tmp_path / 'state'
    path = state_dir / 'cache.db'
    old = storage_db.Database('cache', path, migrations={1: CACHE_MIGRATIONS[1]})
    old.prepare()
    with old.write() as conn:
        _insert_site_cache(conn, 'k1')
    old.close()

    upgraded = storage_db.Database(
        'cache', path, migrations={1: CACHE_MIGRATIONS[1], 2: _migrate_v2_add_pin})
    upgraded.prepare()
    assert upgraded.user_version() == 2
    with upgraded.write() as conn:
        conn.execute('UPDATE site_cache SET pinned = 1 WHERE cache_key = ?', ('k1',))
    row = upgraded.connection().execute(
        'SELECT cache_key, value, pinned FROM site_cache').fetchone()
    assert tuple(row) == ('k1', '{"ok": true}', 1)

    backups = sorted((state_dir / 'backups').glob('cache-v1-*.db'))
    assert len(backups) == 1
    backup = sqlite3.connect(backups[0])
    try:
        assert backup.execute('PRAGMA user_version').fetchone()[0] == 1
        assert backup.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert backup.execute('SELECT cache_key FROM site_cache').fetchall() == [('k1',)]
        with pytest.raises(sqlite3.OperationalError):
            backup.execute('SELECT pinned FROM site_cache')
    finally:
        backup.close()
    upgraded.close()


def test_migration_failure_rolls_back_and_restores_backup(tmp_path, caplog):
    state_dir = tmp_path / 'state'
    path = state_dir / 'cache.db'
    old = storage_db.Database('cache', path, migrations={1: CACHE_MIGRATIONS[1]})
    old.prepare()
    with old.write() as conn:
        _insert_site_cache(conn, 'keep-me')
    old.close()

    def failing_v2(conn):
        conn.execute('CREATE TABLE partial_change (id INTEGER)')
        conn.execute("UPDATE site_cache SET value = 'broken'")
        raise RuntimeError('simulated migration failure')

    broken = storage_db.Database(
        'cache', path, migrations={1: CACHE_MIGRATIONS[1], 2: failing_v2})
    caplog.set_level(logging.WARNING, logger='javsp.storage.db')
    with pytest.raises(storage_db.MigrationError):
        broken.prepare()
    broken.close()

    raw = sqlite3.connect(path)
    try:
        assert raw.execute('PRAGMA user_version').fetchone()[0] == 1
        assert raw.execute('SELECT cache_key, value FROM site_cache').fetchall() == [
            ('keep-me', '{"ok": true}')]
        assert raw.execute(
            "SELECT name FROM sqlite_master WHERE name='partial_change'").fetchone() is None
        assert raw.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    finally:
        raw.close()
    assert list((state_dir / 'backups').glob('cache-v1-*.db'))
    assert any('已恢复备份快照' in record.message for record in caplog.records)

    usable = storage_db.Database('cache', path, migrations={1: CACHE_MIGRATIONS[1]})
    usable.prepare()
    with usable.write() as conn:
        conn.execute(
            "UPDATE site_cache SET value = 'still-writable' WHERE cache_key = 'keep-me'")
    assert usable.connection().execute(
        'SELECT value FROM site_cache').fetchone()[0] == 'still-writable'
    usable.close()


def test_fresh_database_migration_failure_cleans_up_and_can_retry(tmp_path):
    state_dir = tmp_path / 'state'
    path = state_dir / 'cache.db'

    def failing_v1(conn):
        conn.execute('CREATE TABLE partial_change (id INTEGER)')
        raise RuntimeError('boom')

    bad = storage_db.Database('cache', path, migrations={1: failing_v1})
    with pytest.raises(storage_db.MigrationError):
        bad.prepare()
    bad.close()
    assert not path.exists()
    assert not (state_dir / 'backups').exists()

    good = storage_db.open_cache_database(state_dir=state_dir)
    good.prepare()
    assert good.user_version() == CACHE_LATEST_VERSION
    assert good.connection().execute(
        "SELECT name FROM sqlite_master WHERE name='site_cache'").fetchone() is not None
    assert good.connection().execute(
        "SELECT name FROM sqlite_master WHERE name='partial_change'").fetchone() is None
    good.close()


def test_newer_schema_refuses_writes(tmp_path):
    state_dir = tmp_path / 'state'
    path = state_dir / 'cache.db'
    db = storage_db.open_cache_database(state_dir=state_dir)
    db.prepare()
    db.close()
    raw = sqlite3.connect(path)
    raw.execute('PRAGMA user_version = 99')
    raw.close()

    newer = storage_db.open_cache_database(state_dir=state_dir)
    with pytest.raises(storage_db.SchemaTooNewError):
        newer.prepare()
    with pytest.raises(storage_db.SchemaTooNewError):
        with newer.write():
            pass
    newer.close()
    raw = sqlite3.connect(path)
    try:
        assert raw.execute('PRAGMA user_version').fetchone()[0] == 99
    finally:
        raw.close()


def test_unavailable_or_readonly_state_dir_reports_error(tmp_path, monkeypatch):
    blocker = tmp_path / 'not_a_dir'
    blocker.write_text('x', encoding='utf-8')
    db = storage_db.open_cache_database(state_dir=blocker)
    with pytest.raises(storage_db.DatabaseUnavailableError):
        db.prepare()
    db.close()

    occupied = tmp_path / 'occupied'
    (occupied / 'cache.db').mkdir(parents=True)
    db2 = storage_db.open_cache_database(state_dir=occupied)
    with pytest.raises(storage_db.DatabaseUnavailableError):
        db2.prepare()
    db2.close()

    readonly = tmp_path / 'readonly_state'
    readonly.mkdir()
    db3 = storage_db.open_cache_database(state_dir=readonly)

    def deny_write(path, *args, **kwargs):
        if '.write-test-' in str(path):
            raise PermissionError('simulated read-only directory')
        return open(path, *args, **kwargs)

    monkeypatch.setattr(storage_db, 'open', deny_write, raising=False)
    with pytest.raises(storage_db.DatabaseUnavailableError):
        db3.prepare()
    db3.close()
    assert not (readonly / 'cache.db').exists()


def test_concurrent_writes_and_connections_are_safe(tmp_path):
    state_dir = tmp_path / 'state'
    db = storage_db.open_cache_database(state_dir=state_dir)
    db.prepare()
    errors = []
    conn_ids = set()
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker(index):
        try:
            barrier.wait(timeout=10)
            conn = db.connection()
            with lock:
                conn_ids.add(id(conn))
            for n in range(15):
                with db.write() as writer:
                    _insert_site_cache(writer, f't{index}-{n}', '{}')
                conn.execute('SELECT COUNT(*) FROM site_cache').fetchone()
        except Exception as e:
            with lock:
                errors.append(repr(e))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert not any(thread.is_alive() for thread in threads)
    assert len(conn_ids) == 8
    assert db.connection().execute('SELECT COUNT(*) FROM site_cache').fetchone()[0] == 120
    db.close()
    assert db.connection().execute('SELECT COUNT(*) FROM site_cache').fetchone()[0] == 120
    db.close()


def test_concurrent_instances_prepare_shared_file(tmp_path):
    state_dir = tmp_path / 'shared'
    path = state_dir / 'cache.db'
    barrier = threading.Barrier(6)
    errors = []

    def opener():
        try:
            instance = storage_db.Database('cache', path)
            barrier.wait(timeout=10)
            instance.prepare()
            with instance.write() as conn:
                _insert_site_cache(conn, threading.current_thread().name, '{}')
            instance.close()
        except Exception as e:
            errors.append(repr(e))

    threads = [threading.Thread(target=opener) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    final = storage_db.open_cache_database(state_dir=state_dir)
    final.prepare()
    assert final.user_version() == CACHE_LATEST_VERSION
    assert final.connection().execute('SELECT COUNT(*) FROM site_cache').fetchone()[0] == 6
    final.close()


def test_cache_rebuild_and_library_is_separate(tmp_path):
    state_dir = tmp_path / 'state'
    cache_path = storage_db.database_path('cache', state_dir)
    library_path = storage_db.database_path('library', state_dir)
    assert cache_path != library_path
    assert cache_path.name == 'cache.db' and library_path.name == 'library.db'

    cache = storage_db.open_cache_database(state_dir=state_dir)
    cache.prepare()
    with cache.write() as conn:
        _insert_site_cache(conn, 'old')
    cache.close()

    cache_path.write_bytes(b'not a sqlite database')
    corrupt = storage_db.open_cache_database(state_dir=state_dir)
    with pytest.raises(storage_db.DatabaseCorruptError):
        corrupt.prepare()
    corrupt.rebuild()
    assert corrupt.user_version() == CACHE_LATEST_VERSION
    assert corrupt.connection().execute('SELECT COUNT(*) FROM site_cache').fetchone()[0] == 0
    corrupt.close()

    library = storage_db.Database('library', library_path)
    library.prepare()
    assert library.user_version() == LIBRARY_LATEST_VERSION
    # B 阶段已为持久任务库实现完整结构迁移
    tables = {row[0] for row in library.connection().execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'works', 'items', 'parts', 'plans', 'runs', 'jobs', 'actions', 'events'} <= tables
    with pytest.raises(storage_db.DatabaseError):
        library.rebuild()
    library.close()


def _add_movie(root, folder, code):
    directory = Path(root) / folder
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f'{code}.mp4').write_bytes(f'{folder}|{code}\n'.encode('utf-8') * 8)


def _tree_hashes(root):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


@pytest.fixture
def entry_sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Cfg()
    cover = tmp_path / 'cover.jpg'
    Image.new('RGB', (160, 120), (40, 110, 180)).save(cover)
    for owner, name, value in [
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'manual', False),
        (cfg.scanner, 'only_ids', []),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'hard_link', False),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.translator, 'engine', None),
        (cfg.other, 'workers', 1),
        (cfg.network, 'retry', 2),
        (cfg.storage, 'cache_enabled', False),
        (cfg.storage, 'state_dir', None),
    ]:
        monkeypatch.setitem(vars(owner), name, value)
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal', [CrawlerID.javbus])
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    monkeypatch.setattr(main, 'import_crawlers', lambda: None)
    monkeypatch.setattr(main, 'setup_logging', lambda: None)
    monkeypatch.setattr(main.colorama, 'init', lambda **kw: None)

    def parse_data(info):
        info.title = 'Title'
        info.actress = ['Actor']
        info.cover = str(cover)
        info.genre = ['Drama']
        info.plot = 'Plot'

    monkeypatch.setitem(sys.modules, 'javsp.web.javbus', SimpleNamespace(parse_data=parse_data))
    main.reset_crawler_stats()
    try:
        yield SimpleNamespace(cfg=cfg, tmp=tmp_path)
    finally:
        main.reset_crawler_stats()


def test_entry_bypasses_unavailable_cache_and_keeps_results(entry_sandbox, tmp_path, monkeypatch, caplog):
    cfg = entry_sandbox.cfg
    # 缓存不可用降级保留：任务库仍需可用（R04），因此用独立目录分别模拟缓存禁用与缓存路径被占用
    disabled_state = tmp_path / 'state_disabled'
    disabled_state.mkdir()
    unavailable_state = tmp_path / 'state_unavailable'
    unavailable_state.mkdir()
    (unavailable_state / 'cache.db').mkdir()  # 占用缓存库路径使缓存不可用，任务库 library.db 仍可创建
    scenarios = [
        ('disabled', False, disabled_state),
        ('unavailable', True, unavailable_state),
        ('enabled', True, tmp_path / 'fresh_state'),
    ]
    results = {}
    for name, cache_enabled, state_dir in scenarios:
        lib = tmp_path / f'lib_{name}'
        _add_movie(lib, '输入/ABC-123', 'ABC-123')
        monkeypatch.setitem(vars(cfg.scanner), 'input_directory', lib)
        monkeypatch.setitem(vars(cfg.storage), 'cache_enabled', cache_enabled)
        monkeypatch.setitem(vars(cfg.storage), 'state_dir', state_dir)
        monkeypatch.setenv('JAVSP_EVENTS_FILE', str(tmp_path / f'events_{name}.jsonl'))
        caplog.clear()
        caplog.set_level(logging.WARNING, logger='javsp.storage.db')
        with pytest.raises(SystemExit) as result:
            main.entry()
        assert result.value.code == 0, name
        results[name] = _tree_hashes(lib / '#整理完成')
        assert results[name]
        assert not (lib / 'cache.db').exists()
        if name == 'disabled':
            assert not any('缓存数据库' in record.message for record in caplog.records)
            assert not (state_dir / 'cache.db').exists()
            assert (state_dir / 'library.db').is_file()
        elif name == 'unavailable':
            assert any('缓存数据库不可用' in record.message for record in caplog.records)
            assert (state_dir / 'cache.db').is_dir()
            assert (state_dir / 'library.db').is_file()
        else:
            assert (state_dir / 'cache.db').is_file()
            conn = sqlite3.connect(state_dir / 'cache.db')
            try:
                assert conn.execute('PRAGMA user_version').fetchone()[0] == CACHE_LATEST_VERSION
            finally:
                conn.close()
    assert results['disabled'] == results['unavailable'] == results['enabled']
