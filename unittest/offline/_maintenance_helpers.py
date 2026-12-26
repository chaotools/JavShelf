"""阶段 B 离线测试共用夹具（仅使用临时目录、合成文件和模拟下载/翻译）。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from javsp.config import Cfg, Duration
from javsp.library import index as index_mod
from javsp.storage import db as storage_db


def jpeg_bytes(color=(20, 80, 160), size=(200, 120)):
    import io
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG')
    return buf.getvalue()


def save_jpeg(path, color=(20, 80, 160), size=(200, 120)):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', size, color).save(path)


def default_metadata(code='ABC-123', **overrides):
    data = {
        'dvdid': code,
        'title': '中文标题',
        'ori_title': '日本語タイトル',
        'actress': ['演员甲'],
        'plot': '中文简介',
        'score': '8.5',
        'genre': ['剧情'],
        'genre_norm': ['剧情'],
        'preview_pics': ['https://example.invalid/0.jpg', 'https://example.invalid/1.jpg'],
        'sources': {
            'jav321': {'actress_pics': {'演员甲': 'https://pics.dmm.co.jp/pics/actor.jpg'}},
        },
        'actress_pics': {'演员甲': 'https://www.javbus.com/pics/actor.jpg'},
    }
    data.update(overrides)
    return data


def default_nfo(code='ABC-123', title='ABC-123 中文标题', **extra):
    fields = {
        'title': title,
        'plot': '中文简介',
        'rating': '8.5',
        'genre': ['剧情'],
        'actor': '演员甲',
        'thumb': 'https://www.javbus.com/pics/actor.jpg',
    }
    fields.update(extra)
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>',
        '<movie>',
        f'  <title>{fields["title"]}</title>',
        f'  <plot>{fields["plot"]}</plot>',
        f'  <rating>{fields["rating"]}</rating>',
    ]
    for g in fields['genre']:
        parts.append(f'  <genre>{g}</genre>')
    parts.append(f'  <actor><name>{fields["actor"]}</name>'
                 f'<thumb>{fields["thumb"]}</thumb></actor>')
    if fields.get('extra_xml'):
        parts.append(fields['extra_xml'])
    parts.append('</movie>')
    return '\n'.join(parts)


def configure_cfg(monkeypatch, tmp_path, root, *, translator='none'):
    cfg = Cfg()
    state_dir = tmp_path / 'state'
    for owner, name, value in [
        (cfg.scanner, 'input_directory', root),
        (cfg.scanner, 'manual', False),
        (cfg.scanner, 'only_ids', []),
        (cfg.scanner, 'minimum_size', 0),
        (cfg.storage, 'state_dir', state_dir),
        (cfg.storage, 'cache_enabled', False),
        (cfg.storage, 'cache_refresh', False),
        (cfg.summarizer, 'move_files', False),
        (cfg.summarizer.path, 'output_folder_pattern', '#整理完成/{actress}/[{num}] {title}'),
        (cfg.summarizer.path, 'basename_pattern', '{num}'),
        (cfg.summarizer.path, 'max_actress_count', 10),
        (cfg.summarizer.path, 'length_maximum', 250),
        (cfg.summarizer.path, 'length_by_byte', True),
        (cfg.summarizer.nfo, 'title_pattern', '{num} {title}'),
        (cfg.summarizer.cover, 'add_label', False),
        (cfg.summarizer.cover.crop, 'engine', None),
        (cfg.summarizer.cover.crop, 'on_id_pattern', []),
        (cfg.summarizer.extra_fanarts, 'enabled', True),
        (cfg.summarizer.extra_fanarts, 'only_missing', False),
        (cfg.summarizer.extra_fanarts, 'scrap_interval', Duration(0)),
        (cfg.maintenance, 'min_free_mib', 0),
        (cfg.maintenance, 'backup_retention_days', 14),
        (cfg.other, 'workers', 1),
    ]:
        monkeypatch.setitem(vars(owner), name, value)
    if translator == 'mock':
        engine = SimpleNamespace(name='openai', model='mock', url='http://127.0.0.1:9/v1',
                                 api_key='sk-test-secret')
        monkeypatch.setitem(vars(cfg.translator), 'engine', engine)
        monkeypatch.setitem(vars(cfg.translator.fields), 'title', True)
        monkeypatch.setitem(vars(cfg.translator.fields), 'plot', True)
        monkeypatch.setitem(vars(cfg.translator.fields), 'actress', False)
    else:
        monkeypatch.setitem(vars(cfg.translator), 'engine', None)
    return cfg, state_dir


def make_library(tmp_path, monkeypatch, *, code='ABC-123', folder_name='[ABC-123] 中文标题',
                 actress='演员甲', metadata=None, nfo=None, with_media=True,
                 translator='none'):
    root = tmp_path / 'lib'
    folder = root / '#整理完成' / actress / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    video_bytes = f'video-{code}-{folder_name}'.encode('utf-8') * 8
    (folder / f'{code}.mp4').write_bytes(video_bytes)
    save_jpeg(folder / 'fanart.jpg')
    save_jpeg(folder / 'poster.jpg', color=(80, 20, 40), size=(140, 200))
    metadata = default_metadata(code) if metadata is None else metadata
    (folder / 'movie.json').write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    nfo_text = default_nfo(code, extra_xml='<custom>keep-me</custom>') if nfo is None else nfo
    (folder / 'movie.nfo').write_text(nfo_text, encoding='utf-8')
    cfg, state_dir = configure_cfg(monkeypatch, tmp_path, root, translator=translator)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    sync = index_mod.sync_library_index(db, root, cfg=cfg)
    item = None
    for candidate in sync.get('items') or []:
        if candidate.get('dir_path') and \
                os.path.normcase(candidate['dir_path']) == os.path.normcase(str(folder)):
            item = candidate
            break
    if item is None and sync.get('items'):
        item = sync['items'][0]
    return SimpleNamespace(
        root=root, folder=folder, cfg=cfg, state_dir=state_dir, db=db,
        item=item, item_id=item['item_id'] if item else None,
        work_id=item['work_id'] if item else None, metadata=metadata,
        video_path=folder / f'{code}.mp4', nfo_path=folder / 'movie.nfo',
        json_path=folder / 'movie.json',
    )


def tree_snapshot(root):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            result[rel] = {
                'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                'size': path.stat().st_size,
                'mtime_ns': path.stat().st_mtime_ns,
            }
    return result


def tree_hashes(root):
    return {rel: info['sha256'] for rel, info in tree_snapshot(root).items()}


def fake_downloader(calls=None, color=(90, 20, 30), size=(100, 80)):
    def _download(url, dest):
        if calls is not None:
            calls.append(url)
        save_jpeg(dest, color=color, size=size)
        return {'total': Path(dest).stat().st_size, 'elapsed': 0.0, 'rate': 0.0}
    return _download


def close_env(env):
    try:
        env.db.close()
    except Exception:
        pass
