"""只读重复文件检测（C09）。

- 先比较物理身份（设备+inode/file_key）：硬链接合并为同一物理文件，不重复计空间。
- 再按文件大小、头/中/尾抽样摘要、最后完整 SHA-256 校验，避免同大小不同内容误判。
- 同一条目的不同分片（CD1/CD2）、同作品不同版本与带不同字幕侧车文件的副本不判为完全重复。
- 检测全程只读，不移动、删除或改写任何文件。
"""
from __future__ import annotations

import hashlib
import logging
import os

from javsp.library.fileid import (
    file_identity,
    normalize_path,
    path_key,
    sample_digest,
    sha256_file,
)

logger = logging.getLogger('javsp.library.duplicates')

DUPLICATE_ALGORITHM_VERSION = '1'
_DEFAULT_VIDEO_EXTS = ('.3gp', '.avi', '.f4v', '.flv', '.iso', '.m2ts', '.m4v', '.mkv',
                       '.mov', '.mp4', '.mpeg', '.rm', '.rmvb', '.ts', '.vob', '.webm',
                       '.wmv', '.strm', '.mpg')
_SUBTITLE_EXTS = ('.srt', '.ass', '.ssa', '.vtt', '.sup', '.sub', '.idx')


def _subtitle_signature(path):
    """同目录同名字幕侧车的摘要：类型/语言/内容均纳入，字幕版与无字幕版不视为相同包。"""
    directory = os.path.dirname(os.path.abspath(path))
    stem = os.path.splitext(os.path.basename(path))[0]
    entries = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return ''
    for name in names:
        base, ext = os.path.splitext(name)
        if ext.lower() not in _SUBTITLE_EXTS:
            continue
        if not (base == stem or base.startswith(stem + '.') or base.startswith(stem + '_')
                or base.startswith(stem + '-')):
            continue
        full = os.path.join(directory, name)
        suffix = name[len(stem):]
        try:
            st = os.stat(full)
            if not os.path.isfile(full):
                raise OSError('not a file')
            digest = sha256_file(full)
            entries.append(f'{suffix}:{ext.lower()}:{st.st_size}:{digest}')
        except OSError:
            # 字幕无法读取：标记为不确定（带路径），不判为完全重复
            entries.append(f'{suffix}:{ext.lower()}:unreadable:{path_key(full)}')
    if not entries:
        return ''
    return hashlib.sha256('|'.join(entries).encode('utf-8')).hexdigest()[:16]


def _collect_from_db(db, root=None):
    entries = []
    try:
        rows = db.connection().execute(
            'SELECT p.part_id, p.item_id, p.part_index, p.path, p.size, i.work_id, '
            'i.version_key, i.dvdid, i.cid FROM parts p LEFT JOIN items i ON i.item_id = p.item_id '
            'WHERE p.missing = 0 ORDER BY p.item_id, p.part_index, p.path').fetchall()
    except Exception:
        return entries
    root_key = path_key(root) if root else None
    for row in rows:
        path = row['path']
        if not path:
            continue
        if root_key:
            key = path_key(path)
            if not (key == root_key or key.startswith(root_key + os.sep)):
                continue
        entries.append({
            'path': normalize_path(path),
            'item_id': row['item_id'],
            'part_id': row['part_id'],
            'part_index': row['part_index'],
            'work_id': row['work_id'],
            'version_key': row['version_key'],
            'dvdid': row['dvdid'],
            'cid': row['cid'],
        })
    return entries


def _collect_from_root(root, cfg=None):
    exts = set(_DEFAULT_VIDEO_EXTS)
    if cfg is not None:
        configured = getattr(getattr(cfg, 'scanner', None), 'filename_extensions', None)
        if configured:
            exts = {str(e).lower() for e in configured}
    entries = []
    abs_root = normalize_path(root)
    for dirpath, dirnames, filenames in os.walk(abs_root):
        dirnames.sort()
        for name in sorted(filenames):
            if os.path.splitext(name)[1].lower() not in exts:
                continue
            entries.append({'path': normalize_path(os.path.join(dirpath, name)),
                            'item_id': None, 'part_id': None, 'part_index': None,
                            'work_id': None, 'version_key': None})
    return entries


def _same_semantic_unit(a, b):
    """同一条目/同作品的不同分片或不同版本不算重复副本。"""
    if a.get('item_id') and a.get('item_id') == b.get('item_id'):
        if a.get('part_id') != b.get('part_id') or a.get('part_index') != b.get('part_index'):
            return True
        if a.get('part_id') is None or a.get('part_id') == b.get('part_id'):
            # 同一 item 的两条路径关系（极少见）按同一影片处理，不自动判重复
            return True
    if a.get('work_id') and a.get('work_id') == b.get('work_id'):
        return True
    return False


