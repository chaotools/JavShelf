import logging

from javsp.config import SlimefaceEngine
from javsp.cropper.interface import (
    CropReport,
    Cropper,
    DEFAULT_CROP_RATIO,
    DefaultCropper,
)

_REPORT_STATE = {'scope': object(), 'keys': set()}


def _current_report_scope():
    try:
        from javsp.core.transaction import current_task
        task = current_task()
        if task is not None:
            return ('task', task.run_id)
    except Exception:
        pass
    return ('process', 'default')


def reset_crop_report_state():
    """清空同一任务内的引擎提示去重状态（供测试/新会话使用）。"""
    _REPORT_STATE['scope'] = object()
    _REPORT_STATE['keys'] = set()


def report_crop_outcome(report: CropReport | None, logger=None) -> bool:
    """按任务去重输出实际裁剪引擎与回落原因；默认裁剪不产生提示。"""
    if report is None or not report.requested_engine:
        return False
    key = (report.requested_engine, report.actual_engine, report.status,
           report.reason, report.detail if report.reason == 'model_error' else None)
    scope = _current_report_scope()
    if _REPORT_STATE['scope'] != scope:
        _REPORT_STATE['scope'] = scope
        _REPORT_STATE['keys'] = set()
    if key in _REPORT_STATE['keys']:
        return False
    _REPORT_STATE['keys'].add(key)
    message = report.message()
    if not message:
        return False
    target = logger or logging.getLogger('javsp.cropper')
    if report.status == 'ok' and report.actual_engine == report.requested_engine:
        target.info(message)
    else:
        target.warning(message)
    return True


def get_cropper(engine: SlimefaceEngine | None) -> Cropper:
    if engine is None:
        return DefaultCropper()
    name = getattr(engine, 'name', engine)
    if isinstance(engine, dict):
        name = engine.get('name')
    if name == 'slimeface':
        # 延迟导入适配器本身，最小环境即使缺少可选人脸扩展也能正常裁剪
        from javsp.cropper.slimeface_crop import SlimefaceCropper
        return SlimefaceCropper()
    return DefaultCropper(requested_engine=str(name) if name else None)


__all__ = [
    'CropReport', 'Cropper', 'DefaultCropper', 'DEFAULT_CROP_RATIO',
    'get_cropper', 'report_crop_outcome', 'reset_crop_report_state',
]
