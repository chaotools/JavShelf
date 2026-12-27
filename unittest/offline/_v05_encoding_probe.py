"""V05 编码/中文路径对照探针（由测试子进程调用，输出 UTF-8 JSON 结果）。

覆盖：旧 YAML 读取、分片扫描与跳过项、Jellyfin/默认命名、字幕名、NFO 关键字段、
UTF-8 日志、GUI 日志读取，以及连续两次普通整理不重复移动。
"""
from __future__ import annotations

import codecs
import copy
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import yaml  # noqa: E402
from confz import FileSource  # noqa: E402
from PIL import Image  # noqa: E402

from javsp import __main__ as main  # noqa: E402
from javsp.config import Cfg, CrawlerID  # noqa: E402
from javsp.core import events, transaction as tx  # noqa: E402
from javsp.datatype import MovieInfo  # noqa: E402
from javsp.file import (  # noqa: E402
    _common_char_prefix,
    _normalize_slice_files,
    get_failed_when_scan,
    scan_movies,
)
from javsp.library import naming  # noqa: E402
from javsp.nfo import read_nfo_fields, write_nfo  # noqa: E402
from javsp.storage import db as storage_db  # noqa: E402


def _write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _snapshot(root: Path):
    result = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            result[rel] = hashlib.sha256(full.read_bytes()).hexdigest()
    return result


def _patch_cfg(cfg, root, state_dir):
    values = [
        (cfg.scanner, 'input_directory', root),
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'manual', False),
        (cfg.scanner, 'only_ids', []),
        (cfg.scanner, 'skip_nfo_dir', True),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.summarizer.cover.crop, 'engine', None),
        (cfg.summarizer.cover, 'add_label', False),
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


def _fake_crawler(cover):
    def fake(movie, *args, **kwargs):
        info = MovieInfo(movie)
        info.title, info.actress, info.cover = '中文 标题', ['中文 演员'], str(cover)
        info.genre, info.plot, info.score = ['剧情'], '中文 简介', '8.0'
        return {'javbus': info}
    return fake


