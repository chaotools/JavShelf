"""B02 只读体检离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_library_health.py
覆盖关闭网络、目录只读、不可读/缺失/损坏区分、坏 JSON 隔离与各类问题编码。
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _maintenance_helpers import (
    close_env,
    configure_cfg,
    default_metadata,
    default_nfo,
    save_jpeg,
    tree_hashes,
)

from javsp.library import health as health_mod
from javsp.library import index as index_mod
from javsp.storage import db as storage_db


def _write_item(root, rel_dir, code, *, metadata=None, nfo=None, video=True,
                poster=True, fanart=True, video_bytes=b'video-data'):
    folder = root / rel_dir
    folder.mkdir(parents=True, exist_ok=True)
    if video:
        (folder / f'{code}.mp4').write_bytes(video_bytes)
    if metadata is not None:
        (folder / 'movie.json').write_text(
            json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
    if nfo is not None:
        (folder / 'movie.nfo').write_text(nfo, encoding='utf-8')
    if poster:
        save_jpeg(folder / 'poster.jpg', color=(80, 20, 40), size=(140, 200))
    if fanart:
        save_jpeg(folder / 'fanart.jpg')
    return folder


def _build_issue_library(tmp_path):
    root = tmp_path / 'lib'
    # 正常条目（用于确认坏 JSON 不影响其他影片）
    _write_item(
        root, '#整理完成/演员甲/[ABC-123] 中文标题', 'ABC-123',
        metadata=default_metadata(),
        nfo=default_nfo())
    extra = root / '#整理完成/演员甲/[ABC-123] 中文标题' / 'extrafanart'
    extra.mkdir()
    save_jpeg(extra / '0.jpg', size=(60, 40))

    # 坏 JSON
    bad_json = _write_item(
        root, '#整理完成/演员甲/[BAD-001] 坏JSON', 'BAD-001',
        metadata=default_metadata('BAD-001', title='坏JSON'),
        nfo=default_nfo('BAD-001', title='BAD-001 坏JSON'))
    (bad_json / 'movie.json').write_text('{not valid json', encoding='utf-8')

    # 损坏 NFO 与损坏图片合并验证
    corrupt = _write_item(
        root, '#整理完成/演员甲/[COR-001] 损坏', 'COR-001',
        metadata=default_metadata('COR-001', title='损坏'),
        nfo=default_nfo('COR-001', title='COR-001 损坏'))
    (corrupt / 'movie.nfo').write_text('<movie><title>broken', encoding='utf-8')
    (corrupt / 'poster.jpg').write_bytes(b'not-an-image')

    # 缺失视频（仅侧车）
    _write_item(
        root, '#整理完成/演员甲/[MIS-001] 缺视频', 'MIS-001',
        metadata=default_metadata('MIS-001', title='缺视频'),
        nfo=default_nfo('MIS-001', title='MIS-001 缺视频'), video=False)

    # 编号不一致：文件名 ABC-600，元数据 ABC-601
    _write_item(
        root, '#整理完成/演员甲/[ABC-601] 编号错', 'ABC-600',
        metadata=default_metadata('ABC-601', title='编号错'),
        nfo=default_nfo('ABC-600', title='ABC-600 编号错'))

    # 未翻译 + 头像缺失 + 命名偏差
    nfo_no_thumb = ('<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n'
                    '<movie><title>JPN 日本語タイトル</title><plot>日本語のあらすじ</plot>'
                    '<actor><name>日文名</name></actor><custom>keep</custom></movie>')
    _write_item(
        root, '#整理完成/演员甲/[JPN-001] 错名', 'JPN-001',
        metadata=default_metadata('JPN-001', title='日本語タイトル', plot='日本語のあらすじ',
                                  actress=['日文名']),
        nfo=nfo_no_thumb)

    # 分片缺号 CD1/CD3
    gap = root / '#整理完成/演员甲/[GAP-001] 分片缺号'
    gap.mkdir(parents=True)
    (gap / 'GAP-001.CD1.mp4').write_bytes(b'p1')
    (gap / 'GAP-001.CD3.mp4').write_bytes(b'p3')
    (gap / 'movie.json').write_text(json.dumps(default_metadata('GAP-001', title='分片缺号'),
                                                ensure_ascii=False), encoding='utf-8')
    (gap / 'movie.nfo').write_text(default_nfo('GAP-001', title='GAP-001 分片缺号'),
                                    encoding='utf-8')
    save_jpeg(gap / 'poster.jpg', size=(140, 200))
    save_jpeg(gap / 'fanart.jpg')

    # 孤立视频与空目录
    misc = root / 'misc'
    misc.mkdir()
    (misc / '无法识别视频.mp4').write_bytes(b'orphan')
    (root / 'empty-dir').mkdir()
    return root


def test_health_readonly_offline_and_issue_classification(tmp_path, monkeypatch):
    root = _build_issue_library(tmp_path)
    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, root)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        before = tree_hashes(root)
        # 关闭网络：任何网络连接直接失败
        import socket
        monkeypatch.setattr(socket, 'create_connection',
                            lambda *a, **kw: (_ for _ in ()).throw(AssertionError('网络被调用')))
        report = health_mod.check_library(root, db=db, cfg=cfg, mode='fast')
        assert report['read_only'] is True
        assert report['available'] is True
        assert tree_hashes(root) == before  # 媒体目录零写入
        by_code = report['summary']['by_code']
        codes = set(by_code)
        for expected in ('json_corrupt', 'nfo_corrupt', 'poster_corrupt', 'part_missing',
                         'id_mismatch', 'untranslated_title', 'untranslated_plot',
                         'actor_thumb_missing', 'part_sequence_gap', 'naming_deviation',
                         'orphan_file', 'empty_dir'):
            assert expected in codes, f'缺少问题编码 {expected}: {codes}'
        # 坏 JSON 条目仍然被检查，且正常条目也继续体检
        corrupt_issues = [i for i in report['issues']
                          if i['code'] == 'json_corrupt' and 'BAD-001' in (i['path'] or '')]
        assert corrupt_issues
        assert all(i.get('suggested_action') for i in report['issues'])
        assert all(i.get('evidence') is not None for i in report['issues'])
        # 每个问题有严重度
        assert report['summary']['errors'] > 0
        assert report['summary']['warnings'] > 0

        deep = health_mod.check_library(root, db=db, cfg=cfg, mode='deep')
        assert deep['mode'] == 'deep'
        assert tree_hashes(root) == before
        deep_codes = set(deep['summary']['by_code'])
        for expected in ('json_corrupt', 'nfo_corrupt', 'poster_corrupt', 'part_missing'):
            assert expected in deep_codes
    finally:
        db.close()


def test_health_distinguishes_missing_unreadable_and_corrupt(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    unreadable = _write_item(
        root, '#整理完成/演员甲/[UNR-001] 不可读', 'UNR-001',
        metadata=default_metadata('UNR-001', title='不可读'),
        nfo=default_nfo('UNR-001', title='UNR-001 不可读'))
    missing = _write_item(
        root, '#整理完成/演员甲/[MIS-002] 缺失', 'MIS-002',
        metadata=default_metadata('MIS-002', title='缺失'),
        nfo=default_nfo('MIS-002', title='MIS-002 缺失'))
    (missing / 'MIS-002.mp4').unlink()
    corrupt = _write_item(
        root, '#整理完成/演员甲/[COR-002] 损坏', 'COR-002',
        metadata=default_metadata('COR-002', title='损坏'),
        nfo=default_nfo('COR-002', title='COR-002 损坏'))
    (corrupt / 'COR-002.mp4').write_bytes(b'')
    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, root)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    real_stat = health_mod.os.stat

    def guarded_stat(path, *args, **kwargs):
        if str(path).lower().endswith('unr-001.mp4'):
            raise PermissionError('simulated unreadable')
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(health_mod.os, 'stat', guarded_stat)
    try:
        report = health_mod.check_library(root, db=db, cfg=cfg, mode='fast')
        issues_by_code = {}
        for issue in report['issues']:
            issues_by_code.setdefault(issue['code'], []).append(issue)
        assert any('UNR-001' in (i['path'] or '') for i in issues_by_code.get('part_unreadable', []))
        assert any('MIS-002' in (i['path'] or '') for i in issues_by_code.get('part_missing', []))
        assert any('COR-002' in (i['path'] or '') for i in issues_by_code.get('part_corrupt', []))
        # 三种状态编码互不混淆
        assert not any('UNR-001' in (i['path'] or '')
                       for i in issues_by_code.get('part_missing', []))
        assert not any('MIS-002' in (i['path'] or '')
                       for i in issues_by_code.get('part_corrupt', []))
    finally:
        db.close()


def test_health_without_database_never_writes_media_or_state(tmp_path, monkeypatch):
    root = _build_issue_library(tmp_path)
    cfg, _ = configure_cfg(monkeypatch, tmp_path, root)
    before = tree_hashes(root)
    state_dir = tmp_path / 'state'
    report = health_mod.check_library(root, db=None, cfg=cfg, mode='deep')
    assert report['read_only'] is True
    assert report['available'] is True
    assert tree_hashes(root) == before
    assert not (state_dir / 'library.db').exists()
    assert 'json_corrupt' in report['summary']['by_code']


def test_health_unavailable_library_keeps_index(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    folder = _write_item(
        root, '#整理完成/演员甲/[ABC-123] 中文标题', 'ABC-123',
        metadata=default_metadata(), nfo=default_nfo())
    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, root)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        first = index_mod.sync_library_index(db, root, cfg=cfg)
        item_ids = {i['item_id'] for i in first['items']}
        os.rename(root, tmp_path / 'offline')
        report = health_mod.check_library(root, db=db, cfg=cfg, mode='fast')
        assert report['available'] is False
        assert report['summary']['index_preserved'] is True
        assert report['summary']['items'] == len(item_ids)
        assert any(i['code'] == 'library_unavailable' for i in report['issues'])
        assert {i['item_id'] for i in index_mod.list_items(db)} == item_ids
    finally:
        db.close()
