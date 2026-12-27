"""A02 任务标识与结构化事件离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_run_events.py
只使用临时目录、合成视频、本地 JPEG 和模拟站点；不访问网络。
"""
import hashlib
import json
import logging
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from javsp import __main__ as main
from javsp import file as file_mod
from javsp.config import Cfg, CrawlerID
from javsp.core import events
from javsp.datatype import Movie
from javsp.file import scan_movies
from javsp.web.exceptions import MovieNotFoundError

_UTC_RE = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$')


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Cfg()
    cover = tmp_path / 'cover.jpg'
    Image.new('RGB', (160, 120), (40, 110, 180)).save(cover)
    for owner, name, value in [
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'manual', False),
        (cfg.scanner, 'only_ids', []),
        (cfg.scanner, 'input_directory', tmp_path),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'hard_link', False),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.translator, 'engine', None),
        (cfg.other, 'workers', 1),
        (cfg.network, 'retry', 2),
    ]:
        monkeypatch.setitem(vars(owner), name, value)
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal', [CrawlerID.javbus])
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    calls = []

    def parse_data(info):
        calls.append(info.dvdid)
        info.title = 'Title'
        info.actress = ['Actor']
        info.cover = str(cover)
        info.genre = ['Drama']
        info.plot = 'Plot'

    monkeypatch.setitem(sys.modules, 'javsp.web.javbus', SimpleNamespace(parse_data=parse_data))
    main.reset_crawler_stats()
    try:
        yield SimpleNamespace(root=tmp_path, cover=cover, calls=calls)
    finally:
        main.reset_crawler_stats()


def _add_movie(root, folder, code, files=None):
    files = files or [f'{code}.mp4']
    directory = Path(root) / folder
    directory.mkdir(parents=True, exist_ok=True)
    for name in files:
        (directory / name).write_bytes(f'{folder}|{name}\n'.encode('utf-8') * 8)


def _read_events(path):
    raw = Path(path).read_text(encoding='utf-8')
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _tree_hashes(root):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def test_run_writes_structured_jsonl_events(sandbox, tmp_path, caplog):
    _add_movie(tmp_path, '输入/ABC-123', 'ABC-123')
    events_file = tmp_path / 'events.jsonl'
    log = events.EventLog(path=events_file)
    log.start_run()
    movies = scan_movies(str(tmp_path), events=log)
    assert len(movies) == 1
    caplog.set_level(logging.INFO, logger='main')
    completed = main.RunNormalMode(movies, events=log)
    assert len(completed) == 1

    records = _read_events(events_file)
    raw = events_file.read_text(encoding='utf-8')
    assert raw.endswith('\n')
    assert len({record['run_id'] for record in records}) == 1
    assert records[0]['run_id'] == log.run_id
    assert [record['seq'] for record in records] == list(range(1, len(records) + 1))
    for record in records:
        assert record['v'] == 1
        assert _UTC_RE.match(record['time_utc'])
        assert record['stage'] in events.EVENT_STAGES

    assert (records[0]['stage'], records[0]['event']) == ('run', 'run_started')
    assert (records[-1]['stage'], records[-1]['event']) == ('run', 'run_finished')
    assert records[-1]['status'] == 'succeeded'
    assert records[-1]['jobs_total'] == 1
    assert records[-1]['jobs_succeeded'] == 1
    assert records[-1]['jobs_failed'] == 0

    scan_events = [record for record in records if record['stage'] == 'scan']
    assert len(scan_events) == 1
    assert scan_events[0]['event'] == 'stage_finished'
    assert scan_events[0]['status'] == 'ok'
    assert scan_events[0]['movies_recognized'] == 1
    assert scan_events[0]['files_failed'] == 0
    assert scan_events[0]['elapsed_ms'] >= 0

    jobs = [record for record in records if record['stage'] == 'job']
    queued = [record for record in jobs if record['event'] == 'job_queued']
    started = [record for record in jobs if record['event'] == 'job_started']
    finished = [record for record in jobs if record['event'] == 'job_finished']
    assert len(queued) == len(started) == len(finished) == 1
    assert queued[0]['status'] == 'queued'
    assert started[0]['status'] == 'running'
    assert finished[0]['status'] == 'succeeded'
    assert finished[0]['attempt'] == 1
    assert finished[0]['elapsed_ms'] >= 0
    job_id = finished[0]['job_id']
    job_events = [record for record in records if record.get('job_id') == job_id]
    assert all(record['item_id'] == job_events[0]['item_id'] for record in job_events)
    assert all(record['work_id'] == job_events[0]['work_id'] for record in job_events)

    site_events = [record for record in records if record['stage'] == 'crawl' and record['event'] == 'site_finished']
    assert len(site_events) == 1
    assert site_events[0]['site'] == 'javbus'
    assert site_events[0]['status'] == 'success'
    assert site_events[0]['attempt'] == 1
    assert site_events[0]['elapsed_ms'] >= 0

    stage_finished = [record for record in records if record['event'] == 'stage_finished']
    stage_names = [record['stage'] for record in stage_finished]
    for stage in ('scan', 'crawl', 'summary', 'translate', 'download', 'process', 'commit'):
        assert stage in stage_names
    translate = next(record for record in stage_finished if record['stage'] == 'translate')
    assert translate['status'] == 'skipped'

    # 旧日志仍然输出
    assert any('整理完成' in record.message or '整理结束' in record.message for record in caplog.records)


