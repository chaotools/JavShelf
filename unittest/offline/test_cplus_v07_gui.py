"""V07 补充：源码 GUI 离屏启动本地任务并清理临时文件/子进程。"""
import json
import os
import time
from pathlib import Path

import pytest
import yaml
from PIL import Image

REPO = Path(__file__).resolve().parents[2]
FC2_ID = 'FC2-1879420'


def _write_mirror(path: Path, title: str):
    path.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (160, 120), (40, 110, 180)).save(path / 'cover.jpg', format='JPEG')
    html = (
        '<html><head><meta charset="utf-8"></head><body><div class="col-sm-8">'
        f'<h3>{title}</h3>'
        '<h5><strong>影片评分</strong>85</h5>'
        '<h5><strong>资源参数</strong>无码</h5>'
        '<h5><strong>卖家信息</strong><a>shop</a></h5>'
        '<h5><strong>女优名字</strong><a>Actor</a></h5>'
        '<ul class="slides"><li><img src="cover.jpg"></li></ul></div></body></html>'
    )
    (path / f'{FC2_ID}.html').write_text(html, encoding='utf-8')


def test_gui_offscreen_starts_local_task_and_cleans_up(tmp_path, monkeypatch):
    pytest.importorskip('PySide6')
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication
    from javsp import gui as gui_mod

    app_dir = tmp_path / 'GUI 应用 目录'
    library = tmp_path / '媒体 库'
    mirror = tmp_path / '镜像 目录'
    state = tmp_path / '状态 目录'
    app_dir.mkdir()
    source = library / '输入 目录' / FC2_ID / f'{FC2_ID}.mp4'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'gui-video-bytes')
    _write_mirror(mirror, 'GuiTitle')
    cfg = yaml.safe_load((REPO / 'config.yml').read_text(encoding='utf-8'))
    cfg['scanner'].update(manual=False, minimum_size=0, only_ids=[], skip_nfo_dir=True)
    cfg['crawler']['selection'] = {
        key: (['fc2fan'] if key == 'fc2' else [])
        for key in cfg['crawler']['selection']
    }
    cfg['crawler'].update(fc2fan_local_path=str(mirror), sleep_after_scraping='PT0S')
    cfg['translator']['engine'] = None
    cfg['storage'].update(cache_enabled=False, cache_refresh=False, state_dir=str(state))
    cfg['network'].update(proxy_server=None, proxy_free={}, retry=1, timeout='PT5S')
    cfg['other'].update(workers=1, update_actor_thumbs=False)
    cfg['maintenance'].update(min_free_mib=0)
    (app_dir / 'config.yml').write_text(
        yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding='utf-8')
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(app_dir))
    monkeypatch.setenv('PYTHONPATH', str(REPO))

    application = QApplication.instance() or QApplication([])
    window = gui_mod.MainWindow()
    child = None
    try:
        window.folder_edit.setText(str(library))
        window.mode_combo.setCurrentIndex(0)
        window.translate_check.setChecked(False)
        window.fill_fanarts_check.setChecked(False)
        window.update_thumbs_check.setChecked(False)
        window._on_start()
        child = window.proc
        assert child is not None, 'GUI 未启动 CLI 子进程'
        deadline = time.time() + 90
        while time.time() < deadline:
            application.processEvents()
            if window.proc is None:
                break
            if window.proc.poll() is not None:
                window._on_tick()
                break
            time.sleep(0.05)
        application.processEvents()
        assert window.proc is None, 'GUI 子进程未在超时内结束'
        assert child.poll() is not None
        outputs = list(library.glob('#整理完成/*/*'))
        assert len(outputs) == 1 and outputs[0].name == f'[{FC2_ID}] GuiTitle'
        assert (outputs[0] / 'movie.nfo').is_file()
        assert (outputs[0] / 'poster.jpg').is_file()
        assert (outputs[0] / f'{FC2_ID}.mp4').read_bytes() == b'gui-video-bytes'
        assert window.state == 'idle'
        assert window.cfg_path is None and window.stderr_path is None
        assert window.failed == []
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        window.close()
        application.processEvents()
