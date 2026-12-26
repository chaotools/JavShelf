"""按命名模板计算媒体库期望布局（只读，不依赖网络/翻译）。"""
from __future__ import annotations

import os
from pathlib import Path

from javsp.file import replace_illegal_chars
from javsp.library.fileid import normalize_path, path_key


def _metadata_value(metadata, key, default=None):
    value = metadata.get(key) if isinstance(metadata, dict) else None
    return value if value not in (None, '', [], {}) else default


def build_name_dict(metadata, cfg):
    metadata = metadata if isinstance(metadata, dict) else {}
    default = cfg.summarizer.default
    num = _metadata_value(metadata, 'dvdid') or _metadata_value(metadata, 'cid') or '#未知番号'
    title = _metadata_value(metadata, 'title') or default.title
    rawtitle = _metadata_value(metadata, 'ori_title') or title
    actress_list = _metadata_value(metadata, 'actress') or []
    if isinstance(actress_list, str):
        actress_list = [actress_list]
    max_count = getattr(cfg.summarizer.path, 'max_actress_count', 10)
    if len(actress_list) > max_count:
        actress_list = list(actress_list[:max_count]) + ['…']
    actress = ','.join(str(a) for a in actress_list) if actress_list else default.actress
    score = _metadata_value(metadata, 'score') or '0'
    uncensored = metadata.get('uncensored') if isinstance(metadata, dict) else None
    if uncensored is None:
        censor_idx = 2
    else:
        censor_idx = 0 if uncensored else 1
    options = cfg.summarizer.censor_options_representation
    censor = options[censor_idx] if censor_idx < len(options) else options[-1]
    serial = _metadata_value(metadata, 'serial') or default.series
    director = _metadata_value(metadata, 'director') or default.director
    producer = _metadata_value(metadata, 'producer') or default.producer
    publisher = _metadata_value(metadata, 'publisher') or default.publisher
    date = _metadata_value(metadata, 'publish_date') or '0000-00-00'
    year = str(date).split('-')[0]
    num_items = str(num).split('-')
    label = num_items[0] if len(num_items) > 1 else '---'
    genre_list = metadata.get('genre_norm') or metadata.get('genre') or []
    if isinstance(genre_list, str):
        genre_list = [genre_list]
    d = {
        'num': str(num),
        'title': str(title),
        'rawtitle': str(rawtitle),
        'actress': str(actress),
        'score': str(score),
        'censor': str(censor),
        'serial': str(serial),
        'director': str(director),
        'producer': str(producer),
        'publisher': str(publisher),
        'date': str(date),
        'year': str(year),
        'label': str(label),
        'genre': ','.join(str(g) for g in genre_list),
    }
    for key, value in list(d.items()):
        d[key] = replace_illegal_chars(value.strip())
    return d


def expected_layout(metadata, cfg, root):
    """返回条目在媒体库根目录下的期望路径布局（只计算，不访问/修改文件）。"""
    abs_root = normalize_path(root)
    d = build_name_dict(metadata, cfg)
    nfo_title = cfg.summarizer.nfo.title_pattern.format(**d)
    folder_pattern = cfg.summarizer.path.output_folder_pattern.format(**d)
    basename = cfg.summarizer.path.basename_pattern.format(**d)
    basename = os.path.normpath(basename).strip()
    folder_pattern = os.path.normpath(folder_pattern).strip()
    parts = Path(folder_pattern).parts
    root_name = os.path.basename(abs_root)
    if parts and os.path.normcase(parts[0]) == os.path.normcase(root_name):
        rel_parts = parts[1:]
    else:
        rel_parts = parts
    rel_dir = os.path.join(*rel_parts) if rel_parts else ''
    expected_dir = normalize_path(os.path.join(abs_root, rel_dir)) if rel_dir else abs_root
    nfo_name = cfg.summarizer.nfo.basename_pattern.format(**d) + '.nfo'
    fanart_name = cfg.summarizer.fanart.basename_pattern.format(**d) + '.jpg'
    poster_name = cfg.summarizer.cover.basename_pattern.format(**d) + '.jpg'
    return {
        'name_dict': d,
        'nfo_title': nfo_title,
        'dir': expected_dir,
        'rel_dir': rel_dir.replace(os.sep, '/'),
        'basename': basename,
        'nfo_name': nfo_name,
        'fanart_name': fanart_name,
        'poster_name': poster_name,
    }


def expected_video_names(metadata, part_paths, cfg):
    """按命名模板与扩展名计算期望的视频文件名列表。"""
    d = build_name_dict(metadata, cfg)
    basename = os.path.normpath(cfg.summarizer.path.basename_pattern.format(**d)).strip()
    exts = [os.path.splitext(p)[1] for p in part_paths]
    if len(exts) <= 1:
        ext = exts[0] if exts else '.mp4'
        return [basename + ext]
    return [f'{basename}-CD{i}{ext}' for i, ext in enumerate(exts, start=1)]


def layout_paths(item, cfg, root):
    """根据索引条目当前磁盘路径与期望模板，返回当前/期望路径对照。"""
    metadata = item.get('metadata') or {}
    if not metadata and item.get('metadata_json'):
        import json
        try:
            metadata = json.loads(item['metadata_json'])
        except (TypeError, ValueError):
            metadata = {}
    layout = expected_layout(metadata, cfg, root)
    current_dir = normalize_path(item.get('dir_path') or root)
    part_paths = [p['path'] for p in item.get('parts') or [] if p.get('path')]
    expected_names = expected_video_names(metadata, part_paths, cfg)
    return {
        'layout': layout,
        'current_dir': current_dir,
        'expected_dir': layout['dir'],
        'dir_changed': path_key(current_dir) != path_key(layout['dir']),
        'part_paths': part_paths,
        'expected_video_names': expected_names,
        'current_video_names': [os.path.basename(p) for p in part_paths],
    }
