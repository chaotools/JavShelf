"""阶段 B 维护服务与 CLI 入口（B07）。

统一封装体检、预览计划、应用计划、历史、恢复和撤销，供 CLI 与 GUI 共用，
保证同一快照生成相同动作。
"""
from __future__ import annotations

import contextlib
import json
import logging
import sys
from pathlib import Path

from javsp.config import Cfg
from javsp.core import plan as plan_mod
from javsp.core import recovery as recovery_mod
from javsp.library import health as health_mod
from javsp.library import repair as repair_mod
from javsp.library.fileid import normalize_path
from javsp.library.index import sync_library_index
from javsp.storage import cache as cache_mod
from javsp.storage import db as storage_db
from javsp.storage import jobs as jobs_mod

logger = logging.getLogger('javsp.library.maintenance')


class MaintenanceService:
    def __init__(self, cfg=None, *, state_dir=None, root=None, clock=None, failpoint=None,
                 runtime=None):
        self.cfg = cfg or Cfg()
        self.clock = clock
        self.failpoint = failpoint
        self.runtime = dict(runtime or {})
        if state_dir is None:
            self.state_dir = storage_db.resolve_state_dir(getattr(self.cfg, 'storage', None))
        else:
            self.state_dir = storage_db.resolve_state_dir(
                type('S', (), {'state_dir': state_dir})())
        if root is not None:
            self.root = normalize_path(root)
        else:
            configured = getattr(getattr(self.cfg, 'scanner', None), 'input_directory', None)
            self.root = normalize_path(configured) if configured else None
        self.db = storage_db.prepare_library_database(
            getattr(self.cfg, 'storage', None), state_dir=self.state_dir)

    def close(self):
        try:
            self.db.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    @contextlib.contextmanager
    def _cache_context(self):
        cache_db = None
        store = None
        previous = None
        storage_cfg = getattr(self.cfg, 'storage', None)
        if storage_cfg is not None and getattr(storage_cfg, 'cache_enabled', False):
            try:
                cache_db = storage_db.prepare_cache_database(storage_cfg)
                if cache_db is not None:
                    store = cache_mod.create_cache_store(cache_db, storage_cfg)
                    previous = cache_mod.activate_cache(store)
            except Exception as e:
                logger.debug('维护操作无法启用缓存，将在无缓存状态下继续: %s', e)
                cache_db = None
                store = None
        try:
            yield
        finally:
            if store is not None:
                cache_mod.deactivate_cache(previous)
            if cache_db is not None:
                try:
                    cache_db.close()
                except Exception:
                    pass

    def _require_root(self):
        if not self.root:
            raise repair_mod.MaintenanceError('未配置媒体库目录（scanner.input_directory）')
        return self.root

    def health(self, mode='fast', record=True):
        root = self._require_root()
        report = health_mod.check_library(
            root, db=self.db, cfg=self.cfg, mode=mode, clock=self.clock)
        if record:
            try:
                run_id = jobs_mod.create_run(
                    self.db, 'health', root, None, plan_mod.get_config_hash(self.cfg),
                    now=plan_mod.now_ts(self.clock))
                jobs_mod.finish_run(
                    self.db, run_id, 'succeeded',
                    {'items': report['summary'].get('items', 0),
                     'issues': report['summary'].get('issues', 0),
                     'errors': report['summary'].get('errors', 0),
                     'warnings': report['summary'].get('warnings', 0)},
                    now=plan_mod.now_ts(self.clock))
                report['run_id'] = run_id
            except Exception as e:
                logger.debug('记录体检历史失败: %s', e)
        return report

    def plan(self, selected=None, fields=None, item_filters=None, proposed=None,
             allow_protected=False):
        root = self._require_root()
        plan = repair_mod.create_plan(
            self.db, root, self.cfg, selected=selected, fields=fields,
            item_filters=item_filters, proposed=proposed,
            allow_protected=allow_protected, clock=self.clock)
        try:
            run_id = jobs_mod.create_run(
                self.db, 'plan', root, plan['plan_id'], plan.get('config_hash'),
                now=plan_mod.now_ts(self.clock))
            jobs_mod.finish_run(
                self.db, run_id, 'succeeded', plan.get('summary') or {},
                now=plan_mod.now_ts(self.clock))
            plan['preview_run_id'] = run_id
        except Exception:
            pass
        return plan

    def apply(self, plan_id, **kwargs):
        if not self.root:
            try:
                target_plan = plan_mod.load_plan(self.db, plan_id) if isinstance(plan_id, str) else plan_id
                self.root = target_plan.get('root') if isinstance(target_plan, dict) else self.root
            except Exception:
                self.root = self.root
        options = dict(self.runtime)
        options.update(kwargs)
        with self._cache_context():
            return repair_mod.apply_plan(
                self.db, plan_id, self.cfg, state_dir=self.state_dir, clock=self.clock,
                failpoint=self.failpoint, runtime=options)

    def history(self, limit=50):
        history = jobs_mod.get_history(self.db, limit=limit)
        try:
            view = recovery_mod.reconcile_library(
                self.db, root=self.root, cfg=self.cfg, clock=self.clock)
        except Exception as e:
            logger.debug('读取恢复状态失败: %s', e)
            view = {'completed': [], 'unexecuted': [], 'needs_review': []}
        history['recovery'] = view
        return history

    def resume(self, plan_id=None, **kwargs):
        self._require_root()
        options = dict(self.runtime)
        options.update(kwargs)
        with self._cache_context():
            return recovery_mod.resume_plan(
                self.db, self.cfg, plan_id, root=self.root, clock=self.clock,
                failpoint=self.failpoint, runtime=options)

    def undo_preview(self, plan_id):
        return recovery_mod.preview_undo(self.db, plan_id, clock=self.clock)

    def undo(self, plan_id, dry_run=False, **kwargs):
        root = self.root
        try:
            target_plan = plan_mod.load_plan(self.db, plan_id)
            if target_plan.get('root'):
                root = target_plan.get('root')
        except Exception:
            pass
        options = dict(self.runtime)
        options.update(kwargs)
        with self._cache_context():
            return recovery_mod.undo_plan(
                self.db, plan_id, self.cfg, root=root, dry_run=dry_run,
                clock=self.clock, failpoint=self.failpoint, runtime=options)


