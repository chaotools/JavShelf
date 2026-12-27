"""JavShelf 最小可用版图形界面

界面只负责收集参数、启动/停止命令行版 JavShelf.exe、读取 JavShelf.log 展示进度与失败列表，
核心刮削逻辑仍由 javsp.__main__ 完成。
"""
import os
import re
import sys
import time
import json
import codecs
import tempfile
import subprocess
import urllib.request
from pathlib import Path

import yaml
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLabel, QLineEdit, QPushButton, QComboBox, QCheckBox, QSpinBox,
    QProgressBar, QPlainTextEdit, QListWidget, QMessageBox, QFileDialog,
    QGroupBox,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from javshelf import __version__
from javsp.lib import product_env
from javsp.services import translation as translation_service_mod


def _load_translation_runtime_config(app_dir) -> dict:
    data = {}
    try:
        cfg = yaml.safe_load((Path(app_dir) / 'config.yml').read_text(encoding='utf-8')) or {}
        data = cfg.get('translation_runtime') or {}
    except Exception:
        data = {}
    try:
        max_inflight = max(1, int(data.get('max_inflight', 1)))
    except (TypeError, ValueError):
        max_inflight = 1
    try:
        idle_minutes = max(0.0, float(
            data.get('idle_minutes', 10) if data.get('idle_minutes') is not None else 10))
    except (TypeError, ValueError):
        idle_minutes = 10.0
    return {'max_inflight': max_inflight, 'idle_minutes': idle_minutes}


def _app_dir() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    env = product_env('GUI_APP_DIR')
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parent.parent


def _local_ai_dir() -> Path:
    candidates = [
        _app_dir() / 'local_ai',
        _app_dir().parent / 'local_ai',
        Path(__file__).resolve().parent.parent / 'local_ai',
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[1]


def _server_healthy(timeout=0.6) -> bool:
    try:
        with urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=timeout) as resp:
            return resp.status == 200 and b'ok' in resp.read(64)
    except Exception:
        return False


