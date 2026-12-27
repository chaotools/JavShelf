"""C+ regression checks using synthetic files."""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
import re
import shlex
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from javsp import cropper
from javsp.config import Cfg
from javsp.core import recovery, transaction as tx
from javsp.cropper.interface import CropReport
from javsp.library import naming
from javsp.library.fileid import fingerprint_file
from javsp.storage.db import prepare_library_database


def preview(tmp_path):
    folder = tmp_path / '[ABC-123] Title'
    folder.mkdir()
    video = folder / 'old.mp4'
    sub = folder / 'old.zh.srt'
    video.write_bytes(b'orig')
    sub.write_bytes(b'subs')
    plan = naming.preview_jellyfin_layout(
        [dict(label='item', dir=folder, parts=[video],
              metadata=dict(dvdid='ABC-123', title='Title', actress=['Actor']))],
        copy.deepcopy(Cfg()), tmp_path)
    assert [a['kind'] for a in plan['actions']] == ['video', 'subtitle']
    return video, sub, plan, [Path(a['dst']) for a in plan['actions']]


@pytest.mark.parametrize('case', ['normal', 'changed_first', 'missing_last', 'changed_last'])
def test_check_actual_published_target(tmp_path, monkeypatch, case):
    """No second failure to trigger rollback. The post-move check must stand alone."""
    video, sub, plan, dest = preview(tmp_path)
    target = dest[0] if case == 'changed_first' else dest[-1]
    rename = tx.rename_path_no_overwrite
    saved = tmp_path / 'external-save'
    def change_after_move(src, dst):
        rename(src, dst)
        if Path(dst) == target and case != 'normal':
            os.rename(target, saved)
            if case != 'missing_last':
                target.write_bytes(b'new!')
    monkeypatch.setattr(tx, 'rename_path_no_overwrite', change_after_move)
    out = naming.apply_jellyfin_layout(plan, confirm=True)
    if case == 'normal':
        assert out['ok'] and [p.read_bytes() for p in dest] == [b'orig', b'subs']
        return
    assert saved.is_file()
    assert [r['dst'] for r in out['unrecovered']] == [str(target)]
    assert str(target) not in [r['dst'] for r in out['pending']]
    if case != 'changed_first':
        assert video.read_bytes() == b'orig' and not dest[0].exists()
    assert not out['ok'], (case, out['status'], [p.name for p in video.parent.iterdir()])
    assert str(target) in out.get('review_paths', [])
    if case == 'changed_first':
        assert sub.read_bytes() == b'subs' and not dest[1].exists()
    if case != 'missing_last':
        assert target.read_bytes() == b'new!'


def test_post_move_read_error_keeps_track_of_move(tmp_path, monkeypatch):
    video, sub, plan, dest = preview(tmp_path)
    fp = naming.fingerprint_file
    def fail_when_checking_dst(path, *args, **kwargs):
        if Path(path) == dest[0] and dest[0].is_file():
            raise OSError('simulated I/O error during publication check')
        return fp(path, *args, **kwargs)
    monkeypatch.setattr(naming, 'fingerprint_file', fail_when_checking_dst)
    out = naming.apply_jellyfin_layout(plan, confirm=True)
    assert not out['ok'] and sub.is_file()
    if video.exists():
        assert video.read_bytes() == b'orig' and not dest[0].exists()
    else:
        assert out['status'] == 'partial' and str(dest[0]) in out.get('review_paths', []), (
            out['status'], out.get('rolled_back'), out.get('unrecovered'), dest[0].exists())


@pytest.mark.parametrize('changed', [False, True])
def test_rollback_rechecks_what_was_restored(tmp_path, monkeypatch, changed):
    video, sub, plan, dest = preview(tmp_path)
    rename = tx.rename_path_no_overwrite
    def hook(src, dst):
        rename(src, dst)
        if Path(dst) == dest[0]:
            dest[1].write_bytes(b'external')
        if Path(dst) == video and changed:
            video.rename(tmp_path / 'saved')
            video.write_bytes(b'other')
    monkeypatch.setattr(tx, 'rename_path_no_overwrite', hook)
    out = naming.apply_jellyfin_layout(plan, confirm=True)
    assert not out['ok'] and dest[1].read_bytes() == b'external'
    if changed:
        assert video.read_bytes() == b'other' and not dest[0].exists()
        assert out['unrecovered'][0]['src'] == str(video)
        assert str(video) in out['review_paths']
        assert out['rolled_back'] == 0 and out['status'] == 'partial', (
            out['status'], out['rolled_back'], video.read_bytes())
    else:
        assert out['rolled_back'] == 1 and video.read_bytes() == b'orig'