def _json_default(value):
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _print_json(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default) + '\n')
    sys.stdout.flush()


def _format_health(report):
    lines = []
    summary = report.get('summary') or {}
    lines.append(
        f"体检完成（{report.get('mode')}，只读）: 条目 {summary.get('items', 0)}，"
        f"问题 {summary.get('issues', 0)}（错误 {summary.get('errors', 0)}，"
        f"警告 {summary.get('warnings', 0)}，提示 {summary.get('infos', 0)}）")
    if report.get('available') is False:
        lines.append('媒体库不可用，已有索引已保留。')
    for issue in report.get('issues') or []:
        path = issue.get('path') or ''
        lines.append(
            f"[{issue.get('severity')}] {issue.get('code')}: {issue.get('message')}"
            + (f" ({path})" if path else '')
            + (f" -> {issue.get('suggested_action')}" if issue.get('suggested_action') else ''))
    return '\n'.join(lines)


def _format_history(history):
    lines = []
    recovery = history.get('recovery') or {}
    lines.append(
        f"恢复概览: 已完成 {len(recovery.get('completed') or [])}，"
        f"未执行 {len(recovery.get('unexecuted') or [])}，"
        f"需人工核对 {len(recovery.get('needs_review') or [])}")
    plans = history.get('plans') or []
    if plans:
        lines.append('最近计划:')
        for p in plans[:10]:
            lines.append(
                f"  {p.get('plan_id')} [{p.get('kind')}] 状态={p.get('status')} "
                f"动作={len(p.get('actions') or [])} 更新={p.get('updated_at')}")
    runs = history.get('runs') or []
    if runs:
        lines.append('最近运行:')
        for r in runs[:10]:
            lines.append(
                f"  {r.get('run_id')} 类型={r.get('kind')} 状态={r.get('status')} "
                f"计划={r.get('plan_id')} 开始={r.get('started_at')}")
    jobs = history.get('jobs') or []
    if jobs:
        lines.append('任务:')
        for j in jobs[:10]:
            lines.append(
                f"  {j.get('job_id')} 条目={j.get('item_id')} 状态={j.get('status')} "
                f"尝试={j.get('attempt')} 计划={j.get('plan_id')}")
    if recovery.get('needs_review'):
        lines.append('需人工核对:')
        for item in recovery['needs_review'][:20]:
            lines.append(
                f"  {item.get('action_id') or item.get('job_id')} "
                f"条目={item.get('item_id')} 状态={item.get('status')} "
                f"错误={item.get('error')}")
    if recovery.get('unexecuted'):
        lines.append('未执行/可续作:')
        for item in recovery['unexecuted'][:20]:
            lines.append(
                f"  {item.get('action_id') or item.get('job_id')} "
                f"类型={item.get('type')} 条目={item.get('item_id')} 状态={item.get('status')}")
    return '\n'.join(lines)


