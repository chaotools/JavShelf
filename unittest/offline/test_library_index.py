"""B01 媒体、分片与版本索引离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_library_index.py
只使用临时目录、合成视频与本地 JSON/NFO，不访问网络。
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _maintenance_helpers import close_env, configure_cfg, default_metadata, tree_hashes

from javsp.library import index as index_mod
from javsp.storage import db as storage_db


def test_same_code_versions_parts_and_hardlinks(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    v1 = root / 'v1'
    v2 = root / 'v2'
    parts = root / 'parts'
    hl = root / 'hl'
    for folder in (v1, v2, parts, hl):
        folder.mkdir(parents=True)
    (v1 / 'ABC-123.mp4').write_bytes(b'first-version' * 10)
    (v2 / 'ABC-123.mp4').write_bytes(b'second-version' * 10)
    (v1 / 'movie.json').write_text(json.dumps(default_metadata(title='版本一'), ensure_ascii=False),
                                   encoding='utf-8')
    (v2 / 'movie.json').write_text(json.dumps(default_metadata(title='版本二'), ensure_ascii=False),
                                   encoding='utf-8')
    (parts / 'XYZ-456.CD2.mp4').write_bytes(b'part-two' * 10)
    (parts / 'XYZ-456.CD1.mp4').write_bytes(b'part-one' * 10)
    os.link(v1 / 'ABC-123.mp4', hl / 'ABC-123.mp4')

    before = tree_hashes(root)
    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, root)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        result = index_mod.sync_library_index(db, root, cfg=cfg)
        assert result['available'] is True
        assert tree_hashes(root) == before  # 建索引只读，不改媒体目录

        items = index_mod.list_items(db)
        abc_items = [i for i in items if i.get('dvdid') == 'ABC-123']
        # 同号多版本互不覆盖：两个目录各自保留版本，另加一个硬链接目录
        assert len([i for i in items if i['title'] == '版本一']) == 1
        assert len([i for i in items if i['title'] == '版本二']) == 1
        assert len({i['item_id'] for i in abc_items}) == len(abc_items)
        assert len({i['work_id'] for i in abc_items}) == 1
        assert len(abc_items) == 3

        # 分片顺序保留：CD1 在 CD2 前
        part_item = next(i for i in items if any(p['path'].endswith('XYZ-456.CD1.mp4')
                                                 for p in i['parts']))
        names = [os.path.basename(p['path']) for p in part_item['parts']]
        assert names == ['XYZ-456.CD1.mp4', 'XYZ-456.CD2.mp4']
        assert [p['part_index'] for p in part_item['parts']] == [0, 1]

        # 硬链接识别为同一物理文件：file_key 相同，物理占用只计一次
        v1_item = next(i for i in items if os.path.basename(i['dir_path']) == 'v1')
        hl_item = next(i for i in items if os.path.basename(i['dir_path']) == 'hl')
        assert v1_item['parts'][0]['file_key'] == hl_item['parts'][0]['file_key']
        assert result['hardlink_groups'] >= 1
        assert result['unique_physical_files'] < result['parts']
        assert result['unique_storage_bytes'] < result['total_bytes']
        groups = index_mod.physical_files(db)
        same = [paths for paths in groups.values() if len(paths) == 2]
        assert any({os.path.basename(p['path']) for p in g} == {'ABC-123.mp4'} for g in same)
    finally:
        close_env(type('E', (), {'db': db})())


def test_rename_reuses_item_id_and_missing_part_kept(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    folder = root / 'v1'
    folder.mkdir(parents=True)
    (folder / 'ABC-123.mp4').write_bytes(b'video' * 20)
    (folder / 'movie.json').write_text(json.dumps(default_metadata()), encoding='utf-8')
    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, root)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        first = index_mod.sync_library_index(db, root, cfg=cfg)
        item_id = next(i for i in first['items'] if i['dvdid'] == 'ABC-123')['item_id']

        # 文件改名后沿用已有 ID
        os.rename(folder, root / 'v1-renamed')
        second = index_mod.sync_library_index(db, root, cfg=cfg)
        moved = next(i for i in second['items'] if i['dvdid'] == 'ABC-123')
        assert moved['item_id'] == item_id
        assert os.path.basename(moved['dir_path']) == 'v1-renamed'
        assert second['new_items'] == 0

        # 删除视频后保留记录并标记缺失，供体检发现
        os.remove(root / 'v1-renamed' / 'ABC-123.mp4')
        third = index_mod.sync_library_index(db, root, cfg=cfg)
        missing_item = next(i for i in third['items'] if i['item_id'] == item_id)
        assert missing_item['parts']
        assert missing_item['parts'][0]['missing'] == 1
        assert third['missing_parts'] == 1
    finally:
        db.close()


def test_mount_unavailable_does_not_clear_existing_index(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    folder = root / 'ABC-123'
    folder.mkdir(parents=True)
    (folder / 'ABC-123.mp4').write_bytes(b'video' * 20)
    (folder / 'movie.json').write_text(json.dumps(default_metadata()), encoding='utf-8')
    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, root)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        first = index_mod.sync_library_index(db, root, cfg=cfg)
        item_ids = {i['item_id'] for i in first['items']}
        assert item_ids

        os.rename(root, tmp_path / 'offline')
        offline = index_mod.sync_library_index(db, root, cfg=cfg)
        assert offline['available'] is False
        assert offline['error'] == 'library_unavailable'
        assert any(issue['code'] == 'library_unavailable' for issue in offline['issues'])
        # 原记录保持不变
        assert {i['item_id'] for i in index_mod.list_items(db)} == item_ids
        summary = index_mod.library_summary(db)
        assert summary['items'] == len(item_ids)
        assert summary['missing_parts'] == 0
    finally:
        db.close()


def test_sidecar_only_and_corrupt_json_isolated(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    # 仅侧车（视频缺失）的旧条目仍可建立索引
    sidecar_only = root / 'missing-video' / '[DEF-456] 标题'
    sidecar_only.mkdir(parents=True)
    (sidecar_only / 'movie.json').write_text(
        json.dumps(default_metadata('DEF-456', title='缺视频'), ensure_ascii=False),
        encoding='utf-8')
    (sidecar_only / 'movie.nfo').write_text('<movie><title>DEF-456 缺视频</title></movie>',
                                             encoding='utf-8')
    # 坏 JSON 不影响其他影片入索引
    bad_dir = root / 'bad-json'
    bad_dir.mkdir()
    (bad_dir / 'ABC-123.mp4').write_bytes(b'video')
    (bad_dir / 'movie.json').write_text('{bad json', encoding='utf-8')
    good_dir = root / 'good'
    good_dir.mkdir()
    (good_dir / 'GHI-789.mp4').write_bytes(b'video2')
    (good_dir / 'movie.json').write_text(json.dumps(default_metadata('GHI-789')), encoding='utf-8')

    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, root)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        result = index_mod.sync_library_index(db, root, cfg=cfg)
        assert result['available'] is True
        assert any(issue['code'] == 'json_corrupt' for issue in result['issues'])
        items = index_mod.list_items(db)
        by_dir = {os.path.basename(i['dir_path']): i for i in items}
        assert 'good' in by_dir and by_dir['good']['dvdid'] == 'GHI-789'
        assert 'bad-json' in by_dir  # 从实际文件建立索引
        sidecar = next(i for i in items if i['item_id'] != by_dir.get('bad-json', {}).get('item_id')
                       and not i['parts'])
        assert sidecar['dvdid'] == 'DEF-456'
        assert sidecar['parts'] == []
    finally:
        db.close()


def test_same_code_non_slice_files_in_same_dir_are_separate_versions(tmp_path, monkeypatch):
    root = tmp_path / 'lib' / 'same-dir'
    root.mkdir(parents=True)
    (root / 'ABC-123.mp4').write_bytes(b'normal-version' * 8)
    (root / 'ABC-123-uncensored.mp4').write_bytes(b'uncensored-version' * 8)
    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, tmp_path / 'lib')
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        result = index_mod.sync_library_index(db, tmp_path / 'lib', cfg=cfg)
        items = index_mod.list_items(db)
        assert len(items) == 2
        assert len({i['item_id'] for i in items}) == 2
        assert len({i['work_id'] for i in items}) == 1
        assert all(len(i['parts']) == 1 for i in items)
        assert any(issue['code'] == 'part_sequence_invalid' for issue in result['issues'])
    finally:
        db.close()