def main_probe(workdir: Path, out_path: Path):
    workdir = workdir.resolve()
    out_path = out_path.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    result = {
        'mode': {
            'utf8_mode': int(sys.flags.utf8_mode),
            'preferred_encoding': __import__('locale').getpreferredencoding(False),
            'filesystem_encoding': sys.getfilesystemencoding(),
            'python': '.'.join(str(v) for v in sys.version_info[:3]),
        }
    }

    # 1) 旧 YAML 配置读取（中文注释/默认值/旧 crop 配置）
    yaml_path = workdir / '旧 配置.yml'
    yaml_text = (REPO / 'config.yml').read_text(encoding='utf-8')
    yaml_path.write_text(yaml_text, encoding='utf-8')
    with Cfg.change_config_sources([FileSource(file=str(yaml_path))]):
        old_cfg = Cfg()
    result['config'] = {
        'default_title': old_cfg.summarizer.default.title,
        'default_actress': old_cfg.summarizer.default.actress,
        'output_pattern': old_cfg.summarizer.path.output_folder_pattern,
        'basename_pattern': old_cfg.summarizer.path.basename_pattern,
        'crop_engine': (old_cfg.summarizer.cover.crop.engine.name
                        if old_cfg.summarizer.cover.crop.engine else None),
        'yaml_bytes_unchanged': yaml_path.read_text(encoding='utf-8') == yaml_text,
    }

    # 2) 分片识别、跳过项与中文路径
    lib = workdir / '媒体 库'
    folder = lib / '输入 目录' / '中文 影片'
    _write(folder / 'ABC-123 CD2.mp4', b'part2' + b'x' * 200)
    _write(folder / 'ABC-123 CD1.mp4', b'part1' + b'x' * 200)
    _write(folder / 'ABC-123 CD1.zh.srt', '1\n00:00:00,000 --> 00:00:01,000\n中文字幕\n'.encode('utf-8'))
    _write(folder / 'DEF-456.mp4', b'small')
    _write(folder / '无法识别.mp4', b'unknown' + b'y' * 200)
    cfg = copy.deepcopy(old_cfg)
    _patch_cfg(cfg, lib, workdir / 'state')
    vars(cfg.scanner)['minimum_size'] = 50
    vars(cfg.scanner)['skip_nfo_dir'] = False
    task = tx.create_task_context(root=lib, cfg=cfg, run_id='probe-scan')
    scan_records = []
    class _Capture(logging.Handler):
        def emit(self, record):
            scan_records.append(record.getMessage())
    cap = _Capture()
    scan_logger = logging.getLogger('javsp.file')
    old_level = scan_logger.level
    scan_logger.setLevel(logging.INFO)
    scan_logger.addHandler(cap)
    try:
        with tx.task_scope(task):
            movies = scan_movies(str(lib))
            failed = list(get_failed_when_scan())
    finally:
        scan_logger.removeHandler(cap)
        scan_logger.setLevel(old_level)
    result['scan'] = {
        'movies': [{
            'dvdid': m.dvdid,
            'files': [os.path.basename(p) for p in m.files],
        } for m in sorted(movies, key=lambda m: str(m.dvdid))],
        'failed_files': [os.path.basename(m.files[0]) for m in failed if m.files],
        'skipped_log': [line for line in scan_records if '跳过' in line],
        'common_prefix': _common_char_prefix(['中文 空格 CD1.mp4', '中文 空格 CD2.mp4']),
        'slice_check': _normalize_slice_files([
            str(folder / 'ABC-123 CD2.mp4'), str(folder / 'ABC-123 CD1.mp4')]),
    }

    # 3) 命名与字幕关联（默认模板 + Jellyfin 模板）
    metadata = {'dvdid': 'ABC-123', 'title': '中文 标题', 'actress': ['中文 演员']}
    default_names = naming.expected_video_names(
        metadata, [str(folder / 'ABC-123 CD1.mp4'), str(folder / 'ABC-123 CD2.mp4')], cfg)
    cfg_jf = copy.deepcopy(cfg)
    vars(cfg_jf.summarizer.path)['naming_profile'] = 'jellyfin'
    preview = naming.preview_jellyfin_layout([{
        'label': '中文', 'metadata': metadata,
        'parts': [str(folder / 'ABC-123 CD1.mp4'), str(folder / 'ABC-123 CD2.mp4')],
        'dir': folder,
    }], cfg_jf, lib)
    result['naming'] = {
        'default_names': default_names,
        'jellyfin_actions': [
            {'kind': a['kind'], 'src': os.path.basename(a['src']), 'dst': a['dst']}
            for a in preview['actions']
        ],
        'conflicts': preview['conflicts'],
    }

    # 4) 中文 NFO 写入与关键字段回读
    nfo_path = workdir / '中文 输出' / 'movie.nfo'
    nfo_path.parent.mkdir(parents=True, exist_ok=True)
    info = MovieInfo('ABC-123')
    info.title = '中文 标题'
    info.plot = '中文 简介'
    info.actress = ['中文 演员']
    info.genre = ['剧情']
    info.score = '8.5'
    info.duration = '120'
    info.publish_date = '2026-12-27'
    info.director = '中文 导演'
    info.producer = '中文 制作商'
    info.nfo_title = 'ABC-123 中文 标题'
    with tx.task_scope(task.with_changes(run_id='probe-nfo')):
        write_nfo(info, str(nfo_path))
    fields = read_nfo_fields(nfo_path)
    nfo_bytes = nfo_path.read_bytes()
    result['nfo'] = {
        'decodes_utf8': True,
        'has_bom': nfo_bytes.startswith(codecs.BOM_UTF8),
        'title': fields.get('title'),
        'plot': fields.get('plot'),
        'actress': fields.get('actress'),
        'genre': fields.get('genre'),
        'score': fields.get('score'),
        'director': fields.get('director'),
        'producer': fields.get('producer'),
        'dvdid': fields.get('dvdid'),
    }

    # 5) 日志写入与 GUI 读取中文日志
    log_dir = workdir / '日志 目录'
    log_dir.mkdir(parents=True, exist_ok=True)
    cwd = os.getcwd()
    root_logger = logging.getLogger()
    old_handlers = list(root_logger.handlers)
    for handler in old_handlers:
        root_logger.removeHandler(handler)
    try:
        os.chdir(log_dir)
        main.setup_logging()
        logging.getLogger('main').info('中文日志：整理完成 [ABC-123] 中文 标题')
        logging.getLogger('main').warning('中文警告：路径 媒体 库')
        for handler in list(root_logger.handlers):
            handler.flush()
        log_bytes = (log_dir / 'JavShelf.log').read_bytes()
        log_text = log_bytes.decode('utf-8')
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
            handler.close()
        for handler in old_handlers:
            root_logger.addHandler(handler)
        os.chdir(cwd)
    result['log'] = {
        'decodes_utf8': True,
        'lines': [line for line in log_text.splitlines() if '中文' in line],
    }

    # GUI 读取子进程/日志输出（增量 UTF-8 解码 + 展示过滤）
    gui_log = workdir / 'gui-read.log'
    gui_log.write_text(
        '2026-12-27 12:00:00 main INFO: 中文日志：整理完成 [ABC-123] 中文 标题\n'
        '2026-12-27 12:00:01 main WARNING: 中文警告：路径 媒体 库\n',
        encoding='utf-8')
    try:
        from javsp import gui as gui_mod
        window = gui_mod.MainWindow.__new__(gui_mod.MainWindow)
        window.log_path = gui_log
        window.log_offset = 0
        window.log_buffer = ''
        window.log_decoder = codecs.getincrementaldecoder('utf-8')('replace')
        displayed = []
        window.log_view = SimpleNamespace(appendPlainText=lambda text: displayed.append(text))
        window._read_new_log()
        result['gui_log'] = {'displayed': displayed}
    except Exception as e:  # pragma: no cover - 仅无 Qt 环境
        result['gui_log'] = {'error': f'{type(e).__name__}: {e}'}

    # 6) 连续两次普通整理：中文路径输出、无重复移动
    organize_lib = workdir / '整理 样本'
    src_dir = organize_lib / '输入 目录' / 'ABC-123'
    _write(src_dir / 'ABC-123.mp4', 'video-data-中文内容'.encode('utf-8'))
    cover = workdir / '封面 图.jpg'
    Image.new('RGB', (160, 120), (20, 80, 140)).save(cover, format='JPEG')
    org_cfg = copy.deepcopy(old_cfg)
    _patch_cfg(org_cfg, organize_lib, workdir / 'state')
    vars(org_cfg.summarizer.path)['output_folder_pattern'] = '#整理完成/{actress}/[{num}] {title}'
    vars(org_cfg.summarizer.path)['basename_pattern'] = '{num}'
    original_crawler = main.parallel_crawler
    original_sleep = main.time.sleep
    main.parallel_crawler = _fake_crawler(cover)
    main.time.sleep = lambda _: None
    db = storage_db.prepare_library_database(state_dir=workdir / 'state')
    runs = []
    try:
        for round_no in (1, 2):
            log = events.EventLog()
            task2 = tx.create_task_context(
                root=organize_lib, cfg=org_cfg, run_id=log.run_id, events=log, db=db)
            try:
                with tx.task_scope(task2):
                    movies = scan_movies(str(organize_lib))
                processed = main.RunNormalMode(movies, events=log, context=task2) if movies else []
                runs.append({
                    'round': round_no,
                    'scanned': len(movies),
                    'processed': len(processed),
                    'tree': _snapshot(organize_lib),
                })
            finally:
                task2.close()
    finally:
        main.parallel_crawler = original_crawler
        main.time.sleep = original_sleep
        db.close()
    result['organize'] = {
        'runs': runs,
        'tree_stable_after_second': runs[0]['tree'] == runs[1]['tree'],
    }

    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main_probe(Path(sys.argv[1]), Path(sys.argv[2]))