CREATE_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('JavShelf 刮削工具')
        self.resize(860, 680)

        self.app_dir = _app_dir()
        self.setWindowIcon(QIcon(str(self.app_dir / 'image' / 'JavShelf.ico')))
        self.local_ai = _local_ai_dir()
        self.log_path = self.app_dir / 'JavShelf.log'
        self.failure_file = self.app_dir / '失败列表.json'

        self.proc = None
        self.server_proc = None
        self.server_log_file = None
        self.cfg_path = None
        self.stderr_path = None
        self.stderr_file = None
        self.service_started = False
        self.state = 'idle'  # idle / starting_service / running
        self.log_offset = 0
        self.log_buffer = ''
        self.log_decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.total = 0
        self.done = 0
        self.failed = []
        self.failed_items = []
        self.succeeded_ids = set()
        self.last_run = None
        self.summary = ''
        self.stop_requested = False
        self.stop_time = 0.0
        self.service_wait_start = 0.0

        self.translation_config = _load_translation_runtime_config(self.app_dir)
        self.translation_service = translation_service_mod.LocalTranslationService(
            health_check=_server_healthy,
            start_process=self._spawn_server_process,
            stop_process=self._terminate_server_process,
            max_inflight=self.translation_config['max_inflight'],
            idle_minutes=self.translation_config['idle_minutes'],
        )

        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self._on_tick)
        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(30000)
        self._idle_timer.timeout.connect(self._on_idle_tick)
        self._idle_timer.start()

        self._build_ui()
        self._init_defaults()

    # ---------- UI ----------
    def _build_ui(self):
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setSpacing(10)

        header = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(self.windowIcon().pixmap(36, 36))
        header.addWidget(logo)
        title = QLabel('JavShelf')
        title.setStyleSheet('font-size: 22px; font-weight: 700;')
        header.addWidget(title)
        header.addSpacing(8)
        header.addWidget(QLabel('影片整理与媒体库维护'))
        header.addStretch()
        header.addWidget(QLabel(f'v{__version__}'))
        header.addSpacing(6)
        releases = QLabel('<a href="https://github.com/chaotools/JavShelf/releases">查看发布版本</a>')
        releases.setOpenExternalLinks(True)
        header.addWidget(releases)
        root.addLayout(header)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText('要整理的影片所在文件夹（例如 E:\\01_FC2）')
        self.browse_btn = QPushButton('浏览...')
        self.browse_btn.clicked.connect(self._on_browse)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(self.browse_btn)
        form.addRow('影片文件夹：', folder_row)

        opts_row = QHBoxLayout()
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(['整理新影片', '重新刮削已整理'])
        self.translate_check = QCheckBox('启用中文翻译（标题/简介/女优名）')
        self.translate_check.setChecked(True)
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, 8)
        self.workers_spin.setValue(3)
        self.workers_spin.setSuffix(' 路')
        opts_row.addWidget(QLabel('模式：'))
        opts_row.addWidget(self.mode_combo)
        opts_row.addSpacing(16)
        opts_row.addWidget(self.translate_check)
        opts_row.addSpacing(16)
        opts_row.addWidget(QLabel('并发：'))
        opts_row.addWidget(self.workers_spin)
        opts_row.addStretch(1)
        form.addRow('选项：', opts_row)

        accel_row = QHBoxLayout()
        self.strategy_combo = QComboBox()
        self.strategy_combo.addItem('精细（全部可用站点）', 'full')
        self.strategy_combo.addItem('均衡（主站点+缺字段补抓）', 'balanced')
        self.strategy_combo.addItem('极速（必要字段优先）', 'fast')
        self.cache_check = QCheckBox('启用本地缓存')
        self.cache_check.setChecked(False)
        self.refresh_check = QCheckBox('强制刷新缓存')
        self.refresh_check.setChecked(False)
        accel_row.addWidget(self.strategy_combo)
        accel_row.addSpacing(12)
        accel_row.addWidget(self.cache_check)
        accel_row.addSpacing(12)
        accel_row.addWidget(self.refresh_check)
        accel_row.addStretch(1)
        form.addRow('抓取策略：', accel_row)

        fanart_row = QHBoxLayout()
        self.fanart_check = QCheckBox('下载剧照（extrafanart）')
        self.fanart_check.setChecked(False)
        self.fill_fanarts_check = QCheckBox('仅补缺失剧照（不重刮，只补缺剧照的影片）')
        self.fill_fanarts_check.toggled.connect(self._on_fill_only_toggled)
        fanart_row.addWidget(self.fanart_check)
        fanart_row.addSpacing(16)
        fanart_row.addWidget(self.fill_fanarts_check)
        fanart_row.addStretch(1)
        form.addRow('剧照：', fanart_row)

        tool_row = QHBoxLayout()
        self.update_thumbs_check = QCheckBox('仅更新演员头像链接（不重刮，只改 movie.nfo）')
        self.update_thumbs_check.toggled.connect(self._on_update_thumbs_toggled)
        tool_row.addWidget(self.update_thumbs_check)
        tool_row.addStretch(1)
        form.addRow('维护：', tool_row)

        maint_row = QHBoxLayout()
        self.health_btn = QPushButton('体检')
        self.preview_btn = QPushButton('预览维护')
        self.apply_plan_btn = QPushButton('应用计划')
        self.cancel_preview_btn = QPushButton('取消预览')
        self.history_btn = QPushButton('历史')
        self.resume_btn = QPushButton('恢复')
        self.undo_preview_btn = QPushButton('撤销预览')
        self.undo_apply_btn = QPushButton('确认撤销')
        for btn in (self.health_btn, self.preview_btn, self.apply_plan_btn,
                    self.cancel_preview_btn, self.history_btn, self.resume_btn,
                    self.undo_preview_btn, self.undo_apply_btn):
            maint_row.addWidget(btn)
        maint_row.addStretch(1)
        form.addRow('维护入口：', maint_row)
        # 语义化别名，便于外部调用
        self.maintenance_health_btn = self.health_btn
        self.maintenance_preview_btn = self.preview_btn
        self.maintenance_apply_btn = self.apply_plan_btn
        self.maintenance_cancel_btn = self.cancel_preview_btn
        self.maintenance_history_btn = self.history_btn
        self.maintenance_resume_btn = self.resume_btn
        self.maintenance_undo_preview_btn = self.undo_preview_btn
        self.maintenance_undo_apply_btn = self.undo_apply_btn
        root.addLayout(form)
        self.health_btn.clicked.connect(self._on_health_clicked)
        self.preview_btn.clicked.connect(self._on_preview_clicked)
        self.apply_plan_btn.clicked.connect(self._on_apply_plan_clicked)
        self.cancel_preview_btn.clicked.connect(self._on_cancel_preview_clicked)
        self.history_btn.clicked.connect(self._on_history_clicked)
        self.resume_btn.clicked.connect(self._on_resume_clicked)
        self.undo_preview_btn.clicked.connect(self._on_undo_preview_clicked)
        self.undo_apply_btn.clicked.connect(self._on_undo_apply_clicked)
        self.maintenance_plan = None
        self.maintenance_preview = None
        self.maintenance_undo_preview_data = None
        self.maintenance_last_plan_id = None

        self.mode_hint = QLabel('')
        self.mode_hint.setStyleSheet('color: #666;')
        self.mode_hint.setWordWrap(True)
        root.addWidget(self.mode_hint)
        self.mode_combo.currentIndexChanged.connect(self._update_mode_hint)

        btns = QHBoxLayout()
        self.start_btn = QPushButton('开始')
        self.start_btn.setMinimumHeight(34)
        self.stop_btn = QPushButton('停止')
        self.stop_btn.setMinimumHeight(34)
        self.stop_btn.setEnabled(False)
        self.start_btn.clicked.connect(self._on_start)
        self.stop_btn.clicked.connect(self._on_stop)
        self.service_label = QLabel('翻译服务：未启动')
        self.service_label.setStyleSheet('color: #666;')
        btns.addWidget(self.start_btn)
        btns.addWidget(self.stop_btn)
        btns.addSpacing(12)
        btns.addWidget(self.service_label)
        btns.addStretch(1)
        root.addLayout(btns)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setFormat('准备中…')
        root.addWidget(self.progress)
        self.status_label = QLabel('就绪')
        root.addWidget(self.status_label)

        fail_group = QGroupBox('失败列表（0）')
        self.fail_group = fail_group
        fail_layout = QVBoxLayout(fail_group)
        self.failures_list = QListWidget()
        self.failures_list.setMaximumHeight(90)
        fail_layout.addWidget(self.failures_list)
        fail_btns = QHBoxLayout()
        self.retry_btn = QPushButton('重试失败项')
        self.retry_btn.setEnabled(False)
        self.retry_btn.clicked.connect(self._on_retry_failed)
        fail_btns.addWidget(self.retry_btn)
        fail_btns.addStretch(1)
        fail_layout.addLayout(fail_btns)
        root.addWidget(fail_group)

        log_group = QGroupBox('运行日志')
        log_layout = QVBoxLayout(log_group)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(800)
        mono = QFont('Consolas')
        mono.setPointSize(9)
        self.log_view.setFont(mono)
        log_layout.addWidget(self.log_view)
        root.addWidget(log_group, 1)

    def _init_defaults(self):
        try:
            base_cfg = yaml.safe_load((self.app_dir / 'config.yml').read_text(encoding='utf-8')) or {}
            folder = (base_cfg.get('scanner') or {}).get('input_directory')
            if folder:
                self.folder_edit.setText(str(folder))
            workers = (base_cfg.get('other') or {}).get('workers')
            if isinstance(workers, int) and workers > 0:
                self.workers_spin.setMaximum(max(8, workers))
                self.workers_spin.setValue(workers)
            enabled = bool(base_cfg.get('summarizer', {}).get('extra_fanarts', {}).get('enabled', False))
            self.fanart_check.setChecked(enabled)
            strategy = (base_cfg.get('crawler') or {}).get('strategy', 'full')
            if strategy not in ('full', 'balanced', 'fast'):
                strategy = 'full'
            idx = self.strategy_combo.findData(strategy)
            if idx >= 0:
                self.strategy_combo.setCurrentIndex(idx)
            storage_cfg = base_cfg.get('storage') or {}
            self.cache_check.setChecked(bool(storage_cfg.get('cache_enabled', False)))
            self.refresh_check.setChecked(bool(storage_cfg.get('cache_refresh', False)))
        except Exception:
            pass
        self._update_mode_hint()
        self._update_retry_button()

    def _sync_tool_controls(self):
        fill = self.fill_fanarts_check.isChecked()
        thumbs = self.update_thumbs_check.isChecked()
        self.mode_combo.setEnabled(not fill and not thumbs)
        self.translate_check.setEnabled(not fill and not thumbs)
        self.fanart_check.setEnabled(not fill and not thumbs)
        self.strategy_combo.setEnabled(not fill and not thumbs)
        self.cache_check.setEnabled(not fill and not thumbs)
        self.refresh_check.setEnabled(not fill and not thumbs)
        self.fill_fanarts_check.setEnabled(not thumbs)
        self.update_thumbs_check.setEnabled(not fill)
        if fill:
            self.fanart_check.setChecked(True)
        self._update_mode_hint()

    def _on_fill_only_toggled(self, checked):
        if checked:
            self.update_thumbs_check.blockSignals(True)
            self.update_thumbs_check.setChecked(False)
            self.update_thumbs_check.blockSignals(False)
        self._sync_tool_controls()

    def _on_update_thumbs_toggled(self, checked):
        if checked:
            self.fill_fanarts_check.blockSignals(True)
            self.fill_fanarts_check.setChecked(False)
            self.fill_fanarts_check.blockSignals(False)
        self._sync_tool_controls()

    def _update_mode_hint(self):
        if self.update_thumbs_check.isChecked():
            self.mode_hint.setText('仅更新演员头像链接：读取已有 movie.json 里的 jav321/DMM 演员头像地址，只改写 movie.nfo 的 <actor><thumb> 链接（不重爬、不翻译、不动封面/标题/分类/视频）；跑完在 Jellyfin 刷新元数据即可。')
        elif self.fill_fanarts_check.isChecked():
            self.mode_hint.setText('仅补缺失剧照：只扫描已有 movie.json 且还没有 extrafanart 的影片，按其中保存的剧照链接补下剧照（不重刮、不翻译、不改 NFO/封面）；支持递归扫描大文件夹下的 #整理完成。')
        elif self.mode_combo.currentIndex() == 0:
            self.mode_hint.setText('整理新影片：扫描所选文件夹，抓取、翻译并移动到其下的“#整理完成”目录（已含 NFO 的目录会跳过）。')
        else:
            self.mode_hint.setText('重新刮削已整理：全面重刮所选“#整理完成”里所有影片（不跳过同番号多版本），按中文标题更新文件夹名与封面/海报/NFO（不移动视频）；剧照是否下载看上方勾选。若选择的是库根目录会自动进入其“#整理完成”。')

    def _on_browse(self):
        start_dir = self.folder_edit.text().strip() or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, '选择影片文件夹', start_dir)
        if folder:
            self.folder_edit.setText(os.path.normpath(folder))

    # ---------- 运行控制 ----------
    def _on_start(self):
        if self.state != 'idle':
            return
        folder = self.folder_edit.text().strip()
        if not folder or not Path(folder).is_dir():
            QMessageBox.warning(self, '提示', '请选择一个存在的文件夹')
            return
        self._start_run(folder, self.mode_combo.currentIndex() == 1,
                        fill_only=self.fill_fanarts_check.isChecked(),
                        update_thumbs=self.update_thumbs_check.isChecked())

    def _start_run(self, folder: str, rescan: bool, only_ids=None, fill_only=False, update_thumbs=False):
        if self.state != 'idle':
            return
        input_dir = Path(folder)
        if rescan or fill_only or update_thumbs:
            sub = input_dir / '#整理完成'
            if sub.is_dir():
                input_dir = sub
        try:
            self.cfg_path = self._prepare_config(input_dir, rescan, only_ids, fill_only, update_thumbs)
        except Exception as e:
            QMessageBox.critical(self, '错误', f'生成配置失败：{e}')
            return

        self.failed = []
        self.failed_items = []
        self.succeeded_ids = set()
        if update_thumbs:
            mode = 'update_thumbs'
        elif fill_only:
            mode = 'fill_fanarts'
        else:
            mode = 'rescan' if rescan else 'normal'
        self.last_run = {
            'mode': mode,
            'folder': folder,
            'input_dir': str(input_dir),
            'retry_ids': [str(i) for i in only_ids] if only_ids else None,
        }
        self.summary = ''
        self.total = 0
        self.done = 0
        self.log_buffer = ''
        self.log_decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.stop_requested = False
        self.failures_list.clear()
        self.fail_group.setTitle('失败列表（0）')
        self.log_view.clear()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setFormat('准备中…')
        self.log_offset = self.log_path.stat().st_size if self.log_path.exists() else 0

        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.retry_btn.setEnabled(False)
        self._append_log('开始任务：' + str(input_dir))
        if fill_only:
            self._append_log('模式：仅补缺失剧照（不重刮）')
        if update_thumbs:
            self._append_log('模式：仅更新演员头像链接（不重刮）')
        if only_ids:
            self._append_log('仅重试上次失败项：' + ', '.join(str(i) for i in only_ids))

        if fill_only or update_thumbs:
            self.service_label.setText('翻译服务：无需')
            self._run_legacy_maintenance(input_dir, mode, only_ids)
            return
        elif self.translate_check.isChecked():
            if self.translation_service.is_healthy():
                self.translation_service.mark_ready()
                self.service_started = self.translation_service.owned
                self.service_label.setText('翻译服务：运行中')
                self._launch_job()
            else:
                if not self._start_translation_server():
                    QMessageBox.warning(
                        self, '翻译服务',
                        '未找到本地翻译模型/程序（local_ai 目录），请关闭“启用中文翻译”后再试。')
                    self._reset_idle()
                    self._cleanup_temp_files()
                    return
                self.state = 'starting_service'
                self.service_wait_start = time.time()
                self.service_label.setText('翻译服务：启动中…')
                self.status_label.setText('正在启动本地翻译服务（首次加载约 3~5 秒）…')
                self._append_log('正在启动本地 Sakura 翻译服务…')
                self.timer.start()
        else:
            self.service_label.setText('翻译服务：未启用')
            self._launch_job()

    # ---------- 维护入口（B07） ----------

    def _maintenance_root(self, folder=None) -> Path:
        base = Path(folder or getattr(self, '_last_maintenance_folder', None)
                    or self.folder_edit.text().strip() or self.app_dir)
        sub = base / '#整理完成'
        if sub.is_dir():
            return sub
        return base

    def _new_maintenance_service(self, folder=None):
        if folder is not None:
            self._last_maintenance_folder = str(folder)
        elif not getattr(self, '_last_maintenance_folder', None):
            text = self.folder_edit.text().strip()
            if text:
                self._last_maintenance_folder = text
        from javsp.config import Cfg
        from javsp.library.maintenance import MaintenanceService
        from confz import FileSource, EnvSource, CLArgSource
        base = self.app_dir / 'config.yml'
        if not base.is_file():
            base = _REPO_ROOT / 'config.yml'
        root = self._maintenance_root(folder)
        sources = [
            FileSource(file=str(base)),
            EnvSource(prefix='JAVSP_', allow_all=True),
            EnvSource(prefix='JAVSHELF_', allow_all=True),
            CLArgSource(prefix='o'),
        ]
        with Cfg.change_config_sources(sources):
            cfg = Cfg()
            return MaintenanceService(cfg, root=root)

    def _display_maintenance_text(self, text):
        if text:
            self._append_log(text)

    def preview_maintenance(self, folder=None, selected=None, fields=None, item_ids=None):
        from javsp.core.plan import plan_display_text
        if folder is None and self.folder_edit.text().strip():
            folder = self.folder_edit.text().strip()
        if folder is not None:
            self._last_maintenance_folder = str(folder)
        try:
            service = self._new_maintenance_service(folder)
            try:
                plan = service.plan(selected=selected, fields=fields,
                                    item_filters=list(item_ids or []))
            finally:
                service.close()
        except Exception as e:
            self._append_log(f'维护预览失败：{e}')
            self.status_label.setText(f'维护预览失败：{e}')
            return None
        self.maintenance_plan = plan
        self.maintenance_preview = plan
        text = plan_display_text(plan)
        self._append_log(text)
        self.status_label.setText(
            f"预览已生成（未修改媒体目录）：{plan.get('summary', {}).get('actions', 0)} 个动作，"
            f"冲突 {len(plan.get('conflicts') or [])} 项")
        return plan

    def preview_maintenance_plan(self, folder=None, selected=None, fields=None, item_ids=None):
        return self.preview_maintenance(folder, selected, fields, item_ids)

    def cancel_maintenance_preview(self):
        self.maintenance_plan = None
        self.maintenance_preview = None
        self.maintenance_undo_preview_data = None
        self._append_log('已取消维护预览（未修改任何媒体文件）')
        self.status_label.setText('已取消预览')
        return True

    def _on_cancel_preview_clicked(self):
        self.cancel_maintenance_preview()

    def apply_maintenance(self, plan_id=None):
        from javsp.library.maintenance import _format_apply_result
        if plan_id is None and self.maintenance_plan:
            plan_id = self.maintenance_plan.get('plan_id')
        if not plan_id:
            plan_id = self.maintenance_last_plan_id
        if not plan_id:
            self.status_label.setText('没有可应用的维护计划，请先生成预览')
            self._append_log('应用维护计划失败：没有可用的计划 ID')
            return None
        try:
            service = self._new_maintenance_service()
            try:
                result = service.apply(plan_id)
            finally:
                service.close()
        except Exception as e:
            self._append_log(f'应用维护计划失败：{e}')
            self.status_label.setText(f'应用维护计划失败：{e}')
            return None
        self.maintenance_last_plan_id = plan_id
        self._display_maintenance_text(_format_apply_result(result))
        if result.get('ok'):
            self.maintenance_plan = None
            self.maintenance_preview = None
        self.status_label.setText(
            f"维护执行：{result.get('status')} 已提交 {result.get('actions_committed', 0)}/"
            f"{result.get('actions_total', 0)}")
        return result

    def health_maintenance(self, mode='fast', folder=None):
        from javsp.library.maintenance import _format_health
        try:
            service = self._new_maintenance_service(folder)
            try:
                report = service.health(mode=mode)
            finally:
                service.close()
        except Exception as e:
            self._append_log(f'体检失败：{e}')
            self.status_label.setText(f'体检失败：{e}')
            return None
        self._display_maintenance_text(_format_health(report))
        summary = report.get('summary') or {}
        self.status_label.setText(
            f"体检完成：条目 {summary.get('items', 0)}，问题 {summary.get('issues', 0)}"
            f"（错误 {summary.get('errors', 0)}，警告 {summary.get('warnings', 0)}）")
        return report

    def history_maintenance(self, folder=None, limit=50):
        from javsp.library.maintenance import _format_history
        try:
            service = self._new_maintenance_service(folder)
            try:
                history = service.history(limit=limit)
            finally:
                service.close()
        except Exception as e:
            self._append_log(f'读取历史失败：{e}')
            return None
        self._display_maintenance_text(_format_history(history))
        return history

    def resume_maintenance(self, plan_id=None, folder=None):
        from javsp.library.maintenance import _format_resume_result
        try:
            service = self._new_maintenance_service(folder)
            try:
                result = service.resume(plan_id=plan_id)
            finally:
                service.close()
        except Exception as e:
            self._append_log(f'恢复失败：{e}')
            self.status_label.setText(f'恢复失败：{e}')
            return None
        self._display_maintenance_text(_format_resume_result(result))
        self.status_label.setText(f"恢复结果：{result.get('status')}")
        return result

    def preview_undo_maintenance(self, plan_id=None, folder=None):
        from javsp.library.maintenance import _format_undo_result
        if plan_id is None:
            plan_id = (self.maintenance_plan or {}).get('plan_id') or self.maintenance_last_plan_id
        if not plan_id:
            self.status_label.setText('没有可撤销的计划')
            self._append_log('撤销预览失败：没有可用的计划 ID')
            return None
        try:
            service = self._new_maintenance_service(folder)
            try:
                preview = service.undo_preview(plan_id)
            finally:
                service.close()
        except Exception as e:
            self._append_log(f'撤销预览失败：{e}')
            return None
        self.maintenance_undo_preview_data = preview
        self._display_maintenance_text(_format_undo_result(preview))
        self.status_label.setText(
            f"撤销预览：{'可撤销' if preview.get('undoable') else '不可撤销'}"
            f"，冲突 {len(preview.get('conflicts') or [])} 项（未修改媒体文件）")
        return preview

    def apply_undo_maintenance(self, plan_id=None, folder=None):
        from javsp.library.maintenance import _format_undo_result
        if plan_id is None:
            plan_id = (self.maintenance_undo_preview_data or {}).get('plan_id') or self.maintenance_last_plan_id
        if not plan_id:
            self.status_label.setText('没有可撤销的计划')
            return None
        try:
            service = self._new_maintenance_service(folder)
            try:
                result = service.undo(plan_id)
            finally:
                service.close()
        except Exception as e:
            self._append_log(f'撤销失败：{e}')
            self.status_label.setText(f'撤销失败：{e}')
            return None
        self._display_maintenance_text(_format_undo_result(result))
        self.status_label.setText(f"撤销结果：{result.get('status')}")
        return result

    def _on_health_clicked(self):
        self.health_maintenance()

    def _on_preview_clicked(self):
        self.preview_maintenance()

    def _on_apply_plan_clicked(self):
        self.apply_maintenance()

    def _on_history_clicked(self):
        self.history_maintenance()

    def _on_resume_clicked(self):
        self.resume_maintenance()

    def _on_undo_preview_clicked(self):
        self.preview_undo_maintenance()

    def _on_undo_apply_clicked(self):
        self.apply_undo_maintenance()

    def _run_legacy_maintenance(self, input_dir: Path, mode: str, only_ids=None):
        """原“仅补剧照/仅更新头像”按钮映射到统一维护动作。"""
        action_name = 'fanart' if mode == 'fill_fanarts' else 'thumbs'
        plan = self.preview_maintenance(
            folder=str(input_dir), selected=[action_name], item_ids=only_ids or None)
        if not plan:
            self.summary = '成功 0 部，失败 1 部'
            self.failed_items = [{'id': i, 'error': '维护预览失败'} for i in (only_ids or [])]
            self._append_log('整理结束: 成功 0 部, 失败 1 部')
            self._on_job_finished(1)
            return
        total = len(plan.get('actions') or [])
        if total == 0:
            self.total = 0
            self.done = 0
            self.summary = '成功 0 部，失败 0 部'
            self._append_log('整理结束: 成功 0 部, 失败 0 部')
            self._on_job_finished(0)
            return
        result = self.apply_maintenance(plan.get('plan_id'))
        if result is None:
            self.summary = '成功 0 部，失败 1 部'
            self.failed_items = [{'id': '维护任务', 'error': '应用计划失败'}]
            self._append_log('整理结束: 成功 0 部, 失败 1 部')
            self._on_job_finished(1)
            return
        committed = int(result.get('actions_committed', 0) or 0)
        errors = result.get('errors') or []
        failed = len(errors)
        self.total = total
        self.done = committed
        self.failed_items = []
        self.succeeded_ids = set()
        for err in errors:
            item_id = err.get('item_id') or '维护任务'
            self.failed_items.append({'id': item_id, 'error': err.get('error') or '失败'})
            self._append_log(f"整理失败 [{item_id}]: {err.get('error') or '失败'}")
        for item in result.get('results') or []:
            if item.get('status') in ('committed', 'skipped'):
                self.succeeded_ids.add(str(item.get('item_id') or ''))
        self.summary = f'成功 {committed} 部，失败 {failed} 部'
        self._append_log(f'整理结束: 成功 {committed} 部, 失败 {failed} 部')
        self._on_job_finished(0 if failed == 0 and result.get('ok') else 1)

    def _selected_strategy(self) -> str:
        value = self.strategy_combo.currentData()
        return value if value in ('full', 'balanced', 'fast') else 'full'

    def _prepare_config(self, input_dir: Path, rescan: bool, only_ids=None, fill_only=False, update_thumbs=False) -> Path:
        base = self.app_dir / 'config.yml'
        if not base.exists():
            raise FileNotFoundError(f'找不到配置文件: {base}')
        cfg = yaml.safe_load(base.read_text(encoding='utf-8'))
        cfg['scanner']['input_directory'] = str(input_dir)
        cfg['scanner']['manual'] = False
        cfg['scanner']['only_ids'] = list(only_ids or [])
        cfg['other']['workers'] = int(self.workers_spin.value())
        cfg['other']['update_actor_thumbs'] = bool(update_thumbs)
        cfg.setdefault('crawler', {})['strategy'] = self._selected_strategy()
        storage_cfg = cfg.get('storage')
        if not isinstance(storage_cfg, dict):
            storage_cfg = {}
        storage_cfg['cache_enabled'] = bool(self.cache_check.isChecked())
        storage_cfg['cache_refresh'] = bool(self.refresh_check.isChecked())
        cfg['storage'] = storage_cfg
        if rescan:
            cfg['scanner']['skip_nfo_dir'] = False
            cfg['summarizer']['move_files'] = False
        else:
            cfg['summarizer']['move_files'] = True
        cfg['summarizer']['extra_fanarts']['enabled'] = bool(self.fanart_check.isChecked()) or fill_only
        cfg['summarizer']['extra_fanarts']['only_missing'] = bool(fill_only)
        cfg['summarizer']['extra_fanarts']['scrap_interval'] = 'PT0.2S'
        if self.translate_check.isChecked() and not fill_only and not update_thumbs:
            cfg['translator']['engine'] = {
                'name': 'sakura',
                'url': 'http://127.0.0.1:8080/v1/chat/completions',
                'model': 'sakura-8b',
            }
            cfg['translator']['fields'] = {'title': True, 'plot': True, 'actress': True}
        else:
            cfg['translator']['engine'] = None
        fd, tmp_name = tempfile.mkstemp(prefix='javshelf_gui_config_', suffix='.yml')
        os.close(fd)
        out = Path(tmp_name)
        out.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding='utf-8')
        return out

    def _javsp_command(self):
        if getattr(sys, 'frozen', False):
            exe = self.app_dir / 'JavShelf.exe'
            if not exe.exists():
                raise FileNotFoundError(f'找不到 {exe}')
            return [str(exe)]
        return [sys.executable, '-m', 'javsp']

    def _launch_job(self):
        try:
            cmd = self._javsp_command() + ['-c', str(self.cfg_path)]
            fd, stderr_name = tempfile.mkstemp(prefix='javshelf_gui_stderr_', suffix='.log')
            os.close(fd)
            self.stderr_path = stderr_name
            self.stderr_file = open(stderr_name, 'ab')
            self.proc = subprocess.Popen(
                cmd, cwd=str(self.app_dir),
                stdout=self.stderr_file, stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            QMessageBox.critical(self, '错误', f'启动 JavShelf 失败：{e}')
            self._cleanup_after_job()
            self._reset_idle()
            return
        self.state = 'running'
        self.status_label.setText('正在整理…')
        self._append_log('JavShelf 已启动 (PID %s)' % self.proc.pid)
        self.timer.start()

    def _spawn_server_process(self):
        exe = self.local_ai / 'llama' / 'llama-server.exe'
        model = self.local_ai / 'models' / 'sakura-8b-qwen3-v1.1-iq4xs.gguf'
        if not exe.exists() or not model.exists():
            return None
        try:
            self.server_log_file = open(self.local_ai / 'server.log', 'ab')
            return subprocess.Popen(
                [str(exe), '-m', str(model), '--host', '127.0.0.1', '--port', '8080',
                 '-ngl', '99', '-c', '4096', '--reasoning-budget', '0', '--no-webui',
                 '--alias', 'sakura-8b'],
                cwd=str(exe.parent), stdout=self.server_log_file, stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            self._close_server_log()
            self._append_log(f'启动翻译服务失败：{e}')
            return None

    def _start_translation_server(self) -> bool:
        proc = self.translation_service.start_process()
        self.server_proc = proc
        if proc is not None:
            self.service_started = True
            return True
        return False

    def _close_server_log(self):
        f = self.server_log_file
        self.server_log_file = None
        if f is not None:
            try:
                f.close()
            except Exception:
                pass

    def _terminate_server_process(self, proc):
        if proc is not None and getattr(proc, 'poll', lambda: None)() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._close_server_log()
        self.server_proc = None
        self.service_started = False

    def _stop_translation_server(self):
        stopped = self.translation_service.shutdown()
        if stopped:
            self.server_proc = None
            self.service_started = False
            self.service_label.setText('翻译服务：已停止')
        return stopped

    def _on_idle_tick(self):
        if self.state != 'idle':
            return
        if self.translation_service.release_if_idle():
            self.service_label.setText('翻译服务：已停止')
            self._append_log('翻译服务空闲，已自动释放')

    def _on_stop(self):
        if self.state == 'starting_service':
            self.timer.stop()
            self._stop_translation_server()
            self._reset_idle()
            self._cleanup_temp_files()
            self.status_label.setText('已取消')
            return
        if self.state == 'running' and self.proc is not None and self.proc.poll() is None:
            self.stop_requested = True
            self.stop_time = time.time()
            self.status_label.setText('正在停止…')
            try:
                self.proc.terminate()
            except Exception:
                pass

    def _on_tick(self):
        if self.state == 'starting_service':
            if self.translation_service.is_healthy():
                self.translation_service.mark_ready()
                self.service_label.setText('翻译服务：运行中')
                self._append_log('翻译服务已就绪')
                self._launch_job()
            else:
                proc = self.translation_service.owned_process
                exited = proc is not None and proc.poll() is not None
                if (time.time() - self.service_wait_start > 45) or exited:
                    self._stop_translation_server()
                    self._finish_with_error('本地翻译服务启动失败，请检查 local_ai 目录，或关闭中文翻译后重试')
            return
        if self.state == 'running':
            self._read_new_log()
            if self.stop_requested and self.proc is not None and self.proc.poll() is None:
                if time.time() - self.stop_time > 5:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
            if self.proc is not None and self.proc.poll() is not None:
                self._read_new_log()
                self._on_job_finished(self.proc.returncode)

    # ---------- 日志解析 ----------
    def _append_log(self, text: str):
        self.log_view.appendPlainText(text)

    def _read_new_log(self):
        if not self.log_path.exists():
            return
        try:
            with open(self.log_path, 'rb') as f:
                f.seek(self.log_offset)
                data = f.read()
                self.log_offset = f.tell()
        except OSError:
            return
        if not data:
            return
        self.log_buffer += self.log_decoder.decode(data)
        lines = self.log_buffer.split('\n')
        self.log_buffer = lines.pop()
        for line in lines:
            self._handle_log_line(line.rstrip('\r'))

    def _handle_log_line(self, line: str):
        if not line:
            return
        m = re.search(r'扫描影片文件：共识别 (\d+) 部影片', line)
        if m:
            self.total = int(m.group(1))
            self.done = 0
            self.progress.setRange(0, max(self.total, 1))
            self.progress.setValue(0)
            self.progress.setFormat('%v / %m 部')
            self.status_label.setText(f'共识别 {self.total} 部影片，正在整理…')
        m = re.search(r'补缺失剧照：共 (\d+) 部', line)
        if m:
            self.total = int(m.group(1))
            self.done = 0
            self.progress.setRange(0, max(self.total, 1))
            self.progress.setValue(0)
            self.progress.setFormat('%v / %m 部')
            self.status_label.setText(f'共 {self.total} 部缺少剧照，正在补下…')
        m = re.search(r'更新演员头像链接：共 (\d+) 部', line)
        if m:
            self.total = int(m.group(1))
            self.done = 0
            self.progress.setRange(0, max(self.total, 1))
            self.progress.setValue(0)
            self.progress.setFormat('%v / %m 部')
            self.status_label.setText(f'共 {self.total} 部影片待更新演员头像链接…')
        if 'main INFO: 整理完成' in line or 'main INFO: 刮削完成' in line:
            self.done += 1
            self._record_success_from_log(line)
            self._update_progress()
        m = re.search(r'整理失败 \[(.*?)\]: (.*)$', line)
        if m:
            self.done += 1
            item = f'[{m.group(1)}] {m.group(2)}'
            self.failed.append(item)
            self.failed_items.append({'id': m.group(1), 'error': m.group(2)})
            self.failures_list.addItem(item)
            self.fail_group.setTitle(f'失败列表（{len(self.failed)}）')
            self._update_progress()
        m = re.search(r'整理结束: 成功 (\d+) 部, 失败 (\d+) 部', line)
        if m:
            self.summary = f'成功 {m.group(1)} 部，失败 {m.group(2)} 部'
        # 只展示有用的日志行
        if self._should_display_log_line(line):
            self._append_log(line)

    @staticmethod
    def _should_display_log_line(line: str) -> bool:
        """主模块日志全部展示；其他模块仅展示警告及以上，过滤常见噪声"""
        if 'urllib3' in line or 'PIL.' in line:
            return False
        m = re.match(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ([^\s]+) ([A-Z]+): ?(.*)$', line)
        if m:
            logger_name, level = m.group(1), m.group(2)
        else:
            m = re.match(r'^(.*?)\b(DEBUG|INFO|WARNING|ERROR|CRITICAL): ?', line)
            if m:
                prefix = m.group(1).strip()
                logger_name = prefix.split()[-1] if prefix else ''
                level = m.group(2)
            else:
                logger_name, level = '', ''
        if logger_name == 'urllib3' or logger_name.startswith('PIL'):
            return False
        if logger_name == 'main':
            return True
        if level in ('WARNING', 'ERROR', 'CRITICAL'):
            return True
        # 兼容旧版/测试中直接传入的非标准格式行
        if ' main ' in line or line.startswith('main '):
            return True
        if re.search(r'\b(WARNING|ERROR|CRITICAL):', line):
            return True
        return False

    def _update_progress(self):
        if self.total > 0:
            self.progress.setValue(min(self.done, self.total))
            self.status_label.setText(f'正在整理：{min(self.done, self.total)} / {self.total} 部（失败 {len(self.failed)}）')
        else:
            self.status_label.setText(f'正在整理…已完成 {self.done} 部（失败 {len(self.failed)}）')

    @staticmethod
    def _norm_id(value):
        return str(value).strip().upper()

    def _record_success_from_log(self, line):
        """从“整理完成”日志中解析成功影片编号，供重试后准确移除对应失败项"""
        m = re.search(r'整理完成\s*\[([^\]]+)\]', line)
        if not m:
            m = re.search(r'保存到:\s*(.+)$', line)
            if m:
                m = re.search(r'\[([^\]]+)\]', m.group(1))
        if m:
            self.succeeded_ids.add(self._norm_id(m.group(1)))

    def _record_key(self, record):
        mode = record.get('mode') or 'normal'
        folder = record.get('folder') or record.get('input_dir') or ''
        norm_folder = os.path.normcase(os.path.abspath(folder)) if folder else ''
        return f'{mode}|{norm_folder}'

    def _load_failure_records(self):
        try:
            data = json.loads(self.failure_file.read_text(encoding='utf-8'))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        if isinstance(data.get('records'), dict):
            return {k: v for k, v in data['records'].items() if isinstance(v, dict)}
        # 兼容旧版单条记录格式
        if 'items' in data:
            record = dict(data)
            return {self._record_key(record): record}
        return {}

    def _write_failure_records(self, records):
        try:
            self.failure_file.write_text(
                json.dumps({'version': 2, 'records': records}, ensure_ascii=False, indent=2),
                encoding='utf-8')
        except OSError as e:
            self._append_log(f'保存失败列表失败：{e}')

    def _load_saved_failures(self):
        records = self._load_failure_records()
        if not records:
            return None
        if self.last_run is not None:
            key = self._record_key(self.last_run)
            if key in records:
                return records[key]
        return max(records.values(), key=lambda r: str(r.get('time') or ''))

    def _latest_retry_record(self):
        records = self._load_failure_records()
        candidates = [r for r in records.values() if r.get('items')]
        if not candidates:
            return None
        return max(candidates, key=lambda r: str(r.get('time') or ''))

    def _summary_success_count(self):
        m = re.search(r'成功 (\d+) 部', self.summary or '')
        return int(m.group(1)) if m else None

    def _save_failures(self, job_finished=False, stopped=False, exit_code=None):
        if self.last_run is None:
            return
        key = self._record_key(self.last_run)
        records = self._load_failure_records()
        old_record = records.get(key) or {}
        old_items = [dict(i) for i in (old_record.get('items') or []) if isinstance(i, dict)]
        new_failed = [dict(i) for i in self.failed_items if isinstance(i, dict)]
        if not job_finished:
            items = new_failed
        elif stopped:
            # 取消/启动失败：未确认成功的旧失败项全部保留，并合并本次新增失败
            merged = list(new_failed)
            new_ids = {str(i.get('id')) for i in new_failed if i.get('id') is not None}
            for item in old_items:
                if str(item.get('id')) not in new_ids:
                    merged.append(item)
            items = merged
        elif self.last_run.get('retry_ids'):
            # 重试完成：只移除日志里确认成功的旧项，未处理的旧项保留
            succeeded = {self._norm_id(i) for i in self.succeeded_ids}
            new_ids = {self._norm_id(i.get('id')) for i in new_failed if i.get('id') is not None}
            remaining = [
                item for item in old_items
                if self._norm_id(item.get('id')) not in succeeded
                and self._norm_id(item.get('id')) not in new_ids
            ]
            items = new_failed + remaining
        else:
            has_result = bool(self.failed_items or self.summary or self.done or self.succeeded_ids)
            if exit_code not in (0, None) and not has_result:
                # 尚未输出任何有效结果的异常退出（如启动/扫描前失败）：保留原有失败记录
                items = old_items
            else:
                items = new_failed
        records[key] = {
            'time': time.strftime('%Y-%m-%d %H:%M:%S'),
            'mode': self.last_run.get('mode'),
            'folder': self.last_run.get('folder'),
            'input_dir': self.last_run.get('input_dir'),
            'items': items,
        }
        self._write_failure_records(records)
        self._update_retry_button()

    def _update_retry_button(self):
        data = self._latest_retry_record()
        enabled = self.state == 'idle' and bool(data and data.get('items'))
        self.retry_btn.setEnabled(enabled)

    def _on_retry_failed(self):
        if self.state != 'idle':
            return
        data = self._latest_retry_record()
        items = (data or {}).get('items') or []
        ids = []
        for item in items:
            if isinstance(item, dict) and item.get('id'):
                ids.append(str(item['id']))
        if not ids:
            QMessageBox.information(self, '提示', '没有可重试的失败记录')
            self._update_retry_button()
            return
        folder = str((data or {}).get('folder') or (data or {}).get('input_dir') or '').strip()
        if not folder or not Path(folder).is_dir():
            QMessageBox.warning(self, '提示', f'上次的影片文件夹不存在：{folder}')
            return
        mode = (data or {}).get('mode')
        rescan = mode == 'rescan'
        fill_only = mode == 'fill_fanarts'
        update_thumbs = mode == 'update_thumbs'
        self.update_thumbs_check.blockSignals(True)
        self.update_thumbs_check.setChecked(update_thumbs)
        self.update_thumbs_check.blockSignals(False)
        self.fill_fanarts_check.blockSignals(True)
        self.fill_fanarts_check.setChecked(fill_only)
        self.fill_fanarts_check.blockSignals(False)
        self._sync_tool_controls()
        self.folder_edit.setText(folder)
        self.mode_combo.setCurrentIndex(1 if rescan else 0)
        self._start_run(folder, rescan, ids, fill_only, update_thumbs)

    @staticmethod
    def _redact(text: str) -> str:
        """隐藏错误输出中可能出现的密钥/凭证"""
        return re.sub(
            r'(?i)(api[_-]?key|token|cookie|password|authorization)(\s*[=:]\s*)[^\s,;]+',
            r'\1\2***', text)

    def _report_job_stderr(self, code):
        """子进程异常退出时，把捕获到的错误输出脱敏后展示出来"""
        path = self.stderr_path
        if not path or code == 0:
            return
        f = self.stderr_file
        self.stderr_file = None
        if f is not None:
            try:
                f.close()
            except Exception:
                pass
        try:
            text = Path(path).read_text(encoding='utf-8', errors='replace').strip()
        except OSError:
            return
        if not text:
            return
        tail = '\n'.join(text.splitlines()[-20:])
        self._append_log('JavShelf 退出码 %s，错误输出：\n%s' % (code, self._redact(tail)))
        if not self.summary and not self.failed:
            self.status_label.setText(f'运行结束（退出码 {code}），请查看日志')

    def _cleanup_temp_files(self):
        f = self.stderr_file
        self.stderr_file = None
        if f is not None:
            try:
                f.close()
            except Exception:
                pass
        for attr in ('cfg_path', 'stderr_path'):
            path = getattr(self, attr, None)
            setattr(self, attr, None)
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _on_job_finished(self, code):
        self.timer.stop()
        self.proc = None
        stopped = self.stop_requested
        self.stop_requested = False
        self._reset_idle()
        self._report_job_stderr(code)
        self._save_failures(job_finished=True, stopped=stopped, exit_code=code)
        self._cleanup_temp_files()
        if self.total > 0:
            self.progress.setValue(min(self.done, self.total))
        if self.summary:
            self.status_label.setText(('已停止：' if stopped else '整理完成：') + self.summary)
        elif stopped:
            self.status_label.setText(f'已停止：已完成 {self.done} 部，失败 {len(self.failed)} 部')
        else:
            self.status_label.setText(f'运行结束（退出码 {code}）：已完成 {self.done} 部，失败 {len(self.failed)} 部')

    def _finish_with_error(self, msg: str):
        self.timer.stop()
        self._stop_translation_server()
        self._reset_idle()
        self._cleanup_temp_files()
        self.status_label.setText(msg)
        QMessageBox.warning(self, '提示', msg)

    def _cleanup_after_job(self):
        self._stop_translation_server()
        self._cleanup_temp_files()

    def _reset_idle(self):
        self.state = 'idle'
        self.timer.stop()
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self._update_retry_button()

    def closeEvent(self, event):
        self.timer.stop()
        self._idle_timer.stop()
        was_running = self.proc is not None and self.proc.poll() is None
        if was_running:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self._stop_translation_server()
        if was_running:
            self._save_failures(job_finished=True, stopped=True)
        self._cleanup_temp_files()
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName('JavShelf')
    app.setApplicationVersion(__version__)
    app.setStyle('Fusion')
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
