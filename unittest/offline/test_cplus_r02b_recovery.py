"""R02b：发布后、逐文件记账前（after_publish）仅 intent 记录的恢复身份核验。"""
import copy
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from javsp import __main__ as main
from javsp.config import Cfg
from javsp.core import events, recovery, transaction as tx
from javsp.file import scan_movies
from javsp.library.fileid import fingerprint_file
from javsp.storage import db as storage_db
from javsp.storage import jobs as jobs_mod

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_c04_commit_boundary import _fake_crawler, _make_cover, _patch_cfg  # noqa: E402


@pytest.fixture
def db(tmp_path):
    database = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def after_publish_ingest(db, tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    src = root / '输入' / 'ABC-123' / 'ABC-123.mp4'
    src.parent.mkdir(parents=True)
    src.write_bytes(b'video-data')
    cover = tmp_path / 'cover.jpg'
    _make_cover(cover)
    cfg = copy.deepcopy(Cfg())
    _patch_cfg(cfg, root, tmp_path / 'state')
    monkeypatch.setattr(main, 'parallel_crawler', _fake_crawler(cover))
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)

    def run():
        log = events.EventLog()
        task = tx.create_task_context(
            root=root, cfg=cfg, run_id=log.run_id, events=log, db=db,
            failpoint=lambda name, context: name == 'after_publish'
            and str(context.get('path', '')).lower().endswith('.mp4'))
        try:
            with tx.task_scope(task):
                movies = scan_movies(str(root))
            assert len(movies) == 1
            return main.RunNormalMode(movies, events=log, context=task)
        finally:
            task.close()

    def reconcile():
        return recovery.reconcile_library(db, root=root, cfg=cfg)

    def action_status():
        return [r[0] for r in db.connection().execute(
            "SELECT status FROM actions WHERE action_type='ingest'")]

    def video_change():
        return db.connection().execute(
            "SELECT status, after_json FROM file_changes "
            "WHERE change_type='rename_file' ORDER BY seq").fetchone()

    def commit_events():
        return db.connection().execute(
            "SELECT COUNT(*) FROM events WHERE event IN "
            "('action_committed','action_recovered_committed')").fetchone()[0]

    def all_events():
        return db.connection().execute('SELECT COUNT(*) FROM events').fetchone()[0]

    return SimpleNamespace(
        run=run, reconcile=reconcile, root=root, cfg=cfg, src=src, db=db,
        action_status=action_status, video_change=video_change,
        commit_events=commit_events, all_events=all_events)


def _write_sized(path, size):
    with path.open('wb') as out:
        out.truncate(size)


def _edit_first_byte_same_size(path, mtime_delta_ns=2_000_000_000):
    st = os.stat(path)
    with path.open('r+b') as handle:
        handle.seek(0)
        handle.write(b'Z')
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + mtime_delta_ns))


def test_after_publish_intent_only_modified_large_video_needs_review(after_publish_ingest, db):
    ctx = after_publish_ingest
    _write_sized(ctx.src, 17 * 1024 ** 2)
    assert not ctx.run()
    assert ctx.action_status() == ['intent']
    dst, = ctx.root.rglob('*.mp4')
    assert dst != ctx.src and dst.is_file() and not ctx.src.exists()
    assert ctx.video_change()['status'] == 'intent'
    _edit_first_byte_same_size(dst)
    modified = dst.read_bytes()[:4]
    first = ctx.reconcile()
    events_after_first = ctx.all_events()
    ctx.reconcile()
    assert ctx.action_status() == ['needs_review']
    assert ctx.video_change()['status'] == 'intent'
    assert ctx.commit_events() == 0
    assert dst.read_bytes()[:4] == modified and dst.stat().st_size == 17 * 1024 ** 2
    review = [a for a in first.get('needs_review') or [] if a.get('action_id')]
    assert review and str(dst) in review[0].get('paths', [])
    assert 'recovery_uncertain' in (review[0].get('error') or '')
    assert str(dst) in (review[0].get('error') or '')
    assert ctx.all_events() == events_after_first and ctx.action_status() == ['needs_review']


def test_after_publish_intent_only_small_video_in_place_edit_needs_review(after_publish_ingest):
    ctx = after_publish_ingest
    _write_sized(ctx.src, 64)
    assert not ctx.run()
    dst, = ctx.root.rglob('*.mp4')
    _edit_first_byte_same_size(dst)
    ctx.reconcile()
    ctx.reconcile()
    assert ctx.action_status() == ['needs_review']
    assert ctx.video_change()['status'] == 'intent'
    assert ctx.commit_events() == 0


def test_after_publish_intent_only_unmodified_video_marks_partial_only(after_publish_ingest):
    ctx = after_publish_ingest
    _write_sized(ctx.src, 17 * 1024 ** 2)
    assert not ctx.run()
    dst, = ctx.root.rglob('*.mp4')
    original = dst.read_bytes()[:16]
    ctx.reconcile()
    events_after_first = ctx.all_events()
    ctx.reconcile()
    assert ctx.action_status() == ['partial']
    assert ctx.video_change()['status'] == 'published'
    assert ctx.commit_events() == 0
    assert dst.read_bytes()[:16] == original
    assert ctx.all_events() == events_after_first


