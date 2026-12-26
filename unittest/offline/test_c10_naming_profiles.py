"""C10 Jellyfin 可选命名模板预览与确认离线测试（naming_profiles）。"""
import copy
from pathlib import Path

import pytest

from javsp.config import Cfg
from javsp.library import naming as naming_mod


def _cfg(**overrides):
    cfg = Cfg()
    for owner, name, value in overrides.get('settings', []):
        vars(owner)[name] = value
    return cfg


def _touch(path, data=b'x'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_default_profile_keeps_existing_names(tmp_path):
    cfg = copy.deepcopy(Cfg())
    assert naming_mod.naming_profile(cfg) == 'default'
    metadata = {'dvdid': 'ABC-123', 'title': '示例标题', 'actress': ['演员']}
    names = naming_mod.expected_video_names(metadata, ['a.mp4'], cfg)
    assert names == ['ABC-123.mp4']
    names2 = naming_mod.expected_video_names(metadata, ['a.mp4', 'b.mp4'], cfg)
    assert names2 == ['ABC-123-CD1.mp4', 'ABC-123-CD2.mp4']
    assert naming_mod.jellyfin_media_filename('[ABC-123] 示例标题', ext='.mkv',
                                              version='1080p', part_total=2, part_index=1) \
        == '[ABC-123] 示例标题 - 1080p - CD1.mkv'


def test_single_version_subtitles_cd_parts_and_same_number_dirs(tmp_path):
    cfg = copy.deepcopy(Cfg())
    metadata = {'dvdid': 'ABC-123', 'title': '示例标题', 'actress': ['演员']}
    root = tmp_path
    # 单片 + 跨语言字幕
    dir_single = root / 'A' / '[ABC-123] 示例标题'
    old_video = dir_single / 'old.mp4'
    _touch(old_video, b'video')
    _touch(dir_single / 'old.zh.ass', b'sub-zh')
    _touch(dir_single / 'old.en.srt', b'sub-en')
    preview = naming_mod.preview_jellyfin_layout([
        {'label': 'single', 'metadata': metadata, 'parts': [old_video], 'dir': dir_single},
    ], cfg, root)
    targets = {(a['kind'], Path(a['dst']).name) for a in preview['actions']}
    assert ('subtitle', '[ABC-123] 示例标题.zh.ass') in targets
    assert ('subtitle', '[ABC-123] 示例标题.en.srt') in targets

    # 双版本：共享 NFO 且元数据相同允许；版本后缀区分
    dir_multi = root / 'B' / '[ABC-123] 示例标题'
    v1080 = dir_multi / '[ABC-123] 示例标题-1080p.mkv'
    v2160 = dir_multi / '[ABC-123] 示例标题-2160p.mkv'
    _touch(v1080, b'1')
    _touch(v2160, b'2')
    preview_multi = naming_mod.preview_jellyfin_layout([
        {'label': '1080p', 'metadata': metadata, 'parts': [v1080], 'dir': dir_multi,
         'version': '1080p'},
        {'label': '2160p', 'metadata': metadata, 'parts': [v2160], 'dir': dir_multi,
         'version': '2160p'},
    ], cfg, root)
    assert not preview_multi['conflicts']
    names = {Path(a['dst']).name for a in preview_multi['actions']}
    assert names == {'[ABC-123] 示例标题 - 1080p.mkv', '[ABC-123] 示例标题 - 2160p.mkv'}
    assert any(i['associated']['nfo'].get('shared') for i in preview_multi['items'])

    # CD1/CD2 分片 + 版本叠加
    dir_parts = root / 'C' / '[ABC-123] 示例标题'
    cd1 = dir_parts / '[ABC-123] cd1.mp4'
    cd2 = dir_parts / '[ABC-123] cd2.mp4'
    _touch(cd1, b'1')
    _touch(cd2, b'2')
    preview_parts = naming_mod.preview_jellyfin_layout([
        {'label': 'parts', 'metadata': metadata, 'parts': [cd1, cd2], 'dir': dir_parts,
         'version': '1080p'},
    ], cfg, root)
    names_parts = {Path(a['dst']).name for a in preview_parts['actions']}
    assert names_parts == {'[ABC-123] 示例标题 - 1080p - CD1.mp4',
                           '[ABC-123] 示例标题 - 1080p - CD2.mp4'}

    # 同号异目录：各自目录内前缀仍为各自父目录名
    dir_other = root / 'D' / '[ABC-123] 示例标题'
    other_video = dir_other / 'old.mp4'
    _touch(other_video, b'3')
    preview_same = naming_mod.preview_jellyfin_layout([
        {'label': 'other', 'metadata': metadata, 'parts': [other_video], 'dir': dir_other},
    ], cfg, root)
    assert [a['dst'] for a in preview_same['actions']] == [
        str(dir_other / '[ABC-123] 示例标题.mp4')]
    assert not preview_same['conflicts']


def test_confirmation_shared_nfo_conflict_and_path_length(tmp_path):
    cfg = copy.deepcopy(Cfg())
    metadata1 = {'dvdid': 'ABC-123', 'title': '标题一', 'actress': ['演员']}
    metadata2 = {'dvdid': 'ABC-123', 'title': '标题二', 'actress': ['演员']}
    shared_dir = tmp_path / '[ABC-123] 标题一'
    v1 = shared_dir / 'one-1080p.mp4'
    v2 = shared_dir / 'two-2160p.mp4'
    _touch(v1, b'1')
    _touch(v2, b'2')
    before = {p.name: p.read_bytes() for p in shared_dir.iterdir()}
    preview = naming_mod.preview_jellyfin_layout([
        {'label': 'v1', 'metadata': metadata1, 'parts': [v1], 'dir': shared_dir,
         'version': '1080p'},
        {'label': 'v2', 'metadata': metadata2, 'parts': [v2], 'dir': shared_dir,
         'version': '2160p'},
    ], cfg, tmp_path)
    assert any(c['type'] == 'shared_nfo_conflict' for c in preview['conflicts'])
    assert preview['ok'] is False
    # 未确认/有冲突都不改名
    not_confirmed = naming_mod.apply_jellyfin_layout(preview)
    assert not_confirmed['status'] == 'confirmation_required' and not not_confirmed['applied']
    blocked = naming_mod.apply_jellyfin_layout(preview, confirm=True)
    assert blocked['status'] == 'blocked' and not blocked['applied']
    assert {p.name: p.read_bytes() for p in shared_dir.iterdir()} == before

    # 无冲突时仍需确认，确认后才改名
    clean_dir = tmp_path / '[XYZ-999] 单个'
    src = clean_dir / 'old.mp4'
    _touch(src, b'movie')
    clean_preview = naming_mod.preview_jellyfin_layout([
        {'label': 'clean', 'metadata': {'dvdid': 'XYZ-999', 'title': '单个', 'actress': ['演员']},
         'parts': [src], 'dir': clean_dir},
    ], cfg, tmp_path)
    assert not clean_preview['conflicts']
    r0 = naming_mod.apply_jellyfin_layout(clean_preview)
    assert r0['ok'] is False and r0['status'] == 'confirmation_required'
    assert src.exists()
    r1 = naming_mod.apply_jellyfin_layout(clean_preview, confirm=True)
    assert r1['ok'] is True and r1['status'] == 'applied'
    assert not src.exists()
    assert (clean_dir / '[XYZ-999] 单个.mp4').read_bytes() == b'movie'

    # 路径长度限制触发冲突并阻止应用
    cfg_long = copy.deepcopy(Cfg())
    object.__setattr__(cfg_long.summarizer.path, 'length_maximum', 20)
    long_dir = tmp_path / 'long-directory-name' / '[LONG-001] 超长路径标题'
    long_src = long_dir / 'old.mp4'
    _touch(long_src, b'1')
    long_preview = naming_mod.preview_jellyfin_layout([
        {'label': 'long', 'metadata': {'dvdid': 'LONG-001', 'title': '超长路径标题',
                                       'actress': ['演员']},
         'parts': [long_src], 'dir': long_dir},
    ], cfg_long, tmp_path)
    assert any(c['type'] == 'path_too_long' for c in long_preview['conflicts'])
    r2 = naming_mod.apply_jellyfin_layout(long_preview, confirm=True)
    assert r2['status'] == 'blocked' and long_src.exists()
