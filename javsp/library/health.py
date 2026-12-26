"""只读媒体库体检（B02）。

- 关闭网络、媒体目录只读时仍可执行；只读取媒体目录，索引/报告写入独立状态目录。
- 支持快速检查（存在性/解析/头部）与深度检查（完整读取图片和小文件、检查媒体可读性）。
- 问题区分不可读、缺失与损坏，坏 JSON/NFO 按条目隔离，不影响其他影片。
- 输出问题编码、严重度、证据和建议动作，覆盖缺件、损坏、编号不一致、未翻译、
  分片、头像、孤立文件、空目录、命名偏差与遗留临时文件。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from urllib.parse import urlsplit

from PIL import Image

from javsp.avid import get_cid, get_id
from javsp.library.fileid import normalize_path, path_key
from javsp.library.index import (
    _cfg_or_default,
    _ignored_folder_regex,
    _video_extensions,
    list_items,
    library_summary,
    make_issue,
    scan_library,
    sync_library_index,
)
from javsp.library.naming import layout_paths
from javsp.nfo import read_nfo_fields

logger = logging.getLogger('javsp.library.health')

_KANA_RE = re.compile(r'[\u3040-\u30ff]')
_FOLDER_ID_RE = re.compile(r'^\[([^\]]+)\]')
_CD_RE = re.compile(r'(?:^|[-_.\s])(?:CD|cd|Part|part|P|p)?(\d+)\s*$')
_TEMP_PREFIXES = ('.javsp_tmp_', '.javsp_stage_', '.javsp_move_', '.javsp_pic_', '.javsp_img_')
_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')
_SEVERITY_ORDER = {'error': 0, 'warning': 1, 'info': 2}


def _probe_file(path):
    result = {'exists': False, 'readable': False, 'size': None, 'error': None,
              'error_type': None}
    try:
        st = os.stat(path)
    except FileNotFoundError:
        result['error'] = 'missing'
        return result
    except PermissionError as e:
        result['exists'] = os.path.lexists(path)
        result['error'] = 'unreadable'
        result['error_type'] = type(e).__name__
        return result
    except OSError as e:
        result['exists'] = os.path.lexists(path)
        result['error'] = 'unreadable'
        result['error_type'] = type(e).__name__
        return result
    result.update({'exists': True, 'readable': True, 'size': int(st.st_size)})
    try:
        with open(path, 'rb') as f:
            f.read(1)
    except PermissionError as e:
        result['readable'] = False
        result['error'] = 'unreadable'
        result['error_type'] = type(e).__name__
    except OSError as e:
        result['readable'] = False
        result['error'] = 'unreadable'
        result['error_type'] = type(e).__name__
    return result


def _check_image(path, deep=False):
    probe = _probe_file(path)
    if probe['error'] in ('missing', 'unreadable'):
        return probe
    if probe['size'] == 0:
        probe['error'] = 'corrupt'
        probe['error_type'] = 'EmptyFile'
        return probe
    try:
        with Image.open(path) as img:
            if deep:
                img.load()
            else:
                img.verify()
            if img.size[0] <= 0 or img.size[1] <= 0:
                raise ValueError('invalid image size')
    except PermissionError as e:
        probe['error'] = 'unreadable'
        probe['error_type'] = type(e).__name__
    except Exception as e:
        probe['error'] = 'corrupt'
        probe['error_type'] = type(e).__name__
    else:
        probe['error'] = None
    return probe


def _read_json_file(path):
    try:
        with open(path, 'rt', encoding='utf-8') as f:
            data = json.load(f)
    except PermissionError as e:
        return None, make_issue(
            'json_unreadable', 'movie.json 不可读', 'error', path,
            evidence={'error_type': type(e).__name__},
            suggested_action='检查文件读取权限')
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
        return None, make_issue(
            'json_corrupt', 'movie.json 损坏或不是有效 JSON', 'error', path,
            evidence={'error_type': type(e).__name__},
            suggested_action='修复或从备份/重新刮削恢复 movie.json')
    except OSError as e:
        return None, make_issue(
            'json_unreadable', '读取 movie.json 失败', 'error', path,
            evidence={'error_type': type(e).__name__},
            suggested_action='检查文件权限或重新生成 movie.json')
    if not isinstance(data, dict):
        return None, make_issue(
            'json_invalid', 'movie.json 根对象不是字典', 'error', path,
            evidence={'root_type': type(data).__name__},
            suggested_action='将 movie.json 修正为 JSON 对象')
    return data, None


def _read_nfo_file(path):
    try:
        with open(path, 'rt', encoding='utf-8', errors='replace') as f:
            text = f.read()
        return read_nfo_fields(text), None
    except PermissionError as e:
        return None, make_issue(
            'nfo_unreadable', 'NFO 不可读', 'error', path,
            evidence={'error_type': type(e).__name__},
            suggested_action='检查文件读取权限')
    except OSError as e:
        return None, make_issue(
            'nfo_unreadable', '读取 NFO 失败', 'error', path,
            evidence={'error_type': type(e).__name__},
            suggested_action='检查文件权限或重新生成 NFO')
    except Exception as e:
        return None, make_issue(
            'nfo_corrupt', 'NFO 损坏或 XML 无效', 'error', path,
            evidence={'error_type': type(e).__name__},
            suggested_action='修复或重新生成 NFO')


def _norm_id(value):
    return str(value).strip() if value not in (None, '') else None


def _extract_cd_index(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    match = _CD_RE.search(stem)
    if match:
        return int(match.group(1))
    return None


def _check_part_readability(path, deep=False, max_full_read=4 * 1024 * 1024):
    probe = _probe_file(path)
    if probe['error'] in ('missing', 'unreadable'):
        return probe
    if probe['size'] == 0:
        probe['error'] = 'corrupt'
        probe['error_type'] = 'EmptyFile'
        return probe
    try:
        with open(path, 'rb') as f:
            if probe['size'] <= max_full_read:
                while f.read(1 << 16):
                    pass
            else:
                f.read(4096)
                f.seek(max(0, probe['size'] - 4096))
                f.read(4096)
    except PermissionError as e:
        probe['error'] = 'unreadable'
        probe['error_type'] = type(e).__name__
    except OSError as e:
        probe['error'] = 'unreadable'
        probe['error_type'] = type(e).__name__
    else:
        probe['error'] = None
    return probe


def _check_item(item, cfg, root, mode, issues, known_paths):
    item_id = item.get('item_id')
    work_id = item.get('work_id')
    dir_path = normalize_path(item.get('dir_path') or root)
    add = lambda code, message, severity, path=None, evidence=None, action=None: issues.append(  # noqa: E731
        make_issue(code, message, severity, path, item_id, work_id, evidence, action))

    json_path = normalize_path(item.get('json_file') or os.path.join(dir_path, 'movie.json'))
    nfo_path = normalize_path(item.get('nfo_file') or os.path.join(dir_path, 'movie.nfo'))
    known_paths.add(path_key(json_path))
    known_paths.add(path_key(nfo_path))

    metadata = None
    if os.path.exists(json_path):
        metadata, issue = _read_json_file(json_path)
        if issue:
            issues.append(issue)
    else:
        add('json_missing', '缺少 movie.json 侧车文件', 'warning', json_path,
            {'expected': json_path}, '重新抓取或运行重建侧车动作')
    metadata = metadata or {}

    nfo_fields = None
    if os.path.exists(nfo_path):
        nfo_fields, issue = _read_nfo_file(nfo_path)
        if issue:
            issues.append(issue)
    else:
        add('nfo_missing', '缺少 NFO 元数据文件', 'error', nfo_path,
            {'expected': nfo_path}, '重新生成 NFO 或运行重建 NFO 动作')

    # 视频分片：缺失/不可读/损坏/顺序
    parts = list(item.get('parts') or [])
    active_part_paths = []
    if not parts:
        add('part_missing', '条目没有任何视频文件', 'error', dir_path,
            {'reason': 'no_video_files'}, '确认视频是否被移动或删除，或从索引移除旧条目')
    for part in parts:
        part_path = normalize_path(part['path'])
        known_paths.add(path_key(part_path))
        probe = _check_part_readability(part_path, deep=(mode == 'deep'))
        if probe['error'] == 'missing':
            add('part_missing', '视频分片缺失', 'error', part_path,
                {'part_index': part.get('part_index'), 'missing_in_index': bool(part.get('missing'))},
                '确认磁盘/挂载或从备份恢复该分片')
        elif probe['error'] == 'unreadable':
            add('part_unreadable', '视频文件不可读', 'error', part_path,
                {'part_index': part.get('part_index'), 'error_type': probe.get('error_type')},
                '检查文件权限、占用或磁盘健康')
        elif probe['error'] == 'corrupt':
            add('part_corrupt', '视频文件为空或损坏', 'error', part_path,
                {'part_index': part.get('part_index'), 'reason': 'empty_file'},
                '从备份恢复视频或重新下载')
        else:
            active_part_paths.append(part_path)
    if len(active_part_paths) > 1:
        indices = [_extract_cd_index(p) for p in active_part_paths]
        if all(i is not None for i in indices):
            if len(set(indices)) != len(indices):
                add('part_sequence_invalid', '分片编号重复', 'warning', dir_path,
                    {'indices': indices, 'files': [os.path.basename(p) for p in active_part_paths]},
                    '检查并重命名分片文件')
            elif indices != sorted(indices):
                add('part_order_mismatch', '分片顺序与编号不一致', 'warning', dir_path,
                    {'indices': indices, 'files': [os.path.basename(p) for p in active_part_paths]},
                    '确认分片顺序后重新建立索引')
            elif indices[-1] - indices[0] + 1 != len(indices):
                add('part_sequence_gap', '分片编号不连续，可能缺少分片', 'warning', dir_path,
                    {'indices': indices, 'files': [os.path.basename(p) for p in active_part_paths]},
                    '核对是否缺少中间分片')

    # 编号一致性
    id_sources = {'metadata': set(), 'nfo': set(), 'folder': set(), 'filename': set()}
    cid_sources = {'metadata': set(), 'nfo': set(), 'folder': set(), 'filename': set()}
    for name, data in [('metadata', metadata), ('nfo', nfo_fields or {})]:
        if data.get('dvdid'):
            id_sources[name].add(str(data['dvdid']).strip().upper())
        if data.get('cid'):
            cid_sources[name].add(str(data['cid']).strip().lower())
    folder_match = _FOLDER_ID_RE.match(os.path.basename(dir_path))
    if folder_match:
        fid = folder_match.group(1).strip()
        if get_cid(fid) == fid.lower():
            cid_sources['folder'].add(fid.lower())
        else:
            id_sources['folder'].add(fid.upper())
    for part_path in [p['path'] for p in parts if p.get('path')]:
        try:
            fn_dvdid, fn_cid = get_id(part_path), get_cid(part_path)
        except Exception:
            fn_dvdid, fn_cid = '', ''
        if fn_dvdid:
            id_sources['filename'].add(fn_dvdid.upper())
        if fn_cid:
            cid_sources['filename'].add(fn_cid.lower())
    dvd_all = set().union(*id_sources.values())
    cid_all = set().union(*cid_sources.values())
    if len(dvd_all) > 1:
        add('id_mismatch', '影片番号在文件/侧车之间不一致', 'error', dir_path,
            {'type': 'dvdid', 'values': {k: sorted(v) for k, v in id_sources.items() if v}},
            '人工确认正确番号并统一文件名、movie.json、NFO')
    if len(cid_all) > 1:
        add('id_mismatch', 'CID 在文件/侧车之间不一致', 'error', dir_path,
            {'type': 'cid', 'values': {k: sorted(v) for k, v in cid_sources.items() if v}},
            '人工确认正确 CID 并统一侧车与文件名')

    # 未翻译文本
    title_text = str(metadata.get('title') or (nfo_fields or {}).get('title') or '')
    plot_text = str(metadata.get('plot') or (nfo_fields or {}).get('plot') or '')
    if title_text and _KANA_RE.search(title_text):
        add('untranslated_title', '标题仍包含日文假名，可能未翻译', 'warning', json_path,
            {'field': 'title', 'text': title_text[:120], 'language': 'ja'},
            '仅重译标题（运行重译动作）')
    if plot_text and _KANA_RE.search(plot_text):
        add('untranslated_plot', '简介仍包含日文假名，可能未翻译', 'warning', json_path,
            {'field': 'plot', 'text': plot_text[:120], 'language': 'ja'},
            '仅重译简介（运行重译动作）')
    actress = metadata.get('actress') or (nfo_fields or {}).get('actress') or []
    kana_actress = [a for a in actress if isinstance(a, str) and _KANA_RE.search(a)]
    if kana_actress:
        add('untranslated_actress', '演员名仍包含日文假名', 'warning', json_path,
            {'field': 'actress', 'names': kana_actress[:20]},
            '检查演员名翻译或锁定词典')

    # 演员头像节点
    if nfo_fields and nfo_fields.get('actress'):
        pics = nfo_fields.get('actress_pics') or {}
        for name in nfo_fields['actress']:
            url = (pics.get(name) or '').strip()
            if not url:
                add('actor_thumb_missing', f'演员 "{name}" 缺少头像链接', 'warning', nfo_path,
                    {'actor': name, 'field': 'thumb'},
                    '更新演员头像链接动作')
            else:
                parsed = urlsplit(url)
                if url.startswith(('http://', 'https://', '//')) or parsed.scheme in ('http', 'https'):
                    continue
                if not os.path.exists(url):
                    add('actor_thumb_invalid', f'演员 "{name}" 头像链接格式无效', 'warning', nfo_path,
                        {'actor': name, 'url': url[:160]},
                        '更新演员头像链接动作')

    # 封面/海报与剧照
    poster_path = normalize_path(item.get('poster_file') or os.path.join(dir_path, 'poster.jpg'))
    fanart_path = normalize_path(item.get('fanart_file') or os.path.join(dir_path, 'fanart.jpg'))
    for kind, path, missing_code, corrupt_code in [
        ('poster', poster_path, 'poster_missing', 'poster_corrupt'),
        ('fanart', fanart_path, 'fanart_missing', 'fanart_corrupt'),
    ]:
        known_paths.add(path_key(path))
        # 条目路径可能因命名模板不同而后缀不同，同时把同目录下实际图片计入已知文件
        if not os.path.exists(path) and os.path.isdir(dir_path):
            for name in os.listdir(dir_path):
                if name.lower().startswith(kind) and os.path.splitext(name)[1].lower() in _IMAGE_EXTS:
                    path = normalize_path(os.path.join(dir_path, name))
                    known_paths.add(path_key(path))
                    break
        check = _check_image(path, deep=(mode == 'deep'))
        if check['error'] == 'missing':
            add(missing_code, f'缺少{kind}图片', 'warning', path,
                {'expected': path}, '重新下载封面或重裁海报')
        elif check['error'] == 'unreadable':
            add('image_unreadable', f'{kind} 图片不可读', 'error', path,
                {'kind': kind, 'error_type': check.get('error_type')},
                '检查文件权限或重新下载')
        elif check['error'] == 'corrupt':
            add(corrupt_code, f'{kind} 图片损坏', 'error', path,
                {'kind': kind, 'error_type': check.get('error_type')},
                '重新下载封面或重裁海报')

    extra_dir = os.path.join(dir_path, 'extrafanart')
    preview_pics = metadata.get('preview_pics') or []
    if os.path.isdir(extra_dir):
        valid_count = 0
        try:
            names = sorted(os.listdir(extra_dir))
        except OSError as e:
            add('directory_unreadable', '剧照目录不可读', 'error', extra_dir,
                {'error_type': type(e).__name__}, '检查目录权限')
            names = []
        for name in names:
            path = normalize_path(os.path.join(extra_dir, name))
            known_paths.add(path_key(path))
            if os.path.splitext(name)[1].lower() not in _IMAGE_EXTS:
                continue
            check = _check_image(path, deep=(mode == 'deep'))
            if check['error'] == 'unreadable':
                add('image_unreadable', '剧照不可读', 'error', path,
                    {'kind': 'extrafanart', 'error_type': check.get('error_type')},
                    '检查权限或重新下载剧照')
            elif check['error'] == 'corrupt':
                add('extrafanart_corrupt', '剧照文件损坏', 'error', path,
                    {'kind': 'extrafanart', 'error_type': check.get('error_type')},
                    '删除损坏剧照并重新补图')
            elif check['error'] is None:
                valid_count += 1
        if preview_pics and valid_count == 0:
            add('extrafanart_missing', '缺少剧照', 'warning', extra_dir,
                {'preview_pics_count': len(preview_pics) if isinstance(preview_pics, list) else 1},
                '仅补缺失剧照动作')
    elif preview_pics:
        add('extrafanart_missing', '缺少剧照目录', 'warning', extra_dir,
            {'preview_pics_count': len(preview_pics) if isinstance(preview_pics, list) else 1},
            '仅补缺失剧照动作')

    # 命名偏差（仅当元数据有可靠编号/标题时）
    if metadata and (metadata.get('dvdid') or metadata.get('cid')):
        try:
            info = layout_paths(item, cfg, root)
            deviations = []
            if path_key(info['current_dir']) != path_key(info['expected_dir']):
                deviations.append({
                    'kind': 'directory',
                    'actual': info['current_dir'],
                    'expected': info['expected_dir'],
                })
            if active_part_paths and info['expected_video_names']:
                actual_names = [os.path.basename(p) for p in active_part_paths]
                if [n.lower() for n in actual_names] != [n.lower() for n in info['expected_video_names']]:
                    deviations.append({
                        'kind': 'video_names',
                        'actual': actual_names,
                        'expected': info['expected_video_names'],
                    })
            if deviations:
                add('naming_deviation', '目录或视频文件名与当前命名模板不一致', 'warning', dir_path,
                    {'deviations': deviations},
                    '仅重新命名动作（不调用模型）')
        except Exception:
            logger.debug('计算命名偏差失败: %s', dir_path, exc_info=True)

    # 条目目录内遗留临时文件
    try:
        for name in os.listdir(dir_path):
            if name.startswith(_TEMP_PREFIXES) or name.endswith('.part'):
                path = normalize_path(os.path.join(dir_path, name))
                known_paths.add(path_key(path))
                add('leftover_temp', '存在未清理的临时文件', 'warning', path,
                    {'name': name}, '确认没有未完成任务后清理临时文件')
    except OSError:
        pass


def _walk_orphans(root, cfg, issues, known_paths):
    ext_set = _video_extensions(cfg)
    ignored_re = _ignored_folder_regex(cfg)
    empty_dirs = []
    seen_dirs = set()

    def _on_error(error):
        path = getattr(error, 'filename', None) or root
        issues.append(make_issue(
            'directory_unreadable', '目录不可读，已跳过', 'error', path,
            evidence={'error_type': type(error).__name__},
            suggested_action='检查目录读取权限或挂载状态'))

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, onerror=_on_error):
        for name in list(dirnames):
            if ignored_re is not None and ignored_re.match(name):
                if name != '#整理完成':
                    dirnames.remove(name)
                continue
            if name.startswith('.javsp_'):
                dirnames.remove(name)
                continue
        abs_dir = normalize_path(dirpath)
        seen_dirs.add(path_key(abs_dir))
        for name in filenames:
            full = normalize_path(os.path.join(dirpath, name))
            key = path_key(full)
            if name.startswith(_TEMP_PREFIXES) or name.endswith('.part'):
                issues.append(make_issue(
                    'leftover_temp', '存在未清理的临时文件', 'warning', full,
                    evidence={'name': name},
                    suggested_action='确认没有未完成任务后清理临时文件'))
            ext = os.path.splitext(name)[1].lower()
            if ext in ext_set and key not in known_paths:
                issues.append(make_issue(
                    'orphan_file', '发现未纳入索引的孤立视频文件', 'warning', full,
                    evidence={'reason': 'unindexed_or_unrecognized'},
                    suggested_action='确认番号并整理，或移出媒体库'))
    # 空目录：自底向上检查（不把被忽略目录算作空目录）
    for dirpath in sorted(seen_dirs, reverse=True):
        abs_dir = normalize_path(dirpath)
        if path_key(abs_dir) == path_key(root):
            continue
        try:
            entries = os.listdir(abs_dir)
        except OSError:
            continue
        if not entries:
            issues.append(make_issue(
                'empty_dir', '存在空目录', 'info', abs_dir,
                evidence={'path': abs_dir},
                suggested_action='确认后删除空目录'))


def _dedupe_issues(issues):
    seen = set()
    unique = []
    for issue in issues:
        evidence = issue.get('evidence') or {}
        try:
            evidence_key = json.dumps(evidence, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:
            evidence_key = str(evidence)
        key = (issue.get('code'), path_key(issue['path']) if issue.get('path') else None,
               issue.get('item_id'), issue.get('severity'), evidence_key)
        if key in seen:
            continue
        seen.add(key)
        unique.append(issue)
    unique.sort(key=lambda i: (
        _SEVERITY_ORDER.get(i.get('severity'), 9), i.get('code') or '',
        i.get('path') or '', i.get('item_id') or ''))
    return unique


def check_library(root, db=None, cfg=None, mode='fast', sync=True, clock=None):
    """只读体检媒体库，返回 JSON 可序列化报告。"""
    cfg = _cfg_or_default(cfg)
    if mode not in ('fast', 'deep'):
        raise ValueError(f'未知体检模式: {mode}')
    now = int(clock() if clock is not None else time.time())
    abs_root = normalize_path(root) if root else ''
    issues = []
    index_summary = None
    if db is not None:
        if sync:
            index_summary = sync_library_index(db, root, cfg=cfg, clock=clock)
        else:
            index_summary = library_summary(db)
        if index_summary.get('available') is False:
            issues = list(index_summary.get('issues') or [])
            if not any(i.get('code') == 'library_unavailable' for i in issues):
                issues.append(make_issue(
                    'library_unavailable', '媒体库目录不存在或未挂载', 'error',
                    abs_root or None, evidence={'path_exists': bool(abs_root and os.path.exists(abs_root))},
                    suggested_action='确认磁盘/挂载可用后重新执行；已有索引不会被清空'))
            preserved = list_items(db, root=abs_root) if abs_root else []
            unique = _dedupe_issues(issues)
            return {
                'root': abs_root,
                'mode': mode,
                'checked_at': now,
                'read_only': True,
                'available': False,
                'summary': {
                    'items': len(preserved),
                    'issues': len(unique),
                    'errors': sum(1 for i in unique if i.get('severity') == 'error'),
                    'warnings': sum(1 for i in unique if i.get('severity') == 'warning'),
                    'infos': sum(1 for i in unique if i.get('severity') == 'info'),
                    'by_code': _count_codes(unique),
                    'index_preserved': True,
                    'library': index_summary,
                },
                'issues': unique,
            }
        items = list_items(db, root=abs_root)
        issues.extend(index_summary.get('issues') or [])
    else:
        scan = scan_library(abs_root, cfg=cfg)
        if not scan['available']:
            unique = _dedupe_issues(scan['issues'])
            return {
                'root': abs_root,
                'mode': mode,
                'checked_at': now,
                'read_only': True,
                'available': False,
                'summary': {
                    'items': 0, 'issues': len(unique),
                    'errors': sum(1 for i in unique if i.get('severity') == 'error'),
                    'warnings': sum(1 for i in unique if i.get('severity') == 'warning'),
                    'infos': sum(1 for i in unique if i.get('severity') == 'info'),
                    'by_code': _count_codes(unique),
                },
                'issues': unique,
            }
        items = scan['items']
        issues.extend(scan['issues'])

    known_paths = set()
    for item in items:
        try:
            _check_item(item, cfg, abs_root, mode, issues, known_paths)
        except Exception as e:
            logger.warning('检查条目失败，已跳过该条目并继续: %s', e)
            issues.append(make_issue(
                'item_check_failed', '检查条目时发生异常', 'error',
                item.get('dir_path'), item.get('item_id'), item.get('work_id'),
                {'error_type': type(e).__name__},
                '保留现场并查看日志'))
    try:
        _walk_orphans(abs_root, cfg, issues, known_paths)
    except Exception as e:
        logger.warning('扫描孤立文件失败: %s', e)
        issues.append(make_issue(
            'walk_failed', '扫描媒体库目录失败', 'error', abs_root,
            evidence={'error_type': type(e).__name__},
            suggested_action='检查挂载与权限'))
    unique = _dedupe_issues(issues)
    summary = {
        'items': len(items),
        'issues': len(unique),
        'errors': sum(1 for i in unique if i.get('severity') == 'error'),
        'warnings': sum(1 for i in unique if i.get('severity') == 'warning'),
        'infos': sum(1 for i in unique if i.get('severity') == 'info'),
        'by_code': _count_codes(unique),
    }
    if index_summary is not None:
        summary['library'] = {k: v for k, v in index_summary.items()
                              if k not in ('items', 'issues')}
    return {
        'root': abs_root,
        'mode': mode,
        'checked_at': now,
        'read_only': True,
        'available': True,
        'summary': summary,
        'issues': unique,
    }


def _count_codes(issues):
    counts = {}
    for issue in issues:
        code = issue.get('code') or 'unknown'
        counts[code] = counts.get(code, 0) + 1
    return counts


run_health = check_library
