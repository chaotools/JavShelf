"""B03 预览计划、字段保护与过期检测离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_plan_diff.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _maintenance_helpers import close_env, fake_downloader, make_library, tree_snapshot

from javsp.core import plan as plan_mod
from javsp.library import repair
from javsp.nfo import read_nfo_fields
from javsp.storage import jobs as jobs_mod


def test_preview_diff_paths_dependencies_and_no_media_writes(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    before = tree_snapshot(env.root)
    plan = repair.create_plan(
        env.db, env.root, env.cfg,
        selected=['fields:title', 'thumbs', 'fanart', 'rename'],
        proposed={env.item_id: {'title': '新标题'}})
    assert tree_snapshot(env.root) == before  # 预览不写媒体目录

    actions = plan['actions']
    types = [a['type'] for a in actions]
    assert 'update_fields' in types and 'update_actor_thumbs' in types
    assert 'fill_fanarts' in types and 'rename' in types
    field_action = next(a for a in actions if a['type'] == 'update_fields')
    title_diff = next(f for f in field_action['fields'] if f['field'] == 'title')
    assert title_diff['current'] == '中文标题'
    assert title_diff['proposed'] == '新标题'
    assert title_diff['status'] == 'change'
    for action in actions:
        assert action['risk'] in ('low', 'medium', 'high')
        assert action['estimated_requests'] >= 0
        assert action['estimated_time']['min_seconds'] <= action['estimated_time']['max_seconds']
        assert action['action_id']
    rename_action = next(a for a in actions if a['type'] == 'rename')
    # 显示所有文件与目录路径变化
    dir_mapping = next(p for p in rename_action['paths'] if p.get('kind') == 'directory')
    assert '新标题' in dir_mapping['dst']
    assert any(p.get('kind') == 'file' and p['dst'].endswith('movie.nfo')
               for p in rename_action['paths'])
    # 动作依赖：改名依赖前序字段/头像更新动作
    assert rename_action['depends_on']
    assert plan['summary']['actions'] == len(actions)
    assert plan['summary']['estimated_requests'] >= 2
    saved = plan_mod.load_plan(env.db, plan['plan_id'])
    assert saved['status'] == 'ready'
    # 应用后新标题与改名同时生效
    result = repair.apply_plan(env.db, plan, env.cfg, downloader=fake_downloader())
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    new_folder = env.root / '#整理完成' / '演员甲' / '[ABC-123] 新标题'
    assert new_folder.is_dir()
    fields = read_nfo_fields(new_folder / 'movie.nfo')
    assert fields['title'] == 'ABC-123 新标题'
    close_env(env)


def test_first_takeover_protects_unknown_nonempty_values_and_locks(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    # 首次接管：movie.json 改成新标题、NFO 仍是旧标题（非空未知来源）→ 受保护
    data = json.loads(env.json_path.read_text(encoding='utf-8'))
    data['title'] = '新标题'
    env.json_path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['nfo'])
    assert any(c.get('field') == 'title' and c.get('reason') == 'first_takeover_protected_value'
               for c in plan['conflicts'])
    nfo_before = env.nfo_path.read_bytes()
    result = repair.apply_plan(env.db, plan, env.cfg)
    assert result['ok'], result.get('errors')
    # 冲突字段未被覆盖；原本缺失的字段（如 ori_title）可以补全
    fields = read_nfo_fields(env.nfo_path)
    assert fields['title'] == 'ABC-123 中文标题'
    assert b'<custom>keep-me</custom>' in env.nfo_path.read_bytes()
    assert fields['ori_title'] == '日本語タイトル'

    # 人工锁定值：即使明确选择字段也不覆盖
    jobs_mod.lock_field(env.db, env.item_id, 'plot', value='中文简介')
    locked_plan = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '强行修改'}})
    assert any(c.get('field') == 'plot' and c.get('reason') == 'locked_field'
               for c in locked_plan['conflicts'])
    assert not any(a['type'] == 'update_fields' and any(
        f['field'] == 'plot' for f in a['fields']) for a in locked_plan['actions'])
    if locked_plan['actions']:
        repair.apply_plan(env.db, locked_plan, env.cfg)
    assert read_nfo_fields(env.nfo_path)['plot'] == '中文简介'

    # 上次程序写入后被外部手改：保护人工修改并记冲突
    jobs_mod.lock_field(env.db, env.item_id, 'plot', value='中文简介', locked=False)
    p1 = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '程序简介'}})
    assert any(a['type'] == 'update_fields' for a in p1['actions'])
    r1 = repair.apply_plan(env.db, p1, env.cfg)
    assert r1['ok'], r1.get('errors')
    data = json.loads(env.json_path.read_text(encoding='utf-8'))
    data['plot'] = '人工手改'
    env.json_path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    p2 = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '再次修改'}})
    assert any(c.get('field') == 'plot' and c.get('reason') == 'manual_change_since_last_write'
               for c in p2['conflicts'])
    r2 = repair.apply_plan(env.db, p2, env.cfg)
    assert r2['ok']
    assert json.loads(env.json_path.read_text(encoding='utf-8'))['plot'] == '人工手改'
    close_env(env)


def test_plan_stale_after_nfo_edit_or_video_replace(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    plan = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '新简介'}})
    # 计划生成后手改 NFO → 执行前拒绝
    original_nfo = env.nfo_path.read_text(encoding='utf-8')
    env.nfo_path.write_text(original_nfo.replace('<plot>中文简介</plot>', '<plot>手动改</plot>'),
                            encoding='utf-8')
    edited_nfo = env.nfo_path.read_bytes()
    json_before = env.json_path.read_bytes()
    stale = repair.apply_plan(env.db, plan, env.cfg)
    assert stale['ok'] is False and stale['status'] == 'stale'
    assert any(r.get('path') and r['path'].endswith('movie.nfo')
               for r in stale['stale_reasons'])
    assert env.nfo_path.read_bytes() == edited_nfo
    assert env.json_path.read_bytes() == json_before
    assert plan_mod.load_plan(env.db, plan['plan_id'])['status'] == 'stale'

    # 恢复 NFO 后生成新计划，再替换源视频 → 同样拒绝套用且不改 NFO/JSON
    env.nfo_path.write_text(original_nfo, encoding='utf-8')
    plan2 = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '新简介2'}})
    env.video_path.write_bytes(b'completely replaced video content')
    nfo_before = env.nfo_path.read_bytes()
    json_before = env.json_path.read_bytes()
    stale2 = repair.apply_plan(env.db, plan2, env.cfg)
    assert stale2['status'] == 'stale'
    assert any(r.get('path') and r['path'].endswith('ABC-123.mp4')
               for r in stale2['stale_reasons'])
    assert env.nfo_path.read_bytes() == nfo_before
    assert env.json_path.read_bytes() == json_before
    close_env(env)
