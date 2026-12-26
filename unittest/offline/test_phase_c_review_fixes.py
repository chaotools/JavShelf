"""阶段 C 验收修复的补充回归用例（R01–R12 额外边界）。

覆盖独立验收任务单中特别要求的场景：第二文件冲突保护、跨卷/同尺寸原地修改、
多分片第二片记账失败、强制选项不能绕过身份保护、探测 stderr 大输出等。
"""
import copy
import os
import sys
from pathlib import Path

import pytest

from javsp import __main__ as main
from javsp.config import Cfg
from javsp.core import events, recovery, transaction as tx
from javsp.file import scan_movies
from javsp.library import actors, naming
from javsp.services import probe
from javsp.storage import db as storage_db

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_phase_c_review as review  # noqa: E402
from test_phase_c_review import db, ingest  # noqa: E402,F401
from test_c04_commit_boundary import _fake_crawler, _make_cover, _patch_cfg  # noqa: E402
from test_db_migrations import _add_movie, entry_sandbox  # noqa: E402,F401


def test_actor_undo_second_file_conflict_keeps_first_unchanged(tmp_path):
    database = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    try:
        root = tmp_path / 'lib'
        _, path1 = review.c08._insert_item(
            database, 'i-1', root, 'ABC-101', ['Old'],
            nfo_text='<movie><title>One</title><actor><name>Old</name></actor></movie>')
        _, path2 = review.c08._insert_item(
            database, 'i-2', root, 'ABC-102', ['Old'],
            nfo_text='<movie><title>Two</title><actor><name>Old</name></actor></movie>')
        actors.import_actor_records(database, [
            {'item_id': 'i-1', 'name': 'Old', 'position': 0},
            {'item_id': 'i-2', 'name': 'Old', 'position': 0},
        ], zh_map={'Old': 'Old'})
        aid = actors.list_actors(database)[0]['actor_id']
        result = actors.rename_actor_display(
            database, aid, 'New', apply=True, state_dir=tmp_path / 'state')
        first_before = path1.read_bytes()
        # 仅外部改动第二个 NFO 的标题
        path2.write_bytes(path2.read_bytes().replace(b'<title>Two</title>', b'<title>Manual</title>'))
        second_after_edit = path2.read_bytes()
        with pytest.raises(actors.ActorRenameConflictError):
            actors.undo_actor_display_rename(database, result['plan_id'])
        # 整批拒绝：第一个文件也保持原状，演员显示名不回退
        assert path1.read_bytes() == first_before
        assert path2.read_bytes() == second_after_edit
        assert actors.get_actor(database, aid)['display_name'] == 'New'
    finally:
        database.close()


def test_recovery_large_same_inode_in_place_edit_needs_review(ingest, db):
    size = 17 * 1024 ** 2
    with ingest.src.open('wb') as out:
        out.truncate(size)
    assert not ingest.run(interrupt=True)
    dst, = ingest.root.rglob('*.mp4')
    stat_before = os.stat(dst)
    # 同 inode 原地改写（大小不变），并推进 mtime 以模拟外部同尺寸修改
    with dst.open('r+b') as handle:
        handle.seek(1024)
        handle.write(b'Z')
    os.utime(dst, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1_000_000_000))
    ingest.reconcile()
    ingest.reconcile()
    statuses = ingest.statuses()
    count = db.connection().execute(
        "SELECT COUNT(*) FROM events WHERE event IN "
        "('action_committed','action_recovered_committed')").fetchone()[0]
    assert (statuses, count) == (['needs_review'], 0)