@pytest.mark.parametrize('missing_size', [False, True])
@pytest.mark.parametrize('published', [False, True])
def test_legacy_identity_with_no_size_or_hash(tmp_path, missing_size, published):
    """Only a key and mtime survive. An incomplete old record cannot prove size."""
    db = prepare_library_database(state_dir=tmp_path / 'state')
    try:
        src, dst = tmp_path / 'source.mp4', tmp_path / 'moved.mp4'
        with src.open('wb') as f:
            f.truncate(17 * 1024**2)
        before = fingerprint_file(src)
        assert before['file_key'] and before['mtime_ns'] and not before.get('sha256')
        expected = {'exists': True, 'size': before['size']}
        if missing_size:
            before.pop('size')
            expected.pop('size')
        src.rename(dst)
        with dst.open('ab') as f:
            f.write(b'xx')
        os.utime(dst, ns=(dst.stat().st_atime_ns, before['mtime_ns']))
        assert dst.stat().st_mtime_ns == before['mtime_ns']
        now = 1_700_000_000
        with db.write() as conn:
            conn.execute(
                'INSERT INTO actions (action_id, item_id, action_type, idempotency_key, status, '
                'attempt, checkpoint_json, intent_at, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                ('act', 'i1', 'ingest', 'k', 'intent', 1, '{}', now, now, now))
            conn.execute(
                'INSERT INTO file_changes (change_id, action_id, item_id, path, target_path, '
                'change_type, before_json, expected_json, status, seq, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                ('ch', 'act', 'i1', str(src), str(dst), 'rename_file',
                 json.dumps(before), json.dumps(expected), 'intent', 1, now, now))
            if published:
                conn.execute("UPDATE file_changes SET status='published', after_json=? WHERE change_id='ch'",
                             (json.dumps(before),))
        recovery.reconcile_library(db, root=tmp_path)
        status = db.connection().execute("SELECT status FROM actions WHERE action_id='act'").fetchone()[0]
        assert status == 'needs_review'
        count = db.connection().execute('SELECT COUNT(*) FROM events').fetchone()[0]
        recovery.reconcile_library(db, root=tmp_path)
        assert db.connection().execute('SELECT COUNT(*) FROM events').fetchone()[0] == count
        assert db.connection().execute('SELECT status FROM actions').fetchone()[0] == 'needs_review'
    finally:
        db.close()


@pytest.mark.parametrize('interleave', [False, True])
def test_cropper_deduplicates_per_run_even_when_interleaved(tmp_path, interleave):
    a, b = [tx.create_task_context(root=tmp_path, cfg=copy.deepcopy(Cfg()), run_id=i)
            for i in ('run-a', 'run-b')]
    report = CropReport('slimeface', 'default', 'fallback', 'module_missing')
    logger = Mock()
    cropper.reset_crop_report_state()
    try:
        for task in ([a, b, a, b] if interleave else [a, a, b, b]):
            with tx.task_scope(task):
                cropper.report_crop_outcome(report, logger)
        assert logger.warning.call_count == 2
    finally:
        a.close()
        b.close()
        cropper.reset_crop_report_state()


def test_docker_python_heredoc_passes_stdin():
    """Static workflow check only. A real container test is still required."""
    workflow = Path(naming.__file__).resolve().parents[2] / '.github/workflows/docker-build.yml'
    data = yaml.safe_load(workflow.read_text(encoding='utf-8'))
    assert set(data['jobs']) == {'verify-image'}
    assert set(data.get('on', data.get(True))) == {'workflow_dispatch'}
    assert 'docker push' not in workflow.read_text(encoding='utf-8')
    assert all(step.get('with', {}).get('push', False) is False
               for step in data['jobs']['verify-image']['steps'])
    found = False
    for job in data['jobs'].values():
        for step in job.get('steps', []):
            command = step.get('run', '').replace(chr(92) + chr(10), ' ')
            for line in command.splitlines():
                if not (re.search(r'\bdocker\s+run\b', line) and '<<' in line
                        and 'python' in line and re.search(r'\s-\s*<<', line)):
                    continue
                found = True
                args = shlex.split(line.split('<<')[0])
                assert any(arg in ('--interactive', '--interactive=true')
                           or re.fullmatch(r'-[a-zA-Z]*i[a-zA-Z]*', arg)
                           for arg in args), 'docker run must pass the here-document to python -'
    assert found


def test_concurrent_crop_reports_share_task_state(tmp_path):
    task = tx.create_task_context(root=tmp_path, cfg=copy.deepcopy(Cfg()))
    report = CropReport('slimeface', 'default', 'fallback', 'module_missing')
    logger = Mock()

    def emit(_):
        with tx.task_scope(task.with_changes()):
            return cropper.report_crop_outcome(report, logger)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert sum(pool.map(emit, range(64))) == 1
        assert logger.warning.call_count == 1 and task.crop_report_keys
    finally:
        task.close()
    assert not task.crop_report_keys


@pytest.mark.parametrize('field', ['size', 'mtime_ns', 'sha256'])
def test_conflicting_legacy_evidence(tmp_path, field):
    target = tmp_path / 'file'
    target.write_bytes(b'original')
    fp = fingerprint_file(target)
    row = dict(target_path=str(target), expected=fp, after=fp, before={**fp, field: 0 if field != 'sha256' else 'f'*64})
    assert not recovery._rename_identity_matches(row)


def test_javshelf_windows_only_build():
    workflow = Path(naming.__file__).resolve().parents[2] / '.github/workflows/cx_freeze.yml'
    jobs = yaml.safe_load(workflow.read_text(encoding='utf-8'))['jobs']
    assert set(jobs) == {'build'}
    assert jobs['build']['strategy']['matrix']['os'] == ['windows-latest']
