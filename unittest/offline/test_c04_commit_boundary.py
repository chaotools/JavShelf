"""C04 任务上下文与统一正式提交记录离线测试（commit_boundary）。"""
import copy
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID
from javsp.core import events as event_mod
from javsp.core import recovery as recovery_mod
from javsp.core import transaction as transaction_mod
from javsp.datatype import Movie, MovieInfo
from javsp.file import scan_movies
from javsp.storage import db as storage_db
from javsp.storage import jobs as jobs_mod


def _make_cover(path):
    Image.new('RGB', (160, 120), (20, 80, 140)).save(path, format='JPEG')


def _patch_cfg(cfg, root, state_dir, pattern='#整理完成/{actress}/[{num}] {title}'):
    values = [
        (cfg.scanner, 'input_directory', root),
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'manual', False),
        (cfg.scanner, 'only_ids', []),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'output_folder_pattern', pattern),
        (cfg.summarizer.path, 'basename_pattern', '{num}'),
        (cfg.summarizer.path, 'hard_link', False),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.translator, 'engine', None),
        (cfg.other, 'workers', 1),
        (cfg.network, 'retry', 1),
        (cfg.storage, 'state_dir', state_dir),
        (cfg.storage, 'cache_enabled', False),
        (cfg.maintenance, 'min_free_mib', 0),
        (cfg.crawler.selection, 'normal', [CrawlerID.javbus]),
    ]
    for owner, name, value in values:
        vars(owner)[name] = value


def _fake_crawler(cover, title='Title'):
    def fake(movie, *args, **kwargs):
        info = MovieInfo(movie)
        info.title, info.actress, info.cover = title, ['Actor'], str(cover)
        info.genre, info.plot, info.score = ['Drama'], 'Plot', '8.0'
        return {'javbus': info}
    return fake


def test_commit_boundary_interrupt_before_confirm_recovers_once(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    folder = root / '输入' / 'ABC-123'
    folder.mkdir(parents=True)
    (folder / 'ABC-123.mp4').write_bytes(b'video-data')
    cover = tmp_path / 'cover.jpg'
    _make_cover(cover)
    cfg = copy.deepcopy(Cfg())
    _patch_cfg(cfg, root, tmp_path / 'state')
    monkeypatch.setattr(main, 'parallel_crawler', _fake_crawler(cover))
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)

    events = event_mod.EventLog()
    db = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    task = transaction_mod.create_task_context(
        root=root, cfg=cfg, run_id=events.run_id, events=events, db=db,
        failpoint=lambda name, context: name == 'before_confirm')
    try:
        with transaction_mod.task_scope(task):
            movies = scan_movies(str(root))
        assert movies
        processed = main.RunNormalMode(movies, events=events, context=task)
        assert processed == []  # 中断被批次层记录为未完成，文件已落盘等待恢复

        final_dir = root / '#整理完成' / 'Actor' / '[ABC-123] Title'
        assert (final_dir / 'movie.nfo').is_file()
        assert (final_dir / 'poster.jpg').is_file()
        action = db.connection().execute(
            'SELECT * FROM actions WHERE action_type = ?', ('ingest',)).fetchone()
        assert action is not None and action['status'] == 'intent'
        before = db.connection().execute(
            "SELECT COUNT(*) FROM events WHERE event IN "
            "('action_committed', 'action_recovered_committed')").fetchone()[0]
        assert before == 0

        view1 = recovery_mod.reconcile_library(db, root=root, cfg=cfg)
        view2 = recovery_mod.reconcile_library(db, root=root, cfg=cfg)
        action_after = db.connection().execute(
            'SELECT status FROM actions WHERE action_id = ?', (action['action_id'],)).fetchone()
        assert action_after['status'] == 'committed'
        assert len(view2.get('needs_review') or []) == 0
        confirmed = db.connection().execute(
            "SELECT COUNT(*) FROM events WHERE event IN "
            "('action_committed', 'action_recovered_committed')").fetchone()[0]
        assert confirmed == 1
        assert not any(e.get('event') == 'action_committed' for e in events.events)
    finally:
        task.close()
        db.close()


def test_failed_and_preview_emit_no_commit_notification(tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    folder = root / '输入' / 'ABC-123'
    folder.mkdir(parents=True)
    (folder / 'ABC-123.mp4').write_bytes(b'video-data')
    cfg = copy.deepcopy(Cfg())
    _patch_cfg(cfg, root, tmp_path / 'state')
    monkeypatch.setattr(main, 'parallel_crawler', lambda movie, *a, **k: {})
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    events = event_mod.EventLog()
    db = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    task = transaction_mod.create_task_context(
        root=root, cfg=cfg, run_id=events.run_id, events=events, db=db)
    try:
        with transaction_mod.task_scope(task):
            movies = scan_movies(str(root))
        assert movies
        processed = main.RunNormalMode(movies, events=events, context=task)
        assert processed == []
        confirmed = db.connection().execute(
            "SELECT COUNT(*) FROM events WHERE event IN "
            "('action_committed', 'action_recovered_committed')").fetchone()[0]
        assert confirmed == 0
        # 仅预览：不产生动作/提交确认
        from javsp.library import repair as repair_mod
        plan = repair_mod.create_plan(db, root, cfg, selected=['fanart'])
        assert plan['plan_id']
        confirmed = db.connection().execute(
            "SELECT COUNT(*) FROM events WHERE event IN "
            "('action_committed', 'action_recovered_committed')").fetchone()[0]
        assert confirmed == 0
    finally:
        task.close()
        db.close()


def test_two_task_roots_do_not_cross_config_or_commit_state(tmp_path, monkeypatch):
    cover = tmp_path / 'cover.jpg'
    _make_cover(cover)
    monkeypatch.setattr(main, 'parallel_crawler', _fake_crawler(cover))
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    contexts = []
    try:
        for name, code in (('alpha', 'ABC-101'), ('beta', 'ABC-202')):
            root = tmp_path / name
            folder = root / '输入' / code
            folder.mkdir(parents=True)
            (folder / f'{code}.mp4').write_bytes(f'{name}-video'.encode())
            cfg = copy.deepcopy(Cfg())
            _patch_cfg(cfg, root, tmp_path / f'{name}-state',
                       pattern=f'{name}-out/{{actress}}/[{{num}}] {{title}}')
            db = storage_db.prepare_library_database(state_dir=tmp_path / f'{name}-state')
            task = transaction_mod.create_task_context(
                root=root, cfg=cfg, run_id=f'run-{name}', events=event_mod.EventLog(), db=db)
            contexts.append((name, root, db, task))
        for name, root, db, task in contexts:
            code = 'ABC-101' if name == 'alpha' else 'ABC-202'
            with transaction_mod.task_scope(task):
                movies = scan_movies(str(root))
            assert len(movies) == 1 and movies[0].dvdid == code
            processed = main.RunNormalMode(movies, events=task.events, context=task)
            assert len(processed) == 1
        for name, root, db, task in contexts:
            other = 'beta' if name == 'alpha' else 'alpha'
            assert list((root / f'{name}-out').rglob('movie.nfo'))
            assert not list((root / f'{other}-out').rglob('*'))
            rows = db.connection().execute('SELECT item_id, action_type FROM actions').fetchall()
            assert len(rows) == 1 and rows[0]['action_type'] == 'ingest'
            assert rows[0]['item_id'].startswith('i')
            run = jobs_mod.get_run(db, f'run-{name}')
            assert run and run['status'] == 'succeeded'
    finally:
        for _name, _root, db, task in contexts:
            task.close()
            db.close()
