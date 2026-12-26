#!/usr/bin/env python
"""JavSP 离线基准工具（A01 基线）。

只在临时目录中使用合成视频、模拟站点和本地生成的 JPEG 运行，不读取用户媒体目录，
也不访问网络。导入本模块不会执行任何基准任务。

用法:
    python tools/bench.py --repeat 3 --out bench_out
    python tools/bench.py --scenario fault_injection --repeat 1

输出:
    <out>/records.jsonl        每次运行一行 JSON 记录
    <out>/summary.md           汇总表与中位耗时
    <out>/manifests/*.json     规范化文件清单（相对路径、大小、sha256、硬链接组）
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.metadata as importlib_metadata
import io
import json
import logging
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import requests
from PIL import Image

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# javsp 模块在函数内延迟导入：javsp.config 在导入时会解析 sys.argv，
# 顶层导入会让本工具的 --help 被 JavSP 的参数解析器抢先处理。
BENCH_VERSION = 1
MOCK_SITE = 'javbus'
SCENARIO_NAMES = ('small_batch', 'fault_injection', 'strategy_compare', 'cache_rounds')

# 分段耗时由 A02 的结构化事件补齐，当前全部留空
STAGES = ('scan', 'crawl', 'summary', 'translate', 'download', 'process', 'commit', 'finish')

CORE_FIELDS = (
    'dvdid', 'cid', 'title', 'ori_title', 'actress', 'genre', 'genre_norm',
    'cover', 'score', 'plot', 'publish_date', 'duration', 'director', 'producer',
    'publisher', 'serial', 'uncensored', 'label', 'nfo_title',
    'preview_pics', 'actress_pics',
)

FAULT_MOVIES = tuple(f'ABC-{n}' for n in range(101, 109))
STRATEGY_SITES = ('javbus', 'javdb', 'javlib', 'jav321')
STRATEGY_MOVIES = tuple(f'ABC-{n}' for n in range(101, 109))

_FAILURE_LINE = re.compile(r'整理失败 \[([^\]]+)\]:\s*(.*)')
_MISSING = object()


@dataclass(frozen=True)
class Variant:
    scenario: str
    workers: int = 1
    hard_link: bool = False
    retry: int = 3
    strategy: str = 'full'
    cache_mode: str = 'disabled'
    multi_site: bool = False


class Recorder:
    """线程安全地记录模拟站点请求、下载请求和主日志中的错误行"""

    def __init__(self):
        self._lock = threading.Lock()
        self.site_calls = {}
        self.download_urls = []
        self.error_logs = []

    def site_call(self, site):
        with self._lock:
            self.site_calls[site] = self.site_calls.get(site, 0) + 1

    def download_call(self, url):
        with self._lock:
            self.download_urls.append(url)

    def log_message(self, message):
        with self._lock:
            self.error_logs.append(message)


def _small_batch_files():
    """24 部影片共 32 个视频文件（与 test_javsp_round4 的并行批次一致）"""
    result = []
    for number in range(101, 125):
        code = f'ABC-{number}'
        files = [f'{code}.mp4'] if number % 3 else [f'{code}.CD1.mp4', f'{code}.CD2.mp4']
        result.append((code, files))
    return result


def _scenario_codes(scenario):
    if scenario == 'small_batch':
        return [code for code, _ in _small_batch_files()]
    if scenario in ('strategy_compare', 'cache_rounds'):
        return list(STRATEGY_MOVIES)
    return list(FAULT_MOVIES)


def _write_inputs(root: Path, scenario: str):
    if scenario == 'small_batch':
        entries = _small_batch_files()
    else:
        entries = [(code, [f'{code}.mp4']) for code in _scenario_codes(scenario)]
    for code, names in entries:
        folder = root / '输入' / code
        folder.mkdir(parents=True)
        for name in names:
            payload = f'{code}|{name}|bench\n'.encode('utf-8') * 8
            (folder / name).write_bytes(payload)


_COVER_JPEG = None


def _cover_jpeg_bytes():
    global _COVER_JPEG
    if _COVER_JPEG is None:
        buf = io.BytesIO()
        Image.new('RGB', (160, 120), (40, 110, 180)).save(buf, format='JPEG')
        _COVER_JPEG = buf.getvalue()
    return _COVER_JPEG


def _make_download(recorder):
    def download(url, dest):
        recorder.download_call(url)
        if 'bad' in url.split('?')[0].rsplit('/', 1)[-1]:
            data = b'bench-invalid-image'
        else:
            data = _cover_jpeg_bytes()
        Path(dest).write_bytes(data)
        return {'total': len(data), 'elapsed': 0.0, 'rate': 0.0}
    return download


def _fill_mock_info(info, code):
    info.title = f'Bench Title {code}'
    info.actress = ['Actor']
    info.actress_pics = {'Actor': 'https://bench.invalid/actor/actor.jpg'}
    info.plot = f'Plot for {code}'
    info.genre = ['Drama', 'HD']
    info.score = '8.50'
    info.publish_date = '2026-01-02'
    info.duration = '120'
    info.director = 'Director'
    info.producer = 'Producer'
    info.publisher = 'Publisher'
    info.serial = f'Series {code}'
    info.cover = f'https://bench.invalid/cover/{code}.jpg'
    info.preview_pics = [
        f'https://bench.invalid/pic/{code}-1.jpg',
        f'https://bench.invalid/pic/{code}-2.jpg',
    ]
    info.url = f'https://bench.invalid/movie/{code}'


def _make_crawler_parser(scenario, recorder):
    from javsp.web.exceptions import MovieNotFoundError

    attempts = {}
    lock = threading.Lock()

    def next_attempt(code):
        with lock:
            attempts[code] = attempts.get(code, 0) + 1
            return attempts[code]

    def parse_data(info):
        code = info.dvdid
        recorder.site_call(MOCK_SITE)
        if scenario in ('small_batch', 'cache_rounds'):
            _fill_mock_info(info, code)
            return
        if code == 'ABC-104':
            raise MovieNotFoundError('bench', code)
        if code == 'ABC-105':
            if next_attempt(code) == 1:
                raise requests.ConnectionError('bench: transient connection error')
            _fill_mock_info(info, code)
            return
        if code == 'ABC-106':
            raise requests.ReadTimeout('bench: timeout')
        if code == 'ABC-107':
            _fill_mock_info(info, code)
            info.cover = 'https://bench.invalid/cover/bad.jpg'
            return
        if code == 'ABC-108':
            _fill_mock_info(info, code)
            info.title = None
            return
        _fill_mock_info(info, code)

    return parse_data


def _make_strategy_site_parsers(recorder):
    """多站点模拟：javbus/javdb 为主站，javlib/jav321 为可补抓站点。"""
    parsers = {}

    def make(site):
        def parse_data(info):
            code = info.dvdid
            recorder.site_call(site)
            _fill_mock_info(info, code)
            if site in ('javbus', 'jav321'):
                info.score = None
        return parse_data

    for site in STRATEGY_SITES:
        parsers[site] = make(site)
    return parsers


class _ListHandler(logging.Handler):
    def __init__(self, recorder: Recorder):
        super().__init__(level=logging.INFO)
        self.recorder = recorder

    def emit(self, record):
        self.recorder.log_message(record.getMessage())


@contextlib.contextmanager
def _config_overrides(items):
    saved = []
    for owner, name, value in items:
        mapping = vars(owner)
        saved.append((mapping, name, mapping.get(name, _MISSING)))
        mapping[name] = value
    try:
        yield
    finally:
        for mapping, name, old in reversed(saved):
            if old is _MISSING:
                mapping.pop(name, None)
            else:
                mapping[name] = old


@contextlib.contextmanager
def _mock_site_module(parser):
    name = 'javsp.web.' + MOCK_SITE
    old = sys.modules.get(name, _MISSING)
    sys.modules[name] = SimpleNamespace(parse_data=parser)
    try:
        yield
    finally:
        if old is _MISSING:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old


@contextlib.contextmanager
def _mock_site_modules(parsers):
    olds = {}
    for site, parser in parsers.items():
        name = 'javsp.web.' + site
        olds[name] = sys.modules.get(name, _MISSING)
        sys.modules[name] = SimpleNamespace(parse_data=parser)
    try:
        yield
    finally:
        for name, old in olds.items():
            if old is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


@contextlib.contextmanager
def _capture_main_logs(recorder):
    log = logging.getLogger('main')
    handler = _ListHandler(recorder)
    old_handlers, old_propagate, old_level = log.handlers[:], log.propagate, log.level
    log.handlers = [handler]
    log.propagate = False
    log.setLevel(logging.INFO)
    try:
        yield
    finally:
        log.handlers = old_handlers
        log.propagate = old_propagate
        log.setLevel(old_level)


@contextlib.contextmanager
def _no_sleep():
    real_sleep = time.sleep
    time.sleep = lambda _seconds: None
    try:
        yield
    finally:
        time.sleep = real_sleep


class _SilentTqdm:
    """基准运行时不输出进度条，保持汇总输出干净"""

    def __init__(self, *args, **kwargs):
        pass

    def update(self, *args, **kwargs):
        pass

    def close(self):
        pass

    def set_description(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextlib.contextmanager
def _patched_attr(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


def _snapshot_crawler_stats():
    from javsp import __main__ as javsp_main

    with javsp_main._CRAWLER_STATS_LOCK:
        stats = {site: dict(counts) for site, counts in javsp_main._CRAWLER_STATS.items()}
    return {site: dict(sorted(counts.items())) for site, counts in sorted(stats.items())}


def _classify_failure(message):
    if '均未获取到影片信息' in message:
        return 'crawler_no_result'
    if '汇总影片信息失败' in message:
        return 'summary_failed'
    if '下载封面图片失败' in message:
        return 'cover_download_failed'
    return 'other'


def _extract_failures(error_logs, sandbox: Path):
    failures = []
    for message in error_logs:
        match = _FAILURE_LINE.search(message)
        if not match:
            continue
        movie_id, error = match.group(1), match.group(2).strip()
        error = error.replace(str(sandbox), '<sandbox>').replace(sandbox.as_posix(), '<sandbox>')
        failures.append({'id': movie_id, 'type': _classify_failure(error), 'message': error})
    failures.sort(key=lambda item: (item['id'], item['type'], item['message']))
    return failures


def _classify_artifact(rel_path, video_exts):
    parts = rel_path.split('/')
    name = parts[-1]
    if parts[0] == '输入':
        return 'source_video'
    if name == 'movie.nfo':
        return 'nfo'
    if name == 'movie.json':
        return 'json'
    if name == 'fanart.jpg':
        return 'fanart'
    if name == 'poster.jpg':
        return 'poster'
    if os.path.splitext(name)[1].lower() in video_exts:
        return 'video'
    return 'other'


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 16), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_json_sha256(obj):
    text = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _build_manifest(root: Path, video_exts):
    video_exts = {ext.lower() for ext in video_exts}
    entries = []
    inode_groups = {}
    inode_sizes = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, '/')
            st = os.stat(full)
            entries.append({
                'path': rel,
                'kind': _classify_artifact(rel, video_exts),
                'size': st.st_size,
                'sha256': _sha256_file(full),
            })
            key = (st.st_dev, st.st_ino)
            inode_groups.setdefault(key, []).append(rel)
            inode_sizes[key] = st.st_size
    entries.sort(key=lambda item: item['path'])
    counts = {}
    for entry in entries:
        counts[entry['kind']] = counts.get(entry['kind'], 0) + 1
    return {
        'v': 1,
        'kind': 'bench_manifest',
        'counts': dict(sorted(counts.items())),
        'total_bytes': sum(entry['size'] for entry in entries),
        'physical_bytes': sum(inode_sizes.values()),
        'hardlink_groups': sorted(sorted(paths) for paths in inode_groups.values() if len(paths) > 1),
        'entries': entries,
    }


def _extract_fields(completed):
    fields = {}
    for movie in completed:
        key = movie.dvdid or movie.cid
        json_path = os.path.splitext(movie.nfo_file)[0] + '.json'
        with open(json_path, encoding='utf-8') as f:
            data = json.load(f)
        fields[key] = {name: data.get(name) for name in CORE_FIELDS}
    return dict(sorted(fields.items()))


def _config_summary(variant: Variant):
    from javsp.config import Cfg

    cfg = Cfg()
    summary = {
        'workers': variant.workers,
        'hard_link': variant.hard_link,
        'move_files': True,
        'translator_engine': None,
        'extra_fanarts': False,
        'crawler_sites': list(STRATEGY_SITES) if variant.multi_site else [MOCK_SITE],
        'network_retry': variant.retry,
        'sleep_after_scraping': 'disabled-by-bench',
        'output_folder_pattern': cfg.summarizer.path.output_folder_pattern,
        'basename_pattern': cfg.summarizer.path.basename_pattern,
        'nfo_title_pattern': cfg.summarizer.nfo.title_pattern,
        'mock_network': True,
        'simulated_latency': 'none',
    }
    if variant.scenario in ('strategy_compare', 'cache_rounds'):
        summary['strategy'] = variant.strategy
        summary['cache_mode'] = variant.cache_mode
    return summary


def _git_info():
    def git(*args):
        try:
            proc = subprocess.run(
                ['git', *args], cwd=_REPO_ROOT, capture_output=True, text=True, timeout=10)
        except Exception:
            return None
        return proc.stdout.strip() if proc.returncode == 0 else None

    status = git('status', '--porcelain')
    return {
        'commit': git('rev-parse', 'HEAD'),
        'describe': git('describe', '--tags', '--always'),
        'dirty': bool(status) if status is not None else None,
    }


def _package_versions():
    versions = {}
    for name in ('Pillow', 'lxml', 'requests', 'confz', 'pydantic', 'pydantic-core', 'tqdm'):
        try:
            versions[name] = importlib_metadata.version(name)
        except importlib_metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def _collect_versions():
    try:
        javsp_version = importlib_metadata.version('javsp')
    except importlib_metadata.PackageNotFoundError:
        javsp_version = None
    return {
        'javsp': javsp_version,
        'git': _git_info(),
        'python': platform.python_version(),
        'platform': platform.platform(),
        'packages': _package_versions(),
    }


def _stage_timings(events):
    """按 A02 结构化事件汇总分段耗时：前 7 段为各 job 同阶段耗时之和，finish 为批次总耗时"""
    totals = {stage: 0.0 for stage in STAGES if stage != 'finish'}
    seen = set()
    finish = None
    for event in events:
        stage = event.get('stage')
        name = event.get('event')
        if name == 'stage_finished' and stage in totals:
            totals[stage] += float(event.get('elapsed_ms') or 0.0)
            seen.add(stage)
        elif name == 'run_finished':
            finish = event.get('elapsed_ms')
    result = {}
    for stage in STAGES:
        if stage == 'finish':
            result[stage] = round(float(finish), 3) if finish is not None else None
        else:
            result[stage] = round(totals[stage], 3) if stage in seen else None
    return result


def _run_variant(variant: Variant, repeat_index: int, versions: dict, state_dir=None):
    from javsp import __main__ as javsp_main
    from javsp.config import Cfg, CrawlerID
    from javsp.core import events as event_mod
    from javsp.crawler import strategy as crawl_strategy
    from javsp.file import scan_movies
    from javsp.storage import cache as storage_cache
    from javsp.storage import db as storage_db

    with tempfile.TemporaryDirectory(prefix='javsp_bench_') as tmp:
        sandbox = Path(tmp)
        _write_inputs(sandbox, variant.scenario)
        recorder = Recorder()
        if variant.scenario == 'strategy_compare':
            site_parsers = _make_strategy_site_parsers(recorder)
            parser = None
        else:
            parser = _make_crawler_parser(variant.scenario, recorder)
            site_parsers = {MOCK_SITE: parser}
        fake_download = _make_download(recorder)
        cfg = Cfg()
        selection = ([CrawlerID.javbus, CrawlerID.javdb, CrawlerID.javlib, CrawlerID.jav321]
                     if variant.multi_site else [CrawlerID.javbus])
        overrides = [
            (cfg.scanner, 'minimum_size', 0),
            (cfg.scanner, 'manual', False),
            (cfg.scanner, 'only_ids', []),
            (cfg.scanner, 'skip_nfo_dir', True),
            (cfg.scanner, 'input_directory', sandbox),
            (cfg.summarizer, 'move_files', True),
            (cfg.summarizer.path, 'hard_link', variant.hard_link),
            (cfg.summarizer.extra_fanarts, 'enabled', False),
            (cfg.translator, 'engine', None),
            (cfg.other, 'workers', variant.workers),
            (cfg.crawler.selection, 'normal', selection),
            (cfg.crawler, 'strategy', variant.strategy),
            (cfg.network, 'retry', variant.retry),
        ]
        cache_db = None
        cache_store = None
        previous_cache = None
        cache_stats = None
        site_summary = None
        new_scenario = variant.scenario in ('strategy_compare', 'cache_rounds')
        if new_scenario:
            crawl_strategy.reset_metrics()
        if variant.cache_mode in ('cold', 'hot') and state_dir is not None:
            cache_db = storage_db.open_cache_database(state_dir=state_dir)
            cache_db.prepare()
            cache_store = storage_cache.CacheStore(cache_db)
        old_cwd = os.getcwd()
        try:
            os.chdir(sandbox)
            if cache_store is not None:
                previous_cache = storage_cache.activate_cache(cache_store)
            with _config_overrides(overrides), \
                    _mock_site_modules(site_parsers), \
                    _capture_main_logs(recorder), \
                    _no_sleep(), \
                    _patched_attr(javsp_main, 'download', fake_download), \
                    _patched_attr(javsp_main, 'tqdm', _SilentTqdm):
                event_log = event_mod.EventLog()
                event_log.start_run()
                start = time.perf_counter()
                try:
                    movies = scan_movies(str(sandbox), events=event_log)
                    completed = javsp_main.RunNormalMode(movies, events=event_log)
                finally:
                    duration_ms = (time.perf_counter() - start) * 1000.0
                    crawler_stats = _snapshot_crawler_stats()
                    if new_scenario:
                        site_summary = crawl_strategy.global_metrics().site_summary()
                    javsp_main.reset_crawler_stats()
                stages_ms = _stage_timings(event_log.events)
                event_log.close()
                manifest = _build_manifest(sandbox, cfg.scanner.filename_extensions)
                fields = _extract_fields(completed)
                failures = _extract_failures(recorder.error_logs, sandbox)
                config_summary = _config_summary(variant)
        finally:
            if cache_store is not None:
                cache_stats = cache_store.stats()
                storage_cache.deactivate_cache(previous_cache)
            if cache_db is not None:
                cache_db.close()
            os.chdir(old_cwd)

        if variant.scenario == 'strategy_compare':
            run_id = f'{variant.scenario}_{variant.strategy}_r{repeat_index}'
        elif variant.scenario == 'cache_rounds':
            run_id = f'{variant.scenario}_{variant.cache_mode}_r{repeat_index}'
        else:
            run_id = f'{variant.scenario}_w{variant.workers}_hl{int(variant.hard_link)}_r{repeat_index}'
        crawler_counts = dict(sorted(recorder.site_calls.items()))
        download_count = len(recorder.download_urls)
        failure_types = {}
        for failure in failures:
            failure_types[failure['type']] = failure_types.get(failure['type'], 0) + 1
        record = {
            'v': 1,
            'kind': 'bench_record',
            'bench_version': BENCH_VERSION,
            'run_id': run_id,
            'scenario': variant.scenario,
            'repeat': repeat_index,
            'versions': versions,
            'config': config_summary,
            'duration_ms': round(duration_ms, 3),
            'stages_ms': stages_ms,
            'requests': {
                'total': sum(crawler_counts.values()) + download_count,
                'crawler': crawler_counts,
                'download': download_count,
                'translation': 0,
            },
            'crawler_stats': crawler_stats,
            'failures': failures,
            'failure_types': dict(sorted(failure_types.items())),
            'artifacts': {
                'movies_expected': len(_scenario_codes(variant.scenario)),
                'movies_completed': len(completed),
                'counts': manifest['counts'],
                'total_bytes': manifest['total_bytes'],
                'physical_bytes': manifest['physical_bytes'],
                'hardlink_group_count': len(manifest['hardlink_groups']),
                'manifest_file': f'manifests/{run_id}.json',
                'manifest_sha256': _canonical_json_sha256(manifest),
                'fields_sha256': _canonical_json_sha256(fields),
                'fields': fields,
            },
        }
        if variant.scenario == 'strategy_compare':
            record['strategy'] = variant.strategy
            record['site_summary'] = site_summary
        elif variant.scenario == 'cache_rounds':
            record['cache_mode'] = variant.cache_mode
            record['cache_stats'] = cache_stats
            record['site_summary'] = site_summary
        return record, manifest


def build_variants(scenarios=None, workers=None, include_hardlink=True):
    if not scenarios:
        scenarios = list(SCENARIO_NAMES)
    variants = []
    if 'small_batch' in scenarios:
        for worker_count in (list(workers) if workers else [1, 3, 8]):
            variants.append(Variant('small_batch', workers=int(worker_count), hard_link=False))
        if include_hardlink:
            variants.append(Variant('small_batch', workers=3, hard_link=True))
    if 'fault_injection' in scenarios:
        variants.append(Variant('fault_injection', workers=1, hard_link=False, retry=2))
    if 'strategy_compare' in scenarios:
        for strategy in ('full', 'balanced', 'fast'):
            variants.append(Variant('strategy_compare', workers=1, hard_link=False, retry=1,
                                    strategy=strategy, multi_site=True))
    if 'cache_rounds' in scenarios:
        for mode in ('disabled', 'cold', 'hot'):
            variants.append(Variant('cache_rounds', workers=1, hard_link=False, retry=1,
                                    cache_mode=mode))
    return variants


def render_summary(records):
    lines = [
        '# JavSP 离线基准汇总',
        '',
        f'记录数: {len(records)}（bench v{BENCH_VERSION}，模拟站点与下载，零网络延迟）',
        '',
        '| 场景 | workers | hard_link | 轮次 | 耗时(ms) | 站点请求 | 下载请求 | 翻译请求 | 完成/期望 | 失败 | 清单摘要 |',
        '| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |',
    ]
    for record in records:
        requests_info = record['requests']
        artifacts = record['artifacts']
        lines.append(
            f"| {record['scenario']} | {record['config']['workers']} "
            f"| {'是' if record['config']['hard_link'] else '否'} | {record['repeat']} "
            f"| {record['duration_ms']:.3f} | {sum(requests_info['crawler'].values())} "
            f"| {requests_info['download']} | {requests_info['translation']} "
            f"| {artifacts['movies_completed']}/{artifacts['movies_expected']} "
            f"| {len(record['failures'])} | `{artifacts['manifest_sha256'][:12]}` |"
        )
    groups = {}
    for record in records:
        key = (record['scenario'], record['config']['workers'], record['config']['hard_link'])
        groups.setdefault(key, []).append(record['duration_ms'])
    lines += [
        '',
        '## 中位耗时',
        '',
        '| 场景 | workers | hard_link | 轮次 | 中位耗时(ms) |',
        '| --- | ---: | --- | ---: | ---: |',
    ]
    for (scenario, worker_count, hard_link), durations in sorted(groups.items()):
        lines.append(
            f"| {scenario} | {worker_count} | {'是' if hard_link else '否'} "
            f"| {len(durations)} | {statistics.median(durations):.3f} |"
        )
    site_records = [record for record in records if record.get('site_summary')]
    if site_records:
        lines += [
            '',
            '## 站点汇总（策略与缓存场景）',
            '',
            '| 场景 | 配置 | 站点 | 成功率 | 均耗时ms | 字段贡献 | 补抓 | 缓存命中/未命中 |',
            '| --- | --- | --- | ---: | ---: | ---: | ---: | --- |',
        ]
        for record in site_records:
            label = record.get('strategy') or record.get('cache_mode') or ''
            for site, info in sorted((record.get('site_summary') or {}).items()):
                lines.append(
                    f"| {record['scenario']} | {label} | {site} "
                    f"| {info['success_rate']:.0%} | {info['avg_elapsed_ms']:.3f} "
                    f"| {info['field_contribution']} | {info['supplements']} "
                    f"| {info['cache_hits']}/{info['cache_misses']} |"
                )
    return '\n'.join(lines)


def run_benchmark(scenarios=None, repeat=1, warmup=0, out_dir=None, workers=None, include_hardlink=True):
    if scenarios and 'all' in scenarios:
        scenarios = None
    unknown = sorted(set(scenarios or ()) - set(SCENARIO_NAMES))
    if unknown:
        raise ValueError(f'未知场景: {", ".join(unknown)}')
    repeat = max(1, int(repeat))
    warmup = max(0, int(warmup))
    variants = build_variants(scenarios, workers=workers, include_hardlink=include_hardlink)
    versions = _collect_versions()
    out_path = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix='javsp_bench_out_'))
    manifests_dir = out_path / 'manifests'
    manifests_dir.mkdir(parents=True, exist_ok=True)

    records = []
    cache_states = {}
    temp_cache_dirs = []
    try:
        for variant in variants:
            for _ in range(warmup):
                _run_variant(variant, 0, versions)
            for index in range(1, repeat + 1):
                state_dir = None
                if variant.scenario == 'cache_rounds':
                    if variant.cache_mode == 'cold':
                        state_dir = Path(tempfile.mkdtemp(prefix='javsp_bench_cache_'))
                        temp_cache_dirs.append(state_dir)
                        cache_states[index] = state_dir
                    elif variant.cache_mode == 'hot':
                        state_dir = cache_states.get(index)
                        if state_dir is None:
                            state_dir = Path(tempfile.mkdtemp(prefix='javsp_bench_cache_'))
                            temp_cache_dirs.append(state_dir)
                            cache_states[index] = state_dir
                record, manifest = _run_variant(variant, index, versions, state_dir=state_dir)
                manifest_path = manifests_dir / f"{record['run_id']}.json"
                manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
                manifest_path.write_text(manifest_text, encoding='utf-8')
                records.append(record)
    finally:
        for path in temp_cache_dirs:
            shutil.rmtree(path, ignore_errors=True)

    record_file = out_path / 'records.jsonl'
    with open(record_file, 'w', encoding='utf-8') as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + '\n')
    summary_text = render_summary(records)
    summary_file = out_path / 'summary.md'
    summary_file.write_text(summary_text + '\n', encoding='utf-8')
    return {
        'out_dir': str(out_path),
        'record_file': str(record_file),
        'summary_file': str(summary_file),
        'manifest_dir': str(manifests_dir),
        'records': records,
    }


def build_arg_parser():
    parser = argparse.ArgumentParser(
        prog='bench',
        description='JavSP 离线基准工具（只在临时目录中使用模拟数据运行，不读取用户媒体目录）')
    parser.add_argument('--scenario', action='append', choices=SCENARIO_NAMES,
                        help='要运行的场景，可重复指定；默认运行全部')
    parser.add_argument('--workers', default='',
                        help='small_batch 的 workers 列表，逗号分隔（默认 1,3,8）')
    parser.add_argument('--no-hardlink', action='store_true',
                        help='跳过 small_batch 的硬链接组')
    parser.add_argument('--repeat', type=int, default=3,
                        help='每个配置计入结果的轮次（默认 3）')
    parser.add_argument('--warmup', type=int, default=1,
                        help='每个配置计入结果前的预热轮次（默认 1）')
    parser.add_argument('--out', help='输出目录（默认新建临时目录）')
    return parser


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    workers = [int(item) for item in args.workers.split(',') if item.strip()] if args.workers else None
    result = run_benchmark(
        scenarios=args.scenario,
        repeat=args.repeat,
        warmup=args.warmup,
        out_dir=args.out,
        workers=workers,
        include_hardlink=not args.no_hardlink,
    )
    summary_text = render_summary(result['records'])
    print(summary_text)
    print()
    print(f"记录: {result['record_file']}")
    print(f"汇总: {result['summary_file']}")
    print(f"清单: {result['manifest_dir']}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
