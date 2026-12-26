"""JavSP 阶段 C 独立验收。复制至 unittest/offline/ 后从仓库根运行 pytest。
沿用 7f9918c2 的离线夹具，所有写入样本均位于 tmp_path，无需 FFprobe、站点或模型。
失败断言表示尚未满足的安全性或一致性要求，不应通过 xfail 隐藏。
"""
import copy
import importlib.util
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from javsp import __main__ as main
from javsp.config import Cfg
from javsp.core import events, recovery, scheduler, transaction as tx
from javsp.file import scan_movies
from javsp.library import actors, duplicates, index, naming
from javsp.services import probe
from javsp.storage import db as storage_db


def _helpers(name):
    path = Path(main.__file__).resolve().parents[1] / 'unittest' / 'offline' / (name + '.py')
    spec = importlib.util.spec_from_file_location('review_' + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


c04 = _helpers('test_c04_commit_boundary')
c08 = _helpers('test_c08_actor_registry')


@pytest.fixture
def db(tmp_path):
    database = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    try:
        yield database
    finally:
        database.close()


@pytest.mark.parametrize('case', ['normal', 'external_edit', 'missing_backup', 'damaged_backup'])
def test_actor_undo_fails_closed(db, tmp_path, case):
    before = '<movie><title>T</title><actor><name>Old</name></actor></movie>'
    _, path = c08._insert_item(db, 'i-1', tmp_path / 'lib', 'ABC-123', ['Old'], nfo_text=before)
    actors.import_actor_records(db, [{'item_id': 'i-1', 'name': 'Old', 'position': 0}],
                                zh_map={'Old': 'Old'})
    aid = actors.list_actors(db)[0]['actor_id']
    result = actors.rename_actor_display(db, aid, 'New', item_ids=['i-1'], apply=True,
                                         state_dir=tmp_path / 'state')
    pid = result['plan_id']
    assert '<name>New</name>' in path.read_text(encoding='utf-8')
    if case == 'normal':
        assert actors.undo_actor_display_rename(db, pid)['ok']
        assert path.read_bytes() == before.encode()
        assert actors.get_actor(db, aid)['display_name'] == 'Old'
        return
    if case == 'external_edit':
        path.write_bytes(path.read_bytes().replace(b'<title>T</title>', b'<title>Manual</title>'))
        assert b'Manual' in path.read_bytes()
    else:
        plan = actors.plan_mod.load_plan(db, pid)
        backup = Path(plan['actor_rename']['nfo'][0]['backup_path'])
        assert backup.read_bytes() == before.encode()
        if case == 'missing_backup':
            backup.unlink()
        else:
            backup.write_bytes(b'bad backup')
    expected = path.read_bytes()
    try:
        undone = actors.undo_actor_display_rename(db, pid)
    except actors.ActorRenameConflictError:
        undone = {'ok': False}
    actual = (path.read_bytes() == expected, actors.get_actor(db, aid)['display_name'], undone['ok'])
    assert actual == (True, 'New', False), (case, actual, path.read_bytes()[:180])


def _preview(root, *paths):
    meta = {'dvdid': 'ABC-123', 'title': 'Title', 'actress': ['Actor']}
    return naming.preview_jellyfin_layout([
        {'label': p.stem, 'metadata': meta, 'parts': [p], 'dir': p.parent} for p in paths
    ], copy.deepcopy(Cfg()), root)


@pytest.mark.parametrize('case', ['normal', 'replaced', 'collision', 'late_subtitle'])
def test_layout_rechecks_all_files_before_moving(tmp_path, case):
    folder = tmp_path / '[ABC-123] Title'
    folder.mkdir()
    video = folder / 'old.mp4'
    video.write_bytes(b'film')
    videos = [video]
    if case == 'collision':
        other = folder / 'other.mp4'
        other.write_bytes(b'other')
        videos.append(other)
    if case == 'late_subtitle':
        (folder / 'old.zh.srt').write_bytes(b'sub')
    preview = _preview(tmp_path, *videos)
    if case == 'replaced':
        other = folder / 'new.bin'
        other.write_bytes(b'else')
        os.replace(other, video)
    if case == 'late_subtitle':
        dest = next(Path(a['dst']) for a in preview['actions'] if a['kind'] == 'subtitle')
        dest.write_bytes(b'unrelated')
    def snapshot():
        return {p.name: p.read_bytes() for p in folder.iterdir()}
    expected = snapshot()
    result = naming.apply_jellyfin_layout(preview, confirm=True)
    if case == 'normal':
        assert result['ok'] and snapshot() == {'[ABC-123] Title.mp4': b'film'}
    else:
        assert snapshot() == expected, (case, result['status'], snapshot())
        assert not result['ok']
        if case == 'collision':
            assert preview['conflicts']


@pytest.mark.parametrize('size', [64, 262144])
def test_probe_drains_pipes_while_child_runs(size):
    cmd = [sys.executable, '-c', f"import json;print(json.dumps(dict(notes='x'*{size})))"]
    assert len(probe._default_runner(cmd, timeout=2)['notes']) == size


@pytest.fixture
def ingest(db, tmp_path, monkeypatch):
    root = tmp_path / 'lib'
    src = root / '输入' / 'ABC-123' / 'ABC-123.mp4'
    src.parent.mkdir(parents=True)
    src.write_bytes(b'video-data')
    cover = tmp_path / 'cover.jpg'
    c04._make_cover(cover)
    cfg = copy.deepcopy(Cfg())
    c04._patch_cfg(cfg, root, tmp_path / 'state')
    monkeypatch.setattr(main, 'parallel_crawler', c04._fake_crawler(cover))
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    def run(interrupt=False):
        log = events.EventLog()
        task = tx.create_task_context(
            root=root, cfg=cfg, run_id=log.run_id, events=log, db=db,
            failpoint=lambda name, context: interrupt and name == 'before_confirm')
        try:
            with tx.task_scope(task):
                movies = scan_movies(str(root))
            assert len(movies) == 1
            return main.RunNormalMode(movies, events=log, context=task)
        finally:
            task.close()
    def reconcile():
        return recovery.reconcile_library(db, root=root, cfg=cfg)
    def statuses():
        return [row[0] for row in db.connection().execute(
            "SELECT status FROM actions WHERE action_type='ingest'")]
    return SimpleNamespace(run=run, reconcile=reconcile, root=root, cfg=cfg, src=src,
                           statuses=statuses)


@pytest.mark.parametrize('size,replace', [(64, False), (64, True), (17 * 1024**2, True)])
def test_recovery_checks_actual_video_identity(ingest, db, size, replace):
    with ingest.src.open('wb') as out:
        out.truncate(size)
    assert not ingest.run(interrupt=True)
    assert ingest.statuses() == ['intent']
    dst, = ingest.root.rglob('*.mp4')
    assert dst != ingest.src
    if replace:
        other = ingest.root / 'other.bin'
        with other.open('wb') as out:
            out.write(b'X')
            out.truncate(size)
        os.replace(other, dst)
    ingest.reconcile()
    ingest.reconcile()
    count = db.connection().execute(
        "SELECT COUNT(*) FROM events WHERE event IN "
        "('action_committed','action_recovered_committed')").fetchone()[0]
    assert (ingest.statuses(), count) == ((['needs_review'], 0) if replace else (['committed'], 1))


def test_journal_error_after_video_publish(ingest, db, monkeypatch):
    original = tx.CommitJournal.record_file_published
    injected = []
    def fail_once(self, *args, **kwargs):
        path = Path(kwargs['path'])
        if not injected and path.suffix == '.mp4':
            injected.append(path)
            raise OSError('temporary journal failure after move')
        return original(self, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(tx.CommitJournal, 'record_file_published', fail_once)
        ingest.run()
    assert injected
    ingest.reconcile()
    resumed = recovery.resume_plan(db, root=ingest.root, cfg=ingest.cfg)
    dst, = ingest.root.rglob('*.mp4')
    assert dst.read_bytes() == b'video-data'
    restored = dst == ingest.src
    complete = (dst.parent / 'movie.nfo').exists() and ingest.statuses() == ['committed']
    assert restored or complete or ingest.statuses() == ['needs_review'], (
        dst.relative_to(ingest.root), ingest.statuses(), resumed['status'],
        [p.name for p in dst.parent.iterdir()])


@pytest.mark.parametrize('move', [True, False])
def test_normal_writes_have_one_commit(ingest, db, move):
    vars(ingest.cfg.summarizer)['move_files'] = move
    assert ingest.run()
    assert list(ingest.root.rglob('*.nfo'))
    assert db.connection().execute(
        "SELECT COUNT(*) FROM events WHERE event='action_committed'").fetchone()[0] == 1


def test_ingest_decisions_resolve_after_index(ingest, db):
    assert ingest.run()
    index.index_library(db, ingest.root, cfg=ingest.cfg)
    def ids(table):
        return {row[0] for row in db.connection().execute('SELECT DISTINCT item_id FROM ' + table)}
    items = ids('items')
    assert len(items) == 1
    assert items == ids('actions') == ids('field_decisions'), (
        items, ids('actions'), ids('field_decisions'))


def test_throttle_outside_library_lock(ingest, monkeypatch):
    vars(ingest.cfg.crawler)['sleep_after_scraping'] = main.Duration(seconds=3)
    observed = []
    def try_lock():
        lock = scheduler.library_commit_lock(ingest.root)
        if not lock.acquire(blocking=False):
            return False
        lock.release()
        return True
    def check(seconds):
        if seconds == 3:
            with ThreadPoolExecutor(max_workers=1) as worker:
                observed.append(worker.submit(try_lock).result(timeout=3))
    monkeypatch.setattr(main.time, 'sleep', check)
    assert ingest.run()
    assert observed == [True]


@pytest.mark.parametrize('same', [True, False])
def test_subtitle_content_is_part_of_duplicate_check(tmp_path, same):
    videos = []
    for folder, content in [('a', b'first'), ('b', b'first' if same else b'other')]:
        video = tmp_path / folder / 'ABC-123.mp4'
        video.parent.mkdir()
        video.write_bytes(b'media' * 1024)
        video.with_suffix('.zh.srt').write_bytes(
            b'1\n00:00:00,000 --> 00:00:01,000\n' + content + b'\n')
        videos.append(str(video))
    report = duplicates.find_duplicates(paths=videos)
    assert report['hashed_files'] == 2
    assert report['reclaimable_bytes'] == (5120 if same else 0)
    assert bool(report['duplicates']) == same


@pytest.mark.parametrize('initial', [1, 3])
def test_site_limit_applies_to_existing_site_after_config_change(initial):
    limiter = scheduler.SiteLimiter()
    cfg = copy.deepcopy(Cfg())
    vars(cfg.other)['max_site_concurrency'] = initial
    scheduler.configure_from_config(cfg, limiter)
    with limiter.slot('javbus'):
        pass
    vars(cfg.other)['max_site_concurrency'] = 1
    scheduler.configure_from_config(cfg, limiter)
    def enter():
        with limiter.slot('javbus'):
            return True
    with ThreadPoolExecutor(max_workers=1) as worker:
        with limiter.slot('javbus'):
            pending = worker.submit(enter)
            with pytest.raises(FutureTimeout):
                pending.result(timeout=0.3)
        assert pending.result(timeout=2)


@pytest.mark.parametrize('future', [False, True])
def test_cli_requires_usable_journal_for_write(tmp_path, future):
    """正常库可整理。库版本过新时应拒绝写入，不能把正式提交历史当可选缓存。"""
    repo = Path(main.__file__).resolve().parents[1]
    root, mirror, state = [tmp_path / p for p in ('library', 'mirror', 'state')]
    for folder in (root, mirror, state):
        folder.mkdir()
    if future:
        connection = sqlite3.connect(state / 'library.db')
        connection.execute('PRAGMA user_version=99')
        connection.close()
    src = root / 'FC2-1879420.mp4'
    src.write_bytes(b'test')
    (mirror / 'FC2-1879420.html').write_text(
        '<html><head><meta charset="utf-8"></head><body><div class="col-sm-8"><h3>First</h3>'
        '<h5><strong>影片评分</strong>85</h5><h5><strong>资源参数</strong>test</h5>'
        '<h5><strong>卖家信息</strong><a>shop</a></h5><h5><strong>女优名字</strong><a>Actor</a></h5>'
        '<ul class="slides"><li><img src="cover.jpg"></li></ul></div></body></html>',
        encoding='utf-8')
    c04._make_cover(mirror / 'cover.jpg')
    cfg = yaml.safe_load((repo / 'config.yml').read_text(encoding='utf-8'))
    cfg['scanner'].update(input_directory=str(root), manual=False, minimum_size=0)
    cfg['crawler']['selection'] = {k: ['fc2fan'] if k == 'fc2' else []
                                   for k in cfg['crawler']['selection']}
    cfg['crawler'].update(fc2fan_local_path=str(mirror), sleep_after_scraping='PT0S')
    cfg['translator']['engine'] = None
    cfg['storage'].update(cache_enabled=True, state_dir=str(state))
    config = tmp_path / 'config.yml'
    config.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding='utf-8')
    env = dict(os.environ, PYTHONPATH=str(repo), PYTHONUTF8='1', APPDATA=str(tmp_path),
               LOCALAPPDATA=str(tmp_path), XDG_DATA_HOME=str(tmp_path))
    proc = subprocess.run([sys.executable, '-m', 'javsp', '-c', str(config)], cwd=tmp_path,
                          capture_output=True, env=env, timeout=30)
    nfo = list(root.rglob('*.nfo'))
    if future:
        assert (proc.returncode != 0, src.exists(), len(nfo)) == (True, True, 0)
    else:
        assert proc.returncode == 0 and not src.exists() and len(nfo) == 1, proc.stderr[-400:]
        connection = sqlite3.connect(state / 'library.db')
        try:
            assert connection.execute('SELECT status FROM actions').fetchall() == [('committed',)]
        finally:
            connection.close()
