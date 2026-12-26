"""预览计划执行器（B05）：按计划暂存、提交意图、逐项发布、记录与恢复核对。"""
from __future__ import annotations

import copy
import hashlib
import logging
import os
import time
from pathlib import Path

from PIL import Image

from javsp.core import plan as plan_mod
from javsp.core.transaction import (
    CommitJournal,
    InsufficientSpaceError,
    JournalError,
    SimulatedInterruption,
    check_free_space,
    file_change_record,
    publish_staged_file,
    rename_path_no_overwrite,
)
from javsp.image import valid_pic
from javsp.library import repair as repair_mod
from javsp.library.fileid import (
    fingerprint_file,
    normalize_path,
    path_key,
    sha256_file,
)
from javsp.library.index import list_items
from javsp.library.repair import (
    ACTION_RECROP_POSTER,
    ACTION_REDOWNLOAD_COVER,
    ACTION_RENAME,
    ACTION_RETRANSLATE,
    ActionPreconditionError,
    MaintenanceError,
    RecoveryConflictError,
    _apply_crop_and_labels,
    _build_new_json_for_retranslate,
    _build_new_nfo_for_retranslate,
    _call_translate,
    _change_final_matches,
    _cfg_or_default,
    _json_text,
    _now,
    _read_json_sidecar,
    create_plan,
)
from javsp.storage import jobs as jobs_mod

logger = logging.getLogger('javsp.library.executor')



def _seq(op_index, sub=0):
    return int(op_index) * 10 + int(sub)


def _sha256_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _read_text_file(path):
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, 'rt', encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        return None



def _verify_action_inputs(action, db, skip_path_keys=None):
    skip_path_keys = skip_path_keys or set()
    for check in action.get('input_checks') or []:
        path = check.get('path')
        if check.get('kind') == 'dir':
            exists = os.path.isdir(path)
            if bool(check.get('exists')) != exists:
                raise ActionPreconditionError(
                    f'目录状态已变化，拒绝执行动作: {path} (期望存在={check.get("exists")}, 实际={exists})')
            continue
        if path and path_key(path) in skip_path_keys:
            continue
        defer = check.get('defer_to_action')
        if defer:
            prev = jobs_mod.get_action(db, defer)
            if not prev or prev.get('status') not in jobs_mod.COMMITTED_ACTION_STATUSES:
                raise ActionPreconditionError(f'前置动作未完成，拒绝执行: {defer}')
            after = prev.get('after') or {}
            content_map = after.get('content') or {}
            expected = content_map.get(normalize_path(path))
            if expected is None:
                for key, value in content_map.items():
                    if path_key(key) == path_key(path):
                        expected = value
                        break
            if expected is None:
                raise ActionPreconditionError(f'缺少前置动作的输出记录: {path}')
            exists = os.path.exists(path)
            if bool(expected.get('exists')) != exists:
                raise ActionPreconditionError(
                    f'前置动作输出之后目标状态已变化，拒绝执行: {path}')
            if exists and expected.get('sha256'):
                try:
                    actual_sha = sha256_file(path)
                except OSError as e:
                    raise ActionPreconditionError(f'无法读取前置动作输出: {path}') from e
                if actual_sha != expected['sha256']:
                    raise ActionPreconditionError(
                        f'前置动作输出被外部修改，拒绝执行: {path}')
            continue
        exists = os.path.exists(path)
        if 'exists' in check and bool(check.get('exists')) != exists:
            raise ActionPreconditionError(
                f'文件状态已变化，拒绝执行动作: {path} (期望存在={check.get("exists")}, 实际={exists})')
        if exists and os.path.isfile(path):
            if check.get('sha256'):
                try:
                    actual_sha = sha256_file(path)
                except OSError as e:
                    raise ActionPreconditionError(f'无法读取文件: {path}') from e
                if actual_sha != check['sha256']:
                    raise ActionPreconditionError(
                        f'文件内容已变化，拒绝执行动作: {path}')
            elif check.get('size') is not None:
                try:
                    if os.path.getsize(path) != int(check['size']):
                        raise ActionPreconditionError(f'文件大小已变化，拒绝执行动作: {path}')
                except OSError as e:
                    raise ActionPreconditionError(f'无法读取文件: {path}') from e


def _load_checkpoint(db, action_id):
    row = jobs_mod.get_action(db, action_id)
    if not row:
        return {}
    return row.get('checkpoint') or {}


def _persist_translation_checkpoint(db, action, job_id, run_id, field, source, translated,
                                    quality_flag=None, quality_issues=None, existing_action=None):
    checkpoint = {
        'field': field,
        'source': source,
        'translated_value': translated,
        'quality_flag': quality_flag,
        'quality_issues': quality_issues or [],
    }
    attempt = max(1, int(existing_action.get('attempt') or 1)) if existing_action else 1
    jobs_mod.upsert_action(
        db, action['action_id'], job_id=job_id, run_id=run_id,
        item_id=action.get('item_id'), work_id=action.get('work_id'),
        action_type=action.get('type') or ACTION_RETRANSLATE,
        idempotency_key=None, status='running', attempt=attempt,
        checkpoint=checkpoint)