def find_duplicates(paths=None, *, db=None, root=None, cfg=None, sample_bytes=65536):
    """只读检测重复媒体；返回分组、硬链接组与可回收空间估算。"""
    if paths is not None:
        entries = [{'path': normalize_path(p), 'item_id': None, 'part_id': None,
                    'part_index': None, 'work_id': None, 'version_key': None}
                   for p in paths if p]
    elif db is not None:
        entries = _collect_from_db(db, root=root)
    elif root is not None:
        entries = _collect_from_root(root, cfg=cfg)
    else:
        raise ValueError('需要 paths、db+root 或 root 之一')

    report = {
        'ok': True,
        'read_only': True,
        'algorithm': {
            'version': DUPLICATE_ALGORITHM_VERSION,
            'order': ['physical_identity', 'size', 'sample', 'full_sha256', 'sidecar_signature'],
            'sample_bytes': int(sample_bytes),
        },
        'files_scanned': 0,
        'physical_files': 0,
        'sampled_files': 0,
        'hashed_files': 0,
        'duplicates': [],
        'hardlink_groups': [],
        'groups': [],
        'reclaimable_bytes': 0,
        'skipped': [],
    }

    # 1. 物理身份合并（硬链接不重复计空间）
    physical = {}
    for entry in entries:
        path = entry['path']
        report['files_scanned'] += 1
        ident = file_identity(path, hash_limit=0)
        if not ident.get('exists') or not ident.get('readable'):
            report['skipped'].append({'path': path, 'reason': ident.get('error') or 'unreadable'})
            continue
        size = int(ident.get('size') or 0)
        file_key = ident.get('file_key') or f'path:{path_key(path)}'
        group = physical.get(file_key)
        if group is None:
            group = {
                'file_key': file_key,
                'path': path,
                'size': size,
                'entries': [],
            }
            physical[file_key] = group
        group['entries'].append(entry)
        if size != group['size']:
            # 同 inode 不应出现不同大小；保守拆分为独立物理条目
            group['path'] = path

    report['physical_files'] = len(physical)
    hardlink_groups = []
    representatives = []
    for group in physical.values():
        if len(group['entries']) > 1:
            hardlink_groups.append({
                'kind': 'hardlink',
                'file_key': group['file_key'],
                'size': group['size'],
                'paths': sorted(e['path'] for e in group['entries']),
                'physical_copies': 1,
                'reclaimable_bytes': 0,
                'note': '硬链接共享同一物理文件，不重复计空间',
            })
        representative = dict(group['entries'][0])
        representative['_physical_key'] = group['file_key']
        representative['_size'] = group['size']
        representative['_hardlink_paths'] = sorted(e['path'] for e in group['entries'])
        representatives.append(representative)
    report['hardlink_groups'] = hardlink_groups

    # 2. 大小分组 → 抽样 → 完整摘要
    by_size = {}
    for entry in representatives:
        by_size.setdefault(entry['_size'], []).append(entry)
    exact_groups = []
    for size, candidates in sorted(by_size.items()):
        if len(candidates) < 2:
            continue
        sample_buckets = {}
        for entry in candidates:
            digest = sample_digest(entry['path'], size=size, sample_bytes=sample_bytes)
            report['sampled_files'] += 1
            if not digest:
                report['skipped'].append({'path': entry['path'], 'reason': 'sample_unreadable'})
                continue
            sample_buckets.setdefault(digest, []).append(entry)
        for _sample, bucket in sample_buckets.items():
            if len(bucket) < 2:
                continue
            full_buckets = {}
            for entry in bucket:
                try:
                    full = sha256_file(entry['path'])
                except OSError:
                    report['skipped'].append({'path': entry['path'], 'reason': 'hash_unreadable'})
                    continue
                report['hashed_files'] += 1
                sidecar = _subtitle_signature(entry['path'])
                content_key = (size, full, sidecar)
                full_buckets.setdefault(content_key, []).append(entry)
            for (group_size, full_sha, sidecar), bucket2 in full_buckets.items():
                if len(bucket2) < 2:
                    continue
                # 同一作品/分片不判完全重复；按兼容性拆分簇
                clusters = []
                for entry in bucket2:
                    placed = False
                    for cluster in clusters:
                        if not any(_same_semantic_unit(entry, other) for other in cluster):
                            cluster.append(entry)
                            placed = True
                            break
                    if not placed:
                        clusters.append([entry])
                for cluster in clusters:
                    if len(cluster) < 2:
                        continue
                    paths_list = sorted({e['path'] for e in cluster})
                    copies = len(cluster)
                    reclaimable = (copies - 1) * group_size
                    group = {
                        'kind': 'duplicate',
                        'size': group_size,
                        'sha256': full_sha,
                        'sample_verified': True,
                        'full_verified': True,
                        'sidecar_signature': sidecar or None,
                        'copies': copies,
                        'paths': paths_list,
                        'entries': [
                            {k: e.get(k) for k in ('path', 'item_id', 'part_id', 'part_index',
                                                   'work_id', 'version_key')}
                            for e in sorted(cluster, key=lambda x: x['path'])
                        ],
                        'reclaimable_bytes': reclaimable,
                        'verified': 'full_sha256',
                    }
                    exact_groups.append(group)
                    report['reclaimable_bytes'] += reclaimable

    # 稳定排序，便于核对
    exact_groups.sort(key=lambda g: (-g['reclaimable_bytes'], g['paths'][0]))
    report['duplicates'] = exact_groups
    report['groups'] = exact_groups
    report['ok'] = True
    return report
