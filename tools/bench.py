#!/usr/bin/env python
"""JavShelf 离线基准工具（A01 基线）。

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
# 顶层导入会让本工具的 --help 被 JavShelf 的参数解析器抢先处理。
BENCH_VERSION = 1
MOCK_SITE = 'javbus'
SCENARIO_NAMES = ('small_batch', 'fault_injection', 'strategy_compare', 'cache_rounds',
                  'library_drill', 'c_stage_quality')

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



def _drill_jpeg_bytes(color=None, size=(160, 120)):
    buf = io.BytesIO()
    Image.new('RGB', size, color or (40, 110, 180)).save(buf, format='JPEG')
    return buf.getvalue()


def run_library_drill(out_dir=None):
    """B08 样本库迁移与故障演练：使用临时脱敏库走完导入/体检/预览/中断/恢复/撤销。"""
    started = time.perf_counter()
    steps = []

    def step(name, ok, detail=None):
        steps.append({'name': name, 'ok': bool(ok), 'detail': detail or {}})
        return ok

    out_path = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix='javsp_drill_out_'))
    out_path.mkdir(parents=True, exist_ok=True)
    sandbox = Path(tempfile.mkdtemp(prefix='javsp_library_drill_'))
    db = None
    saved_cfg = []
    saved_disk_usage = None
    try:
        from javsp.config import Cfg, Duration
        from javsp.core import plan as plan_mod
        from javsp.core import recovery
        from javsp.core.transaction import SimulatedInterruption
        from javsp.library import health as health_mod
        from javsp.library import index as index_mod
        from javsp.library import repair as repair_mod
        from javsp.storage import db as storage_db
        from javsp.storage import jobs as jobs_mod

        lib = sandbox / '样本库'
        organized = lib / '#整理完成'
        actor_dir = organized / '演员甲'
        v1 = actor_dir / '[ABC-123] 旧标题'
        v1.mkdir(parents=True)
        v2 = organized / '演员乙' / '[ABC-123] 第二版'
        v2.mkdir(parents=True)

        metadata1 = {
            'dvdid': 'ABC-123', 'title': '中文标题', 'ori_title': '日本語タイトル',
            'actress': ['演员甲'], 'plot': '中文简介', 'score': '8.5', 'genre': ['剧情'],
            'genre_norm': ['剧情'],
            'preview_pics': ['https://bench.invalid/pic/0.jpg', 'https://bench.invalid/pic/1.jpg'],
            'sources': {'jav321': {'actress_pics': {'演员甲': 'https://pics.dmm.co.jp/drill.jpg'}}},
            'actress_pics': {'演员甲': 'https://www.javbus.com/drill.jpg'},
        }
        metadata2 = {
            'dvdid': 'ABC-123', 'title': '第二版', 'actress': ['演员乙'], 'plot': '第二版简介',
            'score': '7.5', 'genre': ['剧情'], 'preview_pics': [],
        }
        nfo1 = ('<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n'
                '<movie><title>ABC-123 中文标题</title><plot>中文简介</plot>'
                '<rating>8.5</rating><actor><name>演员甲</name>'
                '<thumb>https://www.javbus.com/drill.jpg</thumb></actor>'
                '<custom>keep-me</custom></movie>')
        nfo2 = ('<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n'
                '<movie><title>ABC-123 第二版</title><plot>第二版简介</plot></movie>')
        (v1 / 'ABC-123.mp4').write_bytes(b'drill-video-one' * 16)
        (v2 / 'ABC-123.mp4').write_bytes(b'drill-video-two' * 16)
        (v1 / 'movie.json').write_text(json.dumps(metadata1, ensure_ascii=False), encoding='utf-8')
        (v2 / 'movie.json').write_text(json.dumps(metadata2, ensure_ascii=False), encoding='utf-8')
        (v1 / 'movie.nfo').write_text(nfo1, encoding='utf-8')
        (v2 / 'movie.nfo').write_text(nfo2, encoding='utf-8')
        (v1 / 'poster.jpg').write_bytes(_drill_jpeg_bytes((80, 20, 40), (140, 200)))
        (v1 / 'fanart.jpg').write_bytes(_drill_jpeg_bytes())
        (v2 / 'poster.jpg').write_bytes(_drill_jpeg_bytes((80, 20, 40), (140, 200)))
        (v2 / 'fanart.jpg').write_bytes(_drill_jpeg_bytes((10, 90, 30)))
        # 未选中的用户自定义文件，必须全程保持不变
        note1 = v1 / '手工备注.txt'
        note2 = v2 / '手工备注.txt'
        note1.write_text('请勿改动版本一备注', encoding='utf-8')
        note2.write_text('请勿改动版本二备注', encoding='utf-8')
        v1_video_sha = hashlib.sha256((v1 / 'ABC-123.mp4').read_bytes()).hexdigest()
        note_hashes = {
            'v1': hashlib.sha256(note1.read_bytes()).hexdigest(),
            'v2': hashlib.sha256(note2.read_bytes()).hexdigest(),
        }
        v2_snapshot = _build_manifest(v2, {'.mp4'})

        cfg = Cfg()
        state_dir = sandbox / 'state'
        settings = [
            (cfg.scanner, 'input_directory', lib),
            (cfg.scanner, 'manual', False),
            (cfg.scanner, 'only_ids', []),
            (cfg.scanner, 'minimum_size', 0),
            (cfg.storage, 'state_dir', state_dir),
            (cfg.storage, 'cache_enabled', False),
            (cfg.summarizer.path, 'output_folder_pattern', '#整理完成/{actress}/[{num}] {title}'),
            (cfg.summarizer.path, 'basename_pattern', '{num}'),
            (cfg.summarizer.nfo, 'title_pattern', '{num} {title}'),
            (cfg.summarizer.cover, 'add_label', False),
            (cfg.summarizer.cover.crop, 'engine', None),
            (cfg.summarizer.extra_fanarts, 'scrap_interval', Duration(0)),
            (cfg.maintenance, 'min_free_mib', 0),
            (cfg.maintenance, 'backup_retention_days', 14),
        ]
        for owner, name, value in settings:
            saved_cfg.append((owner, name, vars(owner).get(name)))
            vars(owner)[name] = value
        saved_cfg.append((cfg.translator, 'engine', vars(cfg.translator).get('engine')))
        vars(cfg.translator)['engine'] = None

        # 1. 导入旧版媒体库
        db = storage_db.prepare_library_database(state_dir=state_dir)
        first = index_mod.sync_library_index(db, lib, cfg=cfg)
        items = index_mod.list_items(db)
        step('import_old_library', first['available'] and len(items) == 2 and
             first['works'] == 1, {'items': len(items), 'works': first['works']})
        item1 = next(i for i in items if '旧标题' in (i.get('dir_path') or ''))
        item2 = next(i for i in items if '第二版' in (i.get('dir_path') or ''))

        # 2. 人工改名（模拟用户在计划外改目录名）
        manual_dir = actor_dir / '[ABC-123] 手工名'
        os.rename(v1, manual_dir)
        v1 = manual_dir
        index_mod.sync_library_index(db, lib, cfg=cfg)
        items = index_mod.list_items(db)
        item1 = next(i for i in items if '手工名' in (i.get('dir_path') or ''))

        # 3. 只读体检
        media_before_health = _sha_media_tree(lib)
        health_report = health_mod.check_library(lib, db=db, cfg=cfg, mode='deep')
        step('readonly_health', health_report['available'] and
             health_report['read_only'] and _sha_media_tree(lib) == media_before_health and
             'naming_deviation' in health_report['summary']['by_code'],
             {'issues': health_report['summary']['issues'],
              'by_code': health_report['summary']['by_code']})

        # 4. 生成预览计划（仅条目一：补图/头像/改名）
        media_before_plan = _sha_media_tree(lib)
        plan = repair_mod.create_plan(
            db, lib, cfg, selected=['fanart', 'thumbs', 'rename'],
            item_filters=[item1['item_id']])
        step('preview_no_media_write',
             bool(plan['actions']) and _sha_media_tree(lib) == media_before_plan,
             {'actions': [a['type'] for a in plan['actions']],
              'conflicts': len(plan.get('conflicts') or [])})

        # 5. 临时断盘：挂载不可用时不丢索引
        offline = sandbox / 'offline-library'
        os.rename(lib, offline)
        offline_result = index_mod.sync_library_index(db, lib, cfg=cfg)
        kept = len(index_mod.list_items(db))
        os.rename(offline, lib)
        step('mount_disconnect_preserves_index',
             offline_result.get('available') is False and kept == 2,
             {'available': offline_result.get('available'), 'items_kept': kept})
        index_mod.sync_library_index(db, lib, cfg=cfg)

        # 6. 低磁盘空间：写入前停止且不改媒体
        media_before_low_disk = _sha_media_tree(lib)
        saved_disk_usage = shutil.disk_usage
        shutil.disk_usage = lambda _p: SimpleNamespace(total=1024, used=1024, free=0)
        try:
            low_result = repair_mod.apply_plan(db, plan, cfg,
                                               downloader=_drill_downloader())
        finally:
            shutil.disk_usage = saved_disk_usage
            saved_disk_usage = None
        step('low_disk_blocked_before_write',
             low_result.get('ok') is False and
             any(e.get('error_type') == 'InsufficientSpaceError'
                 for e in low_result.get('errors') or []) and
             _sha_media_tree(lib) == media_before_low_disk,
             {'status': low_result.get('status')})

        # 7. 意外强退（文件发布后、数据库确认前中断）并恢复
        download_calls = []

        def abort_after_publish(name, context):
            return name == 'after_publish'

        interrupted = False
        try:
            repair_mod.apply_plan(db, plan, cfg, failpoint=abort_after_publish,
                                  downloader=_drill_downloader(download_calls))
        except SimulatedInterruption:
            interrupted = True
        crash_nfo = lib / '#整理完成' / '演员甲' / '[ABC-123] 手工名' / 'movie.nfo'
        nfo_after_crash = (crash_nfo.stat().st_mtime_ns, crash_nfo.read_bytes()) \
            if crash_nfo.is_file() else None
        view = recovery.reconcile_library(db, root=lib, cfg=cfg)
        resume_result = recovery.resume_plan(
            db, cfg, plan['plan_id'], root=lib, downloader=_drill_downloader(download_calls))
        canonical = lib / '#整理完成' / '演员甲' / '[ABC-123] 中文标题'
        resumed_nfo = canonical / 'movie.nfo'
        adopted_no_rewrite = False
        if nfo_after_crash and resumed_nfo.is_file():
            # 中断时 NFO 已发布，恢复后不应再次重写
            adopted_no_rewrite = (resumed_nfo.stat().st_mtime_ns,
                                  resumed_nfo.read_bytes()) == nfo_after_crash
        step('abrupt_exit_and_resume',
             interrupted and resume_result.get('ok') and
             resume_result.get('status') == 'applied' and canonical.is_dir() and
             (canonical / 'extrafanart' / '0.jpg').is_file() and
             len(view.get('needs_review') or []) == 0 and adopted_no_rewrite,
             {'interrupted': interrupted, 'resume_status': resume_result.get('status'),
              'resumed_actions': resume_result.get('actions_committed'),
              'nfo_not_rewritten': adopted_no_rewrite,
              'completed_before_resume': len(view.get('completed') or []),
              'unexecuted_before_resume': len(view.get('unexecuted') or [])})

        # 8. 核对未选文件/视频内容/其他版本
        # 8.1 撤销
        preview = recovery.preview_undo(db, plan['plan_id'])
        undo_result = recovery.undo_plan(db, plan['plan_id'], cfg, root=lib)
        restored_manual = lib / '#整理完成' / '演员甲' / '[ABC-123] 手工名'
        step('undo_restores_previous_state',
             preview.get('undoable') is True and undo_result.get('ok') and
             undo_result.get('status') == 'applied' and restored_manual.is_dir() and
             not canonical.exists() and
             not (restored_manual / 'extrafanart' / '0.jpg').exists(),
             {'undo_status': undo_result.get('status'),
              'preview_changes': len(preview.get('changes') or [])})

        # 8.2 逐个核对视频内容、未选文件与历史记录
        restored_video = restored_manual / 'ABC-123.mp4'
        restored_video_sha = hashlib.sha256(restored_video.read_bytes()).hexdigest()
        note1_now = hashlib.sha256((restored_manual / '手工备注.txt').read_bytes()).hexdigest()
        note2_now = hashlib.sha256((v2 / '手工备注.txt').read_bytes()).hexdigest()
        v2_now = _build_manifest(v2, {'.mp4'})
        nfo_text = (restored_manual / 'movie.nfo').read_text(encoding='utf-8')
        history = jobs_mod.get_history(db)
        undo_plans = [p for p in history['plans'] if p['kind'] == 'undo']
        step('unselected_files_and_history_verified',
             restored_video_sha == v1_video_sha and
             note1_now == note_hashes['v1'] and note2_now == note_hashes['v2'] and
             v2_now == v2_snapshot and '<custom>keep-me</custom>' in nfo_text and
             any(r['kind'] in ('apply', 'resume') for r in history['runs']) and
             bool(undo_plans),
             {'video_unchanged': restored_video_sha == v1_video_sha,
              'v1_note_unchanged': note1_now == note_hashes['v1'],
              'v2_note_unchanged': note2_now == note_hashes['v2'],
              'other_version_unchanged': v2_now == v2_snapshot,
              'history_runs': len(history['runs']),
              'history_plans': len(history['plans']),
              'history_actions': len(history['actions'])})

        manifest = _build_manifest(restored_manual, {'.mp4'})
        record = {
            'run_id': 'library_drill_r1',
            'scenario': 'library_drill',
            'repeat': 1,
            'duration_ms': round((time.perf_counter() - started) * 1000.0, 3),
            'config': {'workers': 1, 'hard_link': False},
            'requests': {'total': len(download_calls), 'crawler': {},
                         'download': len(download_calls), 'translation': 0},
            'failures': [s for s in steps if not s['ok']],
            'artifacts': {
                'movies_expected': 2,
                'movies_completed': 2 if all(s['ok'] for s in steps) else 0,
                'manifest_sha256': _canonical_json_sha256(manifest),
                'checks': {s['name']: s['ok'] for s in steps},
            },
            'steps': steps,
            'ok': all(s['ok'] for s in steps),
            'report_file': str(out_path / 'library_drill_report.json'),
        }
        (out_path / 'library_drill_report.json').write_text(
            json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
            encoding='utf-8')
        return record
    except Exception as e:
        record = {
            'run_id': 'library_drill_r1',
            'scenario': 'library_drill',
            'repeat': 1,
            'duration_ms': round((time.perf_counter() - started) * 1000.0, 3),
            'config': {'workers': 1, 'hard_link': False},
            'requests': {'total': 0, 'crawler': {}, 'download': 0, 'translation': 0},
            'failures': [{'name': 'library_drill', 'ok': False,
                          'detail': {'error': f'{type(e).__name__}: {e}'}}],
            'artifacts': {'movies_expected': 2, 'movies_completed': 0,
                          'manifest_sha256': '', 'checks': {}},
            'steps': steps,
            'ok': False,
            'error': f'{type(e).__name__}: {e}',
        }
        return record
    finally:
        if saved_disk_usage is not None:
            shutil.disk_usage = saved_disk_usage
        for owner, name, old in reversed(saved_cfg):
            vars(owner)[name] = old
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
        shutil.rmtree(sandbox, ignore_errors=True)


def _sha_media_tree(root):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return result


def run_c_stage_quality(out_dir=None):
    """C 阶段质量与并发样本：重复检测/硬链接、Jellyfin 命名、缺 FFprobe 降级、演员与流水线。"""
    started = time.perf_counter()
    checks = {}
    details = {}
    tmp = Path(tempfile.mkdtemp(prefix='javsp_c_quality_'))
    try:
        from javsp.library import actors as actors_mod
        from javsp.library import duplicates as dup_mod
        from javsp.library import naming as naming_mod
        from javsp.core.pipeline import Pipeline, Stage
        from javsp.services import probe as probe_mod
        from javsp.storage import db as storage_db

        media = tmp / 'media'
        media.mkdir()
        a = media / 'ABC-101.mp4'
        b = media / 'ABC-101-copy.mp4'
        a.write_bytes(b'bench-video-content' * 64)
        b.write_bytes(a.read_bytes())
        link = media / 'ABC-101-link.mp4'
        os.link(a, link)
        other = media / 'ABC-102.mp4'
        other.write_bytes(b'X' * a.stat().st_size)
        report = dup_mod.find_duplicates(paths=[a, b, link, other])
        checks['duplicate_hardlink'] = (
            report['read_only'] and len(report['hardlink_groups']) == 1 and
            report['reclaimable_bytes'] == a.stat().st_size and
            all(str(other) not in g['paths'] for g in report['duplicates']))
        details['duplicate_reclaimable_bytes'] = report['reclaimable_bytes']

        name = naming_mod.jellyfin_media_filename(
            '[ABC-123] 示例标题', ext='.mkv', version='1080p', part_total=2, part_index=1)
        checks['naming_jellyfin'] = name == '[ABC-123] 示例标题 - 1080p - CD1.mkv'
        details['naming_sample'] = name

        probe_result = probe_mod.probe_media(
            str(a), ffprobe='__missing_ffprobe__')
        checks['probe_degrade'] = (
            probe_result['available'] is False and probe_result['error'] == 'ffprobe_missing')
        details['probe_error'] = probe_result['error']

        db = storage_db.prepare_library_database(state_dir=tmp / 'state')
        try:
            ids = actors_mod.import_actor_records(db, [
                {'item_id': 'i-1', 'name': 'Person A', 'display_name': '同名'},
                {'item_id': 'i-2', 'name': 'Person B', 'display_name': '同名'},
            ])
            checks['actors_no_auto_merge'] = len(set(ids)) == 2
            details['actor_count'] = len(set(ids))
        finally:
            db.close()

        def stage_fn(task, ctx):
            ctx.check_cancelled()
            return {'value': task.payload['value'] + 1}

        pipeline = Pipeline([Stage('c-stage', stage_fn, workers=3, queue_size=2)], max_queue=2)
        tasks = pipeline.run([{'value': i} for i in range(12)])
        checks['pipeline_terminal_once'] = (
            all(t.terminal_status == 'succeeded' for t in tasks) and
            [t.result['value'] for t in tasks] == [i + 1 for i in range(12)])
        details['pipeline_tasks'] = len(tasks)
    except Exception as e:
        checks['error'] = False
        details['error'] = f'{type(e).__name__}: {e}'
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ok = bool(checks) and all(bool(v) for v in checks.values())
    record = {
        'v': 1,
        'kind': 'bench_record',
        'bench_version': BENCH_VERSION,
        'run_id': 'c_stage_quality_r1',
        'scenario': 'c_stage_quality',
        'repeat': 1,
        'duration_ms': round((time.perf_counter() - started) * 1000.0, 3),
        'config': {'workers': 3},
        'requests': {'total': 0, 'crawler': {}, 'download': 0, 'translation': 0},
        'failures': [] if ok else [{'type': 'c_stage_quality', 'name': k} for k, v in checks.items() if not v],
        'artifacts': {'checks': checks, 'details': details},
        'ok': ok,
    }
    out_path = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix='javsp_c_quality_out_'))
    out_path.mkdir(parents=True, exist_ok=True)
    (out_path / 'c_stage_quality_report.json').write_text(
        json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return record


def _drill_downloader(calls=None):
    def download_fn(url, dest):
        if calls is not None:
            calls.append(url)
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(_drill_jpeg_bytes((30, 120, 60), (120, 90)))
        return {'total': Path(dest).stat().st_size, 'elapsed': 0.0, 'rate': 0.0}
    return download_fn

def render_summary(records):
    normal_records = [r for r in records if r.get('scenario') not in (
        'library_drill', 'c_stage_quality')]
    drill_records = [r for r in records if r.get('scenario') == 'library_drill']
    c_quality_records = [r for r in records if r.get('scenario') == 'c_stage_quality']
    lines = [
        '# JavShelf 离线基准汇总',
        '',
        f'记录数: {len(normal_records)}（bench v{BENCH_VERSION}，模拟站点与下载，零网络延迟）',
        '',
        '| 场景 | workers | hard_link | 轮次 | 耗时(ms) | 站点请求 | 下载请求 | 翻译请求 | 完成/期望 | 失败 | 清单摘要 |',
        '| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |',
    ]
    for record in normal_records:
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
    for record in normal_records:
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
    site_records = [record for record in normal_records if record.get('site_summary')]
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
    if drill_records:
        lines += [
            '',
            '## 样本库迁移与故障演练（library_drill）',
            '',
            '| 检查项 | 结果 | 详情 |',
            '| --- | --- | --- |',
        ]
        for record in drill_records:
            for step_info in record.get('steps') or []:
                lines.append(
                    f"| {step_info.get('name')} | {'通过' if step_info.get('ok') else '失败'} "
                    f"| `{json.dumps(step_info.get('detail') or {}, ensure_ascii=False)}` |")
            lines.append(
                f"| 总体 | {'通过' if record.get('ok') else '失败'} "
                f"| 耗时 {record.get('duration_ms', 0):.1f} ms |")
    if c_quality_records:
        lines += [
            '',
            '## C 阶段质量样本（c_stage_quality）',
            '',
            '| 检查项 | 结果 | 详情 |',
            '| --- | --- | --- |',
        ]
        for record in c_quality_records:
            for name, passed in sorted((record.get('artifacts', {}).get('checks') or {}).items()):
                lines.append(f"| {name} | {'通过' if passed else '失败'} | `{name}` |")
            lines.append(
                f"| 总体 | {'通过' if record.get('ok') else '失败'} "
                f"| `{json.dumps(record.get('artifacts', {}).get('details') or {}, ensure_ascii=False)}` |")
    if any(r.get('scenario') == 'cache_rounds' and r.get('cache_mode') == 'hot'
           for r in normal_records):
        lines += ['', '说明：hot 为热缓存无网络样本（站点/下载请求为 0）；网络失败样本见 fault_injection。']
    return '\n'.join(lines)


def run_benchmark(scenarios=None, repeat=1, warmup=0, out_dir=None, workers=None, include_hardlink=True):
    drill_requested = bool(scenarios and 'library_drill' in scenarios)
    c_quality_requested = bool(scenarios and 'c_stage_quality' in scenarios)
    if drill_requested or c_quality_requested:
        scenarios = [s for s in scenarios
                     if s not in ('library_drill', 'c_stage_quality')] or None
    if scenarios and 'all' in scenarios:
        scenarios = None
    unknown = sorted(set(scenarios or ()) - set(SCENARIO_NAMES))
    if unknown:
        raise ValueError(f'未知场景: {", ".join(unknown)}')
    repeat = max(1, int(repeat))
    warmup = max(0, int(warmup))
    if (drill_requested or c_quality_requested) and scenarios is None:
        variants = []
    else:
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
    if drill_requested:
        records.append(run_library_drill(out_path))
    if c_quality_requested:
        records.append(run_c_stage_quality(out_path))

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
        description='JavShelf 离线基准工具（只在临时目录中使用模拟数据运行，不读取用户媒体目录）')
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
