"""B07 CLI 与原 GUI 维护入口离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_maintenance_entry.py
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _maintenance_helpers import tree_hashes

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_config(tmp_path, root, state_dir):
    cfg_data = yaml.safe_load((REPO_ROOT / 'config.yml').read_text(encoding='utf-8'))
    cfg_data['scanner']['input_directory'] = str(root)
    cfg_data['scanner']['manual'] = False
    cfg_data['scanner']['only_ids'] = []
    cfg_data['storage']['state_dir'] = str(state_dir)
    cfg_data['storage']['cache_enabled'] = False
    cfg_data['translator']['engine'] = None
    cfg_data['maintenance']['min_free_mib'] = 0
    cfg_data['summarizer']['extra_fanarts']['scrap_interval'] = 'PT0S'
    cfg_path = tmp_path / 'config.yml'
    cfg_path.write_text(yaml.safe_dump(cfg_data, allow_unicode=True, sort_keys=False),
                        encoding='utf-8')
    return cfg_path


def _run_javsp(args, cwd=REPO_ROOT, timeout=120):
    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'QT_QPA_PLATFORM': 'offscreen'}
    return subprocess.run(
        [sys.executable, '-m', 'javsp', *args], cwd=cwd, capture_output=True, text=True,
        encoding='utf-8', timeout=timeout, env=env)


def _normalize_actions(plan):
    result = []
    for action in plan.get('actions') or []:
        fields = tuple(sorted(
            (f.get('field'), str(f.get('current')), str(f.get('proposed')))
            for f in action.get('fields') or []))
        paths = tuple(sorted(
            (p.get('kind'), p.get('change'), p.get('src'), p.get('dst'), p.get('path'))
            for p in action.get('paths') or []))
        result.append((action.get('type'), action.get('item_id'), fields, paths))
    return sorted(result)


def test_cli_maintenance_actions_and_undo_end_to_end(tmp_path):
    # 直接构造临时库（CLI 子进程使用独立配置，不依赖 pytest monkeypatch）
    root = tmp_path / 'lib'
    folder = root / '#整理完成' / '演员甲' / '[ABC-123] 旧名字'
    folder.mkdir(parents=True)
    (folder / 'ABC-123.mp4').write_bytes(b'cli-video' * 10)
    from _maintenance_helpers import default_metadata, default_nfo, save_jpeg
    (folder / 'movie.json').write_text(
        json.dumps(default_metadata(), ensure_ascii=False), encoding='utf-8')
    (folder / 'movie.nfo').write_text(default_nfo(extra_xml='<custom>keep-me</custom>'),
                                       encoding='utf-8')
    save_jpeg(folder / 'poster.jpg', color=(10, 20, 30), size=(140, 200))
    save_jpeg(folder / 'fanart.jpg')
    state_dir = tmp_path / 'state'
    cfg_path = _write_config(tmp_path, root, state_dir)
    before = tree_hashes(root)

    # 旧命令/帮助仍可用
    help_proc = _run_javsp(['-h'])
    assert help_proc.returncode == 0 and 'usage: JavShelf' in help_proc.stdout

    # 体检（只读）
    health_proc = _run_javsp(['-c', str(cfg_path), '--action', 'health', '--json'])
    assert health_proc.returncode == 0, health_proc.stderr
    health = json.loads(health_proc.stdout)
    assert health['available'] is True and health['summary']['items'] == 1
    assert tree_hashes(root) == before

    # 预览计划（仅改名，不调用模型/网络）
    plan_proc = _run_javsp(['-c', str(cfg_path), '--action', 'plan', '--only', 'rename', '--json'])
    assert plan_proc.returncode == 0, plan_proc.stderr
    plan = json.loads(plan_proc.stdout)
    assert [a['type'] for a in plan['actions']] == ['rename']
    assert tree_hashes(root) == before
    plan_id = plan['plan_id']

    # 应用计划
    apply_proc = _run_javsp(['-c', str(cfg_path), '--action', 'apply',
                              '--plan-id', plan_id, '--json'])
    assert apply_proc.returncode == 0, apply_proc.stdout + apply_proc.stderr
    applied = json.loads(apply_proc.stdout)
    assert applied['ok'] and applied['status'] == 'applied'
    new_folder = root / '#整理完成' / '演员甲' / '[ABC-123] 中文标题'
    assert new_folder.is_dir() and not folder.exists()

    # 历史包含计划/运行/动作
    history_proc = _run_javsp(['-c', str(cfg_path), '--action', 'history', '--json'])
    assert history_proc.returncode == 0, history_proc.stderr
    history = json.loads(history_proc.stdout)
    assert any(p['plan_id'] == plan_id and p['status'] == 'applied'
               for p in history['plans'])
    assert any(r['kind'] == 'apply' for r in history['runs'])

    # 撤销预览不改媒体；确认撤销恢复旧目录并记录新历史
    preview_proc = _run_javsp(['-c', str(cfg_path), '--action', 'undo-plan',
                                '--plan-id', plan_id, '--dry-run', '--json'])
    assert preview_proc.returncode == 0, preview_proc.stderr
    preview = json.loads(preview_proc.stdout)
    assert preview['undoable'] is True and preview['status'] == 'ready'
    assert new_folder.is_dir()
    undo_proc = _run_javsp(['-c', str(cfg_path), '--action', 'undo-plan',
                             '--plan-id', plan_id, '--json'])
    assert undo_proc.returncode == 0, undo_proc.stdout + undo_proc.stderr
    undo_result = json.loads(undo_proc.stdout)
    assert undo_result['ok'] and undo_result['status'] == 'applied'
    assert folder.is_dir() and not new_folder.exists()
    assert tree_hashes(root) == before


def test_cli_and_gui_same_snapshot_same_actions_and_cancel_preview(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    # 在进程内构造库与配置
    root = tmp_path / 'lib'
    folder = root / '#整理完成' / '演员甲' / '[ABC-123] 旧名字'
    folder.mkdir(parents=True)
    (folder / 'ABC-123.mp4').write_bytes(b'gui-video' * 10)
    from _maintenance_helpers import default_metadata, default_nfo, save_jpeg
    (folder / 'movie.json').write_text(
        json.dumps(default_metadata(), ensure_ascii=False), encoding='utf-8')
    (folder / 'movie.nfo').write_text(default_nfo(extra_xml='<custom>keep-me</custom>'),
                                       encoding='utf-8')
    save_jpeg(folder / 'poster.jpg', color=(10, 20, 30), size=(140, 200))
    save_jpeg(folder / 'fanart.jpg')
    state_dir = tmp_path / 'state'
    app_dir = tmp_path / 'gui_app'
    app_dir.mkdir()
    cfg_path = _write_config(app_dir, root, state_dir)
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(app_dir))
    before = tree_hashes(root)

    selected = ['fanart', 'thumbs', 'rename']
    cli_proc = _run_javsp(['-c', str(cfg_path), '--action', 'plan',
                           '--only', ','.join(selected), '--json'])
    assert cli_proc.returncode == 0, cli_proc.stderr
    cli_plan = json.loads(cli_proc.stdout)
    assert tree_hashes(root) == before

    pytest_mod = __import__('pytest')
    pytest_mod.importorskip('PySide6.QtWidgets')
    from javsp import gui
    app = gui.QApplication.instance() or gui.QApplication([])
    win = gui.MainWindow()
    try:
        gui_plan = win.preview_maintenance(folder=str(root), selected=selected)
        assert gui_plan is not None
        assert tree_hashes(root) == before
        assert _normalize_actions(gui_plan) == _normalize_actions(cli_plan)
        log_text = win.log_view.toPlainText()
        for keyword in ('计划:', '风险', '预计请求', '预计耗时', '路径:'):
            assert keyword in log_text
        # 取消预览后无媒体变化
        assert win.cancel_maintenance_preview() is True
        assert win.maintenance_plan is None
        assert tree_hashes(root) == before

        # 原“仅补图/仅更新头像”按钮映射到统一维护动作名
        captured = {}
        monkeypatch.setattr(win, 'preview_maintenance',
                            lambda **kw: captured.update(kw) or None)
        monkeypatch.setattr(win, '_on_job_finished', lambda code: captured.update(code=code))
        win.last_run = {'folder': str(root), 'input_dir': str(root), 'mode': 'fill_fanarts'}
        win._run_legacy_maintenance(folder, 'fill_fanarts', None)
        assert captured.get('selected') == ['fanart']
        captured.clear()
        win._run_legacy_maintenance(folder, 'update_thumbs', None)
        assert captured.get('selected') == ['thumbs']

        # GUI 体检入口
        report = win.health_maintenance(folder=str(root))
        assert report['available'] is True and report['summary']['items'] == 1
    finally:
        win.deleteLater()
        app.processEvents()
