from dataclasses import dataclass
from typing import Optional, Tuple

from PIL.Image import Image
from abc import ABC, abstractmethod

DEFAULT_CROP_RATIO = 1.42

_REASON_LABELS = {
    'module_missing': '未安装模块',
    'native_load_failed': '原生 DLL 加载失败',
    'model_error': '模型执行异常',
    'no_face': '未检测到人脸',
    'engine_unavailable': '引擎不可用',
}


@dataclass
class CropReport:
    """裁剪引擎执行结果：记录请求/实际引擎、状态、回落原因与检测结果。"""
    requested_engine: Optional[str]
    actual_engine: str
    status: str  # ok / fallback
    reason: Optional[str] = None
    detected: bool = False
    face_box: Optional[Tuple[int, int, int, int]] = None
    detail: Optional[str] = None

    @property
    def fallback(self) -> bool:
        return self.status == 'fallback'

    def message(self) -> Optional[str]:
        if not self.requested_engine:
            return None
        if self.actual_engine == self.requested_engine and self.status == 'ok':
            return f'人脸裁剪引擎 {self.requested_engine} 检测成功，已按人脸位置裁剪'
        reason = _REASON_LABELS.get(self.reason, self.reason or '未知原因')
        detail = f'（{self.detail}）' if self.detail else ''
        if self.reason == 'no_face':
            return (f'人脸裁剪引擎 {self.requested_engine} 未检测到人脸，'
                    f'已回退为默认裁剪')
        return (f'人脸裁剪引擎 {self.requested_engine} 不可用：{reason}{detail}，'
                f'已回退为默认裁剪')

    def to_dict(self) -> dict:
        return {
            'requested_engine': self.requested_engine,
            'actual_engine': self.actual_engine,
            'status': self.status,
            'reason': self.reason,
            'detected': self.detected,
            'face_box': list(self.face_box) if self.face_box else None,
            'detail': self.detail,
            'message': self.message(),
        }


class Cropper(ABC):
    requested_engine: Optional[str] = None

    def __init__(self, requested_engine: Optional[str] = None):
        self.requested_engine = requested_engine
        self.last_report: Optional[CropReport] = None

    @abstractmethod
    def crop_specific(self, fanart: Image, ratio: float) -> Image:
        pass

    def _crop_with_report(self, fanart: Image, ratio: float) -> Tuple[Image, CropReport]:
        image = self.crop_specific(fanart, ratio)
        report = CropReport(self.requested_engine, 'default', 'ok')
        return image, report

    def crop_report(self, fanart: Image, ratio: float | None = None) -> Tuple[Image, CropReport]:
        if ratio is None:
            ratio = DEFAULT_CROP_RATIO
        image, report = self._crop_with_report(fanart, ratio)
        self.last_report = report
        return image, report

    def crop(self, fanart: Image, ratio: float | None = None) -> Image:
        if ratio is None:
            ratio = DEFAULT_CROP_RATIO
        image, _report = self.crop_report(fanart, ratio)
        return image


class DefaultCropper(Cropper):
    def crop_specific(self, fanart: Image, ratio: float) -> Image:
        """将给定的fanart图片文件裁剪为适合poster尺寸的图片"""
        (fanart_w, fanart_h) = fanart.size
        (poster_w, poster_h) = \
            (int(fanart_h / ratio), fanart_h) \
            if fanart_h / fanart_w < ratio \
            else (fanart_w, int(fanart_w * ratio)) # 图片太“瘦”时以宽度来定裁剪高度

        dh = int((fanart_h - poster_h) / 2)
        box = (fanart_w - poster_w, dh, fanart_w, poster_h + dh)
        return fanart.crop(box)