def _execute_action(action, plan, db, cfg, journal, root, job_id, run_id, runtime):
    action_id = action['action_id']
    plan_id = plan['plan_id']
    item_id = action.get('item_id')
    work_id = action.get('work_id')
    existing_action = jobs_mod.get_action(db, action_id)
    if existing_action and existing_action.get('status') in jobs_mod.COMMITTED_ACTION_STATUSES:
        return {'status': 'skipped', 'action_id': action_id, 'already_committed': True}
    existing_rows_list = jobs_mod.list_file_changes(db, action_id=action_id)
    skip_path_keys = set()
    for row in existing_rows_list:
        if row.get('status') in ('published', 'committed') or \
                (row.get('status') == 'intent' and _change_final_matches(row)):
            for key in ('path', 'target_path'):
                if row.get(key):
                    skip_path_keys.add(path_key(row[key]))
    _verify_action_inputs(action, db, skip_path_keys=skip_path_keys)

    min_free_bytes = 0
    maintenance = getattr(cfg, 'maintenance', None)
    if maintenance is not None:
        min_free_bytes = int(getattr(maintenance, 'min_free_mib', 0) or 0) * 1024 * 1024
    check_free_space([root, journal.state_dir], 0, min_free_bytes)

    downloader = runtime.get('downloader') or repair_mod.download_image
    translator_fn = runtime.get('translator_fn')
    existing_rows = {c['seq']: c for c in existing_rows_list}
    changes = []
    pending = []
    content_map = {}
    op_results = []
    field_updates = copy.deepcopy(action.get('field_updates') or {})
    action_extra_result = {}

    def _already_done(seq, target_path):
        row = existing_rows.get(seq)
        if row and row.get('status') in ('published', 'committed'):
            if not _change_final_matches(row):
                raise RecoveryConflictError(
                    f'已发布目标被外部替换，需人工核对: {row.get("target_path") or row.get("path")}')
            return row
        if row and row.get('status') == 'intent':
            expected = row.get('expected') or {}
            if expected.get('sha256') and os.path.isfile(target_path) and \
                    sha256_file(target_path) == expected.get('sha256'):
                return row
        return None

    def _add_staged_write(seq, target_path, content_bytes, *, before=None, change_type=None,
                          staged_override=None, expected_exists=True):
        target_path = normalize_path(target_path)
        before = before if before is not None else fingerprint_file(target_path)
        sha = hashlib.sha256(content_bytes).hexdigest()
        size = len(content_bytes)
        if before.get('exists') and before.get('sha256') == sha and \
                staged_override is None and expected_exists:
            content_map[target_path] = {'exists': True, 'sha256': sha, 'size': size}
            return None
        backup = journal.create_backup(target_path, plan_id, action_id, seq) if before.get('exists') else None
        if staged_override is not None:
            stage_path = staged_override
            stage_sha = sha256_file(stage_path)
            stage_size = os.path.getsize(stage_path)
            stage = {'path': stage_path, 'sha256': stage_sha, 'size': stage_size}
            sha, size = stage_sha, stage_size
        else:
            stage = journal.stage_bytes(plan_id, action_id, seq, os.path.basename(target_path),
                                        content_bytes)
        change_type = change_type or ('update' if before.get('exists') else 'create')
        change = file_change_record(
            action_id, seq, path=target_path, target_path=target_path, change_type=change_type,
            before=before, expected={'exists': True, 'sha256': sha, 'size': size},
            backup=backup, stage=stage)
        changes.append(change)
        pending.append({
            'change': change, 'kind': 'staged', 'target': target_path,
            'staged_path': stage['path'], 'overwrite': bool(before.get('exists')),
        })
        return change

    for op_index, op in enumerate(action.get('operations') or []):
        op_type = op.get('op')
        if op_type == 'write_text':
            seq = _seq(op_index, 0)
            target = normalize_path(op['path'])
            content = op.get('content')
            if content is None:
                content = ''
            content_bytes = content.encode('utf-8') if isinstance(content, str) else bytes(content)
            done = _already_done(seq, target)
            if done is not None:
                current = fingerprint_file(target)
                if current.get('exists'):
                    content_map[target] = {'exists': True, 'sha256': current.get('sha256'),
                                           'size': current.get('size')}
                op_results.append({'op': 'write_text', 'path': target, 'status': 'already_published'})
                continue
            _add_staged_write(seq, target, content_bytes)
            op_results.append({'op': 'write_text', 'path': target, 'status': 'staged'})

        elif op_type == 'download_image':
            seq = _seq(op_index, 0)
            target = normalize_path(op['target_path'])
            done = _already_done(seq, target)
            if done is not None:
                current = fingerprint_file(target)
                if current.get('exists'):
                    content_map[target] = {'exists': True, 'sha256': current.get('sha256'),
                                           'size': current.get('size')}
                op_results.append({'op': 'download_image', 'path': target, 'status': 'already_published'})
                continue
            ext = os.path.splitext(target)[1] or '.jpg'
            stage_dir = journal.action_stage_dir(plan_id, action_id)
            stage_path = str(stage_dir / f'{seq:02d}_download{ext}')
            try:
                downloader(op['url'], stage_path)
                if not os.path.isfile(stage_path) or not valid_pic(stage_path):
                    raise MaintenanceError(f'下载的图片无效: {op.get("url")}')
                content_bytes = Path(stage_path).read_bytes()
                before = fingerprint_file(target)
                change = _add_staged_write(
                    seq, target, content_bytes, before=before,
                    change_type='update' if before.get('exists') else 'create',
                    staged_override=stage_path)
                if change is None:
                    # 内容相同，视为已满足
                    content_map[target] = {'exists': True, 'sha256': hashlib.sha256(content_bytes).hexdigest(),
                                           'size': len(content_bytes)}
                    try:
                        os.remove(stage_path)
                    except OSError:
                        pass
                op_results.append({'op': 'download_image', 'url': op.get('url'),
                                   'path': target, 'status': 'staged' if change else 'already_satisfied'})
            except Exception:
                try:
                    if os.path.exists(stage_path):
                        os.remove(stage_path)
                except OSError:
                    pass
                raise

        elif op_type == 'retranslate':
            field = op['field']
            source = op['source']
            nfo_path = normalize_path(op['nfo_path'])
            json_path = normalize_path(op['json_path'])
            seq_nfo = _seq(op_index, 0)
            seq_json = _seq(op_index, 1)
            checkpoint = _load_checkpoint(db, action_id)
            translated = None
            quality_flag = None
            quality_issues = []
            if checkpoint.get('field') == field and checkpoint.get('source') == source and \
                    isinstance(checkpoint.get('translated_value'), str) and \
                    checkpoint.get('translated_value').strip():
                translated = checkpoint['translated_value']
                quality_flag = checkpoint.get('quality_flag')
                quality_issues = checkpoint.get('quality_issues') or []
            if translated is None:
                disk_metadata, _ = _read_json_sidecar(json_path)
                if not isinstance(disk_metadata, dict):
                    disk_metadata = action.get('metadata') or {}
                result = _call_translate(field, source, disk_metadata, cfg, translator_fn)
                if not isinstance(result, dict):
                    result = {'error': 'invalid_translation_result'}
                translated_raw = result.get('trans')
                if result.get('error') or not isinstance(translated_raw, str) or \
                        not translated_raw.strip():
                    raise MaintenanceError(f'翻译失败或结果为空: {result.get("error") or "empty_output"}')
                translated = translated_raw.strip()
                quality_flag = result.get('quality_flag')
                quality_issues = result.get('quality_issues') or []
                _persist_translation_checkpoint(
                    db, action, job_id, run_id, field, source, translated,
                    quality_flag, quality_issues, existing_action)
            if quality_flag == 'needs_review':
                # 异常译文不静默替换现有/人工值：保留原文件，记录复核原因供后续处理
                action_extra_result = {
                    'field': field, 'translated': translated, 'preserved_existing': True,
                    'quality_flag': quality_flag, 'quality_issues': quality_issues,
                }
                op_results.append({
                    'op': 'retranslate', 'field': field, 'status': 'needs_review',
                    'quality_flag': quality_flag, 'quality_issues': quality_issues,
                })
                try:
                    jobs_mod.append_event(
                        db.connection(), run_id, 'translate', 'translation_quality_review',
                        quality_flag, job_id=job_id, item_id=action.get('item_id'),
                        payload={'action_id': action_id, 'field': field,
                                 'quality_issues': quality_issues})
                except Exception:
                    pass
                continue
            current_json_text = _read_text_file(json_path)
            disk_metadata, _ = _read_json_sidecar(json_path)
            current_metadata = disk_metadata if isinstance(disk_metadata, dict) else {}
            new_json_text, new_metadata = _build_new_json_for_retranslate(
                current_json_text, current_metadata, field, translated, source, cfg, root)
            current_nfo_text = _read_text_file(nfo_path) or ''
            new_nfo_text, _ = _build_new_nfo_for_retranslate(
                current_nfo_text, field, translated, source, new_metadata, cfg, root)
            nfo_done = _already_done(seq_nfo, nfo_path)
            json_done = _already_done(seq_json, json_path)
            if nfo_done is None:
                _add_staged_write(seq_nfo, nfo_path, new_nfo_text.encode('utf-8'),
                                  change_type='update' if os.path.exists(nfo_path) else 'create')
            else:
                cur = fingerprint_file(nfo_path)
                content_map[nfo_path] = {'exists': cur.get('exists'),
                                         'sha256': cur.get('sha256'), 'size': cur.get('size')}
            if json_done is None:
                _add_staged_write(seq_json, json_path, new_json_text.encode('utf-8'),
                                  change_type='update' if os.path.exists(json_path) else 'create')
            else:
                cur = fingerprint_file(json_path)
                content_map[json_path] = {'exists': cur.get('exists'),
                                          'sha256': cur.get('sha256'), 'size': cur.get('size')}
            # 如果目标内容已经与期望一致（例如中断后文件已发布但未记账），更新 content_map
            for pth, expected_text in ((nfo_path, new_nfo_text), (json_path, new_json_text)):
                if os.path.isfile(pth) and pth not in content_map:
                    cur = fingerprint_file(pth)
                    if cur.get('sha256') == _sha256_text(expected_text):
                        content_map[pth] = {'exists': True, 'sha256': cur.get('sha256'),
                                            'size': cur.get('size')}
            target_meta = action.setdefault('metadata', {})
            field_updates[field] = translated
            action_extra_result = {
                'field': field, 'translated': translated,
                'quality_flag': quality_flag, 'quality_issues': quality_issues,
            }
            op_results.append({'op': 'retranslate', 'field': field, 'status': 'staged'})

        elif op_type == 'recrop_poster':
            seq = _seq(op_index, 0)
            fanart_path = normalize_path(op['fanart_path'])
            poster_path = normalize_path(op['poster_path'])
            done = _already_done(seq, poster_path)
            if done is not None:
                cur = fingerprint_file(poster_path)
                if cur.get('exists'):
                    content_map[poster_path] = {'exists': True, 'sha256': cur.get('sha256'),
                                                'size': cur.get('size')}
                op_results.append({'op': 'recrop_poster', 'path': poster_path,
                                   'status': 'already_published'})
                continue
            if not os.path.isfile(fanart_path) or not valid_pic(fanart_path):
                raise MaintenanceError(f'本地封面原图缺失或损坏，无法重裁: {fanart_path}')
            cropped = _apply_crop_and_labels(fanart_path, op.get('metadata') or {}, cfg)
            import io
            buf = io.BytesIO()
            ext = os.path.splitext(poster_path)[1].lower()
            if ext == '.png':
                cropped.save(buf, format='PNG')
            else:
                cropped.save(buf, format='JPEG', quality=95)
            content_bytes = buf.getvalue()
            _add_staged_write(seq, poster_path, content_bytes)
            op_results.append({'op': 'recrop_poster', 'path': poster_path, 'status': 'staged'})

        elif op_type == 'redownload_cover':
            seq_fan = _seq(op_index, 0)
            seq_post = _seq(op_index, 1)
            fanart_path = normalize_path(op['fanart_path'])
            poster_path = normalize_path(op['poster_path'])
            fan_done = _already_done(seq_fan, fanart_path)
            post_done = _already_done(seq_post, poster_path)
            if fan_done is not None and post_done is not None:
                for pth in (fanart_path, poster_path):
                    cur = fingerprint_file(pth)
                    if cur.get('exists'):
                        content_map[pth] = {'exists': True, 'sha256': cur.get('sha256'),
                                            'size': cur.get('size')}
                op_results.append({'op': 'redownload_cover', 'status': 'already_published'})
                continue
            stage_dir = journal.action_stage_dir(plan_id, action_id)
            fan_stage_path = None
            downloaded_bytes = None
            if fan_done is None:
                last_error = None
                for idx, url in enumerate(op.get('urls') or []):
                    ext = os.path.splitext(url.split('?')[0])[1].lower()
                    if ext not in _IMAGE_EXTS:
                        ext = os.path.splitext(fanart_path)[1] or '.jpg'
                    candidate = str(stage_dir / f'{seq_fan:02d}_cover_{idx}{ext}')
                    try:
                        downloader(url, candidate)
                        if not os.path.isfile(candidate) or not valid_pic(candidate):
                            raise MaintenanceError(f'下载的封面无效: {url}')
                        fan_stage_path = candidate
                        downloaded_bytes = Path(candidate).read_bytes()
                        break
                    except Exception as e:
                        last_error = e
                        try:
                            if os.path.exists(candidate):
                                os.remove(candidate)
                        except OSError:
                            pass
                if downloaded_bytes is None:
                    raise MaintenanceError(f'封面下载均失败: {last_error}')
            else:
                # 封面已在上次发布，使用现有 fanart 生成 poster
                fan_stage_path = fanart_path
            if fan_done is None and downloaded_bytes is not None:
                _add_staged_write(seq_fan, fanart_path, downloaded_bytes,
                                  staged_override=fan_stage_path)
            else:
                cur = fingerprint_file(fanart_path)
                content_map[fanart_path] = {'exists': cur.get('exists'),
                                            'sha256': cur.get('sha256'), 'size': cur.get('size')}
            if post_done is None:
                cropped = _apply_crop_and_labels(fan_stage_path, op.get('metadata') or {}, cfg)
                import io
                buf = io.BytesIO()
                ext = os.path.splitext(poster_path)[1].lower()
                if ext == '.png':
                    cropped.save(buf, format='PNG')
                else:
                    cropped.save(buf, format='JPEG', quality=95)
                _add_staged_write(seq_post, poster_path, buf.getvalue())
            else:
                cur = fingerprint_file(poster_path)
                content_map[poster_path] = {'exists': cur.get('exists'),
                                            'sha256': cur.get('sha256'), 'size': cur.get('size')}
            op_results.append({'op': 'redownload_cover', 'status': 'staged'})

        elif op_type == 'rename_dir':
            seq = _seq(op_index, 0)
            src = normalize_path(op['src'])
            dst = normalize_path(op['dst'])
            done = _already_done(seq, dst)
            if done is not None:
                for entry in op.get('files') or []:
                    dst_f = normalize_path(entry['dst'])
                    if os.path.isfile(dst_f):
                        cur = fingerprint_file(dst_f)
                        content_map[dst_f] = {'exists': True, 'sha256': cur.get('sha256'),
                                              'size': cur.get('size')}
                op_results.append({'op': 'rename_dir', 'src': src, 'dst': dst,
                                   'status': 'already_published'})
                continue
            if not os.path.isdir(src):
                raise ActionPreconditionError(f'待重命名目录不存在: {src}')
            if os.path.exists(dst):
                raise FileExistsError(f'目标文件夹已存在，无法改名: {dst}')
            produced_by_prior = {}
            for prior in pending:
                if prior.get('kind') == 'rename_file' and prior.get('dst'):
                    produced_by_prior[path_key(prior['dst'])] = prior
            mapping = []
            for entry in op.get('files') or []:
                src_f = normalize_path(entry['src'])
                dst_f = normalize_path(entry['dst'])
                check_path = src_f
                if not os.path.isfile(check_path):
                    prior = produced_by_prior.get(path_key(src_f))
                    if prior is not None:
                        candidate = prior.get('actual_src') or prior.get('src')
                        if candidate and os.path.isfile(candidate):
                            check_path = candidate
                if not os.path.isfile(check_path):
                    raise ActionPreconditionError(f'待重命名文件不存在: {src_f}')
                fp = fingerprint_file(check_path)
                if entry.get('check_content', True):
                    if entry.get('sha256') and fp.get('sha256') and fp.get('sha256') != entry['sha256']:
                        raise ActionPreconditionError(f'源文件在计划后已变化: {src_f}')
                    if entry.get('size') is not None and fp.get('size') != entry.get('size'):
                        raise ActionPreconditionError(f'源文件大小在计划后已变化: {src_f}')
                mapping.append({
                    'src': src_f, 'dst': dst_f,
                    'sha256': fp.get('sha256') or entry.get('sha256'),
                    'size': fp.get('size') if fp.get('size') is not None else entry.get('size'),
                    'file_key': fp.get('file_key'),
                })
            expected = {
                'exists': True, 'path': dst,
                'files': [{'src': m['src'], 'dst': m['dst'], 'sha256': m['sha256'],
                           'size': m['size']} for m in mapping],
            }
            before = {'exists': True, 'path': src, 'files': [
                {'src': m['src'], 'dst': m['dst'], 'sha256': m['sha256'],
                 'size': m['size'], 'file_key': m['file_key']} for m in mapping]}
            change = file_change_record(
                action_id, seq, path=src, target_path=dst, change_type='rename_dir',
                before=before, expected=expected)
            changes.append(change)
            pending.append({'change': change, 'kind': 'rename_dir', 'src': src, 'dst': dst,
                            'mapping': mapping, 'target': dst})
            op_results.append({'op': 'rename_dir', 'src': src, 'dst': dst, 'status': 'staged'})

        elif op_type == 'rename_file':
            seq = _seq(op_index, 0)
            src = normalize_path(op['src'])
            dst = normalize_path(op['dst'])
            done = _already_done(seq, dst)
            if done is not None:
                cur = fingerprint_file(dst)
                if cur.get('exists'):
                    content_map[dst] = {'exists': True, 'sha256': cur.get('sha256'),
                                        'size': cur.get('size')}
                op_results.append({'op': 'rename_file', 'src': src, 'dst': dst,
                                   'status': 'already_published'})
                continue
            actual_src = src
            if not os.path.exists(actual_src):
                # 目录重命名之后的文件改名：当前仍位于原目录路径
                dir_ops = [x for x in action.get('operations') or [] if x.get('op') == 'rename_dir']
                if dir_ops:
                    dir_dst = normalize_path(dir_ops[0]['dst'])
                    dir_src = normalize_path(dir_ops[0]['src'])
                    if path_key(src).startswith(path_key(dir_dst) + os.sep):
                        rel = os.path.relpath(src, dir_dst)
                        candidate = normalize_path(os.path.join(dir_src, rel))
                        if os.path.exists(candidate):
                            actual_src = candidate
            if not os.path.exists(actual_src):
                raise ActionPreconditionError(f'待重命名文件不存在: {src}')
            if os.path.exists(dst):
                raise FileExistsError(f'目标文件已存在，拒绝覆盖: {dst}')
            fp = fingerprint_file(actual_src)
            expected = {'exists': True, 'sha256': fp.get('sha256'), 'size': fp.get('size')}
            change = file_change_record(
                action_id, seq, path=src, target_path=dst, change_type='rename_file',
                before={**fp, 'path': actual_src}, expected=expected)
            changes.append(change)
            pending.append({'change': change, 'kind': 'rename_file', 'src': src, 'dst': dst,
                            'actual_src': actual_src, 'target': dst})
            op_results.append({'op': 'rename_file', 'src': src, 'dst': dst, 'status': 'staged'})

        elif op_type == 'restore_backup':
            seq = _seq(op_index, 0)
            target = normalize_path(op['target_path'])
            backup_path = normalize_path(op['backup_path'])
            done = _already_done(seq, target)
            if done is not None:
                cur = fingerprint_file(target)
                if cur.get('exists'):
                    content_map[target] = {'exists': True, 'sha256': cur.get('sha256'),
                                           'size': cur.get('size')}
                op_results.append({'op': 'restore_backup', 'path': target,
                                   'status': 'already_published'})
                continue
            if not os.path.isfile(backup_path):
                raise MaintenanceError(f'备份文件不存在，无法恢复: {backup_path}')
            expires_at = op.get('backup_expires_at')
            if expires_at is not None and journal.now() >= int(expires_at):
                raise MaintenanceError(f'备份已过期，明确不可撤销: {backup_path}')
            backup_bytes = Path(backup_path).read_bytes()
            backup_sha = hashlib.sha256(backup_bytes).hexdigest()
            expected_sha = op.get('backup_sha256')
            if expected_sha and backup_sha != expected_sha:
                raise MaintenanceError(f'备份文件内容校验失败: {backup_path}')
            before = fingerprint_file(target)
            backup = journal.create_backup(target, plan_id, action_id, seq) if before.get('exists') else None
            stage_dir = journal.action_stage_dir(plan_id, action_id)
            stage_path = str(stage_dir / f'{seq:02d}_restore_{os.path.basename(target)}')
            Path(stage_path).write_bytes(backup_bytes)
            stage = {'path': stage_path, 'sha256': backup_sha, 'size': len(backup_bytes)}
            change = file_change_record(
                action_id, seq, path=target, target_path=target, change_type='update',
                before=before, expected={'exists': True, 'sha256': backup_sha,
                                         'size': len(backup_bytes)},
                backup=backup, stage=stage)
            changes.append(change)
            pending.append({
                'change': change, 'kind': 'staged', 'target': target,
                'staged_path': stage_path, 'overwrite': bool(before.get('exists')),
            })
            op_results.append({'op': 'restore_backup', 'path': target,
                               'backup_path': backup_path, 'status': 'staged'})

        elif op_type == 'delete_file':
            seq = _seq(op_index, 0)
            target = normalize_path(op['target_path'])
            done = _already_done(seq, target)
            if done is not None:
                content_map[target] = {'exists': False, 'sha256': None, 'size': None}
                op_results.append({'op': 'delete_file', 'path': target,
                                   'status': 'already_published'})
                continue
            if not os.path.isfile(target):
                raise ActionPreconditionError(f'待删除文件不存在: {target}')
            before = fingerprint_file(target)
            expected_sha = op.get('expected_sha256')
            if expected_sha and before.get('sha256') and before.get('sha256') != expected_sha:
                raise RecoveryConflictError(f'目标文件已被外部替换，拒绝删除: {target}')
            backup = journal.create_backup(target, plan_id, action_id, seq)
            change = file_change_record(
                action_id, seq, path=target, target_path=target, change_type='delete',
                before=before, expected={'exists': False}, backup=backup)
            changes.append(change)
            pending.append({'change': change, 'kind': 'delete', 'target': target,
                            'expected_before': before})
            op_results.append({'op': 'delete_file', 'path': target, 'status': 'staged'})

        else:
            raise MaintenanceError(f'未知修复操作类型: {op_type}')

    # 如果所有操作均已完成/内容一致，无需再次发布
    if not pending:
        after = {
            'content': content_map,
            'paths': [],
            'values': dict(field_updates),
            'operations': op_results,
        }
        result = {'ops': op_results, **action_extra_result}
        existing_change_ids = [row['change_id'] for row in existing_rows.values()]
        journal.record_action_committed(
            action_id, run_id, job_id=job_id, item_id=item_id, after=after,
            result=result, changes=existing_change_ids or None, field_updates=field_updates)
        _update_index_after_action(db, action)
        journal.cleanup_staging(plan_id, action_id)
        return {'status': 'committed', 'action_id': action_id, 'no_changes': True,
                'result': result}

    # 发布前最终检查磁盘空间（暂存已占用状态目录空间）
    required_bytes = 0
    target_paths = [root, journal.state_dir]
    for spec in pending:
        target = spec.get('target')
        if target:
            target_paths.append(target)
        expected = spec['change'].get('expected') or {}
        required_bytes += int(expected.get('size') or 0)
        if expected.get('backup_size'):
            required_bytes += int(expected['backup_size'])
    check_free_space(target_paths, required_bytes, min_free_bytes)

    intent_action = copy.deepcopy(action)
    intent_action['before'] = {
        'changes': len(changes),
        'paths': [spec['change'].get('target_path') or spec['change'].get('path')
                  for spec in pending],
    }
    journal.record_intent(intent_action, job_id, run_id, [spec['change'] for spec in pending])

    published_after = {}
    for publish_index, spec in enumerate(pending, start=1):
        kind = spec['kind']
        target = spec.get('target')
        if kind == 'staged':
            after = publish_staged_file(spec['staged_path'], target, overwrite=spec['overwrite'])
            expected = spec['change'].get('expected') or {}
            if expected.get('sha256') and after.get('sha256') != expected['sha256']:
                raise MaintenanceError(f'发布内容校验失败: {target}')
        elif kind == 'rename_dir':
            rename_path_no_overwrite(spec['src'], spec['dst'])
            after_files = []
            for entry in spec['mapping']:
                dst_f = entry['dst']
                if not os.path.isfile(dst_f):
                    raise MaintenanceError(f'目录重命名后缺少文件: {dst_f}')
                fp = fingerprint_file(dst_f)
                if entry.get('sha256') and fp.get('sha256') and fp.get('sha256') != entry['sha256']:
                    raise MaintenanceError(f'目录重命名后内容校验失败: {dst_f}')
                after_files.append({
                    'src': entry['src'], 'dst': dst_f, 'sha256': fp.get('sha256'),
                    'size': fp.get('size'),
                })
                content_map[dst_f] = {'exists': True, 'sha256': fp.get('sha256'),
                                      'size': fp.get('size')}
            after = {'exists': True, 'path': spec['dst'], 'files': after_files}
        elif kind == 'rename_file':
            rename_path_no_overwrite(spec['src'], spec['dst'])
            after = fingerprint_file(spec['dst'])
            expected = spec['change'].get('expected') or {}
            if expected.get('sha256') and after.get('sha256') != expected['sha256']:
                raise MaintenanceError(f'文件重命名后内容校验失败: {spec["dst"]}')
            content_map[spec['dst']] = {'exists': True, 'sha256': after.get('sha256'),
                                        'size': after.get('size')}
        elif kind == 'delete':
            from javsp.core.transaction import remove_file_verified
            before_fp = spec.get('expected_before') or {}
            remove_file_verified(target, before_fp)
            after = {'exists': False, 'sha256': None, 'size': None}
            content_map[target] = {'exists': False, 'sha256': None, 'size': None}
        else:
            raise MaintenanceError(f'未知发布类型: {kind}')
        journal.record_file_published(
            action_id, spec['change']['change_id'], run_id, job_id=job_id, item_id=item_id,
            after=after, index=publish_index, path=target)
        published_after[spec['change']['change_id']] = after
        if kind == 'staged':
            expected = spec['change'].get('expected') or {}
            content_map[target] = {'exists': True, 'sha256': expected.get('sha256') or after.get('sha256'),
                                   'size': expected.get('size') or after.get('size')}

    # 发布完成后再确认一次所有 target 内容，然后提交动作
    all_rows = jobs_mod.list_file_changes(db, action_id=action_id)
    all_change_ids = [row['change_id'] for row in all_rows]
    after_summary = {
        'content': content_map,
        'paths': [{'path': k, 'sha256': v.get('sha256'), 'size': v.get('size')}
                  for k, v in content_map.items()],
        'values': dict(field_updates),
        'operations': op_results,
    }
    result = {'ops': op_results, **action_extra_result}
    journal.record_action_committed(
        action_id, run_id, job_id=job_id, item_id=item_id, after=after_summary,
        result=result, changes=all_change_ids, field_updates=field_updates)
    _update_index_after_action(db, action)
    journal.cleanup_staging(plan_id, action_id)
    return {'status': 'committed', 'action_id': action_id, 'result': result}


