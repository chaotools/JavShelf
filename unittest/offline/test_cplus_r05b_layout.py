"""R05b：批量改名执行期间外部变化与安全回滚（附录 B2 五组场景及目标消失）。"""
import copy
import os
from pathlib import Path

import pytest

from javsp.config import Cfg
from javsp.core import scheduler, transaction as tx
from javsp.library import naming


def _preview(root, video):
    meta = {'dvdid': 'ABC-123', 'title': 'Title', 'actress': ['Actor']}
    return naming.preview_jellyfin_layout([
        {'label': 'ABC-123', 'metadata': meta, 'parts': [video], 'dir': video.parent}
    ], copy.deepcopy(Cfg()), root)


def _snapshot(folder):
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}


def _setup(tmp_path):
    folder = tmp_path / '[ABC-123] Title'
    folder.mkdir()
    video = folder / 'old.mp4'
    video.write_bytes(b'orig')
    sub = folder / 'old.zh.srt'
    sub.write_bytes(b'subs')
    preview = _preview(tmp_path, video)
    assert [a['kind'] for a in preview['actions']] == ['video', 'subtitle']
    target_video = Path(preview['actions'][0]['dst'])
    target_sub = Path(preview['actions'][1]['dst'])
    return folder, video, sub, preview, target_video, target_sub


def _run_with_injection(monkeypatch, preview, inject, trigger_path=None):
    original = tx.rename_path_no_overwrite
    original_fp = naming.fingerprint_file
    calls = []
    state = {'moved': False, 'injected': False}

    def wrapper(src, dst):
        result = original(src, dst)
        calls.append((str(src), str(dst)))
        state['moved'] = True
        return result

    def fp_wrapper(path, *args, **kwargs):
        if (inject is not None and state['moved'] and not state['injected']
                and (trigger_path is None or Path(path) == trigger_path)):
            state['injected'] = True
            inject()
        return original_fp(path, *args, **kwargs)

    monkeypatch.setattr(tx, 'rename_path_no_overwrite', wrapper)
    monkeypatch.setattr(naming, 'fingerprint_file', fp_wrapper)
    result = naming.apply_jellyfin_layout(preview, confirm=True)
    assert inject is None or state['injected']
    return result, calls


def test_normal_control_moves_both_files(tmp_path, monkeypatch):
    folder, video, sub, preview, target_video, target_sub = _setup(tmp_path)
    result, calls = _run_with_injection(monkeypatch, preview, None)
    assert result['ok'] is True and result['status'] == 'applied'
    assert len(result['applied']) == 2 and len(calls) == 2
    assert _snapshot(folder) == {
        '[ABC-123] Title.mp4': b'orig', '[ABC-123] Title.zh.srt': b'subs'}
    assert not result.get('unrecovered')


def test_replaced_second_source_is_not_renamed_and_first_is_restored(tmp_path, monkeypatch):
    folder, video, sub, preview, target_video, target_sub = _setup(tmp_path)

    def inject():
        sub.write_bytes(b'new!')

    result, calls = _run_with_injection(monkeypatch, preview, inject, sub)
    assert result['ok'] is False and result['status'] == 'failed'
    assert result['rolled_back'] == 1 and result['applied'] == []
    assert len(calls) == 2  # 仅 A 的前进与回滚，B 未被移动
    snap = _snapshot(folder)
    assert snap == {'old.mp4': b'orig', 'old.zh.srt': b'new!'}
    assert not target_video.exists() and not target_sub.exists()
    assert any('已变化或被替换' in e.get('error', '') for e in result['errors'])
    assert [p['src'] for p in result['pending']] == [str(sub)]


