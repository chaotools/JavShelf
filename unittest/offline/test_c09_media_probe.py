"""C09 FFprobe 只读探测缓存与只读重复检测离线测试（media_probe）。"""
import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from javsp.core.transaction import CancelToken
from javsp.library import duplicates as dup_mod
from javsp.services import probe as probe_mod
from javsp.storage import db as storage_db


def _sample_probe_data(width=1920, height=1080):
    return {
        'format': {
            'filename': 'x.mp4', 'format_name': 'mp4', 'duration': '123.456',
            'size': '1000', 'bit_rate': '800000',
        },
        'streams': [
            {'index': 0, 'codec_type': 'video', 'codec_name': 'h264',
             'width': width, 'height': height, 'duration': '123.456',
             'bit_rate': '700000', 'tags': {'language': 'jpn'}, 'disposition': {'default': 1}},
            {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac',
             'channels': 2, 'channel_layout': 'stereo', 'bit_rate': '128000',
             'tags': {'language': 'jpn', 'title': 'Japanese'}, 'disposition': {}},
            {'index': 2, 'codec_type': 'subtitle', 'codec_name': 'ass',
             'tags': {'language': 'chi', 'title': '简体'}, 'disposition': {'default': 1}},
        ],
    }


def test_probe_degrades_without_ffprobe_and_caches_by_file_identity(tmp_path, monkeypatch):
    media = tmp_path / 'ABC-123.mp4'
    media.write_bytes(b'video-bytes-123' * 100)
    monkeypatch.delenv('JAVSP_FFPROBE', raising=False)
    monkeypatch.setattr(probe_mod, 'find_ffprobe', lambda binary=None: None)
    degraded = probe_mod.probe_media(str(media))
    assert degraded['available'] is False and degraded['degraded'] is True
    assert degraded['error'] == 'ffprobe_missing'
    assert degraded['streams'] == [] and degraded['summary']['duration'] is None

    db = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    try:
        calls = []

        def runner(cmd, timeout, cancel_token):
            calls.append(cmd)
            return _sample_probe_data()

        first = probe_mod.probe_part(db, str(media), part_id='part-1', runner=runner,
                                     ffprobe='ffprobe-fake')
        assert first['available'] is True and first['cached'] is False
        assert first['summary']['duration'] == pytest.approx(123.456)
        assert first['summary']['width'] == 1920 and first['summary']['height'] == 1080
        assert first['summary']['video_codec'] == 'h264'
        assert first['summary']['audio_count'] == 1
        assert first['summary']['subtitle_count'] == 1
        assert first['summary']['audio_streams'][0]['codec'] == 'aac'
        assert first['summary']['subtitle_streams'][0]['language'] == 'chi'
        assert len(calls) == 1
        stored = probe_mod.list_media_streams(db, part_id='part-1')
        assert len(stored) == 3  # video + audio + subtitle（format 行不列出）
        assert {s['codec_type'] for s in stored} == {'video', 'audio', 'subtitle'}

        second = probe_mod.probe_part(db, str(media), part_id='part-1', runner=runner,
                                      ffprobe='ffprobe-fake')
        assert second['cached'] is True and len(calls) == 1
        assert second['summary'] == first['summary']

        # 同一 part_id 对应文件变化后重新探测
        time.sleep(0.01)
        media.write_bytes(b'changed-bytes!!' * 100)
        third = probe_mod.probe_part(db, str(media), part_id='part-1', runner=runner,
                                     ffprobe='ffprobe-fake')
        assert third['cached'] is False and len(calls) == 2
        assert third['size'] == len(b'changed-bytes!!' * 100)
    finally:
        db.close()