def _quiet_console_handlers(enabled):
    if not enabled:
        return []
    saved = []
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if isinstance(handler, logging.StreamHandler) and not isinstance(
                handler, logging.FileHandler):
            saved.append((handler, handler.level))
            handler.setLevel(logging.CRITICAL + 10)
    return saved


def _restore_console_handlers(saved):
    for handler, level in saved:
        try:
            handler.setLevel(level)
        except Exception:
            pass


def run_maintenance_cli(args, cfg=None):
    """CLI 维护动作分发；返回退出码。"""
    cfg = cfg or Cfg()
    json_output = bool(getattr(args, 'json_output', False))
    saved_handlers = _quiet_console_handlers(json_output)

    def _output(payload, text_builder=None):
        if json_output:
            _print_json(payload)
        else:
            text = text_builder(payload) if text_builder else str(payload)
            sys.stdout.write(text + '\n')
            sys.stdout.flush()

    service = None
    try:
        action = args.action
        service = MaintenanceService(cfg)
        if action == 'health':
            mode = getattr(args, 'mode', None) or ('deep' if getattr(args, 'deep', False) else 'fast')
            report = service.health(mode=mode)
            _output(report, _format_health)
            return 0 if report.get('available') is not False else 1

        if action == 'plan':
            selected = getattr(args, 'only', None)
            fields = getattr(args, 'fields', None)
            item_filters = list(getattr(args, 'item_ids', None) or [])
            plan = service.plan(
                selected=selected, fields=fields, item_filters=item_filters,
                allow_protected=bool(getattr(args, 'allow_protected', False)))
            _output(plan, plan_mod.plan_display_text)
            return 0

        if action == 'apply':
            plan_id = getattr(args, 'plan_id', None)
            if not plan_id:
                raise repair_mod.MaintenanceError('apply 需要 --plan-id')
            result = service.apply(plan_id)
            _output(result, _format_apply_result)
            return 0 if result.get('ok') else 1

        if action == 'history':
            history = service.history(limit=int(getattr(args, 'limit', 50) or 50))
            _output(history, _format_history)
            return 0

        if action == 'resume':
            result = service.resume(plan_id=getattr(args, 'plan_id', None))
            _output(result, _format_resume_result)
            return 0 if result.get('ok') else 1

        if action == 'undo-plan':
            plan_id = getattr(args, 'plan_id', None)
            if not plan_id:
                raise repair_mod.MaintenanceError('undo-plan 需要 --plan-id')
            dry_run = bool(getattr(args, 'dry_run', False))
            result = service.undo(plan_id, dry_run=dry_run)
            _output(result, _format_undo_result)
            if dry_run:
                return 0
            return 0 if result.get('ok') and result.get('status') in (
                'applied', 'already_applied') else 1

        raise repair_mod.MaintenanceError(f'未知维护动作: {action}')
    except Exception as e:
        payload = {'ok': False, 'error': str(e), 'error_type': type(e).__name__}
        if json_output:
            _print_json(payload)
        else:
            sys.stderr.write(f'维护操作失败: {e}\n')
            sys.stderr.flush()
        return 1
    finally:
        if service is not None:
            service.close()
        _restore_console_handlers(saved_handlers)