def test_multipart_second_record_failure_restores_all_sources(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    folder = root / '输入' / 'ABC-123'
    folder.mkdir(parents=True)
    sources = [folder / 'ABC-123.CD1.mp4', folder / 'ABC-123.CD2.mp4']
    for i, src in enumerate(sources, start=1):
        src.write_bytes(f'video-part-{i}'.encode('utf-8'))
    cover = tmp_path / 'cover.jpg'
    _make_cover(cover)
    cfg = copy.deepcopy(Cfg())
    _patch_cfg(cfg, root, tmp_path / 'state')
    monkeypatch.setattr(main, 'parallel_crawler', _fake_crawler(cover))
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    database = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    log = events.EventLog()
    task = tx.create_task_context(root=root, cfg=cfg, run_id=log.run_id, events=log, db=database)
    original = tx.CommitJournal.record_file_published
    seen = []

    def fail_second(self, *args, **kwargs):
        path = Path(kwargs['path'])
        if path.suffix == '.mp4':
            seen.append(path)
            if len(seen) == 2:
                raise OSError('temporary journal failure on second part')
        return original(self, *args, **kwargs)

    try:
        with tx.task_scope(task):
            movies = scan_movies(str(root))
        assert len(movies) == 1 and len(movies[0].files) == 2
        with monkeypatch.context() as patch:
            patch.setattr(tx.CommitJournal, 'record_file_published', fail_second)
            assert main.RunNormalMode(movies, events=log, context=task) == []
        assert len(seen) == 2
        assert all(src.is_file() for src in sources)
        assert [src.read_bytes() for src in sources] == [b'video-part-1', b'video-part-2']
        count = database.connection().execute(
            "SELECT COUNT(*) FROM events WHERE event IN "
            "('action_committed','action_recovered_committed')").fetchone()[0]
        assert count == 0
    finally:
        task.close()
        database.close()


def test_force_cannot_bypass_layout_identity_protection(tmp_path):
    folder = tmp_path / '[ABC-123] Title'
    folder.mkdir()
    video = folder / 'old.mp4'
    video.write_bytes(b'film')
    preview = review._preview(tmp_path, video)
    other = folder / 'new.bin'
    other.write_bytes(b'else')
    os.replace(other, video)
    expected = {p.name: p.read_bytes() for p in folder.iterdir()}
    result = naming.apply_jellyfin_layout(preview, confirm=True, force=True)
    assert result['ok'] is False
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == expected


def test_probe_drains_large_stderr_while_child_runs():
    size = 262144
    cmd = [sys.executable, '-c',
           f"import sys,json; sys.stderr.write('e'*{size}); print(json.dumps(dict(ok=1)))"]
    data = probe._default_runner(cmd, timeout=5)
    assert data == {'ok': 1}


def test_actor_undo_legacy_plan_without_after_hash_is_rejected(tmp_path):
    database = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    try:
        root = tmp_path / 'lib'
        _, path = review.c08._insert_item(
            database, 'i-1', root, 'ABC-123', ['Old'],
            nfo_text='<movie><title>T</title><actor><name>Old</name></actor></movie>')
        actors.import_actor_records(database, [{'item_id': 'i-1', 'name': 'Old'}],
                                    zh_map={'Old': 'Old'})
        aid = actors.list_actors(database)[0]['actor_id']
        result = actors.rename_actor_display(
            database, aid, 'New', apply=True, state_dir=tmp_path / 'state')
        # 模拟旧版计划缺少写后/备份摘要证据
        plan = actors.plan_mod.load_plan(database, result['plan_id'])
        for record in plan['actor_rename']['nfo']:
            record.pop('after_sha256', None)
            record.pop('changed', None)
        actors.plan_mod.save_plan(database, plan, kind='actor_rename')
        before = path.read_bytes()
        with pytest.raises(actors.ActorRenameConflictError):
            actors.undo_actor_display_rename(database, result['plan_id'])
        assert path.read_bytes() == before
        assert actors.get_actor(database, aid)['display_name'] == 'New'
    finally:
        database.close()


def test_recovery_decisions_resolve_after_index(ingest, db):
    from javsp.library import index
    assert not ingest.run(interrupt=True)
    ingest.reconcile()
    index.index_library(db, ingest.root, cfg=ingest.cfg)
    def ids(table):
        return {row[0] for row in db.connection().execute(
            'SELECT DISTINCT item_id FROM ' + table)}
    items = ids('items')
    assert len(items) == 1
    assert items == ids('actions') == ids('field_decisions')


def test_recovery_hardlink_video_commits_once(ingest, db):
    vars(ingest.cfg.summarizer.path)['hard_link'] = True
    with ingest.src.open('wb') as out:
        out.truncate(17 * 1024 ** 2)
    assert not ingest.run(interrupt=True)
    moved = [p for p in ingest.root.rglob('*.mp4') if p != ingest.src]
    assert len(moved) == 1
    dst = moved[0]
    assert os.path.samefile(ingest.src, dst)
    ingest.reconcile()
    ingest.reconcile()
    count = db.connection().execute(
        "SELECT COUNT(*) FROM events WHERE event IN "
        "('action_committed','action_recovered_committed')").fetchone()[0]
    assert ingest.statuses() == ['committed'] and count == 1


def test_entry_stops_when_task_state_dir_unavailable(tmp_path, monkeypatch, entry_sandbox):
    cfg = entry_sandbox.cfg
    blocked = tmp_path / 'blocked_state'
    blocked.write_text('x', encoding='utf-8')
    library = tmp_path / 'lib_stop'
    _add_movie(library, '输入/ABC-123', 'ABC-123')
    monkeypatch.setitem(vars(cfg.scanner), 'input_directory', library)
    monkeypatch.setitem(vars(cfg.storage), 'cache_enabled', True)
    monkeypatch.setitem(vars(cfg.storage), 'state_dir', blocked)
    monkeypatch.setenv('JAVSP_EVENTS_FILE', str(tmp_path / 'events.jsonl'))
    before = (library / '输入' / 'ABC-123' / 'ABC-123.mp4').read_bytes()
    with pytest.raises(SystemExit) as result:
        main.entry()
    assert result.value.code == 1
    assert blocked.read_text(encoding='utf-8') == 'x'
    assert (library / '输入' / 'ABC-123' / 'ABC-123.mp4').read_bytes() == before
    assert not list(library.rglob('*.nfo'))