def _update_index_after_action(db, action):
    ops = action.get('operations') or []
    has_rename = any(op.get('op') in ('rename_dir', 'rename_file') for op in ops)
    if action.get('type') != ACTION_RENAME and not has_rename:
        return
    item_id = action.get('item_id')
    if not item_id:
        return
    try:
        item = None
        for candidate in list_items(db):
            if candidate.get('item_id') == item_id:
                item = candidate
                break
        if item is None:
            return
        from javsp.library.index import update_item_paths
        old_dir = normalize_path(item.get('dir_path'))
        new_dir = old_dir
        file_map = {}
        for op in action.get('operations') or []:
            if op.get('op') == 'rename_dir':
                new_dir = normalize_path(op['dst'])
                for f in op.get('files') or []:
                    file_map[normalize_path(f['src'])] = normalize_path(f['dst'])
            elif op.get('op') == 'rename_file':
                file_map[normalize_path(op['src'])] = normalize_path(op['dst'])

        def _map_path(path):
            if not path:
                return None
            p = normalize_path(path)
            old_key = path_key(old_dir)
            if path_key(p).startswith(old_key + os.sep):
                rel = os.path.relpath(p, old_dir)
                p = normalize_path(os.path.join(new_dir, rel))
            for _ in range(4):
                if p in file_map:
                    p = file_map[p]
                else:
                    break
            return p

        parts = []
        for part in sorted(item.get('parts') or [], key=lambda p: p.get('part_index', 0)):
            if part.get('missing'):
                continue
            new_path = _map_path(part['path'])
            parts.append({
                'part_id': part.get('part_id'),
                'part_index': len(parts),
                'path': new_path,
                'rel_path': os.path.basename(new_path),
            })
        update_item_paths(
            db, item_id,
            dir_path=new_dir,
            nfo_file=_map_path(item.get('nfo_file')),
            poster_file=_map_path(item.get('poster_file')),
            fanart_file=_map_path(item.get('fanart_file')),
            json_file=_map_path(item.get('json_file')),
            parts=parts,
        )
    except Exception as e:
        logger.warning('同步重命名后的索引路径失败（可重新索引修复）: %s', e)


