"""B05 统一增量修复执行器离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_targeted_repair.py
覆盖只补图不抓取、只改名不调用模型、未选字段/未知节点/锁定值保留、
重复执行幂等、海报重裁、字段更新与重译。
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _maintenance_helpers import (
    close_env,
    default_metadata,
    default_nfo,
    fake_downloader,
    jpeg_bytes,
    make_library,
    tree_hashes,
    tree_snapshot,
)

from javsp import __main__ as main_mod
from javsp.library import index as index_mod
from javsp.library import repair
from javsp.nfo import read_nfo_fields
from javsp.storage import jobs as jobs_mod
from javsp.web import translate as translate_mod


def test_fill_fanarts_only_does_not_crawl_or_translate(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    snapshot = tree_snapshot(env.root)

    def forbidden(*args, **kwargs):
        raise AssertionError('不应调用抓取或翻译')

    monkeypatch.setattr(main_mod, 'parallel_crawler', forbidden)
    monkeypatch.setattr(translate_mod, 'translate_movie_info', forbidden)
    monkeypatch.setattr(translate_mod, 'translate', forbidden)
    calls = []
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['fanart'])
    assert [a['type'] for a in plan['actions']] == ['fill_fanarts']
    assert plan['summary']['estimated_requests'] == 2
    result = repair.apply_plan(env.db, plan, env.cfg, downloader=fake_downloader(calls))
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    assert len(calls) == 2
    assert (env.folder / 'extrafanart' / '0.jpg').is_file()
    assert (env.folder / 'extrafanart' / '1.jpg').is_file()
    # 只新增剧照，文字侧车内容与修改时间保持不变
    after = tree_snapshot(env.root)
    for rel, info in snapshot.items():
        assert after[rel] == info
    close_env(env)


def test_rename_only_does_not_call_model_and_preserves_files(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch, folder_name='[ABC-123] 旧名字')
    before_hashes = tree_hashes(env.root)

    def forbidden(*args, **kwargs):
        raise AssertionError('改名不应调用模型/翻译')

    monkeypatch.setattr(translate_mod, 'translate', forbidden)
    monkeypatch.setattr(translate_mod, 'translate_movie_info', forbidden)
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['rename'])
    assert [a['type'] for a in plan['actions']] == ['rename']
    action = plan['actions'][0]
    assert action['estimated_requests'] == 0
    assert any(p.get('kind') == 'directory' for p in action['paths'])
    # 文件内容全部列在路径映射中
    mapped_files = {os.path.basename(p['dst']) for p in action['paths'] if p.get('kind') == 'file'}
    assert {'ABC-123.mp4', 'movie.nfo', 'movie.json', 'poster.jpg', 'fanart.jpg'} <= mapped_files
    result = repair.apply_plan(env.db, plan, env.cfg)
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    new_folder = env.root / '#整理完成' / '演员甲' / '[ABC-123] 中文标题'
    assert new_folder.is_dir() and not env.folder.exists()
    after_hashes = tree_hashes(new_folder)
    # 仅路径变化，所有文件内容逐字节不变（含未知 XML 节点与其他文件）
    for name in ('ABC-123.mp4', 'movie.nfo', 'movie.json', 'poster.jpg', 'fanart.jpg'):
        old_rel = next(k for k in before_hashes if k.endswith('/' + name))
        assert before_hashes[old_rel] == after_hashes[name]
    assert b'<custom>keep-me</custom>' in (new_folder / 'movie.nfo').read_bytes()
    item = next(i for i in index_mod.list_items(env.db) if i['item_id'] == env.item_id)
    assert os.path.normcase(item['dir_path']) == os.path.normcase(str(new_folder))
    close_env(env)


def test_unselected_unknown_xml_and_locked_values_are_preserved(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    jobs_mod.lock_field(env.db, env.item_id, 'plot', value='中文简介')
    plan = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:title,plot'],
        proposed={env.item_id: {'title': '更新标题', 'plot': '更新简介'}})
    assert any(c.get('field') == 'plot' and c.get('reason') == 'locked_field'
               for c in plan['conflicts'])
    assert len([a for a in plan['actions'] if a['type'] == 'update_fields']) == 1
    action = next(a for a in plan['actions'] if a['type'] == 'update_fields')
    assert [f['field'] for f in action['fields']] == ['title']
    result = repair.apply_plan(env.db, plan, env.cfg)
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    nfo = read_nfo_fields(env.nfo_path)
    assert nfo['title'] == 'ABC-123 更新标题'
    assert nfo['plot'] == '中文简介'  # 锁定值保留
    assert nfo['score'] == '8.5' and nfo['genre'] == ['剧情']  # 未选字段保留
    assert b'<custom>keep-me</custom>' in env.nfo_path.read_bytes()  # 未知 XML 节点保留
    data = json.loads(env.json_path.read_text(encoding='utf-8'))
    assert data['title'] == '更新标题'
    assert data['plot'] == '中文简介'
    state = jobs_mod.get_field_states(env.db, env.item_id)
    assert state['title']['origin'] == 'program' and state['title']['value'] == '更新标题'
    assert state['plot']['locked'] is True and state['plot']['origin'] == 'manual'
    close_env(env)


def test_repeated_apply_same_plan_does_not_rewrite(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    calls = []
    plan = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '新简介'}})
    r1 = repair.apply_plan(env.db, plan, env.cfg, downloader=fake_downloader(calls))
    assert r1['ok'] and r1['status'] == 'applied'
    snapshot = tree_snapshot(env.root)
    r2 = repair.apply_plan(env.db, plan, env.cfg, downloader=fake_downloader(calls))
    assert r2['status'] == 'applied' and r2['already_applied'] is True
    assert r2['actions_committed'] == len(plan['actions'])
    assert tree_snapshot(env.root) == snapshot  # 无重复写入
    # 针对当前状态重新生成相同选择，没有新增动作
    plan2 = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '新简介'}})
    assert plan2['actions'] == []
    close_env(env)


def test_recrop_poster_uses_local_original_without_network(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    # 破坏当前海报，计划重裁
    (env.folder / 'poster.jpg').write_bytes(jpeg_bytes(color=(1, 1, 1), size=(10, 10)))
    calls = []
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['recrop'])
    actions = [a for a in plan['actions'] if a['type'] == 'recrop_poster']
    assert len(actions) == 1
    assert actions[0]['estimated_requests'] == 0
    result = repair.apply_plan(env.db, plan, env.cfg, downloader=fake_downloader(calls))
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    assert calls == []  # 仅使用本地原图，不下载
    assert (env.folder / 'poster.jpg').is_file()
    assert (env.folder / 'poster.jpg').read_bytes() != jpeg_bytes(color=(1, 1, 1), size=(10, 10))
    from javsp.image import valid_pic
    assert valid_pic(str(env.folder / 'poster.jpg'))
    close_env(env)


def test_update_score_genre_and_retranslate_only_selected_fields(tmp_path, monkeypatch):
    env = make_library(
        tmp_path, monkeypatch, translator='mock',
        metadata=default_metadata(score='9.1', genre=['新分类'], genre_norm=['新分类'],
                                  title='日本語タイトル', plot='日本語のあらすじ'),
        nfo=default_nfo(title='ABC-123 日本語タイトル', plot='日本語のあらすじ',
                        extra_xml='<custom>keep-me</custom>'))
    # 评分/分类更新
    p_score = repair.create_plan(
        env.db, env.root, env.cfg, selected=['score'],
        proposed={env.item_id: {'score': '9.1'}})
    # metadata 已经是 9.1，用 proposed 覆盖为 9.3 触发差异
    p_score = repair.create_plan(
        env.db, env.root, env.cfg, selected=['score'],
        proposed={env.item_id: {'score': '9.3'}})
    score_actions = [a for a in p_score['actions'] if a['type'] == 'update_score_genre']
    assert len(score_actions) == 1
    r_score = repair.apply_plan(env.db, p_score, env.cfg)
    assert r_score['ok'], r_score.get('errors')
    nfo = read_nfo_fields(env.nfo_path)
    assert nfo['score'] == '9.3'
    assert nfo['genre'] == ['剧情']  # 未选分类保留
    assert b'<custom>keep-me</custom>' in env.nfo_path.read_bytes()

    # 仅重译标题：不重译简介
    calls = []

    def fake_translate(field, source, metadata, cfg):
        calls.append((field, source))
        return {'trans': '中文译文标题'}

    p_rt = repair.create_plan(env.db, env.root, env.cfg, selected=['retranslate:title'])
    rt_actions = [a for a in p_rt['actions'] if a['type'] == 'retranslate']
    assert len(rt_actions) == 1
    assert rt_actions[0]['fields'][0]['field'] == 'title'
    r_rt = repair.apply_plan(env.db, p_rt, env.cfg, translator_fn=fake_translate)
    assert r_rt['ok'], r_rt.get('errors')
    assert calls == [('title', '日本語タイトル')]
    nfo = read_nfo_fields(env.nfo_path)
    assert nfo['title'] == 'ABC-123 中文译文标题'
    assert nfo['plot'] == '日本語のあらすじ'  # 未选简介保留
    assert nfo['ori_title'] == '日本語タイトル'
    data = json.loads(env.json_path.read_text(encoding='utf-8'))
    assert data['title'] == '中文译文标题'
    assert data['plot'] == '日本語のあらすじ'
    assert b'<custom>keep-me</custom>' in env.nfo_path.read_bytes()
    close_env(env)
