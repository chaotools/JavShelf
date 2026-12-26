"""B08 样本库迁移与故障演练离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_maintenance_release.py
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_PATH = REPO_ROOT / 'tools' / 'bench.py'


def _load_bench():
    spec = importlib.util.spec_from_file_location('javsp_bench_b08', BENCH_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bench = _load_bench()


def test_library_drill_runs_full_round_and_writes_report(tmp_path):
    out = tmp_path / 'drill_out'
    record = bench.run_library_drill(out_dir=out)
    assert record['ok'] is True, record.get('failures') or record.get('error')
    assert record['scenario'] == 'library_drill'
    assert record['artifacts']['checks']
    assert all(record['artifacts']['checks'].values())
    checks = record['artifacts']['checks']
    for required in (
            'import_old_library', 'readonly_health', 'preview_no_media_write',
            'mount_disconnect_preserves_index', 'low_disk_blocked_before_write',
            'abrupt_exit_and_resume', 'undo_restores_previous_state',
            'unselected_files_and_history_verified'):
        assert checks.get(required) is True, f'演练步骤失败: {required}'
    steps = {s['name']: s for s in record['steps']}
    assert steps['import_old_library']['detail']['items'] == 2
    assert steps['import_old_library']['detail']['works'] == 1
    assert 'naming_deviation' in steps['readonly_health']['detail']['by_code']
    assert steps['abrupt_exit_and_resume']['detail']['interrupted'] is True
    assert steps['abrupt_exit_and_resume']['detail']['nfo_not_rewritten'] is True
    assert steps['unselected_files_and_history_verified']['detail']['video_unchanged'] is True
    assert steps['unselected_files_and_history_verified']['detail']['other_version_unchanged'] is True
    assert steps['unselected_files_and_history_verified']['detail']['v1_note_unchanged'] is True

    report_file = out / 'library_drill_report.json'
    assert report_file.is_file()
    saved = json.loads(report_file.read_text(encoding='utf-8'))
    assert saved['ok'] is True
    assert saved['steps'] == record['steps']


def test_library_drill_scenario_in_benchmark_outputs_summary_and_records(tmp_path):
    out = tmp_path / 'bench_out'
    result = bench.run_benchmark(
        scenarios=['library_drill'], repeat=1, warmup=0, out_dir=out)
    records = result['records']
    assert len(records) == 1
    assert records[0]['scenario'] == 'library_drill'
    assert records[0]['ok'] is True
    lines = (out / 'records.jsonl').read_text(encoding='utf-8').splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])['scenario'] == 'library_drill'
    summary = (out / 'summary.md').read_text(encoding='utf-8')
    assert '## 样本库迁移与故障演练（library_drill）' in summary
    assert 'abrupt_exit_and_resume' in summary
    assert 'undo_restores_previous_state' in summary
    assert (out / 'library_drill_report.json').is_file()


def test_bench_cli_accepts_library_drill_scenario(tmp_path):
    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8'}
    proc = subprocess.run(
        [sys.executable, str(BENCH_PATH), '--scenario', 'library_drill',
         '--repeat', '1', '--warmup', '0', '--out', str(tmp_path / 'cli_out')],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8',
        timeout=120, env=env)
    assert proc.returncode == 0, proc.stderr
    summary = (tmp_path / 'cli_out' / 'summary.md').read_text(encoding='utf-8')
    assert '样本库迁移与故障演练' in summary
    report = json.loads((tmp_path / 'cli_out' / 'library_drill_report.json').read_text(
        encoding='utf-8'))
    assert report['ok'] is True


def test_release_and_recovery_docs_present():
    recovery_doc = REPO_ROOT / 'docs' / 'recovery.md'
    phase_b = REPO_ROOT / 'docs' / 'releases' / 'phase-b.md'
    assert recovery_doc.is_file() and phase_b.is_file()
    recovery_text = recovery_doc.read_text(encoding='utf-8')
    for keyword in ('备份', '恢复', '回切', '保留期限', '中文路径', '重复编号',
                    '低磁盘', '手动改名', '强退', '样本库'):
        assert keyword in recovery_text, f'恢复文档缺少关键字: {keyword}'
    release_text = phase_b.read_text(encoding='utf-8')
    for keyword in ('B01', 'B02', 'B03', 'B04', 'B05', 'B06', 'B07', 'B08',
                    '回切', '升级', '已知限制', 'library_drill', '未决'):
        assert keyword in release_text, f'阶段 B 发布说明缺少关键字: {keyword}'
    readme = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')
    for keyword in ('--action', 'health', 'plan', 'apply', 'undo-plan',
                    'backup_retention_days', 'min_free_mib'):
        assert keyword in readme, f'README 缺少关键字: {keyword}'
    # 离线测试文件齐全
    offline = REPO_ROOT / 'unittest' / 'offline'
    for name in ('test_library_index.py', 'test_library_health.py', 'test_plan_diff.py',
                 'test_commit_journal.py', 'test_targeted_repair.py', 'test_resume_undo.py',
                 'test_maintenance_entry.py', 'test_maintenance_release.py'):
        assert (offline / name).is_file()