def test_after_publish_hardlink_unmodified_is_confirmed(after_publish_ingest):
    ctx = after_publish_ingest
    vars(ctx.cfg.summarizer.path)['hard_link'] = True
    _write_sized(ctx.src, 17 * 1024 ** 2)
    assert not ctx.run()
    moved = [p for p in ctx.root.rglob('*.mp4') if p != ctx.src]
    assert len(moved) == 1
    assert os.path.samefile(ctx.src, moved[0])
    ctx.reconcile()
    assert ctx.action_status() == ['partial']
    assert ctx.video_change()['status'] == 'published'
    assert ctx.commit_events() == 0


def test_rename_identity_rules_for_same_inode_cross_volume_and_legacy(tmp_path):
    target = tmp_path / 'moved.mp4'
    target.write_bytes(b'x' * 128)
    fp = fingerprint_file(target)
    base_row = {'change_type': 'rename_file', 'path': str(tmp_path / 'src.mp4'),
                'target_path': str(target), 'status': 'intent'}
    before = {'exists': True, 'file_key': fp['file_key'], 'size': 128,
              'mtime_ns': fp['mtime_ns'], 'sha256': fp['sha256']}
    expected = {'exists': True, 'size': 128, 'sha256': fp['sha256']}
    # 同盘移动/硬链接：身份、大小、修改时间与摘要一致才确认
    assert recovery._rename_identity_matches({**base_row, 'before': before, 'expected': expected})
    assert not recovery._rename_identity_matches({
        **base_row, 'before': {**before, 'mtime_ns': fp['mtime_ns'] - 1}, 'expected': expected})
    assert not recovery._rename_identity_matches({
        **base_row, 'before': {**before, 'sha256': '0' * 64}, 'expected': expected})
    # 旧记录缺少身份/时间字段：不得自动确认
    assert not recovery._rename_identity_matches({
        **base_row, 'before': {'exists': True, 'size': 128},
        'expected': {'exists': True, 'size': 128}})
    # 跨盘复制：身份不同，需大小、修改时间与摘要都一致
    cross_before = {**before, 'file_key': '9:9'}
    assert recovery._rename_identity_matches({
        **base_row, 'before': cross_before, 'expected': {'exists': True, 'size': 128}})
    assert not recovery._rename_identity_matches({
        **base_row, 'before': {**cross_before, 'sha256': None},
        'expected': {'exists': True, 'size': 128}})
    assert not recovery._rename_identity_matches({
        **base_row, 'before': {**cross_before, 'mtime_ns': fp['mtime_ns'] - 1},
        'expected': {'exists': True, 'size': 128}})
    # 已有 after 身份（大文件无摘要）时核对物理身份与修改时间
    after = {'exists': True, 'file_key': fp['file_key'], 'size': 128,
             'mtime_ns': fp['mtime_ns'], 'sha256': None}
    assert recovery._rename_identity_matches({
        **base_row, 'before': before, 'expected': {'exists': True, 'size': 128}, 'after': after})
    assert not recovery._rename_identity_matches({
        **base_row, 'before': before, 'expected': {'exists': True, 'size': 128},
        'after': {**after, 'mtime_ns': fp['mtime_ns'] + 1}})
    assert not recovery._rename_identity_matches({
        **base_row, 'before': before, 'expected': {'exists': True, 'size': 128},
        'after': {**after, 'file_key': '8:8'}})


def test_legacy_intent_record_without_identity_fields_goes_to_review(db, tmp_path):
    src = tmp_path / 'src.mp4'
    dst = tmp_path / 'dst.mp4'
    dst.write_bytes(b'legacy-video')
    src.write_bytes(b'legacy-video')
    now = 1_700_000_000
    with db.write() as conn:
        conn.execute(
            'INSERT INTO actions (action_id, item_id, action_type, idempotency_key, status, '
            'attempt, checkpoint_json, intent_at, created_at, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('act-legacy', 'i-1', 'ingest', 'k-legacy', 'intent', 1, '{}', now, now, now))
        conn.execute(
            'INSERT INTO file_changes (change_id, action_id, item_id, path, target_path, '
            'change_type, before_json, expected_json, status, seq, created_at, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('act-legacy:1', 'act-legacy', 'i-1', str(src), str(dst), 'rename_file',
             jobs_mod._dump({'exists': True, 'size': 12}),
             jobs_mod._dump({'exists': True, 'size': 12}),
             'intent', 1, now, now))
    src.unlink()
    view = recovery.reconcile_library(db, root=tmp_path)
    status = db.connection().execute(
        "SELECT status, error FROM actions WHERE action_id='act-legacy'").fetchone()
    assert status['status'] == 'needs_review'
    assert str(dst) in (status['error'] or '')
    assert any(a.get('action_id') == 'act-legacy' for a in view['needs_review'])
    change = db.connection().execute(
        "SELECT status FROM file_changes WHERE change_id='act-legacy:1'").fetchone()
    assert change['status'] == 'intent'
