"""V04：人脸裁剪引擎与默认安装解耦、五类分支与配置兼容。"""
import builtins
import copy
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from PIL import Image

from javsp import __main__ as main
from javsp.config import Cfg, SlimefaceEngine
from javsp.core import transaction as tx
from javsp.cropper import (
    CropReport,
    DefaultCropper,
    get_cropper,
    report_crop_outcome,
    reset_crop_report_state,
)
from javsp.cropper.slimeface_crop import SlimefaceCropper
from javsp.cropper.utils import get_bound_box_by_face

REPO = Path(__file__).resolve().parents[2]


def _fanart():
    image = Image.new('RGB', (800, 400), (0, 0, 255))
    left = Image.new('RGB', (400, 400), (255, 0, 0))
    image.paste(left, (0, 0))
    return image


def _fake_module(detect):
    module = types.ModuleType('slimeface')
    module.detectRGB = detect
    return module


def _block_import(monkeypatch, exc):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == 'slimeface' or name.startswith('slimeface.'):
            raise exc
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', fake_import)


@pytest.fixture(autouse=True)
def _reset_reports():
    reset_crop_report_state()
    yield
    reset_crop_report_state()


def _parse_config_with_engine(tmp_path, engine_value):
    data = yaml.safe_load((REPO / 'config.yml').read_text(encoding='utf-8'))
    data['summarizer']['cover']['crop']['engine'] = engine_value
    config = tmp_path / 'config.yml'
    config.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
    before = config.read_bytes()
    from confz import FileSource
    with Cfg.change_config_sources([FileSource(file=str(config))]):
        cfg = Cfg()
    assert config.read_bytes() == before
    return cfg


def test_old_config_engine_none_and_slimeface_still_parse(tmp_path):
    cfg_none = _parse_config_with_engine(tmp_path, None)
    assert cfg_none.summarizer.cover.crop.engine is None
    cfg_face = _parse_config_with_engine(tmp_path, {'name': 'slimeface'})
    engine = cfg_face.summarizer.cover.crop.engine
    assert isinstance(engine, SlimefaceEngine) and engine.name == 'slimeface'
    assert get_cropper(cfg_face.summarizer.cover.crop.engine).requested_engine == 'slimeface'


def test_default_crop_does_not_require_slimeface(monkeypatch):
    _block_import(monkeypatch, ModuleNotFoundError("No module named 'slimeface'", name='slimeface'))
    image = _fanart()
    cropper = get_cropper(None)
    assert isinstance(cropper, DefaultCropper)
    cropped, report = cropper.crop_report(image)
    assert report.requested_engine is None and report.actual_engine == 'default'
    assert report.status == 'ok' and report.message() is None
    assert cropped.tobytes() == DefaultCropper().crop_specific(image, 1.42).tobytes()
    assert cropped.getpixel((10, 10)) == (0, 0, 255)


def test_branch_module_missing_falls_back_with_default_crop(monkeypatch):
    _block_import(monkeypatch, ModuleNotFoundError("No module named 'slimeface'", name='slimeface'))
    image = _fanart()
    cropper = get_cropper(SlimefaceEngine(name='slimeface'))
    cropped, report = cropper.crop_report(image)
    assert report.requested_engine == 'slimeface'
    assert report.actual_engine == 'default'
    assert report.status == 'fallback' and report.reason == 'module_missing'
    assert report.detected is False
    assert cropped.tobytes() == DefaultCropper().crop_specific(image, 1.42).tobytes()
    assert '未安装模块' in report.message() and '默认裁剪' in report.message()


def test_branch_native_dll_failure_falls_back(monkeypatch):
    _block_import(monkeypatch, ImportError(
        'DLL load failed while importing slimeface: The specified module could not be found.'))
    image = _fanart()
    cropped, report = get_cropper(SlimefaceEngine(name='slimeface')).crop_report(image)
    assert report.status == 'fallback' and report.reason == 'native_load_failed'
    assert report.actual_engine == 'default'
    assert cropped.tobytes() == DefaultCropper().crop_specific(image, 1.42).tobytes()
    assert 'DLL 加载失败' in report.message()


def test_branch_model_error_falls_back(monkeypatch):
    def detect(*_args):
        raise RuntimeError('model crashed')

    monkeypatch.setitem(sys.modules, 'slimeface', _fake_module(detect))
    image = _fanart()
    cropped, report = get_cropper(SlimefaceEngine(name='slimeface')).crop_report(image)
    assert report.status == 'fallback' and report.reason == 'model_error'
    assert 'model crashed' in (report.detail or '')
    assert report.actual_engine == 'default'
    assert cropped.tobytes() == DefaultCropper().crop_specific(image, 1.42).tobytes()


