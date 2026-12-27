"""A01 离线基准测试：验证 tools/bench.py 可复现、只用临时目录、不读取用户媒体目录。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_bench_baseline.py
"""
import copy
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_PATH = REPO_ROOT / 'tools' / 'bench.py'


def _load_bench():
    spec = importlib.util.spec_from_file_location('javsp_bench_tool', BENCH_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bench = _load_bench()


def _without_timing(records):
    cleaned = copy.deepcopy(records)
    for record in cleaned:
        record.pop('duration_ms', None)
        record.pop('stages_ms', None)
    return cleaned


def test_import_does_not_run_benchmark():
    proc = subprocess.run(
        [sys.executable, '-c', 'import tools.bench'],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8', timeout=120,
        env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ''


def test_cli_help_is_own_help():
    proc = subprocess.run(
        [sys.executable, str(BENCH_PATH), '--help'],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8', timeout=120,
        env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    assert proc.returncode == 0, proc.stderr
    assert '--scenario' in proc.stdout
    assert 'JavShelf 离线基准工具' in proc.stdout


def test_benchmark_rerun_is_reproducible(tmp_path):
    kwargs = dict(
        scenarios=['small_batch', 'fault_injection'],
        repeat=1, warmup=0, workers=[1, 3], include_hardlink=True)
    out_a, out_b = tmp_path / 'a', tmp_path / 'b'
    result_a = bench.run_benchmark(out_dir=out_a, **kwargs)
    result_b = bench.run_benchmark(out_dir=out_b, **kwargs)

    assert len(result_a['records']) == 4
    assert _without_timing(result_a['records']) == _without_timing(result_b['records'])
    for record in result_a['records']:
        manifest_name = Path(record['artifacts']['manifest_file']).name
        manifest_a = (out_a / 'manifests' / manifest_name).read_bytes()
        manifest_b = (out_b / 'manifests' / manifest_name).read_bytes()
        assert manifest_a == manifest_b

    lines = (out_a / 'records.jsonl').read_text(encoding='utf-8').splitlines()
    assert len(lines) == 4
    assert [json.loads(line) for line in lines] == result_a['records']
    small = [record for record in result_a['records']
             if record['scenario'] == 'small_batch' and not record['config']['hard_link']]
    assert len({record['artifacts']['manifest_sha256'] for record in small}) == 1
    assert len({record['artifacts']['fields_sha256'] for record in small}) == 1
    summary = (out_a / 'summary.md').read_text(encoding='utf-8')
    assert '| 场景 | workers | hard_link | 轮次 |' in summary
    assert '## 中位耗时' in summary


def test_small_batch_contract(tmp_path):
    out = tmp_path / 'out'
    result = bench.run_benchmark(
        scenarios=['small_batch'], repeat=1, warmup=0, workers=[3],
        include_hardlink=True, out_dir=out)
    records = {record['run_id']: record for record in result['records']}
    assert set(records) == {'small_batch_w3_hl0_r1', 'small_batch_w3_hl1_r1'}

    normal = records['small_batch_w3_hl0_r1']
    assert normal['artifacts']['movies_expected'] == 24
    assert normal['artifacts']['movies_completed'] == 24
    assert normal['failures'] == []
    assert normal['failure_types'] == {}
    assert normal['requests'] == {
        'total': 48,
        'crawler': {'javbus': 24},
        'download': 24,
        'translation': 0,
    }
    assert normal['crawler_stats'] == {'javbus': {'success': 24}}
    assert normal['artifacts']['counts'] == {
        'fanart': 24, 'json': 24, 'nfo': 24, 'poster': 24, 'video': 32,
    }
    assert normal['artifacts']['hardlink_group_count'] == 0
    assert normal['artifacts']['physical_bytes'] == normal['artifacts']['total_bytes']
    assert set(normal['stages_ms']) == {
        'scan', 'crawl', 'summary', 'translate', 'download', 'process', 'commit', 'finish'}
    for stage in ('scan', 'crawl', 'summary', 'download', 'process', 'commit', 'finish'):
        assert normal['stages_ms'][stage] > 0
    assert normal['stages_ms']['translate'] >= 0
    assert len(normal['artifacts']['fields']) == 24
    sample = normal['artifacts']['fields']['ABC-101']
    assert sample['title'] == 'Bench Title ABC-101'
    assert sample['actress'] == ['Actor']
    assert sample['cover'] == 'https://bench.invalid/cover/ABC-101.jpg'
    assert sample['nfo_title'] == 'ABC-101 Bench Title ABC-101'

    hardlink = records['small_batch_w3_hl1_r1']
    assert hardlink['artifacts']['movies_completed'] == 24
    assert hardlink['artifacts']['counts'] == {
        'fanart': 24, 'json': 24, 'nfo': 24, 'poster': 24,
        'source_video': 32, 'video': 32,
    }
    assert hardlink['artifacts']['hardlink_group_count'] == 32
    assert hardlink['artifacts']['physical_bytes'] < hardlink['artifacts']['total_bytes']
    manifest = json.loads(
        (out / hardlink['artifacts']['manifest_file']).read_text(encoding='utf-8'))
    assert len(manifest['hardlink_groups']) == 32
    for group in manifest['hardlink_groups']:
        assert len(group) == 2
        assert any(path.startswith('输入/') for path in group)
        assert any(path.startswith('#整理完成/') for path in group)


def test_fault_injection_records_failure_types(tmp_path):
    result = bench.run_benchmark(
        scenarios=['fault_injection'], repeat=1, warmup=0, out_dir=tmp_path / 'out')
    record = result['records'][0]
    assert record['artifacts']['movies_expected'] == 8
    assert record['artifacts']['movies_completed'] == 4
    assert record['requests'] == {
        'total': 15,
        'crawler': {'javbus': 10},
        'download': 5,
        'translation': 0,
    }
    assert record['crawler_stats'] == {
        'javbus': {'network_error': 1, 'not_found': 1, 'success': 6},
    }
    failures = {item['id']: item['type'] for item in record['failures']}
    assert failures == {
        'ABC-104': 'crawler_no_result',
        'ABC-106': 'crawler_no_result',
        'ABC-107': 'cover_download_failed',
        'ABC-108': 'summary_failed',
    }
    assert record['failure_types'] == {
        'cover_download_failed': 1,
        'crawler_no_result': 2,
        'summary_failed': 1,
    }
    assert sorted(record['artifacts']['fields']) == ['ABC-101', 'ABC-102', 'ABC-103', 'ABC-105']


def test_benchmark_ignores_user_media_and_restores_state(tmp_path, monkeypatch):
    from javsp import __main__ as javsp_main
    from javsp.config import Cfg

    cfg = Cfg()
    sentinel = tmp_path / '私人媒体库'
    sentinel.mkdir()
    (sentinel / 'ABC-999.mp4').write_bytes(b'user media')
    before = sorted(p.relative_to(sentinel).as_posix() for p in sentinel.rglob('*'))
    monkeypatch.setitem(vars(cfg.scanner), 'input_directory', sentinel)
    monkeypatch.setitem(vars(cfg.other), 'workers', 7)
    old_cwd = os.getcwd()
    old_download = javsp_main.download
    old_site_module = sys.modules.get('javsp.web.javbus')

    out = tmp_path / 'out'
    bench.run_benchmark(
        scenarios=['fault_injection'], repeat=1, warmup=0, out_dir=out)

    assert os.getcwd() == old_cwd
    assert Cfg().other.workers == 7
    assert Cfg().scanner.input_directory == sentinel
    assert javsp_main.download is old_download
    assert sys.modules.get('javsp.web.javbus') is old_site_module
    assert sorted(p.relative_to(sentinel).as_posix() for p in sentinel.rglob('*')) == before
    raw = (out / 'records.jsonl').read_text(encoding='utf-8')
    assert str(sentinel) not in raw
    assert 'ABC-999' not in raw


def test_cli_writes_outputs(tmp_path):
    out = tmp_path / 'cli'
    code = bench.main([
        '--scenario', 'fault_injection', '--repeat', '1', '--warmup', '0', '--out', str(out)])
    assert code == 0
    lines = (out / 'records.jsonl').read_text(encoding='utf-8').splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])['scenario'] == 'fault_injection'
    assert (out / 'summary.md').is_file()
    assert list((out / 'manifests').glob('fault_injection_*.json'))
