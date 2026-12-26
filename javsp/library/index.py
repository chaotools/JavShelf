"""媒体、分片与版本索引（B01）。

- 只读扫描媒体目录：结合实际视频文件、movie.json、NFO 与目录番号建立索引。
- 持久化到 library.db 的 works/items/parts：同一番号的不同版本各自保留 item，
  分片按扫描器规则排序，硬链接路径共享同一 file_key（不重复计算物理存储）。
- 文件改名后可通过物理身份复用原 item_id；挂载不可用/目录不可读时绝不删除已有记录。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

from javsp.avid import get_cid, get_id, guess_av_type
from javsp.core.events import make_work_id, new_item_id, new_part_id
from javsp.file import _normalize_slice_files
from javsp.library.fileid import file_identity, normalize_path, path_key
from javsp.nfo import read_nfo_fields

logger = logging.getLogger('javsp.library.index')

_DEFAULT_EXTENSIONS = ('.3gp', '.avi', '.f4v', '.flv', '.iso', '.m2ts', '.m4v', '.mkv',
                       '.mov', '.mp4', '.mpeg', '.rm', '.rmvb', '.ts', '.vob', '.webm',
                       '.wmv', '.strm', '.mpg')
_DEFAULT_IGNORED_FOLDERS = ('^\\.', '^#recycle$', '^#整理完成$', '^#不要扫描$')
_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')
_FOLDER_ID_RE = re.compile(r'^\[([^\]]+)\]')


def _cfg_or_default(cfg=None):
    if cfg is not None:
        return cfg
    from javsp.config import Cfg
    return Cfg()


def make_issue(code, message, severity='warning', path=None, item_id=None, work_id=None,
               evidence=None, suggested_action=None):
    return {
        'code': code,
        'severity': severity,
        'message': message,
        'path': normalize_path(path) if path else None,
        'item_id': item_id,
        'work_id': work_id,
        'evidence': evidence or {},
        'suggested_action': suggested_action,
    }


def _clean_id(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _metadata_ids(metadata, nfo_fields=None):
    metadata = metadata if isinstance(metadata, dict) else {}
    nfo_fields = nfo_fields or {}
    dvdid = _clean_id(metadata.get('dvdid')) or _clean_id(nfo_fields.get('dvdid'))
    cid = _clean_id(metadata.get('cid')) or _clean_id(nfo_fields.get('cid'))
    data_src = metadata.get('data_src') or 'normal'
    if data_src not in ('normal', 'fc2', 'cid', 'getchu', 'gyutto'):
        data_src = 'normal'
    return dvdid, cid, data_src


def _typed_key(dvdid, cid, data_src='normal'):
    if data_src == 'cid' and cid:
        return 'cid', str(cid).strip().lower()
    if dvdid:
        return 'dvdid', str(dvdid).strip().upper()
    if cid:
        return 'cid', str(cid).strip().lower()
    return None


def _filename_ids(raw_dvdid, raw_cid):
    dvdid = _clean_id(raw_dvdid)
    cid = _clean_id(raw_cid)
    if cid and not dvdid:
        return None, cid.lower(), 'cid'
    if cid:
        # 与现有扫描器一致：文件名识别出 cid 时优先将 cid 视为有效 id
        return dvdid.upper(), cid.lower(), 'cid'
    if dvdid:
        return dvdid.upper(), None, guess_av_type(dvdid)
    return None, None, 'normal'


def _folder_id(dirpath):
    match = _FOLDER_ID_RE.match(os.path.basename(os.path.normpath(dirpath)))
    if match:
        value = _clean_id(match.group(1))
        if value:
            return value
    return None


def _natural_key(text):
    return [int(part) if part.isdigit() else part.lower()
            for part in re.split(r'(\d+)', text)]


def _read_sidecars(dirpath):
    issues = []
    json_file = os.path.join(dirpath, 'movie.json')
    metadata = None
    json_exists = os.path.exists(json_file)
    if json_exists:
        try:
            with open(json_file, 'rt', encoding='utf-8') as f:
                loaded = json.load(f)
        except PermissionError as e:
            issues.append(make_issue(
                'json_unreadable', 'movie.json 不可读', 'error', json_file,
                evidence={'error_type': type(e).__name__},
                suggested_action='检查文件权限或重新生成 movie.json'))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
            issues.append(make_issue(
                'json_corrupt', 'movie.json 损坏或不是有效 JSON', 'error', json_file,
                evidence={'error_type': type(e).__name__},
                suggested_action='修复或从备份/重新抓取恢复 movie.json'))
        except OSError as e:
            issues.append(make_issue(
                'json_unreadable', '读取 movie.json 失败', 'error', json_file,
                evidence={'error_type': type(e).__name__},
                suggested_action='检查文件权限或重新生成 movie.json'))
        else:
            if isinstance(loaded, dict):
                metadata = loaded
            else:
                issues.append(make_issue(
                    'json_invalid', 'movie.json 根对象不是字典', 'error', json_file,
                    evidence={'root_type': type(loaded).__name__},
                    suggested_action='将 movie.json 修正为 JSON 对象'))

    nfo_candidates = sorted(
        (name for name in os.listdir(dirpath) if name.lower().endswith('.nfo')),
        key=lambda name: (name.lower() != 'movie.nfo', _natural_key(name)))
    nfo_file = os.path.join(dirpath, nfo_candidates[0]) if nfo_candidates else None
    nfo_fields = None
    if nfo_file:
        try:
            with open(nfo_file, 'rt', encoding='utf-8', errors='replace') as f:
                nfo_fields = read_nfo_fields(f.read())
        except OSError as e:
            issues.append(make_issue(
                'nfo_unreadable', 'NFO 不可读', 'error', nfo_file,
                evidence={'error_type': type(e).__name__},
                suggested_action='检查文件权限或重新生成 NFO'))
        except Exception as e:
            issues.append(make_issue(
                'nfo_corrupt', 'NFO 损坏或 XML 无效', 'error', nfo_file,
                evidence={'error_type': type(e).__name__},
                suggested_action='修复或重新生成 NFO'))
    return {
        'metadata': metadata,
        'json_file': json_file if json_exists else os.path.join(dirpath, 'movie.json'),
        'json_exists': json_exists,
        'nfo_file': nfo_file or os.path.join(dirpath, 'movie.nfo'),
        'nfo_exists': bool(nfo_file),
        'nfo_fields': nfo_fields,
        'issues': issues,
    }


def _find_image_file(dirpath, stem):
    for ext in _IMAGE_EXTS:
        candidate = os.path.join(dirpath, stem + ext)
        if os.path.isfile(candidate):
            return candidate
    try:
        for name in sorted(os.listdir(dirpath)):
            base, ext = os.path.splitext(name)
            if base.lower() == stem.lower() and ext.lower() in _IMAGE_EXTS:
                return os.path.join(dirpath, name)
    except OSError:
        pass
    return os.path.join(dirpath, stem + '.jpg')


def _looks_like_slice_name(path):
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    return bool(re.search(r'(?:^|[-_.\s])(?:cd|part|p)?\d+\s*$', stem))


def _ignored_folder_regex(cfg):
    scanner = getattr(cfg, 'scanner', None)
    patterns = getattr(scanner, 'ignored_folder_name_pattern', None) or list(_DEFAULT_IGNORED_FOLDERS)
    patterns = [str(p) for p in patterns if str(p)]
    if not patterns:
        return None
    try:
        return re.compile('|'.join(patterns))
    except re.error:
        return None


def _video_extensions(cfg):
    scanner = getattr(cfg, 'scanner', None)
    exts = getattr(scanner, 'filename_extensions', None) or list(_DEFAULT_EXTENSIONS)
    return {str(ext).lower() for ext in exts if str(ext)}


def scan_library(root, cfg=None, compute_hashes=False):
    """只读扫描媒体目录，返回候选索引（不写数据库，也不修改媒体目录）。"""
    cfg = _cfg_or_default(cfg)
    abs_root = normalize_path(root) if root else ''
    scan = {
        'root': abs_root,
        'available': False,
        'error': None,
        'items': [],
        'video_files': [],
        'directories': [],
        'issues': [],
        'scanned_at': int(time.time()),
    }
    if not abs_root or not os.path.isdir(abs_root):
        scan['error'] = 'library_unavailable'
        scan['issues'].append(make_issue(
            'library_unavailable', '媒体库目录不存在或未挂载', 'error', abs_root or None,
            evidence={'path_exists': bool(abs_root and os.path.exists(abs_root))},
            suggested_action='确认磁盘/挂载可用后重新执行；已有索引不会被清空'))
        return scan
    try:
        os.listdir(abs_root)
    except PermissionError as e:
        scan['error'] = 'library_unreadable'
        scan['issues'].append(make_issue(
            'library_unreadable', '媒体库目录不可读', 'error', abs_root,
            evidence={'error_type': type(e).__name__},
            suggested_action='检查挂载与读取权限；已有索引不会被清空'))
        return scan
    except OSError as e:
        scan['error'] = 'library_unavailable'
        scan['issues'].append(make_issue(
            'library_unavailable', '无法访问媒体库目录', 'error', abs_root,
            evidence={'error_type': type(e).__name__},
            suggested_action='确认磁盘/挂载可用后重新执行；已有索引不会被清空'))
        return scan

    scan['available'] = True
    ext_set = _video_extensions(cfg)
    ignored_re = _ignored_folder_regex(cfg)

    def _on_walk_error(error):
        path = getattr(error, 'filename', None) or abs_root
        scan['issues'].append(make_issue(
            'directory_unreadable', '目录不可读，已跳过', 'error', path,
            evidence={'error_type': type(error).__name__, 'errno': getattr(error, 'errno', None)},
            suggested_action='检查目录读取权限或挂载状态后重新扫描'))

    for dirpath, dirnames, filenames in os.walk(abs_root, topdown=True, onerror=_on_walk_error):
        for name in list(dirnames):
            if name.startswith('.javsp_'):
                dirnames.remove(name)
                continue
            if name != '#整理完成' and ignored_re is not None and ignored_re.match(name):
                dirnames.remove(name)
        dirnames.sort(key=_natural_key)
        scan['directories'].append(normalize_path(dirpath))
        try:
            local_filenames = sorted(filenames, key=_natural_key)
            sidecars = _read_sidecars(dirpath)
        except OSError as e:
            scan['issues'].append(make_issue(
                'directory_unreadable', '读取目录内容失败，已跳过', 'error', dirpath,
                evidence={'error_type': type(e).__name__},
                suggested_action='检查目录读取权限或挂载状态'))
            continue
        scan['issues'].extend(sidecars['issues'])

        video_groups = {}
        video_order = []
        for name in local_filenames:
            ext = os.path.splitext(name)[1].lower()
            if ext not in ext_set:
                continue
            fullpath = normalize_path(os.path.join(dirpath, name))
            scan['video_files'].append(fullpath)
            try:
                raw_dvdid, raw_cid = get_id(fullpath), get_cid(fullpath)
            except Exception as e:
                scan['issues'].append(make_issue(
                    'id_unreadable', '识别番号失败', 'warning', fullpath,
                    evidence={'error_type': type(e).__name__},
                    suggested_action='人工确认影片番号后重建索引'))
                raw_dvdid, raw_cid = '', ''
            fn_dvdid, fn_cid, fn_src = _filename_ids(raw_dvdid, raw_cid)
            avid = fn_cid if fn_src == 'cid' and fn_cid else fn_dvdid
            if not avid:
                scan['issues'].append(make_issue(
                    'orphan_file', '无法从文件名或目录识别番号', 'warning', fullpath,
                    evidence={'reason': 'unrecognized_id'},
                    suggested_action='检查文件名/目录名番号，或移出媒体库'))
                continue
            if avid not in video_groups:
                video_groups[avid] = []
                video_order.append(avid)
            video_groups[avid].append(fullpath)

        metadata = sidecars['metadata']
        nfo_fields = sidecars['nfo_fields']
        meta_dvdid, meta_cid, meta_src = _metadata_ids(metadata, nfo_fields)
        meta_key = _typed_key(meta_dvdid, meta_cid, meta_src)
        metadata_id = _clean_id(meta_dvdid or meta_cid)
        folder_id = _folder_id(dirpath)
        folder_dvdid = folder_cid = None
        folder_src = 'normal'
        if folder_id:
            if get_cid(folder_id) == folder_id.lower():
                folder_cid = folder_id.lower()
                folder_src = 'cid'
            else:
                folder_dvdid = folder_id.upper()

        rel_dir = os.path.relpath(dirpath, abs_root).replace(os.sep, '/')
        if rel_dir == '.':
            rel_dir = ''
        nfo_file = sidecars['nfo_file']
        poster_file = _find_image_file(dirpath, 'poster')
        fanart_file = _find_image_file(dirpath, 'fanart')

        def _build_candidate(files, filename_id, filename_src, candidate_dvdid, candidate_cid):
            parts = []
            for idx, fullpath in enumerate(files):
                ident = file_identity(fullpath, force_hash=compute_hashes)
                part = {
                    'path': fullpath,
                    'rel_path': os.path.relpath(fullpath, abs_root).replace(os.sep, '/'),
                    'file_key': ident['file_key'],
                    'device': ident['device'],
                    'inode': ident['inode'],
                    'size': ident['size'],
                    'mtime_ns': ident['mtime_ns'],
                    'content_sha256': ident['sha256'],
                    'missing': 0 if ident['exists'] else 1,
                    'part_index': idx,
                }
                if ident.get('error') == 'unreadable':
                    scan['issues'].append(make_issue(
                        'part_unreadable', '视频文件不可读', 'error', fullpath,
                        evidence={'error_type': ident.get('error_type')},
                        suggested_action='检查文件权限或磁盘后重新扫描'))
                    part['missing'] = 0
                elif not ident['exists']:
                    scan['issues'].append(make_issue(
                        'part_missing', '扫描期间视频文件已不存在', 'error', fullpath,
                        evidence={'reason': 'missing'},
                        suggested_action='确认文件是否被移动或删除'))
                    part['missing'] = 1
                parts.append(part)

            fn_key = _typed_key(fn_dvdid, fn_cid, fn_src) if filename_id else None
            chosen_key = fn_key or meta_key or (_typed_key(folder_dvdid, folder_cid, folder_src)
                                                if folder_id else None)
            if chosen_key:
                work_id = make_work_id(*chosen_key)
                work_type, work_value = chosen_key
            else:
                temp_value = rel_dir or '.'
                if parts:
                    temp_value += '|' + '|'.join(
                        p['file_key'] or path_key(p['path']) for p in parts)
                work_id = make_work_id('temp', temp_value)
                work_type, work_value = 'temp', hashlib.sha256(temp_value.encode('utf-8')).hexdigest()[:16]

            dvdid = meta_dvdid or candidate_dvdid or (folder_dvdid if not parts else None)
            cid = meta_cid or candidate_cid or (folder_cid if not parts else None)
            data_src = meta_src if (metadata and metadata.get('data_src')) else (
                filename_src if filename_src and filename_src != 'normal' else 'normal')
            if filename_src == 'cid' and not metadata:
                data_src = 'cid'
            title = None
            if isinstance(metadata, dict):
                title = metadata.get('title')
            if not title and nfo_fields:
                title = nfo_fields.get('title')
            if not title:
                title = os.path.basename(dirpath)

            physical_keys = [p['file_key'] or path_key(p['path']) for p in parts]
            if physical_keys:
                version_source = f"{rel_dir}|{'|'.join(physical_keys)}"
            else:
                version_source = f"{rel_dir}|sidecar|{meta_key or ''}"
            version_key = hashlib.sha256(version_source.encode('utf-8')).hexdigest()[:16]

            metadata_text = None
            if isinstance(metadata, dict):
                metadata_text = json.dumps(metadata, ensure_ascii=False, sort_keys=False)
            return {
                'work_id': work_id,
                'work_type': work_type,
                'work_value': work_value,
                'version_key': version_key,
                'data_src': data_src,
                'dvdid': dvdid,
                'cid': cid,
                'filename_id': filename_id,
                'metadata_id': metadata_id or folder_id,
                'title': title,
                'dir_path': normalize_path(dirpath),
                'rel_dir': rel_dir,
                'nfo_file': normalize_path(nfo_file),
                'poster_file': normalize_path(poster_file),
                'fanart_file': normalize_path(fanart_file),
                'json_file': normalize_path(sidecars['json_file']),
                'basename': os.path.splitext(os.path.basename(parts[0]['path']))[0] if parts else None,
                'metadata': metadata if isinstance(metadata, dict) else {},
                'metadata_json': metadata_text,
                'parts': parts,
                'source': 'scan',
            }

        if video_groups:
            for avid in video_order:
                files = video_groups[avid]
                ordered = _normalize_slice_files(files)
                part_issue = False
                if ordered is None:
                    sorted_files = sorted(files, key=_natural_key)
                    part_issue = True
                    # 疑似分片但编号不连续/重复：保留为一组供体检提示缺片；
                    # 否则视为同目录同号多版本，逐个建立独立条目避免互不覆盖。
                    slice_like = all(_looks_like_slice_name(f) for f in sorted_files)
                    file_sets = [sorted_files] if slice_like else [[f] for f in sorted_files]
                else:
                    file_sets = [ordered]
                for item_files in file_sets:
                    first_dvdid, first_cid = get_id(item_files[0]), get_cid(item_files[0])
                    fn_dvdid, fn_cid, fn_src = _filename_ids(first_dvdid, first_cid)
                    filename_id = fn_cid if fn_src == 'cid' and fn_cid else fn_dvdid
                    if fn_src == 'cid' and fn_cid:
                        candidate = _build_candidate(item_files, filename_id, 'cid', fn_dvdid, fn_cid)
                    else:
                        candidate = _build_candidate(item_files, filename_id, fn_src, fn_dvdid, None)
                    if part_issue:
                        scan['issues'].append(make_issue(
                            'part_sequence_invalid', '同号多文件不符合分片命名规则，未合并为分片',
                            'warning', candidate['dir_path'],
                            evidence={'files': [os.path.basename(p) for p in item_files]},
                            suggested_action='按 CD1/CD2 连续分片重命名后再检查'))
                    scan['items'].append(candidate)
        elif sidecars['json_exists'] or sidecars['nfo_exists']:
            if meta_key or folder_id or metadata_id:
                candidate = _build_candidate([], None, 'normal', folder_dvdid, folder_cid)
                scan['items'].append(candidate)

    return scan


def _existing_index_state(conn):
    items = {}
    for row in conn.execute('SELECT * FROM items').fetchall():
        item = dict(row)
        item['parts'] = []
        items[item['item_id']] = item
    for row in conn.execute('SELECT * FROM parts ORDER BY item_id, part_index').fetchall():
        part = dict(row)
        if part['item_id'] in items:
            items[part['item_id']]['parts'].append(part)
    return items


def _find_existing_item(candidates, item):
    new_path_keys = {path_key(p['path']) for p in item['parts']}
    new_file_keys = {p['file_key'] for p in item['parts'] if p.get('file_key')}
    for existing in candidates:
        for part in existing['parts']:
            if path_key(part['path']) in new_path_keys:
                return existing, 'path'
    # 改名后沿用原 ID：旧路径已不存在且物理文件身份一致
    for existing in candidates:
        for part in existing['parts']:
            if (part.get('file_key') and part['file_key'] in new_file_keys
                    and path_key(part['path']) not in new_path_keys
                    and not os.path.exists(part['path'])):
                return existing, 'identity'
    for existing in candidates:
        if existing.get('version_key') == item.get('version_key'):
            return existing, 'version'
    return None, None


def _part_from_row(row):
    return dict(row)


def _claim_ingest_item_id(conn, item, new_path_keys, new_file_keys, unavailable_ids):
    """优先沿用已提交/已登记整理动作的 item_id，保持动作、字段证据与最终索引一致。"""
    try:
        rows = conn.execute(
            "SELECT action_id, item_id, before_json, status FROM actions "
            "WHERE action_type = 'ingest' AND item_id IS NOT NULL "
            "AND status IN ('intent', 'committed', 'partial', 'published', 'running', "
            "'needs_review') "
            "ORDER BY created_at DESC, action_id DESC").fetchall()
    except Exception:
        return None
    item_dvdid = str(item.get('dvdid') or '').strip().upper()
    item_cid = str(item.get('cid') or '').strip().lower()
    for row in rows:
        candidate = row['item_id']
        if not candidate or candidate in unavailable_ids:
            continue
        try:
            before = json.loads(row['before_json'] or '{}')
        except (TypeError, ValueError):
            before = {}
        if not isinstance(before, dict):
            before = {}
        b_dvdid = str(before.get('dvdid') or '').strip().upper()
        b_cid = str(before.get('cid') or '').strip().lower()
        if b_dvdid and item_dvdid and b_dvdid != item_dvdid:
            continue
        if b_cid and item_cid and b_cid != item_cid:
            continue
        if (b_dvdid or b_cid) and not (
                (b_dvdid and b_dvdid == item_dvdid) or (b_cid and b_cid == item_cid)):
            # 动作有明确编号但扫描条目编号不一致：不错误关联
            if item_dvdid or item_cid:
                continue
        matched = False
        src_files = before.get('src_files') or []
        for path in src_files:
            if path and path_key(path) in new_path_keys:
                matched = True
                break
        if not matched:
            try:
                changes = conn.execute(
                    'SELECT path, target_path, before_json, after_json FROM file_changes '
                    'WHERE action_id = ?', (row['action_id'],)).fetchall()
            except Exception:
                changes = []
            for change in changes:
                for field in ('path', 'target_path'):
                    value = change[field] if hasattr(change, '__getitem__') else None
                    if value and path_key(value) in new_path_keys:
                        matched = True
                        break
                if matched:
                    break
                for json_field in ('before_json', 'after_json'):
                    try:
                        payload = json.loads(change[json_field] or '{}')
                    except (TypeError, ValueError):
                        payload = {}
                    if isinstance(payload, dict) and payload.get('file_key') in new_file_keys:
                        matched = True
                        break
                if matched:
                    break
        if matched:
            return candidate
    return None


def sync_library_index(db, root, cfg=None, clock=None, compute_hashes=False):
    """扫描并增量更新持久索引，返回扫描摘要。root 不可用时保留全部已有记录。"""
    scan = scan_library(root, cfg=cfg, compute_hashes=compute_hashes)
    now = int(clock() if clock is not None else time.time())
    abs_root = scan['root']
    if not scan['available']:
        summary = library_summary(db)
        summary.update({
            'root': abs_root,
            'available': False,
            'error': scan['error'],
            'indexed_at': now,
            'scanned_items': 0,
            'new_items': 0,
            'updated_items': 0,
            'issues': scan['issues'],
            'items': list_items(db, root=abs_root) if abs_root else [],
        })
        try:
            with db.write() as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO library_meta (key, value) VALUES (?, ?)',
                    ('last_unavailable', json.dumps({
                        'root': abs_root, 'at': now, 'error': scan['error'],
                    }, ensure_ascii=False)))
        except Exception:
            pass
        return summary

    new_count = 0
    updated_count = 0
    with db.write() as conn:
        existing_items = _existing_index_state(conn)
        by_work = {}
        for existing in existing_items.values():
            by_work.setdefault(existing['work_id'], []).append(existing)

        seen_item_ids = set()
        unavailable_ids = set(existing_items.keys())
        for item in scan['items']:
            work_id = item['work_id']
            work_type = item['work_type']
            work_value = item['work_value']
            conn.execute(
                'INSERT INTO works (work_id, id_type, id_value, display_id, title, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(work_id) DO UPDATE SET '
                'title = COALESCE(NULLIF(excluded.title, \'\'), works.title), '
                'display_id = COALESCE(excluded.display_id, works.display_id), '
                'updated_at = excluded.updated_at',
                (work_id, work_type, work_value, item.get('dvdid') or item.get('cid'),
                 item.get('title'), now, now))
            candidates = by_work.get(work_id, [])
            existing, matched_by = _find_existing_item(candidates, item)
            if existing is not None:
                item_id = existing['item_id']
                updated_count += 1
                old_work = existing.get('work_id')
                if old_work != work_id:
                    conn.execute('UPDATE items SET work_id = ? WHERE item_id = ?', (work_id, item_id))
                    by_work.setdefault(work_id, []).append(existing)
                existing['work_id'] = work_id
                existing['version_key'] = item['version_key']
                old_parts = list(existing['parts'])
                created_at = existing.get('created_at', now)
            else:
                new_path_keys = {path_key(p['path']) for p in item.get('parts') or []
                                 if p.get('path')}
                new_file_keys = {p.get('file_key') for p in item.get('parts') or []
                                 if p.get('file_key')}
                item_id = None
                if new_path_keys or new_file_keys:
                    item_id = _claim_ingest_item_id(
                        conn, item, new_path_keys, new_file_keys,
                        unavailable_ids | seen_item_ids)
                if not item_id:
                    item_id = new_item_id()
                unavailable_ids.add(item_id)
                new_count += 1
                old_parts = []
                created_at = now
                existing = {'item_id': item_id, 'parts': []}
                candidates.append(existing)
                by_work.setdefault(work_id, []).append(existing)

            # 匹配旧分片以沿用 part_id；未出现的旧分片保留并标记缺失
            old_by_path = {path_key(p['path']): p for p in old_parts}
            old_by_key = {}
            for p in old_parts:
                if p.get('file_key'):
                    old_by_key.setdefault(p['file_key'], []).append(p)
            assigned_old = set()
            new_part_rows = []
            for index, part in enumerate(item['parts']):
                old = old_by_path.get(path_key(part['path']))
                if old is not None:
                    part_id = old['part_id']
                    assigned_old.add(part_id)
                else:
                    key_candidates = [p for p in old_by_key.get(part.get('file_key'), [])
                                      if p['part_id'] not in assigned_old]
                    if not key_candidates:
                        key_candidates = [p for p in old_by_key.get(part.get('file_key'), [])
                                          if not os.path.exists(p['path'])]
                    if key_candidates:
                        old = key_candidates[0]
                        part_id = old['part_id']
                        assigned_old.add(part_id)
                    else:
                        part_id = new_part_id()
                new_part_rows.append({
                    'part_id': part_id, 'item_id': item_id, 'part_index': index,
                    'path': part['path'], 'rel_path': part['rel_path'],
                    'file_key': part.get('file_key'), 'device': part.get('device'),
                    'inode': part.get('inode'), 'size': part.get('size'),
                    'mtime_ns': part.get('mtime_ns'),
                    'content_sha256': part.get('content_sha256'),
                    'missing': int(part.get('missing', 0)),
                    'created_at': now, 'updated_at': now,
                })
            # 保留未在扫描中出现的旧分片（例如视频被删除），便于体检发现缺件
            next_index = len(new_part_rows)
            for old in old_parts:
                if old['part_id'] in assigned_old:
                    continue
                try:
                    still_exists = os.path.exists(old['path'])
                except OSError:
                    still_exists = False
                # 文件已改名且被新路径沿用时不重复保留；其余保留为缺失记录
                new_part_rows.append({
                    'part_id': old['part_id'], 'item_id': item_id, 'part_index': next_index,
                    'path': old['path'], 'rel_path': old.get('rel_path'),
                    'file_key': old.get('file_key'), 'device': old.get('device'),
                    'inode': old.get('inode'), 'size': old.get('size'),
                    'mtime_ns': old.get('mtime_ns'),
                    'content_sha256': old.get('content_sha256'),
                    'missing': 0 if still_exists else 1,
                    'created_at': old.get('created_at', now), 'updated_at': now,
                })
                next_index += 1

            conn.execute(
                'INSERT INTO items (item_id, work_id, version_key, data_src, dvdid, cid, '
                'filename_id, metadata_id, title, dir_path, nfo_file, poster_file, fanart_file, '
                'json_file, basename, metadata_json, source, created_at, updated_at, last_seen_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(item_id) DO UPDATE SET '
                'work_id = excluded.work_id, version_key = excluded.version_key, '
                'data_src = excluded.data_src, dvdid = excluded.dvdid, cid = excluded.cid, '
                'filename_id = excluded.filename_id, metadata_id = excluded.metadata_id, '
                'title = excluded.title, dir_path = excluded.dir_path, '
                'nfo_file = excluded.nfo_file, poster_file = excluded.poster_file, '
                'fanart_file = excluded.fanart_file, json_file = excluded.json_file, '
                'basename = excluded.basename, metadata_json = excluded.metadata_json, '
                'source = excluded.source, updated_at = excluded.updated_at, '
                'last_seen_at = excluded.last_seen_at',
                (item_id, work_id, item['version_key'], item['data_src'], item.get('dvdid'),
                 item.get('cid'), item.get('filename_id'), item.get('metadata_id'),
                 item.get('title'), item['dir_path'], item['nfo_file'], item['poster_file'],
                 item['fanart_file'], item['json_file'], item.get('basename'),
                 item.get('metadata_json'), item.get('source', 'scan'), created_at, now, now))
            conn.execute('DELETE FROM parts WHERE item_id = ?', (item_id,))
            for row in new_part_rows:
                conn.execute(
                    'INSERT INTO parts (part_id, item_id, part_index, path, rel_path, file_key, '
                    'device, inode, size, mtime_ns, content_sha256, missing, created_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (row['part_id'], row['item_id'], row['part_index'], row['path'],
                     row['rel_path'], row['file_key'],
                     None if row['device'] is None else str(row['device']),
                     None if row['inode'] is None else str(row['inode']),
                     row['size'], row['mtime_ns'], row['content_sha256'], row['missing'],
                     row['created_at'], row['updated_at']))
            seen_item_ids.add(item_id)
            existing['parts'] = new_part_rows

        # 本次扫描未见到的旧条目：只更新缺失标记，绝不删除
        root_prefix = path_key(abs_root)
        for item_id, existing in existing_items.items():
            if item_id in seen_item_ids:
                continue
            dir_path = existing.get('dir_path')
            if not dir_path:
                continue
            try:
                key = path_key(dir_path)
                inside_root = key == root_prefix or key.startswith(root_prefix + os.sep)
            except Exception:
                inside_root = False
            if not inside_root:
                continue
            for part in existing['parts']:
                try:
                    exists = os.path.exists(part['path'])
                except OSError:
                    exists = False
                missing = 0 if exists else 1
                if int(part.get('missing', 0)) != missing:
                    conn.execute(
                        'UPDATE parts SET missing = ?, updated_at = ? WHERE part_id = ?',
                        (missing, now, part['part_id']))
                    part['missing'] = missing
            conn.execute(
                'UPDATE items SET updated_at = ? WHERE item_id = ?', (now, item_id))

        counts = library_summary_conn(conn)
        meta_payload = {
            'root': abs_root, 'at': now, 'available': True,
            'scanned_items': len(scan['items']),
            'works': counts['works'], 'items': counts['items'], 'parts': counts['parts'],
        }
        conn.execute(
            'INSERT OR REPLACE INTO library_meta (key, value) VALUES (?, ?)',
            ('last_sync', json.dumps(meta_payload, ensure_ascii=False)))
        conn.execute(
            'INSERT OR REPLACE INTO library_meta (key, value) VALUES (?, ?)',
            ('root', abs_root))

    summary = library_summary(db)
    summary.update({
        'root': abs_root,
        'available': True,
        'error': None,
        'indexed_at': now,
        'scanned_items': len(scan['items']),
        'new_items': new_count,
        'updated_items': updated_count,
        'issues': scan['issues'],
        'items': list_items(db, root=abs_root),
    })
    return summary


def library_summary_conn(conn):
    works = conn.execute('SELECT COUNT(*) FROM works').fetchone()[0]
    items = conn.execute('SELECT COUNT(*) FROM items').fetchone()[0]
    parts = conn.execute('SELECT COUNT(*) FROM parts').fetchone()[0]
    missing = conn.execute('SELECT COUNT(*) FROM parts WHERE missing = 1').fetchone()[0]
    active = conn.execute('SELECT COUNT(*) FROM parts WHERE missing = 0').fetchone()[0]
    rows = conn.execute(
        'SELECT path, file_key, size FROM parts WHERE missing = 0').fetchall()
    physical = {}
    total_bytes = 0
    for row in rows:
        total_bytes += int(row['size'] or 0)
        key = row['file_key'] or f'path:{path_key(row["path"])}'
        physical.setdefault(key, []).append(dict(row))
    hardlink_groups = sum(1 for entries in physical.values() if len(entries) > 1)
    physical_bytes = 0
    for entries in physical.values():
        sizes = [int(e['size'] or 0) for e in entries]
        physical_bytes += max(sizes) if sizes else 0
    return {
        'works': int(works),
        'items': int(items),
        'parts': int(parts),
        'active_parts': int(active),
        'missing_parts': int(missing),
        'unique_physical_files': len(physical),
        'hardlink_groups': int(hardlink_groups),
        'total_bytes': int(total_bytes),
        'unique_storage_bytes': int(physical_bytes),
    }


def library_summary(db):
    conn = db.connection()
    return library_summary_conn(conn)


def list_items(db, root=None):
    """列出索引中的条目及按顺序排列的分片。"""
    conn = db.connection()
    items = {}
    for row in conn.execute('SELECT * FROM items ORDER BY created_at, item_id').fetchall():
        item = dict(row)
        try:
            item['metadata'] = json.loads(item.pop('metadata_json') or '{}')
        except (TypeError, ValueError):
            item['metadata'] = {}
        item['parts'] = []
        items[item['item_id']] = item
    for row in conn.execute('SELECT * FROM parts ORDER BY item_id, part_index').fetchall():
        part = dict(row)
        if part['item_id'] in items:
            items[part['item_id']]['parts'].append(part)
    result = list(items.values())
    if root:
        root_key = path_key(root)
        filtered = []
        for item in result:
            dir_path = item.get('dir_path')
            if not dir_path:
                continue
            key = path_key(dir_path)
            if key == root_key or key.startswith(root_key + os.sep):
                filtered.append(item)
        return filtered
    return result


def get_item(db, item_id):
    for item in list_items(db):
        if item['item_id'] == item_id:
            return item
    return None


def update_item_paths(db, item_id, *, dir_path=None, nfo_file=None, poster_file=None,
                      fanart_file=None, json_file=None, parts=None):
    """供修复/重命名/恢复在文件系统变化后同步索引路径。"""
    now = int(time.time())
    with db.write() as conn:
        fields = []
        values = []
        for column, value in [
            ('dir_path', dir_path), ('nfo_file', nfo_file), ('poster_file', poster_file),
            ('fanart_file', fanart_file), ('json_file', json_file),
        ]:
            if value is not None:
                fields.append(f'{column} = ?')
                values.append(normalize_path(value))
        if fields:
            fields.append('updated_at = ?')
            values.extend([now, item_id])
            conn.execute(f'UPDATE items SET {", ".join(fields)} WHERE item_id = ?', values)
        if parts is not None:
            rows = conn.execute(
                'SELECT * FROM parts WHERE item_id = ? ORDER BY part_index', (item_id,)).fetchall()
            now_parts = sorted(parts, key=lambda p: p.get('part_index', 0))
            for index, part in enumerate(now_parts):
                path = part.get('path')
                if not path:
                    continue
                ident = file_identity(path, force_hash=False)
                existing = None
                if part.get('part_id'):
                    for row in rows:
                        if row['part_id'] == part['part_id']:
                            existing = row
                            break
                if existing is None and index < len(rows):
                    existing = rows[index]
                if existing is not None:
                    conn.execute(
                        'UPDATE parts SET part_index = ?, path = ?, rel_path = ?, file_key = ?, '
                        'device = ?, inode = ?, size = ?, mtime_ns = ?, missing = ?, updated_at = ? '
                        'WHERE part_id = ?',
                        (index, normalize_path(path),
                         part.get('rel_path', os.path.basename(path)),
                         ident['file_key'],
                         None if ident['device'] is None else str(ident['device']),
                         None if ident['inode'] is None else str(ident['inode']),
                         ident['size'], ident['mtime_ns'],
                         0 if ident['exists'] else 1, now,
                         existing['part_id']))
                else:
                    conn.execute(
                        'INSERT INTO parts (part_id, item_id, part_index, path, rel_path, file_key, '
                        'device, inode, size, mtime_ns, content_sha256, missing, created_at, updated_at) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (part.get('part_id') or new_part_id(), item_id, index,
                         normalize_path(path), part.get('rel_path', os.path.basename(path)),
                         ident['file_key'],
                         None if ident['device'] is None else str(ident['device']),
                         None if ident['inode'] is None else str(ident['inode']),
                         ident['size'], ident['mtime_ns'], ident['sha256'],
                         0 if ident['exists'] else 1, now, now))


def physical_files(db):
    conn = db.connection()
    groups = {}
    for row in conn.execute(
            'SELECT path, file_key, size, missing FROM parts ORDER BY path').fetchall():
        key = row['file_key'] or f'path:{path_key(row["path"])}'
        groups.setdefault(key, []).append(dict(row))
    return groups


def index_library(db, root, cfg=None, **kwargs):
    """同步索引的兼容入口。"""
    return sync_library_index(db, root, cfg=cfg, **kwargs)


def build_library_index(root, state_dir=None, cfg=None, **kwargs):
    """独立调用：打开 library.db、只读扫描并同步索引，返回摘要。"""
    from javsp.storage.db import open_library_database, resolve_state_dir
    if state_dir is None and cfg is not None:
        state_dir = resolve_state_dir(getattr(cfg, 'storage', None))
    db = open_library_database(state_dir=state_dir)
    try:
        db.prepare()
        return sync_library_index(db, root, cfg=cfg, **kwargs)
    finally:
        db.close()