def test_branch_no_face_falls_back(monkeypatch):
    monkeypatch.setitem(sys.modules, 'slimeface', _fake_module(lambda *a: []))
    image = _fanart()
    cropped, report = get_cropper(SlimefaceEngine(name='slimeface')).crop_report(image)
    assert report.status == 'fallback' and report.reason == 'no_face'
    assert report.detected is False and report.actual_engine == 'default'
    assert cropped.tobytes() == DefaultCropper().crop_specific(image, 1.42).tobytes()
    assert '未检测到人脸' in report.message()


def test_branch_detection_success_crops_at_face_position(monkeypatch):
    calls = []

    def detect(width, height, raw):
        calls.append((width, height, len(raw)))
        # 第二张脸置信度更高；人脸在左侧，裁剪结果应不同于默认右侧裁剪
        return [[50, 100, 80, 80, 0.5], [80, 100, 80, 80, 0.95]]

    monkeypatch.setitem(sys.modules, 'slimeface', _fake_module(detect))
    image = _fanart()
    cropper = get_cropper(SlimefaceEngine(name='slimeface'))
    cropped, report = cropper.crop_report(image)
    assert calls == [(800, 400, 800 * 400 * 3)]
    assert report.status == 'ok' and report.actual_engine == 'slimeface'
    assert report.detected is True and report.reason is None
    assert report.face_box == (80, 100, 80, 80)
    expected_box = get_bound_box_by_face((80, 100, 80, 80), image.size, 1.42)
    assert cropped.tobytes() == image.crop(expected_box).tobytes()
    default = DefaultCropper().crop_specific(image, 1.42)
    assert cropped.tobytes() != default.tobytes()
    assert cropped.getpixel((10, 10)) == (255, 0, 0)
    assert default.getpixel((10, 10)) == (0, 0, 255)
    assert '检测成功' in report.message()


def test_report_visible_once_per_task_and_gui_displays_warning(caplog):
    reset_crop_report_state()
    report = CropReport('slimeface', 'default', 'fallback', reason='module_missing')
    cfg = copy.deepcopy(Cfg())
    vars(cfg.summarizer.cover.crop)['engine'] = SlimefaceEngine(name='slimeface')
    vars(cfg.summarizer.cover.crop)['on_id_pattern'] = ['.*']
    vars(cfg.summarizer.cover)['add_label'] = False
    # 用临时目录验证 process_poster 的可见提示与去重
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        art = td_path / 'fanart.jpg'
        poster = td_path / 'poster.jpg'
        _fanart().save(art, format='JPEG')
        task = tx.create_task_context(root=td_path, cfg=cfg, run_id='run-crop-1')
        movie = SimpleNamespace(
            info=SimpleNamespace(uncensored=False, label='ABC-123'),
            data_src='normal', fanart_file=str(art), poster_file=str(poster),
            hard_sub=False, uncensored=False)

        def fake_import(name, *args, **kwargs):
            if name == 'slimeface':
                raise ModuleNotFoundError("No module named 'slimeface'", name='slimeface')
            return real_import(name, *args, **kwargs)

        real_import = builtins.__import__
        original = builtins.__import__
        builtins.__import__ = fake_import
        try:
            with caplog.at_level(logging.WARNING, logger='main'):
                with tx.task_scope(task):
                    main.process_poster(movie)
                    main.process_poster(movie)
            records = [r for r in caplog.records if r.name == 'main' and 'slimeface' in r.message]
            assert len(records) == 1
            assert '未安装模块' in records[0].getMessage()
            assert poster.is_file()
            # 同一任务第二次不重复；新任务再次提示
            task2 = tx.create_task_context(root=td_path, cfg=cfg, run_id='run-crop-2')
            with caplog.at_level(logging.WARNING, logger='main'):
                with tx.task_scope(task2):
                    main.process_poster(movie)
            records = [r for r in caplog.records if r.name == 'main' and 'slimeface' in r.message]
            assert len(records) == 2
        finally:
            builtins.__import__ = original
    # GUI 日志过滤规则应展示 main 模块的警告行
    try:
        from javsp import gui
        line = '2026-12-27 12:00:00 main WARNING: 人脸裁剪引擎 slimeface 不可用：未安装模块，已回退为默认裁剪'
        assert gui.MainWindow._should_display_log_line(line) is True
    except ImportError:
        pytest.skip('PySide6 未安装，跳过 GUI 日志过滤断言')


def test_report_crop_outcome_dedupes_within_scope():
    reset_crop_report_state()
    messages = []

    class _Logger:
        def info(self, msg):
            messages.append(('info', msg))

        def warning(self, msg):
            messages.append(('warning', msg))

    report = CropReport('slimeface', 'default', 'fallback', reason='no_face')
    assert report_crop_outcome(report, _Logger()) is True
    assert report_crop_outcome(report, _Logger()) is False
    assert len(messages) == 1 and messages[0][0] == 'warning'
    reset_crop_report_state()
    assert report_crop_outcome(report, _Logger()) is True
    assert len(messages) == 2
