"""B04 任务历史、提交意图与中断恢复核对离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_commit_journal.py
覆盖写意图前、文件发布后、数据库确认前中断，以及日志写失败安全停止。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _maintenance_helpers import close_env, fake_downloader, make_library, tree_snapshot

from javsp.core import plan as plan_mod
from javsp.core import recovery
from javsp.core.transaction import SimulatedInterruption
from javsp.library import repair
from javsp.storage import jobs as jobs_mod
from javsp.storage.db import DatabaseError


def test_interrupt_before_intent_touches_no_media_and_resume_works(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    before = tree_snapshot(env.root)
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['fanart'])
    assert plan['actions']
    calls = []

    def failpoint(name, context):
        return name == 'before_intent'

    with __import__('pytest').raises(SimulatedInterruption):
        repair.apply_plan(env.db, plan, env.cfg, failpoint=failpoint,
                          downloader=fake_downloader(calls))
    # 写意图前中断：媒体目录完全未变，文件变更表没有已发布记录
    assert tree_snapshot(env.root) == before
    assert not (env.folder / 'extrafanart').exists()
    assert jobs_mod.list_file_changes(env.db, status='published') == []

    view = recovery.reconcile_library(env.db, root=env.root, cfg=env.cfg)
    assert view['completed'] == [] or all(
        item.get('status') != 'needs_review' for item in view['completed'])
    assert view['needs_review'] == []
    assert any(item.get('type') == 'fill_fanarts' or item.get('type') is None
               for item in view['unexecuted'])
    assert any(item.get('status') == 'interrupted' for item in view['unexecuted'])

    result = recovery.resume_plan(env.db, env.cfg, plan['plan_id'], root=env.root,
                                  downloader=fake_downloader(calls))
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    assert (env.folder / 'extrafanart' / '0.jpg').is_file()
    assert (env.folder / 'extrafanart' / '1.jpg').is_file()
    close_env(env)


def test_interrupt_after_publish_resumes_without_rewriting_published_file(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    plan = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '新简介'}})
    trigger_count = {'n': 0}

    def failpoint(name, context):
        if name == 'after_publish':
            trigger_count['n'] += 1
            if trigger_count['n'] == 1:
                return True
        return False

    with __import__('pytest').raises(SimulatedInterruption):
        repair.apply_plan(env.db, plan, env.cfg, failpoint=failpoint)
    # 第一个文件（NFO）已写入磁盘，但数据库尚未确认；第二个文件（JSON）未动
    assert '新简介' in env.nfo_path.read_text(encoding='utf-8')
    assert json.loads(env.json_path.read_text(encoding='utf-8'))['plot'] == '中文简介'
    nfo_state_after_crash = (env.nfo_path.stat().st_mtime_ns, env.nfo_path.read_bytes())
    rows = jobs_mod.list_file_changes(env.db)
    assert any(r['status'] == 'intent' for r in rows)
    assert not any(r['status'] == 'committed' for r in rows)

    view = recovery.reconcile_library(env.db, root=env.root, cfg=env.cfg)
    assert view['needs_review'] == []
    assert any(item.get('status') in ('partial', 'interrupted') or
               item.get('type') == 'job' and item.get('status') == 'interrupted'
               for item in view['unexecuted'])
    # 核对后已发布的文件行不会重复写入；分辨率保持
    result = recovery.resume_plan(env.db, env.cfg, plan['plan_id'], root=env.root)
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    assert json.loads(env.json_path.read_text(encoding='utf-8'))['plot'] == '新简介'
    assert (env.nfo_path.stat().st_mtime_ns, env.nfo_path.read_bytes()) == nfo_state_after_crash
    assert plan_mod.load_plan(env.db, plan['plan_id'])['status'] == 'applied'
    close_env(env)


def test_interrupt_before_db_confirm_is_adopted_on_restart(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['thumbs'])
    assert plan['actions'] and plan['actions'][0]['type'] == 'update_actor_thumbs'

    def failpoint(name, context):
        return name == 'before_confirm'

    with __import__('pytest').raises(SimulatedInterruption):
        repair.apply_plan(env.db, plan, env.cfg, failpoint=failpoint)
    nfo_state = (env.nfo_path.stat().st_mtime_ns, env.nfo_path.read_bytes())
    assert 'pics.dmm.co.jp' in env.nfo_path.read_text(encoding='utf-8')

    view = recovery.reconcile_library(env.db, root=env.root, cfg=env.cfg)
    assert any(item.get('action_id') == plan['actions'][0]['action_id']
               for item in view['completed'])
    assert view['needs_review'] == []
    assert any(job['status'] == 'succeeded' for job in view['jobs'])
    assert plan_mod.load_plan(env.db, plan['plan_id'])['status'] == 'applied'

    # 已补记完成，不再重复写入
    result = recovery.resume_plan(env.db, env.cfg, plan['plan_id'], root=env.root)
    assert result['ok'] and result.get('already_applied') is True
    assert (env.nfo_path.stat().st_mtime_ns, env.nfo_path.read_bytes()) == nfo_state
    close_env(env)


def test_journal_write_failure_stops_before_touching_media(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    before = tree_snapshot(env.root)
    plan = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '新简介'}})
    real_append = jobs_mod.append_event

    def failing_append(conn, run_id, stage, event, *args, **kwargs):
        if event == 'action_intent':
            raise DatabaseError('simulated journal write failure')
        return real_append(conn, run_id, stage, event, *args, **kwargs)

    monkeypatch.setattr(jobs_mod, 'append_event', failing_append)
    result = repair.apply_plan(env.db, plan, env.cfg)
    monkeypatch.undo()
    assert result['ok'] is False
    assert any(e.get('error_type') == 'JournalError' for e in result['errors'])
    assert tree_snapshot(env.root) == before  # 日志写失败后媒体文件未变
    rows = jobs_mod.list_file_changes(env.db, action_id=plan['actions'][0]['action_id'])
    assert not rows or all(r['status'] == 'intent' for r in rows)
    assert all(r['status'] != 'published' for r in rows)
    close_env(env)


def test_uncertain_external_change_enters_manual_review_and_blocks_resume(tmp_path, monkeypatch):
    env = make_library(tmp_path, monkeypatch)
    plan = repair.create_plan(
        env.db, env.root, env.cfg, selected=['fields:plot'],
        proposed={env.item_id: {'plot': '新简介'}})

    def failpoint(name, context):
        return name == 'after_publish'

    with __import__('pytest').raises(SimulatedInterruption):
        repair.apply_plan(env.db, plan, env.cfg, failpoint=failpoint)
    # 中断后目标被外部替换为第三种内容 → 证据不足，进入人工核对
    env.nfo_path.write_text(env.nfo_path.read_text(encoding='utf-8') + '<!-- external -->',
                            encoding='utf-8')
    external_bytes = env.nfo_path.read_bytes()
    view = recovery.reconcile_library(env.db, root=env.root, cfg=env.cfg)
    assert any(item.get('status') == 'needs_review' for item in view['needs_review'])
    assert any(job['status'] == 'recovery_required' for job in view['jobs'])
    result = recovery.resume_plan(env.db, env.cfg, plan['plan_id'], root=env.root)
    assert result['ok'] is False and result['status'] == 'recovery_required'
    assert env.nfo_path.read_bytes() == external_bytes
    close_env(env)