def test_probe_timeout_and_cancel_terminate_process(tmp_path):
    script = 'import time; time.sleep(5)'
    cmd = [os.sys.executable, '-c', script]
    start = time.monotonic()
    with pytest.raises(probe_mod.ProbeTimeoutError):
        probe_mod._default_runner(cmd, timeout=0.15)
    assert time.monotonic() - start < 2.0

    token = CancelToken()

    def cancel_soon():
        time.sleep(0.1)
        token.cancel()

    import threading
    thread = threading.Thread(target=cancel_soon)
    thread.start()
    start = time.monotonic()
    with pytest.raises(probe_mod.ProbeCancelledError):
        probe_mod._default_runner(cmd, timeout=5, cancel_token=token)
    thread.join(2)
    assert time.monotonic() - start < 2.0

    # probe_media 透传超时异常
    media = tmp_path / 'x.mp4'
    media.write_bytes(b'video')
    with pytest.raises(probe_mod.ProbeTimeoutError):
        probe_mod.probe_media(
            str(media), ffprobe='fake',
            runner=lambda c, t, k: (_ for _ in ()).throw(probe_mod.ProbeTimeoutError('t')))


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_state(root):
    result = {}
    for p in sorted(Path(root).rglob('*')):
        if p.is_file():
            st = p.stat()
            result[p.relative_to(root).as_posix()] = (_sha(p), st.st_mtime_ns, st.st_size)
    return result


def test_duplicates_hardlinks_same_size_subtitles_edits_and_parts(tmp_path):
    root = tmp_path / 'media'
    root.mkdir()
    payload = b'A' * 4096
    a = root / 'work1' / 'A.mp4'
    b = root / 'work2' / 'B.mp4'
    for p in (a, b):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
    hardlink = root / 'work1' / 'A-link.mp4'
    os.link(a, hardlink)

    # 同大小不同内容
    d = root / 'diff1.mp4'
    e = root / 'diff2.mp4'
    d.write_bytes(b'C' * 4096)
    e.write_bytes(b'D' * 4096)
    # 字幕版：视频字节相同但存在不同字幕侧车文件
    sub = root / 'subbed' / 'S.mp4'
    sub.parent.mkdir()
    sub.write_bytes(payload)
    (sub.parent / 'S.ass').write_text('subtitle content', encoding='utf-8')
    # 剪辑版：同大小不同内容
    edited = root / 'edited' / 'E.mp4'
    edited.parent.mkdir()
    edited.write_bytes(b'X' * 2048 + b'Y' * 2048)
    # 分片：同一 item 的两个分片内容故意相同，也不能被判完全重复
    part1 = root / 'parts' / 'CD1.mp4'
    part2 = root / 'parts' / 'CD2.mp4'
    part1.parent.mkdir()
    part1.write_bytes(b'P' * 4096)
    part2.write_bytes(b'P' * 4096)

    before = _tree_state(root)
    report = dup_mod.find_duplicates(paths=[a, b, hardlink, d, e, sub, edited])
    assert report['ok'] is True and report['read_only'] is True
    assert _tree_state(root) == before

    hardlink_groups = report['hardlink_groups']
    assert any(set(g['paths']) == {str(a), str(hardlink)} for g in hardlink_groups)
    dup_groups = report['duplicates']
    # A/B 是两份物理相同内容；hardlink 与 A 同物理，不额外增加空间
    group = next(g for g in dup_groups if str(a) in g['paths'] and str(b) in g['paths'])
    assert group['copies'] == 2
    assert group['reclaimable_bytes'] == 4096
    assert report['reclaimable_bytes'] == 4096
    assert not any(str(d) in g['paths'] and str(e) in g['paths'] for g in dup_groups)
    assert not any(str(sub) in g['paths'] for g in dup_groups)
    assert not any(str(edited) in g['paths'] for g in dup_groups)

    # 同一作品的分片即使字节相同也不算重复
    db = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    try:
        now = 1700000000
        with db.write() as conn:
            conn.execute(
                'INSERT INTO works (work_id, id_type, id_value, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?)', ('w-parts', 'dvdid', 'ABC-123', now, now))
            conn.execute(
                'INSERT INTO items (item_id, work_id, version_key, data_src, dvdid, title, '
                'dir_path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                ('i-parts', 'w-parts', 'v1', 'normal', 'ABC-123', 'T', str(part1.parent),
                 now, now))
            for idx, path in enumerate((part1, part2)):
                conn.execute(
                    'INSERT INTO parts (part_id, item_id, part_index, path, rel_path, size, '
                    'missing, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)',
                    (f'p-{idx}', 'i-parts', idx, str(path), path.name, path.stat().st_size,
                     now, now))
        report2 = dup_mod.find_duplicates(db=db, root=root)
        assert not report2['duplicates']
        assert report2['reclaimable_bytes'] == 0
    finally:
        db.close()