def test_same_number_movies_are_distinguishable_and_terminal_once(sandbox, tmp_path, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    _add_movie(tmp_path, '版本A', 'ABC-123')
    _add_movie(tmp_path, '版本B', 'ABC-123')
    events_file = tmp_path / 'events.jsonl'
    log = events.EventLog(path=events_file)
    log.start_run()
    movies = scan_movies(str(tmp_path), events=log)
    assert len(movies) == 2
    assert {movie.dvdid for movie in movies} == {'ABC-123'}
    assert len({movie.item_id for movie in movies}) == 2
    assert len({movie.work_id for movie in movies}) == 1
    item_ids_before = {movie.item_id for movie in movies}

    completed = main.RunNormalMode(movies, events=log)
    assert len(completed) == 1

    records = _read_events(events_file)
    assert [record['seq'] for record in records] == list(range(1, len(records) + 1))
    scan_event = next(record for record in records if record['stage'] == 'scan')
    assert scan_event['movies_recognized'] == 2 and scan_event['files_failed'] == 0

    finished = [record for record in records if record['stage'] == 'job' and record['event'] == 'job_finished']
    assert len(finished) == 2
    assert sorted(record['status'] for record in finished) == ['failed', 'succeeded']
    assert len({record['job_id'] for record in finished}) == 2
    assert len({record['item_id'] for record in finished}) == 2
    assert len({record['work_id'] for record in finished}) == 1
    assert {record['item_id'] for record in finished} == item_ids_before

    by_job = {}
    for record in records:
        if 'job_id' in record:
            by_job.setdefault(record['job_id'], []).append(record)
    assert set(by_job) == {record['job_id'] for record in finished}
    for job_id, job_records in by_job.items():
        assert len({record['item_id'] for record in job_records}) == 1
        assert len({record['work_id'] for record in job_records}) == 1
        assert sum(1 for record in job_records if record['event'] == 'job_finished') == 1
        assert any(record['event'] == 'job_started' for record in job_records)

    failed_job = next(record for record in finished if record['status'] == 'failed')
    assert failed_job['error_type'] == 'FileExistsError'
    run_finished = records[-1]
    assert run_finished['event'] == 'run_finished'
    assert run_finished['status'] == 'partial'
    assert run_finished['jobs_total'] == 2
    assert run_finished['jobs_succeeded'] == 1
    assert run_finished['jobs_failed'] == 1
    terminal_total = sum(run_finished[key] for key in (
        'jobs_succeeded', 'jobs_failed', 'jobs_partial', 'jobs_cancelled'))
    unique_jobs = {record['job_id'] for record in records if 'job_id' in record}
    assert terminal_total == len(unique_jobs) == 2


def test_event_file_write_failure_does_not_change_result(sandbox, tmp_path, monkeypatch, caplog):
    ok_dir, bad_dir = tmp_path / 'ok', tmp_path / 'bad'
    _add_movie(ok_dir, '输入/ABC-123', 'ABC-123')
    _add_movie(bad_dir, '输入/ABC-123', 'ABC-123')

    monkeypatch.chdir(ok_dir)
    ok_log = events.EventLog(path=ok_dir / 'events.jsonl')
    ok_log.start_run()
    ok_movies = scan_movies(str(ok_dir), events=ok_log)
    assert len(main.RunNormalMode(ok_movies, events=ok_log)) == 1

    monkeypatch.chdir(bad_dir)
    blocker = bad_dir / 'events.block'
    blocker.write_text('not a directory', encoding='utf-8')
    bad_log = events.EventLog(path=blocker / 'events.jsonl')
    bad_log.start_run()
    caplog.set_level(logging.WARNING, logger='javsp.core.events')
    bad_movies = scan_movies(str(bad_dir), events=bad_log)
    completed = main.RunNormalMode(bad_movies, events=bad_log)

    assert len(completed) == 1
    assert bad_log.file_failed is True
    assert [record['seq'] for record in bad_log.events] == list(range(1, len(bad_log.events) + 1))
    terminal = [record for record in bad_log.events
                if record['stage'] == 'job' and record['event'] == 'job_finished']
    assert len(terminal) == 1 and terminal[0]['status'] == 'succeeded'
    assert bad_log.events[-1]['event'] == 'run_finished'
    assert bad_log.events[-1]['status'] == 'succeeded'
    assert any('事件文件写入失败' in record.message for record in caplog.records)

    ok_tree = _tree_hashes(ok_dir / '#整理完成')
    bad_tree = _tree_hashes(bad_dir / '#整理完成')
    assert ok_tree
    assert ok_tree == bad_tree
    assert not (blocker / 'events.jsonl').exists()


def test_events_contain_no_secrets(sandbox, tmp_path, monkeypatch):
    secrets = [
        'sk-test-SECRET-KEY', 'SECRET-TITLE-内容', 'SECRET-PLOT-长篇原文',
        'SIGNED-SECRET-TOKEN', 'URL-SECRET', 'PIC-SECRET', 'SECRET-EXCEPTION-TOKEN',
    ]
    monkeypatch.setitem(
        vars(Cfg().translator), 'engine',
        SimpleNamespace(name='openai', api_key=secrets[0], url='https://secret.invalid', model='m'))
    monkeypatch.setattr(main, 'translate_movie_info', lambda info: True)
    cover = sandbox.cover

    def parse_data(info):
        if info.dvdid == 'ABC-102':
            raise requests.ConnectionError('Bearer SECRET-EXCEPTION-TOKEN')
        info.title = 'SECRET-TITLE-内容'
        info.plot = 'SECRET-PLOT-长篇原文'
        info.actress = ['Actor']
        info.cover = 'https://example.invalid/cover/ABC-101.jpg?token=SIGNED-SECRET-TOKEN'
        info.url = 'https://example.invalid/movie?key=URL-SECRET'
        info.preview_pics = ['https://example.invalid/p.jpg?sign=PIC-SECRET']

    monkeypatch.setitem(sys.modules, 'javsp.web.javbus', SimpleNamespace(parse_data=parse_data))

    def fake_download(url, dest):
        data = Path(cover).read_bytes()
        Path(dest).write_bytes(data)
        return {'total': len(data), 'elapsed': 0.0, 'rate': 0.0}

    monkeypatch.setattr(main, 'download', fake_download)
    _add_movie(tmp_path, '输入/ABC-101', 'ABC-101')
    _add_movie(tmp_path, '输入/ABC-102', 'ABC-102')
    events_file = tmp_path / 'events.jsonl'
    log = events.EventLog(path=events_file)
    log.start_run()
    movies = scan_movies(str(tmp_path), events=log)
    completed = main.RunNormalMode(movies, events=log)
    assert len(completed) == 1

    combined = events_file.read_text(encoding='utf-8') + json.dumps(log.events, ensure_ascii=False)
    for secret in secrets:
        assert secret not in combined
    allowed_keys = {
        'v', 'run_id', 'seq', 'job_id', 'item_id', 'work_id', 'stage', 'event',
        'attempt', 'elapsed_ms', 'cache', 'status', 'time_utc', 'site', 'error_type',
        'phase', 'movies_total', 'movies_recognized', 'files_failed', 'jobs_total',
        'jobs_succeeded', 'jobs_failed', 'jobs_partial', 'jobs_cancelled', 'sites_ok',
        'warning', 'failed', 'total', 'fanarts_total', 'fanarts_failed',
    }
    for record in log.events:
        assert set(record) <= allowed_keys
    assert any(record.get('error_type') == 'ConnectionError' for record in log.events)


def test_site_events_record_retries_and_multiple_sites(sandbox, tmp_path, monkeypatch):
    monkeypatch.setitem(
        vars(Cfg().crawler.selection), 'normal', [CrawlerID.javbus, CrawlerID.javdb])
    cover = sandbox.cover
    bus_attempts = []

    def parse_bus(info):
        bus_attempts.append(info.dvdid)
        if len(bus_attempts) == 1:
            raise requests.ConnectionError('transient')
        info.title = 'Title'
        info.actress = ['Actor']
        info.cover = str(cover)

    def parse_db(info):
        raise MovieNotFoundError('javdb', info.dvdid)

    monkeypatch.setitem(sys.modules, 'javsp.web.javbus', SimpleNamespace(parse_data=parse_bus))
    monkeypatch.setitem(sys.modules, 'javsp.web.javdb', SimpleNamespace(parse_data=parse_db))
    _add_movie(tmp_path, '输入/ABC-123', 'ABC-123')
    events_file = tmp_path / 'events.jsonl'
    log = events.EventLog(path=events_file)
    log.start_run()
    movies = scan_movies(str(tmp_path), events=log)
    completed = main.RunNormalMode(movies, events=log)
    assert len(completed) == 1

    records = _read_events(events_file)
    bus = [record for record in records if record.get('site') == 'javbus' and record['stage'] == 'crawl']
    assert [(record['event'], record['status'], record['attempt']) for record in bus] == [
        ('site_retry', 'retry', 1),
        ('site_finished', 'success', 2),
    ]
    assert bus[0]['error_type'] == 'ConnectionError'
    assert 'error_type' not in bus[1]

    javdb = [record for record in records if record.get('site') == 'javdb' and record['stage'] == 'crawl']
    assert len(javdb) == 1
    assert javdb[0]['event'] == 'site_finished'
    assert javdb[0]['status'] == 'not_found'
    assert javdb[0]['attempt'] == 1
    assert javdb[0]['error_type'] == 'MovieNotFoundError'

    crawl_stage = [record for record in records
                   if record['event'] == 'stage_finished' and record['stage'] == 'crawl']
    assert len(crawl_stage) == 1
    assert crawl_stage[0]['status'] == 'ok' and crawl_stage[0]['sites_ok'] == 1
    jobs = [record for record in records if record['event'] == 'job_finished']
    assert len(jobs) == 1 and jobs[0]['status'] == 'succeeded'


def test_default_run_writes_jsonl_and_honors_env_override(sandbox, tmp_path, monkeypatch):
    events_file = tmp_path / 'custom' / 'run.jsonl'
    monkeypatch.setenv('JAVSP_EVENTS_FILE', str(events_file))
    _add_movie(tmp_path, '输入/ABC-123', 'ABC-123')
    movies = scan_movies(str(tmp_path))
    completed = main.RunNormalMode(movies)
    assert len(completed) == 1
    assert events_file.is_file()
    assert not (tmp_path / 'JavShelf.events.jsonl').exists()
    records = _read_events(events_file)
    assert records[0]['event'] == 'run_started'
    assert records[-1]['event'] == 'run_finished'
    assert records[-1]['status'] == 'succeeded'
    assert any(record['event'] == 'job_finished' for record in records)


def test_identity_is_typed_stable_and_temporary():
    a, b = Movie('ABC-123'), Movie('abc-123')
    c = Movie(cid='abc-123')
    c.data_src = 'cid'
    events.ensure_movie_identity(a)
    events.ensure_movie_identity(b)
    events.ensure_movie_identity(c)
    assert a.item_id.startswith('i')
    assert a.item_id != b.item_id
    assert a.work_id == b.work_id
    assert c.work_id != a.work_id

    unknown = Movie('无法识别番号')
    events.ensure_movie_identity(unknown)
    assert unknown.item_id
    assert unknown.work_id is None

    movie = Movie('XYZ-456')
    movie.files = ['/tmp/XYZ-456.CD1.mp4', '/tmp/XYZ-456.CD2.mp4']
    events.ensure_movie_identity(movie)
    first_item, first_parts = movie.item_id, list(movie.part_ids)
    assert len(first_parts) == 2 and all(part.startswith('p') for part in first_parts)
    movie.files = ['/tmp/renamed-1.mp4', '/tmp/renamed-2.mp4']
    events.ensure_movie_identity(movie)
    assert movie.item_id == first_item and movie.part_ids == first_parts
    movie.files.append('/tmp/part3.mp4')
    events.ensure_movie_identity(movie)
    assert movie.item_id == first_item and len(movie.part_ids) == 3

    events.assign_job_identity(movie, 'r-test')
    assert movie.job_id.startswith('j')
    assert movie.run_id == 'r-test'
    assert movie.item_id == first_item
    previous_job = movie.job_id
    events.assign_job_identity(movie, 'r-test-2')
    assert movie.job_id != previous_job and movie.item_id == first_item


def test_scan_events_report_failures_and_temporary_identity(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Cfg()
    monkeypatch.setitem(vars(cfg.scanner), 'minimum_size', 0)
    monkeypatch.setitem(vars(cfg.scanner), 'only_ids', [])
    monkeypatch.setitem(vars(cfg.summarizer), 'move_files', True)
    (tmp_path / '随机命名.mp4').write_bytes(b'x' * 16)
    events_file = tmp_path / 'events.jsonl'
    log = events.EventLog(path=events_file)
    log.start_run()
    movies = scan_movies(str(tmp_path), events=log)
    assert movies == []
    failed = file_mod.get_failed_when_scan()
    assert len(failed) == 1
    assert failed[0].item_id and failed[0].work_id is None
    scan_event = next(record for record in _read_events(events_file) if record['stage'] == 'scan')
    assert scan_event['status'] == 'ok'
    assert scan_event['movies_recognized'] == 0 and scan_event['files_failed'] == 1

    def boom(root):
        raise RuntimeError('scan failed')

    monkeypatch.setattr(file_mod, '_scan_movies', boom)
    fail_file = tmp_path / 'fail.jsonl'
    fail_log = events.EventLog(path=fail_file)
    fail_log.start_run()
    with pytest.raises(RuntimeError):
        scan_movies(str(tmp_path), events=fail_log)
    fail_scan = _read_events(fail_file)[-1]
    assert fail_scan['stage'] == 'scan' and fail_scan['status'] == 'failed'
    assert fail_scan['error_type'] == 'RuntimeError'


def test_entry_writes_events_next_to_launch_dir_and_keeps_exit_code(sandbox, tmp_path, monkeypatch):
    lib = tmp_path / 'library'
    monkeypatch.setitem(vars(Cfg().scanner), 'input_directory', lib)
    _add_movie(lib, '输入/ABC-123', 'ABC-123')
    monkeypatch.setattr(main, 'import_crawlers', lambda: None)
    monkeypatch.setattr(main, 'setup_logging', lambda: None)
    monkeypatch.setattr(main.colorama, 'init', lambda **kw: None)
    with pytest.raises(SystemExit) as result:
        main.entry()
    assert result.value.code == 0
    events_file = tmp_path / 'JavShelf.events.jsonl'
    assert events_file.is_file()
    assert not (lib / 'JavShelf.events.jsonl').exists()
    records = _read_events(events_file)
    assert len({record['run_id'] for record in records}) == 1
    assert records[0]['event'] == 'run_started'
    assert records[-1]['event'] == 'run_finished' and records[-1]['status'] == 'succeeded'
    assert any(record['stage'] == 'scan' for record in records)
    assert any(record['stage'] == 'job' and record['event'] == 'job_finished' for record in records)
