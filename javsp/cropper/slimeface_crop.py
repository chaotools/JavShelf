from PIL import Image
from javsp.cropper.interface import (
    Cropper,
    CropReport,
    DefaultCropper,
    DEFAULT_CROP_RATIO,
)
from javsp.cropper.utils import get_bound_box_by_face


def classify_slimeface_import_error(exc: BaseException) -> str:
    """区分模块缺失与原生 DLL 加载失败（兼容 Windows 中文错误文本）。"""
    if isinstance(exc, ModuleNotFoundError):
        return 'module_missing'
    if isinstance(exc, ImportError):
        text = f'{exc} {getattr(exc, "name", "") or ""}'.lower()
        markers = (
            'dll', 'winerror', 'load library', 'specified module could not be found',
            'specified procedure could not be found', '找不到指定的模块', '找不到指定的程序',
            '动态链接库',
        )
        if any(marker in text for marker in markers):
            return 'native_load_failed'
        return 'module_missing'
    if isinstance(exc, OSError):
        return 'native_load_failed'
    return 'model_error'


class SlimefaceCropper(Cropper):
    def __init__(self):
        super().__init__(requested_engine='slimeface')

    def _fallback(self, fanart: Image.Image, ratio: float, reason: str,
                  detail: str | None = None):
        image = DefaultCropper().crop_specific(fanart, ratio)
        report = CropReport(
            requested_engine='slimeface', actual_engine='default', status='fallback',
            reason=reason, detected=False, detail=detail)
        self.last_report = report
        return image, report

    def _crop_with_report(self, fanart: Image.Image, ratio: float):
        try:
            # 延迟导入可选依赖：未安装 slimeface 或原生库加载失败时回落默认裁剪
            from slimeface import detectRGB
        except Exception as e:  # noqa: BLE001 - 需区分并记录各类可选依赖失败
            reason = classify_slimeface_import_error(e)
            return self._fallback(fanart, ratio, reason,
                                  detail=f'{type(e).__name__}: {e}')
        try:
            bbox_confs = detectRGB(
                fanart.width, fanart.height, fanart.convert('RGB').tobytes())
        except Exception as e:  # noqa: BLE001 - 模型/原生调用异常统一回落并记录
            return self._fallback(fanart, ratio, 'model_error',
                                  detail=f'{type(e).__name__}: {e}')
        if not bbox_confs:
            return self._fallback(fanart, ratio, 'no_face')
        try:
            ordered = sorted(bbox_confs, key=lambda item: -float(item[4]))
            face = tuple(int(v) for v in ordered[0][:4])
            if len(face) < 4:
                raise ValueError('检测结果缺少人脸坐标')
            poster_box = get_bound_box_by_face(face, fanart.size, ratio)
            cropped = fanart.crop(poster_box)
            report = CropReport(
                requested_engine='slimeface', actual_engine='slimeface', status='ok',
                reason=None, detected=True, face_box=face)
            self.last_report = report
            return cropped, report
        except Exception as e:  # noqa: BLE001 - 结果异常按模型执行异常回落
            return self._fallback(fanart, ratio, 'model_error',
                                  detail=f'{type(e).__name__}: {e}')

    def crop_specific(self, fanart: Image.Image, ratio: float) -> Image.Image:
        image, _report = self._crop_with_report(fanart, ratio)
        return image


if __name__ == '__main__':
    from argparse import ArgumentParser

    arg_parser = ArgumentParser(prog='slimeface crop')

    arg_parser.add_argument('-i', '--image', help='path to image to detect')

    args, _ = arg_parser.parse_known_args()

    if (args.image is None):
        print("USAGE: slimeface_crop.py -i/--image [path]")
        exit(1)

    input = Image.open(args.image)
    im = SlimefaceCropper().crop(input)
    im.save('output.png')