def _format_apply_result(result):
    lines = [
        f"应用结果: 状态={result.get('status')} 已提交={result.get('actions_committed', 0)}/"
        f"{result.get('actions_total', 0)} 失败={result.get('actions_failed', 0)}"
        + ('（计划此前已应用，无新增写入）' if result.get('already_applied') else '')
    ]
    if result.get('plan_id'):
        lines.append(f"计划: {result.get('plan_id')} 运行: {result.get('run_id')}")
    if result.get('stale_reasons'):
        lines.append('计划已过期，已拒绝套用：')
        for reason in result.get('stale_reasons') or []:
            lines.append(f"  {reason.get('type')}: {reason.get('path') or ''} {reason.get('status') or ''}".rstrip())
    for error in result.get('errors') or []:
        lines.append(
            f"  [{error.get('error_type') or 'Error'}] {error.get('action_id') or ''} "
            f"{error.get('error')}")
    for item in result.get('results') or []:
        if item.get('status') == 'committed':
            lines.append(f"  已完成: {item.get('type')} {item.get('action_id')} 条目={item.get('item_id')}")
        elif item.get('status') == 'skipped':
            lines.append(f"  已跳过: {item.get('type')} {item.get('action_id')} 条目={item.get('item_id')}")
    return '\n'.join(lines)


def _format_resume_result(result):
    lines = [
        f"恢复结果: 状态={result.get('status')} 已提交={result.get('actions_committed', 0)}/"
        f"{result.get('actions_total', 0)}"
    ]
    if result.get('plan_id'):
        lines.append(f"计划: {result.get('plan_id')} 运行: {result.get('run_id')}")
    recovery = result.get('recovery') or result.get('recovery_before')
    if isinstance(recovery, dict) and 'completed' in recovery:
        lines.append(
            f"恢复概览: 已完成 {len(recovery.get('completed') or [])}，"
            f"未执行 {len(recovery.get('unexecuted') or [])}，"
            f"需人工核对 {len(recovery.get('needs_review') or [])}")
    for error in result.get('errors') or []:
        lines.append(f"  {error.get('action_id') or ''} {error.get('error')}")
    for item in result.get('results') or []:
        lines.append(f"  {item.get('type')} 条目={item.get('item_id')} 状态={item.get('status')}")
    return '\n'.join(lines)


def _format_undo_result(result):
    if 'changes' in result and 'undoable' in result and 'actions_total' not in result:
        lines = [
            f"撤销预览: 状态={result.get('status')} 可撤销={result.get('undoable')} "
            f"计划={result.get('plan_id')} 撤销计划={result.get('undo_plan_id')}"
        ]
        for change in result.get('changes') or []:
            lines.append(
                f"  {change.get('reverse')}: {change.get('path')}"
                + (f" <- {change.get('backup_path')}"
                   if change.get('backup_path') else ''))
        for conflict in result.get('conflicts') or []:
            lines.append(f"  冲突: {conflict.get('reason')} {conflict.get('path') or ''}")
        return '\n'.join(lines)
    text = _format_apply_result(result)
    if result.get('undo_plan_id'):
        text = (f"撤销计划: {result.get('undo_plan_id')}（撤回 {result.get('undo_of')}）\n" + text)
    preview = result.get('preview') or {}
    if preview.get('conflicts') and not result.get('ok'):
        for conflict in preview.get('conflicts') or []:
            text += f"\n  不可撤销原因: {conflict.get('reason')} {conflict.get('path') or ''}"
    return text
