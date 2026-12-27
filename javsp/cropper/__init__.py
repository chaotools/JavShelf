import logging
import threading

from javsp.config import SlimefaceEngine
from javsp.cropper.interface import (
    CropReport,
    Cropper,
    DEFAULT_CROP_RATIO,
    DefaultCropper,
)

_PROCESS_KEYS = set()
_PROCESS_LOCK = threading.Lock()


def _report_state():
    from javsp.core.transaction import current_task
    task = current_task()
    if task is not None:
        return task.crop_report_keys, task.crop_report_lock
    return _PROCESS_KEYS, _PROCESS_LOCK


def reset_crop_report_state():
    """清空当前任务的提示记录，无任务时清空进程级记录。"""
    keys, lock = _report_state()
    with lock:
        keys.clear()


def report_crop_outcome(report: CropReport | None, logger=None) -> bool:
    """按任务去重输出实际裁剪引擎与回落原因；默认裁剪不产生提示。"""
    if report is None or not report.requested_engine:
        return False
    key = (report.requested_engine, report.actual_engine, report.status,
           report.reason, report.detail if report.reason == 'model_error' else None)
    message = report.message()
    if not message:
        return False
    keys, lock = _report_state()
    with lock:
        if key in keys:
            return False
        keys.add(key)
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
