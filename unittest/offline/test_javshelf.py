"""JavShelf 品牌切换与 JavSP 默认目录的一次性迁移。"""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from javsp.core.events import default_event_path
from javsp.storage import db, legacy


@pytest.fixture
def locations(tmp_path, monkeypatch):
    parent = tmp_path / '本地 数据'
    monkeypatch.setenv('LOCALAPPDATA', str(parent))
    monkeypatch.setenv('XDG_DATA_HOME', str(parent))
    monkeypatch.setattr(db, 'CONTAINER_STATE_DIR', str(tmp_path / 'no-container'))
    old = parent / 'JavSP'
    old.mkdir(parents=True)
    return old, parent / 'JavShelf'


def test_import_is_independent_and_rewrites_only_internal_paths(locations):
    old, new = locations
    backup = old / 'backups' / 'plans' / 'a' / 'movie.nfo'
    staged = old / 'staging' / 's'
    image = old / 'images' / 'ab' / 'cover.jpg'
    for path in (backup, staged, image):
        path.parent.mkdir(parents=True)
        path.write_bytes(b'original')
    (old / 'stray.txt').touch()
    db.prepare_cache_database(state_dir=old).close()
    library = db.prepare_library_database(state_dir=old)
    expected = dict(backup_path=str(backup), staged_path=str(staged), title='JavSP')
    media = str(old / 'media' / 'movie.nfo')
    with library.write() as conn:
        conn.execute('INSERT INTO file_changes (change_id, action_id, path, change_type, '
                     'backup_path, expected_json, created_at, updated_at) VALUES (?,?,?,?,?,?,0,0)',
                     ('c', 'a', media, 'replace', str(backup), json.dumps(expected)))
    library.close()
    original = (old / 'library.db').read_bytes()
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(db.resolve_state_dir, [None]*4)) == [new]*4
    assert (old / 'library.db').read_bytes() == original
    assert not (new / 'stray.txt').exists()
    assert (new / 'cache.db').is_file()
    assert (new / image.relative_to(old)).read_bytes() == b'original'
    with closing(sqlite3.connect(new / 'library.db')) as conn:
        path, stored, raw = conn.execute('SELECT path, backup_path, expected_json FROM file_changes').fetchone()
        assert path == media
        assert stored == str(new / backup.relative_to(old))
        assert json.loads(raw) == dict(backup_path=stored, staged_path=str(new / staged.relative_to(old)),
                                      title='JavSP')
    backup.write_bytes(b'later')
    assert db.resolve_state_dir() == new
    assert Path(stored).read_bytes() == b'original'


def test_committed_wal_is_imported(locations):
    old, new = locations
    db.prepare_library_database(state_dir=old).close()
    with closing(sqlite3.connect(old / 'library.db')) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute("INSERT INTO library_meta VALUES ('a','recent')")
        writer.commit()
        assert (old / 'library.db-wal').stat().st_size > 0
        assert db.resolve_state_dir() == new
    with closing(sqlite3.connect(new / 'library.db')) as conn:
        assert conn.execute("SELECT value FROM library_meta WHERE key='a'").fetchone() == ('recent',)


def test_custom_and_existing_directories_never_import(locations):
    old, new = locations
    (old / 'library.db').write_bytes(b'bad')
    custom = old.parent / 'custom'
    assert db.resolve_state_dir(SimpleNamespace(state_dir=custom)) == custom
    assert not new.exists()
    new.mkdir()
    (new / 'library.db').write_bytes(b'current')
    assert db.resolve_state_dir() == new
    assert (new / 'library.db').read_bytes() == b'current'


@pytest.mark.parametrize('case', ['corrupt', 'newer', 'changed'])
def test_no_partial_import_on_failure(locations, case, monkeypatch):
    old, new = locations
    path = old / 'library.db'
    if case == 'corrupt':
        path.write_bytes(b'broken')
    elif case == 'newer':
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('PRAGMA user_version=9999')
    else:
        db.prepare_library_database(state_dir=old).close()
        copy = legacy.shutil.copyfile
        def simulate_write(src, dest):
            copy(src, dest)
            (old / 'library.db-wal').write_bytes(b'changed')
        monkeypatch.setattr(legacy.shutil, 'copyfile', simulate_write)
    before = path.read_bytes()
    with pytest.raises(db.MigrationError):
        db.resolve_state_dir()
    assert path.read_bytes() == before
    assert not new.exists()
    assert not list(new.parent.glob('.JavShelf-import-*'))


def test_env_transition(monkeypatch, tmp_path):
    monkeypatch.delenv('JAVSHELF_EVENTS_FILE', raising=False)
    monkeypatch.setenv('JAVSP_EVENTS_FILE', str(tmp_path / 'old'))
    assert default_event_path() == tmp_path / 'old'
    monkeypatch.setenv('JAVSHELF_EVENTS_FILE', str(tmp_path / 'new'))
    assert default_event_path() == tmp_path / 'new'
