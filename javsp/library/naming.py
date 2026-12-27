"""按命名模板计算媒体库期望布局（只读，不依赖网络/翻译）。

- default：保持既有命名规则与输出不变。
- jellyfin：可选模板，视频文件名以父目录名精确开头，多版本后缀与 CD 分片编号分开处理；
  NFO/图片保持目录级共享，预览检测共享 NFO 冲突、字幕关联与路径长度。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from javsp.file import replace_illegal_chars
from javsp.library.fileid import (
    fingerprint_file,
    fingerprints_equal,
    normalize_path,
    path_key,
)

NAMING_PROFILES = ('default', 'jellyfin')
_SUBTITLE_EXTS = ('.srt', '.ass', '.ssa', '.vtt', '.sup', '.sub', '.idx')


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


def naming_profile(cfg) -> str:
    try:
        value = getattr(cfg.summarizer.path, 'naming_profile', 'default') or 'default'
    except Exception:
        value = 'default'
    return value if str(value) in NAMING_PROFILES else 'default'


def jellyfin_media_filename(parent_folder_name, *, ext='.mp4', version=None,
                            part_index=None, part_total=1):
    """以父目录名精确开头构造 Jellyfin 视频文件名。

    版本后缀（如 1080p/2160p）与多分片编号（CD1/CD2）分别处理：
    先写版本后缀，再写分片后缀；分片编号仅当 part_total>1 时追加。
    """
    folder = str(parent_folder_name or '').strip()
    if not folder:
        raise ValueError('父目录名不能为空')
    suffix = ''
    if version not in (None, ''):
        suffix += f' - {str(version).strip()}'
    if part_total and int(part_total) > 1 and part_index is not None:
        suffix += f' - CD{int(part_index)}'
    ext = ext or '.mp4'
    if not ext.startswith('.'):
        ext = '.' + ext
    return f'{folder}{suffix}{ext}'


def expected_video_names(metadata, part_paths, cfg, *, folder_name=None, version=None):
    """按命名模板与扩展名计算期望的视频文件名列表。"""
    d = build_name_dict(metadata, cfg)
    exts = [os.path.splitext(p)[1] for p in part_paths]
    if naming_profile(cfg) == 'jellyfin':
        if folder_name is None:
            folder_pattern = cfg.summarizer.path.output_folder_pattern.format(**d)
            folder_name = os.path.basename(os.path.normpath(folder_pattern))
        if not exts:
            exts = ['.mp4']
        total = len(exts)
        return [
            jellyfin_media_filename(
                folder_name, ext=ext, version=version,
                part_index=(index if total > 1 else None), part_total=total)
            for index, ext in enumerate(exts, start=1)
        ]
    basename = os.path.normpath(cfg.summarizer.path.basename_pattern.format(**d)).strip()
    if len(exts) <= 1:
        ext = exts[0] if exts else '.mp4'
        return [basename + ext]
    return [f'{basename}-CD{i}{ext}' for i, ext in enumerate(exts, start=1)]


def layout_paths(item, cfg, root):
    """根据索引条目当前磁盘路径与期望模板，返回当前/期望路径对照。"""
    metadata = item.get('metadata') or {}
    if not metadata and item.get('metadata_json'):
        try:
            metadata = json.loads(item['metadata_json'])
        except (TypeError, ValueError):
            metadata = {}
    layout = expected_layout(metadata, cfg, root)
    current_dir = normalize_path(item.get('dir_path') or root)
    part_paths = [p['path'] for p in item.get('parts') or [] if p.get('path')]
    expected_names = expected_video_names(
        metadata, part_paths, cfg, folder_name=os.path.basename(layout['dir']),
        version=item.get('version') or metadata.get('version'))
    return {
        'layout': layout,
        'current_dir': current_dir,
        'expected_dir': layout['dir'],
        'dir_changed': path_key(current_dir) != path_key(layout['dir']),
        'part_paths': part_paths,
        'expected_video_names': expected_names,
        'current_video_names': [os.path.basename(p) for p in part_paths],
    }


def _path_length(path, cfg):
    text = str(path)
    try:
        use_bytes = bool(cfg.summarizer.path.length_by_byte)
        limit = int(cfg.summarizer.path.length_maximum)
    except Exception:
        use_bytes, limit = True, 250
    length = len(text.encode('utf-8')) if use_bytes else len(text)
    return length, limit


def nfo_signature(metadata):
    keys = ('dvdid', 'cid', 'title', 'ori_title', 'plot', 'score', 'genre', 'genre_norm',
            'actress', 'serial', 'director', 'producer', 'publisher', 'publish_date',
            'uncensored', 'duration')
    data = {key: (metadata or {}).get(key) for key in keys}
    return hashlib.sha256(
        json.dumps(data, ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')
    ).hexdigest()


def _part_paths(item):
    paths = []
    for part in item.get('parts') or item.get('files') or []:
        if isinstance(part, dict):
            path = part.get('path')
        else:
            path = part
        if path:
            paths.append(normalize_path(path))
    return paths


def _discover_subtitles(part_path, item):
    subtitles = list(item.get('subtitles') or [])
    directory = os.path.dirname(part_path)
    stem = os.path.splitext(os.path.basename(part_path))[0]
    try:
        names = sorted(os.listdir(directory)) if os.path.isdir(directory) else []
    except OSError:
        names = []
    explicit_paths = set()
    for entry in subtitles:
        if isinstance(entry, dict) and entry.get('path'):
            explicit_paths.add(normalize_path(entry['path']))
        elif isinstance(entry, str):
            explicit_paths.add(normalize_path(entry))
    result = []
    for name in names:
        ext = os.path.splitext(name)[1].lower()
        if ext not in _SUBTITLE_EXTS:
            continue
        if not (name.startswith(stem + '.') or name.startswith(stem + '_')
                or name.startswith(stem + '-')) and name != os.path.basename(part_path):
            continue
        full = normalize_path(os.path.join(directory, name))
        if full in explicit_paths:
            continue
        remainder = name[len(stem):]
        result.append({'path': full, 'remainder': remainder, 'language': None,
                       'source': 'discovered'})
    for entry in subtitles:
        if isinstance(entry, dict) and entry.get('path'):
            path = normalize_path(entry['path'])
            stem_old = os.path.splitext(os.path.basename(part_path))[0]
            base = os.path.splitext(os.path.basename(path))[0]
            lang = entry.get('language')
            if base.startswith(stem_old):
                remainder = os.path.basename(path)[len(stem_old):]
            elif lang:
                remainder = f'.{lang}{os.path.splitext(path)[1]}'
            else:
                remainder = os.path.splitext(path)[1]
            result.append({'path': path, 'remainder': remainder, 'language': lang,
                           'source': 'explicit'})
        elif isinstance(entry, str):
            path = normalize_path(entry)
            stem_old = os.path.splitext(os.path.basename(part_path))[0]
            base = os.path.basename(path)
            remainder = base[len(stem_old):] if base.startswith(stem_old) else os.path.splitext(base)[1]
            result.append({'path': path, 'remainder': remainder, 'language': None,
                           'source': 'explicit'})
    return result


def preview_jellyfin_layout(items, cfg=None, root=None):
    """预览 Jellyfin 命名模板的批量改名：只读，返回动作、字幕/图片/NFO 关联与冲突。"""
    if cfg is None:
        from javsp.config import Cfg
        cfg = Cfg()
    if root is None:
        root = getattr(getattr(cfg, 'scanner', None), 'input_directory', None)
    actions = []
    conflicts = []
    previews = []
    dir_groups = {}
    for item in items or []:
        metadata = item.get('metadata') or {}
        part_paths = _part_paths(item)
        expected = expected_layout(metadata, cfg, root)
        target_dir = normalize_path(item.get('dir') or expected['dir'])
        folder_name = os.path.basename(target_dir)
        version = item.get('version') or metadata.get('version')
        exts = [os.path.splitext(p)[1] or '.mp4' for p in part_paths]
        total = len(exts)
        video_names = [
            jellyfin_media_filename(
                folder_name, ext=ext, version=version,
                part_index=(index if total > 1 else None), part_total=total)
            for index, ext in enumerate(exts, start=1)
        ]
        dir_groups.setdefault(path_key(target_dir), []).append({
            'label': item.get('label') or metadata.get('dvdid') or metadata.get('cid'),
            'dir': target_dir,
            'signature': nfo_signature(metadata),
            'metadata': metadata,
        })
        item_preview = {
            'label': item.get('label') or metadata.get('dvdid') or metadata.get('cid'),
            'dir': target_dir,
            'folder_name': folder_name,
            'version': version,
            'video_names': video_names,
            'actions': [],
            'associated': {},
        }
        for index, (old_path, new_name) in enumerate(zip(part_paths, video_names)):
            new_path = normalize_path(os.path.join(target_dir, new_name))
            if path_key(old_path) != path_key(new_path):
                action = {
                    'kind': 'video',
                    'label': item_preview['label'],
                    'version': version,
                    'part_index': index + 1,
                    'part_total': len(part_paths),
                    'src': old_path,
                    'dst': new_path,
                    'identity': fingerprint_file(old_path),
                    'previewed_size': os.path.getsize(old_path) if os.path.isfile(old_path) else None,
                }
                actions.append(action)
                item_preview['actions'].append(action)
            for subtitle in _discover_subtitles(old_path, item):
                new_stem = os.path.splitext(new_name)[0]
                sub_dst = normalize_path(os.path.join(
                    target_dir, new_stem + subtitle['remainder']))
                if path_key(subtitle['path']) != path_key(sub_dst):
                    action = {
                        'kind': 'subtitle',
                        'label': item_preview['label'],
                        'part_index': index + 1,
                        'language': subtitle.get('language'),
                        'src': subtitle['path'],
                        'dst': sub_dst,
                        'identity': fingerprint_file(subtitle['path']),
                    }
                    actions.append(action)
                    item_preview['actions'].append(action)
        associated = {
            'nfo': normalize_path(os.path.join(target_dir, 'movie.nfo')),
            'poster': normalize_path(os.path.join(target_dir, 'poster.jpg')),
            'fanart': normalize_path(os.path.join(target_dir, 'fanart.jpg')),
            'json': normalize_path(os.path.join(target_dir, 'movie.json')),
        }
        for key, path in associated.items():
            item_preview['associated'][key] = {
                'path': path, 'exists': os.path.exists(path),
            }
        previews.append(item_preview)

    # 同目录多版本共享 NFO：元数据不一致时先反馈冲突，不自动覆盖
    for group_key, group in dir_groups.items():
        if len(group) <= 1:
            continue
        signatures = {entry['signature'] for entry in group}
        if len(signatures) > 1:
            nfo_path = normalize_path(os.path.join(group[0]['dir'], 'movie.nfo'))
            conflicts.append({
                'type': 'shared_nfo_conflict',
                'path': nfo_path,
                'versions': [entry['label'] for entry in group],
                'reason': '同一目录多个版本共用 movie.nfo 且元数据不一致，需人工确认或拆分目录',
            })
        else:
            for preview in previews:
                if path_key(preview['dir']) == group_key:
                    preview['associated']['nfo']['shared'] = True

    # 整批目标唯一性：多个动作指向同一目标时在写入前反馈冲突
    by_dst = {}
    for action in actions:
        dst = action.get('dst')
        if dst:
            by_dst.setdefault(path_key(dst), []).append(action)
    for dst_key, group in by_dst.items():
        if len(group) <= 1:
            continue
        conflicts.append({
            'type': 'duplicate_target',
            'path': group[0]['dst'],
            'sources': [item.get('src') for item in group],
            'reason': '多个文件映射到同一目标路径，需先确认版本区分或拆分目录',
        })

    # 路径长度检查（目录与每个目标文件）
    for action in actions:
        for path in (os.path.dirname(action['dst']), action['dst']):
            length, limit = _path_length(path, cfg)
            if limit and length > limit:
                conflicts.append({
                    'type': 'path_too_long',
                    'path': path,
                    'length': length,
                    'limit': limit,
                    'reason': '目标路径超过配置的长度上限',
                })
    for preview in previews:
        length, limit = _path_length(preview['dir'], cfg)
        if limit and length > limit:
            conflicts.append({
                'type': 'path_too_long', 'path': preview['dir'], 'length': length,
                'limit': limit, 'reason': '目标目录超过配置的长度上限',
            })

    # 去重冲突
    unique_conflicts = []
    seen = set()
    for conflict in conflicts:
        key = (conflict.get('type'), conflict.get('path'))
        if key in seen:
            continue
        seen.add(key)
        unique_conflicts.append(conflict)
    return {
        'ok': not unique_conflicts,
        'profile': 'jellyfin',
        'root': normalize_path(root) if root else None,
        'items': previews,
        'actions': actions,
        'conflicts': unique_conflicts,
        'requires_confirmation': True,
        'applied': False,
    }


def apply_jellyfin_layout(preview, *, confirm=False, force=False):
    """应用已预览的 Jellyfin 命名动作；必须明确确认，存在冲突时默认阻止。

    确认后先一次性核对整批源文件身份、目标占用与目标唯一性；任何异常在写入前
    整批拒绝，强制选项也不能绕过文件身份保护。执行中失败进入可恢复回滚。
    """
    if not isinstance(preview, dict) or preview.get('profile') != 'jellyfin':
        raise ValueError('需要 preview_jellyfin_layout 生成的预览结果')
    conflicts = list(preview.get('conflicts') or [])
    if not confirm:
        return {
            'ok': False, 'status': 'confirmation_required',
            'applied': [], 'conflicts': conflicts,
            'reason': '批量改名必须明确确认后才执行',
        }
    if conflicts and not force:
        return {
            'ok': False, 'status': 'blocked',
            'applied': [], 'conflicts': conflicts,
            'reason': '存在命名冲突，需先处理共享 NFO、目标占用或路径长度问题',
        }
    # ---------- 写前整批复核（任何异常都不触碰文件） ----------
    from javsp.core import scheduler as scheduler_mod
    from javsp.core.transaction import rename_path_no_overwrite

    lock_root = preview.get('root')
    if not lock_root:
        dsts = [normalize_path(a.get('dst')) for a in preview.get('actions') or [] if a.get('dst')]
        if dsts:
            try:
                lock_root = os.path.commonpath(dsts)
            except ValueError:
                lock_root = None
    lock = scheduler_mod.library_commit_lock(lock_root) if lock_root else None
    if lock is not None:
        lock.acquire()
    try:
        preflight = []
        errors = []
        seen_dsts = {}
        for action in preview.get('actions') or []:
            src = action.get('src')
            dst = action.get('dst')
            if not src or not dst or path_key(src) == path_key(dst):
                continue
            src_key = normalize_path(src)
            dst_key = normalize_path(dst)
            if not os.path.isfile(src_key):
                errors.append({'src': src, 'dst': dst, 'error': '源文件不存在'})
                continue
            if dst_key in seen_dsts:
                errors.append({'src': src, 'dst': dst,
                               'error': f'目标路径与另一动作冲突: {seen_dsts[dst_key]}'})
                continue
            seen_dsts[dst_key] = src_key
            recorded = action.get('identity')
            if not isinstance(recorded, dict) or not recorded.get('exists'):
                errors.append({'src': src, 'dst': dst,
                               'error': '预览缺少源文件身份，拒绝移动（请重新预览）'})
                continue
            try:
                current = fingerprint_file(src_key)
            except OSError as e:
                errors.append({'src': src, 'dst': dst, 'error': f'无法读取源文件身份: {e}'})
                continue
            if not current.get('exists') or not fingerprints_equal(recorded, current):
                errors.append({'src': src, 'dst': dst,
                               'error': '源文件在预览后已变化或被替换，要求重新预览'})
                continue
            if os.path.exists(dst_key):
                errors.append({'src': src, 'dst': dst,
                               'error': '目标文件已存在，拒绝覆盖'})
                continue
            preflight.append({'kind': action.get('kind'), 'src': src_key, 'dst': dst_key,
                              'label': action.get('label'), 'identity': recorded})
        if errors:
            return {
                'ok': False, 'status': 'blocked', 'applied': [],
                'errors': errors, 'conflicts': conflicts,
                'reason': '写前整批复核失败，未移动任何文件',
            }

        # ---------- 统一执行；每步复核身份与目标空闲，失败按逆序安全还原 ----------
        applied = []
        exec_errors = []
        pending = []
        try:
            for entry in preflight:
                src = entry['src']
                dst = entry['dst']
                # 整批预检通过后仍需防外部替换：每次移动前重新核对源身份与目标空闲
                if not os.path.isfile(src):
                    raise FileNotFoundError(f'源文件不存在: {src}')
                try:
                    current = fingerprint_file(src)
                except OSError as e:
                    raise OSError(f'无法读取源文件身份: {src}: {e}') from e
                if not current.get('exists') or not fingerprints_equal(entry['identity'], current):
                    raise RuntimeError(f'源文件在执行期间已变化或被替换，停止后续移动: {src}')
                if os.path.exists(dst):
                    raise FileExistsError(f'目标文件已存在，拒绝覆盖: {dst}')
                os.makedirs(os.path.dirname(dst) or '.', exist_ok=True)
                rename_path_no_overwrite(src, dst)
                # 移动已发生，哪怕首次读取目标失败也必须纳入回滚。
                applied.append(entry)
                entry['observed'] = fingerprint_file(dst)
                if not fingerprints_equal(entry['identity'], entry['observed']):
                    raise RuntimeError(f'移动后目标缺失或身份不符: {dst}')
        except Exception as e:
            exec_errors.append({'src': entry.get('src'), 'dst': entry.get('dst'),
                                'expected': entry['identity'], 'observed': entry.get('observed'),
                                'error': str(e)})
            for rest in preflight[len(applied):]:
                pending.append({
                    'kind': rest.get('kind'), 'src': rest['src'], 'dst': rest['dst'],
                    'label': rest.get('label'), 'reason': 'not_completed',
                })
            unrecovered = []
            restored = 0
            # 倒序回滚：只处理能证明由本批发布且原路径仍空闲的文件
            for applied_entry in reversed(applied):
                dst = applied_entry['dst']
                src = applied_entry['src']
                if not os.path.exists(dst):
                    unrecovered.append({
                        'kind': applied_entry.get('kind'), 'src': src, 'dst': dst,
                        'label': applied_entry.get('label'), 'reason': 'target_missing',
                    })
                    continue
                try:
                    current_dst = fingerprint_file(dst)
                except OSError as re:
                    unrecovered.append({
                        'kind': applied_entry.get('kind'), 'src': src, 'dst': dst,
                        'label': applied_entry.get('label'),
                        'reason': f'target_unreadable: {re}',
                    })
                    continue
                if (not current_dst.get('exists')
                        or not fingerprints_equal(applied_entry['identity'], current_dst)):
                    unrecovered.append({
                        'kind': applied_entry.get('kind'), 'src': src, 'dst': dst,
                        'label': applied_entry.get('label'), 'reason': 'target_identity_mismatch',
                        'expected': applied_entry['identity'], 'observed': current_dst,
                    })
                    continue
                if os.path.exists(src):
                    unrecovered.append({
                        'kind': applied_entry.get('kind'), 'src': src, 'dst': dst,
                        'label': applied_entry.get('label'), 'reason': 'source_occupied',
                    })
                    continue
                try:
                    rename_path_no_overwrite(dst, src)
                    # 仅证明此核验点的状态，无法排除外部程序随后写入。
                    actual = fingerprint_file(src)
                    if not fingerprints_equal(applied_entry['identity'], actual) or os.path.lexists(dst):
                        unrecovered.append({
                            'kind': applied_entry.get('kind'), 'src': src, 'dst': dst,
                            'label': applied_entry.get('label'), 'reason': 'rollback_verification_failed',
                            'expected': applied_entry['identity'], 'observed': actual,
                        })
                        continue
                except Exception as re:
                    unrecovered.append({
                        'kind': applied_entry.get('kind'), 'src': src, 'dst': dst,
                        'label': applied_entry.get('label'),
                        'reason': f'rollback_failed: {re}',
                    })
                    continue
                restored += 1
            unrecovered_dsts = {u['dst'] for u in unrecovered}
            remaining = [{
                'kind': e.get('kind'), 'src': e['src'], 'dst': e['dst'],
                'label': e.get('label'),
            } for e in applied if e['dst'] in unrecovered_dsts]
            if unrecovered:
                review_paths = []
                for item in unrecovered:
                    for key in ('dst', 'src'):
                        if item.get(key) and item[key] not in review_paths:
                            review_paths.append(item[key])
                for item in pending:
                    for key in ('dst', 'src'):
                        if item.get(key) and item[key] not in review_paths:
                            review_paths.append(item[key])
                return {
                    'ok': False, 'status': 'partial', 'applied': remaining,
                    'errors': exec_errors + [
                        {'src': u['src'], 'dst': u['dst'], 'error': u['reason']}
                        for u in unrecovered],
                    'conflicts': conflicts, 'rolled_back': restored,
                    'unrecovered': unrecovered, 'pending': pending,
                    'review_paths': review_paths,
                }
            return {
                'ok': False, 'status': 'failed', 'applied': [],
                'errors': exec_errors, 'conflicts': conflicts,
                'rolled_back': restored, 'unrecovered': [], 'pending': pending,
            }
        return {
            'ok': True,
            'status': 'applied',
            'applied': [{'kind': e['kind'], 'src': e['src'], 'dst': e['dst'],
                         'label': e.get('label')} for e in applied],
            'errors': [],
            'conflicts': conflicts,
        }
    finally:
        if lock is not None:
            lock.release()