def apply_plan(db, plan, cfg=None, *, state_dir=None, clock=None, failpoint=None,
               downloader=None, translator_fn=None, runtime=None, resume=False,
               skip_snapshot_check=False, run_id=None, run_kind=None):
    """应用预览计划；返回结果字典。过期计划会在触碰媒体前被拒绝。"""
    cfg = _cfg_or_default(cfg)
    if isinstance(plan, str):
        plan_mod_ = plan_mod
        plan = plan_mod_.load_plan(db, plan)
    elif plan is None:
        raise MaintenanceError('缺少计划')
    else:
        # 重新从库读取权威状态（如果已保存）
        try:
            loaded = plan_mod.load_plan(db, plan['plan_id'])
            plan = loaded
        except Exception:
            pass
    plan_id = plan['plan_id']
    root = normalize_path(plan.get('root') or '')
    runtime = dict(runtime or {})
    if downloader is not None:
        runtime['downloader'] = downloader
    if translator_fn is not None:
        runtime['translator_fn'] = translator_fn
    now = _now(clock)

    if plan.get('status') == 'applied':
        return {
            'ok': True, 'status': 'applied', 'already_applied': True,
            'plan_id': plan_id, 'actions_total': len(plan.get('actions') or []),
            'actions_committed': len(plan.get('actions') or []),
            'actions_failed': 0, 'errors': [], 'results': [],
        }
    if plan.get('status') in ('stale', 'cancelled', 'blocked', 'undone'):
        return {
            'ok': False, 'status': plan.get('status'), 'already_applied': False,
            'plan_id': plan_id, 'stale_reasons': [{'type': 'plan_status',
                                                   'status': plan.get('status')}],
            'errors': [{'error': f'计划状态为 {plan.get("status")}，拒绝执行'}],
        }
    expected_hash = plan.get('config_hash')
    if expected_hash and plan_mod.get_config_hash(cfg) != expected_hash:
        reasons = [{'type': 'config_changed', 'expected': expected_hash,
                    'actual': plan_mod.get_config_hash(cfg)}]
        plan_mod.update_plan_status(db, plan_id, 'stale', result={'stale_reasons': reasons}, now=now)
        return {'ok': False, 'status': 'stale', 'already_applied': False, 'plan_id': plan_id,
                'stale_reasons': reasons, 'errors': [{'error': '配置在计划生成后发生变化'}]}
    if not resume and not skip_snapshot_check:
        check = plan_mod.validate_plan(plan, cfg, db, mark_stale=True)
        if check.get('already_applied'):
            return {'ok': True, 'status': 'applied', 'already_applied': True,
                    'plan_id': plan_id, 'actions_total': len(plan.get('actions') or []),
                    'actions_committed': len(plan.get('actions') or []),
                    'actions_failed': 0, 'errors': [], 'results': []}
        if not check.get('ok'):
            try:
                failed_run = jobs_mod.create_run(db, 'apply', root, plan_id, expected_hash, now=now)
                jobs_mod.finish_run(db, failed_run, 'failed',
                                    {'stale_reasons': check.get('reasons')}, now=now)
            except Exception:
                pass
            return {
                'ok': False, 'status': 'stale', 'already_applied': False, 'plan_id': plan_id,
                'stale_reasons': check.get('reasons') or [],
                'errors': [{'error': '计划已过期：源文件或 NFO 在生成后被修改，拒绝套用原计划'}],
            }
    elif plan.get('status') == 'stale':
        return {'ok': False, 'status': 'stale', 'already_applied': False, 'plan_id': plan_id,
                'stale_reasons': [], 'errors': [{'error': '计划已过期，拒绝执行'}]}
    if not os.path.isdir(root):
        return {
            'ok': False, 'status': 'recovery_required', 'already_applied': False,
            'plan_id': plan_id, 'errors': [{'error': '媒体库目录不可用，已保留历史与暂存区'}],
            'library_unavailable': True,
        }

    state_dir = Path(state_dir) if state_dir is not None else Path(db.path).parent
    retention_days = 14
    maintenance = getattr(cfg, 'maintenance', None)
    min_free_bytes = 0
    if maintenance is not None:
        retention_days = int(getattr(maintenance, 'backup_retention_days', 14) or 0)
        min_free_bytes = int(getattr(maintenance, 'min_free_mib', 0) or 0) * 1024 * 1024
    journal = CommitJournal(
        db, state_dir, clock=clock, failpoint=failpoint, retention_days=retention_days)
    try:
        check_free_space([root, state_dir], 0, min_free_bytes)
    except InsufficientSpaceError as e:
        return {
            'ok': False, 'status': 'failed', 'already_applied': False, 'plan_id': plan_id,
            'errors': [{'error': str(e), 'error_type': 'InsufficientSpaceError'}],
            'actions_total': len(plan.get('actions') or []), 'actions_committed': 0,
            'actions_failed': len(plan.get('actions') or []), 'results': [],
        }

    run_id = run_id or jobs_mod.create_run(
        db, run_kind or ('resume' if resume else 'apply'), root, plan_id, expected_hash, now=now)
    action_results = []
    errors = []
    actions = plan.get('actions') or []
    actions_by_item = {}
    for action in actions:
        actions_by_item.setdefault(action.get('item_id'), []).append(action)
    job_ids = {}
    for item_id, item_actions in actions_by_item.items():
        job_key = hashlib.sha256(
            f'{plan_id}|{item_id}'.encode('utf-8')).hexdigest()[:16]
        job_ids[item_id] = 'j-' + job_key
    started_jobs = set()
    job_errors = {}
    first_item = next(iter(actions_by_item), None)
    for action in actions:
        action_id = action['action_id']
        item_id = action.get('item_id')
        job_id = job_ids.get(item_id)
        existing_row = jobs_mod.get_action(db, action_id)
        if existing_row and existing_row.get('status') in jobs_mod.COMMITTED_ACTION_STATUSES:
            action_results.append({'action_id': action_id, 'type': action.get('type'),
                                   'item_id': item_id, 'status': 'skipped',
                                   'already_committed': True})
            continue
        missing_dep = None
        for dep in action.get('depends_on') or []:
            dep_row = jobs_mod.get_action(db, dep)
            if not dep_row or dep_row.get('status') not in jobs_mod.COMMITTED_ACTION_STATUSES:
                missing_dep = dep
                break
        if missing_dep:
            err = {'action_id': action_id, 'type': action.get('type'), 'item_id': item_id,
                   'error': f'依赖动作未完成: {missing_dep}', 'error_type': 'DependencyNotCompleted'}
            errors.append(err)
            action_results.append({**err, 'status': 'failed'})
            job_errors.setdefault(item_id, err['error'])
            try:
                journal.record_action_failed(
                    action_id, run_id, job_id=job_id, item_id=item_id,
                    error=err['error'], status='failed')
            except Exception:
                pass
            continue
        if job_id and job_id not in started_jobs:
            existing_job = jobs_mod.get_job(db, job_id)
            if existing_job is None:
                attempt = 1
            elif existing_job.get('status') in ('succeeded',):
                attempt = int(existing_job.get('attempt') or 1)
            else:
                attempt = int(existing_job.get('attempt') or 1) + 1
            jobs_mod.upsert_job(
                db, job_id, run_id=run_id, plan_id=plan_id, item_id=item_id,
                work_id=action.get('work_id'), kind='repair', status='running',
                attempt=attempt, checkpoint={'started_at': now}, now=now)
            started_jobs.add(job_id)
        try:
            result = _execute_action(action, plan, db, cfg, journal, root, job_id, run_id,
                                     runtime)
            action_results.append({**result, 'type': action.get('type'),
                                   'item_id': item_id})
        except (SimulatedInterruption, KeyboardInterrupt):
            raise
        except Exception as e:
            status = 'failed'
            if isinstance(e, (ActionPreconditionError, RecoveryConflictError)):
                status = 'needs_review'
            try:
                rows = jobs_mod.list_file_changes(db, action_id=action_id)
                if any(r.get('status') in ('published', 'committed') for r in rows):
                    status = 'partial'
            except Exception:
                pass
            try:
                journal.record_action_failed(
                    action_id, run_id, job_id=job_id, item_id=item_id, error=e,
                    status=status)
            except Exception:
                pass
            err = {
                'action_id': action_id, 'type': action.get('type'), 'item_id': item_id,
                'error': str(e), 'error_type': type(e).__name__, 'status': status,
            }
            errors.append(err)
            action_results.append(err)
            job_errors.setdefault(item_id, str(e))
            logger.warning('动作执行失败 [%s] %s: %s', action.get('type'), action_id, e)

    # 汇总每个条目的 job 与计划状态
    committed_ids = set()
    failed_ids = set()
    review_ids = set()
    for action in actions:
        row = jobs_mod.get_action(db, action['action_id'])
        st = row.get('status') if row else 'pending'
        if st in jobs_mod.COMMITTED_ACTION_STATUSES:
            committed_ids.add(action['action_id'])
        elif st in ('needs_review', 'recovery_required'):
            review_ids.add(action['action_id'])
            failed_ids.add(action['action_id'])
        else:
            failed_ids.add(action['action_id'])
    for item_id, item_actions in actions_by_item.items():
        job_id = job_ids.get(item_id)
        statuses = []
        for action in item_actions:
            row = jobs_mod.get_action(db, action['action_id'])
            statuses.append(row.get('status') if row else 'pending')
        if statuses and all(s in jobs_mod.COMMITTED_ACTION_STATUSES for s in statuses):
            job_status = 'succeeded'
        elif any(s in ('needs_review', 'recovery_required') for s in statuses):
            job_status = 'recovery_required'
        elif any(s in jobs_mod.COMMITTED_ACTION_STATUSES or s in ('partial', 'published')
                 for s in statuses):
            job_status = 'partial'
        else:
            job_status = 'failed' if statuses else 'succeeded'
        jobs_mod.upsert_job(
            db, job_id, run_id=run_id, plan_id=plan_id, item_id=item_id,
            work_id=item_actions[0].get('work_id') if item_actions else None,
            kind='repair', status=job_status, checkpoint={'completed_at': now},
            error=job_errors.get(item_id), now=now,
            finished=job_status in ('succeeded', 'failed', 'partial', 'cancelled'))

    all_committed = len(committed_ids) == len(actions)
    if all_committed:
        plan_status = 'applied'
        plan_ok = True
    elif committed_ids:
        plan_status = 'partial'
        plan_ok = False
    else:
        plan_status = 'failed'
        plan_ok = False
    result_summary = {
        'ok': plan_ok,
        'status': plan_status,
        'plan_id': plan_id,
        'run_id': run_id,
        'already_applied': False,
        'actions_total': len(actions),
        'actions_committed': len(committed_ids),
        'actions_failed': len(failed_ids),
        'actions_needs_review': len(review_ids),
        'errors': errors,
        'results': action_results,
    }
    plan_mod.update_plan_status(
        db, plan_id, plan_status, result=result_summary,
        applied_at=now if plan_status == 'applied' else None, now=now)
    jobs_mod.finish_run(
        db, run_id, 'succeeded' if plan_ok else ('partial' if committed_ids else 'failed'),
        summary={k: result_summary[k] for k in
                 ('actions_total', 'actions_committed', 'actions_failed', 'actions_needs_review')},
        now=now)
    return result_summary


def apply_saved_plan(db, plan_id, cfg=None, **kwargs):
    return apply_plan(db, plan_id, cfg, **kwargs)


build_plan = create_plan
execute_plan = apply_plan
