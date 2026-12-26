"""B06 断点续作、失败重试与安全撤销离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_resume_undo.py
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _maintenance_helpers import (
    close_env,
    configure_cfg,
    default_metadata,
    default_nfo,
    fake_downloader,
    make_library,
    save_jpeg,
    tree_hashes,
    tree_snapshot,
)

from javsp.core import plan as plan_mod
from javsp.core import recovery
from javsp.core.transaction import SimulatedInterruption
from javsp.library import index as index_mod
from javsp.library import repair
from javsp.storage import jobs as jobs_mod


def test_interrupted_translation_is_not_rerun_on_resume(tmp_path, monkeypatch):
    env = make_library(
        tmp_path, monkeypatch, translator='mock',
        metadata=default_metadata(title='日本語タイトル', plot='日本語のあらすじ'),
        nfo=default_nfo(title='ABC-123 日本語タイトル', plot='日本語のあらすじ',
                        extra_xml='<custom>keep-me</custom>'))
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['retranslate:title,plot'])
    assert [a['fields'][0]['field'] for a in plan['actions']] == ['title', 'plot']
    calls = []

    def fake_translate(field, source, metadata, cfg):
        calls.append(field)
        return {'trans': f'{field} 的中文译文'}

    def failpoint(name, context):
        return name == 'before_intent'

    with __import__('pytest').raises(SimulatedInterruption):
        repair.apply_plan(env.db, plan, env.cfg, translator_fn=fake_translate,
                          failpoint=failpoint)
    # 标题翻译已完成并写入检查点，但尚未触碰媒体文件
    assert calls == ['title']
    assert json.loads(env.json_path.read_text(encoding='utf-8'))['title'] == '日本語タイトル'

    view = recovery.reconcile_library(env.db, root=env.root, cfg=env.cfg)
    assert view['needs_review'] == []
    result = recovery.resume_plan(env.db, env.cfg, plan['plan_id'], root=env.root,
                                  translator_fn=fake_translate)
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    # 标题只调用一次（复用检查点），简介补译一次
    assert calls == ['title', 'plot']
    nfo = env.nfo_path.read_text(encoding='utf-8')
    assert 'title 的中文译文' in nfo and 'plot 的中文译文' in nfo
    assert '<custom>keep-me</custom>' in nfo
    close_env(env)


def test_failed_action_retry_does_not_touch_same_code_other_version(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    # 同号第二个版本（另一个目录）
    other = env.root / 'v2'
    other.mkdir()
    (other / 'ABC-123.mp4').write_bytes(b'other-version-video' * 8)
    other_meta = default_metadata(title='另一个版本', preview_pics=['https://example.invalid/v2.jpg'])
    (other / 'movie.json').write_text(json.dumps(other_meta, ensure_ascii=False), encoding='utf-8')
    (other / 'movie.nfo').write_text(default_nfo(title='ABC-123 另一个版本'), encoding='utf-8')
    save_jpeg(other / 'poster.jpg', size=(140, 200))
    save_jpeg(other / 'fanart.jpg')
    other_before = tree_snapshot(other)

    # 旧失败列表只有同号 ID，面对两个版本时必须拒绝，避免误重试其他版本
    with pytest.raises(Exception):
        repair.create_plan(env.db, env.root, env.cfg, selected=['fanart'],
                           item_filters=['ABC-123'])
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['fanart'],
                              item_filters=[env.item_id])
    assert all(a['item_id'] == env.item_id for a in plan['actions'])
    attempts = {'n': 0}

    def flaky_downloader(url, dest):
        attempts['n'] += 1
        if attempts['n'] == 1:
            raise OSError('simulated network failure')
        save_jpeg(dest, color=(30, 120, 40))

    first = repair.apply_plan(env.db, plan, env.cfg, downloader=flaky_downloader)
    assert first['ok'] is False
    assert not (env.folder / 'extrafanart' / '0.jpg').exists()
    assert tree_snapshot(other) == other_before
    view = recovery.reconcile_library(env.db, root=env.root, cfg=env.cfg)
    assert any(item.get('action_id') == plan['actions'][0]['action_id']
               for item in view['unexecuted'])

    second = recovery.resume_plan(env.db, env.cfg, plan['plan_id'], root=env.root,
                                  downloader=flaky_downloader)
    assert second['ok'] and second['status'] == 'applied', second.get('errors')
    assert (env.folder / 'extrafanart' / '0.jpg').is_file()
    # 同编号其他版本不被误重试/修改
    assert tree_snapshot(other) == other_before
    assert not (other / 'extrafanart').exists()

    # 旧失败列表：同号多版本无法唯一确定时标为 ambiguous，不自动重试
    resolved = recovery.resolve_legacy_failures(env.db, [{'id': 'ABC-123'}])
    assert resolved['items'] == []
    assert len(resolved['ambiguous']) == 1
    resolved_one = recovery.resolve_legacy_failures(env.db, [{'item_id': env.item_id}])
    assert resolved_one['items'] == [env.item_id]
    legacy_file = tmp_path / '失败列表.json'
    legacy_file.write_text(json.dumps({'items': [{'id': 'ABC-123', 'error': 'x'}]},
                                      ensure_ascii=False), encoding='utf-8')
    assert recovery.load_legacy_failures(legacy_file)[0]['id'] == 'ABC-123'
    close_env(env)


def test_undo_restores_files_records_history_and_blocks_expired_or_replaced(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    original_nfo = env.nfo_path.read_bytes()
    original_json = env.json_path.read_bytes()
    plan = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot', 'fanart'],
        proposed={env.item_id: {'plot': '新简介'}})
    result = repair.apply_plan(env.db, plan, env.cfg, downloader=fake_downloader())
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    assert (env.folder / 'extrafanart' / '0.jpg').is_file()

    preview = recovery.preview_undo(env.db, plan['plan_id'])
    assert preview['undoable'] is True and preview['status'] == 'ready'
    assert preview['conflicts'] == []
    assert any(c['reverse'] == 'restore_backup' for c in preview['changes'])
    assert any(c['reverse'] == 'delete' for c in preview['changes'])
    # 预览不修改媒体文件
    assert '新简介' in env.nfo_path.read_text(encoding='utf-8')

    undo_result = recovery.undo_plan(env.db, plan['plan_id'], env.cfg, root=env.root)
    assert undo_result['ok'] and undo_result['status'] == 'applied', undo_result.get('errors')
    assert env.nfo_path.read_bytes() == original_nfo
    assert env.json_path.read_bytes() == original_json
    assert not (env.folder / 'extrafanart' / '0.jpg').exists()
    assert plan_mod.load_plan(env.db, plan['plan_id'])['status'] == 'undone'
    # 撤销本身进入历史：新的 undo 计划/运行/动作
    plans = jobs_mod.list_plans(env.db)
    undo_plans = [p for p in plans if p['kind'] == 'undo' and p['undo_of'] == plan['plan_id']]
    assert len(undo_plans) == 1 and undo_plans[0]['status'] == 'applied'
    history = jobs_mod.get_history(env.db)
    assert any(r['kind'] == 'undo' for r in history['runs'])

    # 目标被外部替换后不撤销
    plan2 = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '第二次修改'}})
    assert repair.apply_plan(env.db, plan2, env.cfg)['ok']
    env.nfo_path.write_text(env.nfo_path.read_text(encoding='utf-8') + '<!-- external -->',
                            encoding='utf-8')
    external_bytes = env.nfo_path.read_bytes()
    blocked = recovery.preview_undo(env.db, plan2['plan_id'])
    assert blocked['undoable'] is False and blocked['status'] == 'blocked'
    assert any(c['reason'] == 'target_replaced' for c in blocked['conflicts'])
    blocked_result = recovery.undo_plan(env.db, plan2['plan_id'], env.cfg, root=env.root)
    assert blocked_result['ok'] is False
    assert env.nfo_path.read_bytes() == external_bytes
    # 手动恢复 NFO 后再次计划并验证备份过期拒绝
    env.nfo_path.write_bytes(original_nfo)
    monkeypatch.setitem(vars(env.cfg.maintenance), 'backup_retention_days', 0)
    plan3 = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '过期测试'}})
    assert repair.apply_plan(env.db, plan3, env.cfg)['ok']
    updated_bytes = env.nfo_path.read_bytes()
    expired = recovery.preview_undo(env.db, plan3['plan_id'])
    assert expired['undoable'] is False and expired['status'] == 'blocked'
    assert any(c['reason'] == 'backup_expired' for c in expired['conflicts'])
    expired_result = recovery.undo_plan(env.db, plan3['plan_id'], env.cfg, root=env.root)
    assert expired_result['ok'] is False
    assert env.nfo_path.read_bytes() == updated_bytes
    close_env(env)


def test_rename_directory_and_video_file_can_be_undone(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch, folder_name='[ABC-123] 旧名字')
    monkeypatch.setitem(vars(env.cfg.summarizer.path), 'basename_pattern', '{num}-{title}')
    before = tree_hashes(env.root)
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['rename'])
    assert [a['type'] for a in plan['actions']] == ['rename']
    ops = [op['op'] for op in plan['actions'][0]['operations']]
    assert ops == ['rename_dir', 'rename_file']
    result = repair.apply_plan(env.db, plan, env.cfg)
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    canonical = env.root / '#整理完成' / '演员甲' / '[ABC-123] 中文标题'
    assert canonical.is_dir() and not env.folder.exists()
    assert (canonical / 'ABC-123-中文标题.mp4').is_file()
    preview = recovery.preview_undo(env.db, plan['plan_id'])
    assert preview['undoable'] is True and preview['conflicts'] == []
    undo_result = recovery.undo_plan(env.db, plan['plan_id'], env.cfg, root=env.root)
    assert undo_result['ok'] and undo_result['status'] == 'applied', undo_result.get('errors')
    assert env.folder.is_dir() and not canonical.exists()
    assert (env.folder / 'ABC-123.mp4').is_file()
    assert tree_hashes(env.root) == before
    close_env(env)