def test_plain_rollback_keeps_external_target(tmp_path, monkeypatch):
    folder, video, sub, preview, target_video, target_sub = _setup(tmp_path)

    def inject():
        target_sub.write_bytes(b'late')

    result, calls = _run_with_injection(monkeypatch, preview, inject, sub)
    assert result['ok'] is False and result['status'] == 'failed'
    assert result['rolled_back'] == 1 and result['applied'] == []
    assert len(calls) == 2  # A 前进 + A 回滚，B 未移动
    assert _snapshot(folder) == {
        'old.mp4': b'orig', 'old.zh.srt': b'subs', '[ABC-123] Title.zh.srt': b'late'}
    assert result['unrecovered'] == []


def test_replaced_target_is_not_moved_back_and_reports_partial(tmp_path, monkeypatch):
    folder, video, sub, preview, target_video, target_sub = _setup(tmp_path)

    def inject():
        target_sub.write_bytes(b'late')
        tmp = folder / 'tmp.bin'
        tmp.write_bytes(b'new!')
        os.replace(tmp, target_video)

    result, calls = _run_with_injection(monkeypatch, preview, inject, sub)
    assert result['ok'] is False and result['status'] == 'partial'
    assert result['rolled_back'] == 0
    assert len(calls) == 1
    assert [a['dst'] for a in result['applied']] == [str(target_video)]
    assert [u['reason'] for u in result['unrecovered']] == ['target_identity_mismatch']
    assert _snapshot(folder) == {
        '[ABC-123] Title.mp4': b'new!', '[ABC-123] Title.zh.srt': b'late',
        'old.zh.srt': b'subs'}
    assert str(target_video) in result['review_paths']
    assert str(video) in result['review_paths']
    assert str(target_sub) in result['review_paths']


def test_reoccupied_source_is_not_overwritten_and_reports_partial(tmp_path, monkeypatch):
    folder, video, sub, preview, target_video, target_sub = _setup(tmp_path)

    def inject():
        target_sub.write_bytes(b'late')
        video.write_bytes(b'other')

    result, calls = _run_with_injection(monkeypatch, preview, inject, sub)
    assert result['ok'] is False and result['status'] == 'partial'
    assert result['rolled_back'] == 0
    assert [a['dst'] for a in result['applied']] == [str(target_video)]
    assert [u['reason'] for u in result['unrecovered']] == ['source_occupied']
    assert _snapshot(folder) == {
        'old.mp4': b'other', 'old.zh.srt': b'subs',
        '[ABC-123] Title.mp4': b'orig', '[ABC-123] Title.zh.srt': b'late'}
    assert str(target_video) in result['review_paths']
    assert str(video) in result['review_paths']


def test_missing_target_during_rollback_is_reported_unrecovered(tmp_path, monkeypatch):
    folder, video, sub, preview, target_video, target_sub = _setup(tmp_path)

    def inject():
        target_sub.write_bytes(b'late')
        target_video.unlink()

    result, calls = _run_with_injection(monkeypatch, preview, inject, sub)
    assert result['status'] == 'partial' and result['rolled_back'] == 0
    assert [u['reason'] for u in result['unrecovered']] == ['target_missing']
    assert _snapshot(folder) == {'old.zh.srt': b'subs', '[ABC-123] Title.zh.srt': b'late'}


def test_layout_execution_holds_library_commit_lock(tmp_path, monkeypatch):
    folder, video, sub, preview, target_video, target_sub = _setup(tmp_path)
    original = tx.rename_path_no_overwrite
    observed = []

    def wrapper(src, dst):
        result = original(src, dst)
        lock = scheduler.library_commit_lock(tmp_path)
        # 同线程 RLock 可重入；验证其它线程在提交区内无法取得同库锁
        import threading
        acquired = []

        def try_acquire():
            ok = lock.acquire(blocking=False)
            if ok:
                lock.release()
            acquired.append(ok)

        worker = threading.Thread(target=try_acquire)
        worker.start()
        worker.join(2)
        observed.append(acquired[0] if acquired else None)
        return result

    monkeypatch.setattr(tx, 'rename_path_no_overwrite', wrapper)
    result = naming.apply_jellyfin_layout(preview, confirm=True)
    assert result['status'] == 'applied'
    assert observed and all(v is False for v in observed)
