"""V05：分片识别字符前缀行为、中文路径与两种编码模式对照。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from javsp.file import _common_char_prefix, _normalize_slice_files

REPO = Path(__file__).resolve().parents[2]
PROBE = REPO / 'unittest' / 'offline' / '_v05_encoding_probe.py'


def _names(paths):
    return [Path(p).name for p in paths]


def test_common_char_prefix_matches_character_semantics():
    assert _common_char_prefix([]) == ''
    assert _common_char_prefix(['ABC-123.mp4']) == 'ABC-123.mp4'
    assert _common_char_prefix(['ABC-123.CD1.mp4', 'ABC-123.CD2.mp4']) == 'ABC-123.CD'
    assert _common_char_prefix(['中文 空格 CD1.mp4', '中文 空格 CD2.mp4']) == '中文 空格 CD'
    assert _common_char_prefix(['ABC-1.mp4', 'XYZ-2.mp4']) == ''


def test_slice_normalization_matrix(tmp_path):
    def p(*parts):
        return str(tmp_path.joinpath(*parts))

    assert _names(_normalize_slice_files([p('ABC-123.CD1.mp4'), p('ABC-123.CD2.mp4')])) == [
        'ABC-123.CD1.mp4', 'ABC-123.CD2.mp4']
    assert _names(_normalize_slice_files([p('ABC-123.CD2.mp4'), p('ABC-123.CD1.mp4')])) == [
        'ABC-123.CD1.mp4', 'ABC-123.CD2.mp4']
    assert _names(_normalize_slice_files([
        p('ABC-123-2.mp4'), p('ABC-123-1.mp4'), p('ABC-123-3.mp4')])) == [
        'ABC-123-1.mp4', 'ABC-123-2.mp4', 'ABC-123-3.mp4']
    assert _names(_normalize_slice_files([
        p('ABC-123.CDc.mp4'), p('ABC-123.CDa.mp4'), p('ABC-123.CDb.mp4')])) == [
        'ABC-123.CDa.mp4', 'ABC-123.CDb.mp4', 'ABC-123.CDc.mp4']
    assert _names(_normalize_slice_files([
        p('ABC-123-02.mp4'), p('ABC-123-01.mp4')])) == [
        'ABC-123-01.mp4', 'ABC-123-02.mp4']
    assert _names(_normalize_slice_files([
        p('中文 空格 CD2.mp4'), p('中文 空格 CD1.mp4')])) == [
        '中文 空格 CD1.mp4', '中文 空格 CD2.mp4']
    # 单文件
    assert _names(_normalize_slice_files([p('ABC-123.mp4')])) == ['ABC-123.mp4']
    # 重复片、缺片、同号不同目录、不同版本、无公共前缀均不误分组
    assert _normalize_slice_files([p('ABC-123.CD1.mp4'), p('ABC-123.CD1.mp4')]) is None
    assert _normalize_slice_files([p('ABC-123.CD1.mp4'), p('ABC-123.CD3.mp4')]) is None
    assert _normalize_slice_files([
        p('a', 'ABC-123.CD1.mp4'), p('b', 'ABC-123.CD2.mp4')]) is None
    assert _normalize_slice_files([
        p('ABC-123-1080p.mp4'), p('ABC-123-2160p.mp4')]) is None
    assert _normalize_slice_files([p('ABC-1.mp4'), p('XYZ-2.mp4')]) is None


def test_deprecated_commonprefix_not_called(monkeypatch, tmp_path):
    def forbidden(*_args, **_kwargs):
        raise AssertionError('os.path.commonprefix 不应再被调用')

    monkeypatch.setattr(os.path, 'commonprefix', forbidden)
    ordered = _normalize_slice_files([
        str(tmp_path / 'ABC-123.CD2.mp4'), str(tmp_path / 'ABC-123.CD1.mp4')])
    assert _names(ordered) == ['ABC-123.CD1.mp4', 'ABC-123.CD2.mp4']


def _clean_env(utf8: bool):
    env = dict(os.environ)
    for key in ('PYTHONUTF8', 'PYTHONIOENCODING', 'PYTHONPATH'):
        env.pop(key, None)
    if utf8:
        env['PYTHONUTF8'] = '1'
    return env


def _run_probe(tmp_path, utf8):
    workdir = tmp_path / ('utf8' if utf8 else 'default')
    out = tmp_path / ('result-utf8.json' if utf8 else 'result-default.json')
    proc = subprocess.run(
        [sys.executable, str(PROBE), str(workdir), str(out)],
        cwd=str(REPO), env=_clean_env(utf8), capture_output=True, timeout=120)
    assert proc.returncode == 0, proc.stderr.decode('utf-8', errors='replace')[-2000:]
    return json.loads(out.read_text(encoding='utf-8')), workdir


def test_default_and_utf8_modes_preserve_chinese_outputs_and_no_duplicate_move(tmp_path):
    default, default_dir = _run_probe(tmp_path, utf8=False)
    utf8, utf8_dir = _run_probe(tmp_path, utf8=True)
    assert default['mode']['utf8_mode'] == 0
    assert default['mode']['preferred_encoding'].lower() in ('cp936', 'gbk', 'gb2312', 'cp1252')
    assert utf8['mode']['utf8_mode'] == 1
    assert utf8['mode']['preferred_encoding'].lower() == 'utf-8'

    assert default['config'] == utf8['config']
    assert default['config']['default_title'] == '#未知标题'
    assert default['config']['yaml_bytes_unchanged'] is True

    assert default['scan']['movies'] == utf8['scan']['movies']
    assert default['scan']['failed_files'] == utf8['scan']['failed_files']
    assert default['scan']['skipped_log'] == utf8['scan']['skipped_log']
    assert default['scan']['common_prefix'] == '中文 空格 CD'
    assert [Path(p).name for p in default['scan']['slice_check']] == [
        'ABC-123 CD1.mp4', 'ABC-123 CD2.mp4']
    assert default['scan']['movies'][0]['files'] == ['ABC-123 CD1.mp4', 'ABC-123 CD2.mp4']
    assert default['scan']['skipped_log']  # 小文件被跳过且记录

    assert default['naming']['default_names'] == ['ABC-123-CD1.mp4', 'ABC-123-CD2.mp4']
    assert default['naming']['default_names'] == utf8['naming']['default_names']
    assert default['naming']['conflicts'] == utf8['naming']['conflicts'] == []

    def _rel_actions(result, base):
        return [{'kind': a['kind'], 'src': a['src'],
                 'dst': Path(a['dst']).relative_to(base).as_posix()}
                for a in result['naming']['jellyfin_actions']]

    assert _rel_actions(default, default_dir) == _rel_actions(utf8, utf8_dir)
    assert any(a['kind'] == 'subtitle' and a['dst'].endswith('.zh.srt')
               for a in default['naming']['jellyfin_actions'])

    assert default['nfo'] == utf8['nfo']
    assert default['nfo']['title'] == 'ABC-123 中文 标题'
    assert default['nfo']['plot'] == '中文 简介'
    assert default['nfo']['actress'] == ['中文 演员']
    assert default['nfo']['director'] == '中文 导演'
    assert default['nfo']['producer'] == '中文 制作商'
    assert default['nfo']['decodes_utf8'] and not default['nfo']['has_bom']

    def _log_messages(result):
        return [line.split(' ', 2)[2] for line in result['log']['lines']]

    assert default['log']['decodes_utf8'] == utf8['log']['decodes_utf8'] is True
    assert _log_messages(default) == _log_messages(utf8)
    assert any('中文日志：整理完成 [ABC-123] 中文 标题' in line for line in default['log']['lines'])
    assert any('中文警告：路径 媒体 库' in line for line in default['log']['lines'])

    assert default['gui_log'] == utf8['gui_log']
    assert len(default['gui_log']['displayed']) == 2
    assert any('中文日志' in line for line in default['gui_log']['displayed'])

    for result in (default, utf8):
        runs = result['organize']['runs']
        assert runs[0]['scanned'] == 1 and runs[0]['processed'] == 1
        assert runs[1]['scanned'] == 0 and runs[1]['processed'] == 0
        assert result['organize']['tree_stable_after_second'] is True
        tree = runs[0]['tree']
        assert '#整理完成/中文 演员/[ABC-123] 中文 标题/ABC-123.mp4' in tree
        assert '#整理完成/中文 演员/[ABC-123] 中文 标题/movie.nfo' in tree
        assert len([p for p in tree if p.endswith('.mp4')]) == 1
    # movie.json 内记录封面绝对路径（含各模式独立工作目录），其余文件内容逐字节一致
    default_tree = {k: v for k, v in default['organize']['runs'][0]['tree'].items()
                    if not k.endswith('movie.json')}
    utf8_tree = {k: v for k, v in utf8['organize']['runs'][0]['tree'].items()
                 if not k.endswith('movie.json')}
    assert default_tree == utf8_tree
