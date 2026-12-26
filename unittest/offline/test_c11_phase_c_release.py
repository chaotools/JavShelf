"""C11 阶段 C 发布文档、CI、迁移结构与质量基准离线测试（phase_c_release）。"""
import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_PATH = REPO_ROOT / 'tools' / 'bench.py'


def _load_bench():
    spec = importlib.util.spec_from_file_location('javsp_bench_c11', BENCH_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_phase_c_docs_ci_and_quality_suites_present():
    phase_c = (REPO_ROOT / 'docs' / 'releases' / 'phase-c.md').read_text(encoding='utf-8')
    for keyword in ('C01', 'C02', 'C03', 'C04', 'C05', 'C06', 'C07', 'C08', 'C09', 'C10', 'C11',
                    '回切', '升级', '已知限制', '性能对照', '测试与验收', 'bounded_cache',
                    'cache_generation', 'commit_boundary', 'pipeline_limits',
                    'translation_dispatch', 'matcher_fallback', 'actor_registry',
                    'media_probe', 'naming_profiles', 'phase_c_release'):
        assert keyword in phase_c, f'阶段 C 发布说明缺少关键字: {keyword}'
    log = (REPO_ROOT / 'docs' / 'development-log-c.md').read_text(encoding='utf-8')
    for keyword in ('C01', 'C11', 'baseline_cg', '回切', '偏差说明', '验证'):
        assert keyword in log
    recovery = (REPO_ROOT / 'docs' / 'recovery.md').read_text(encoding='utf-8')
    for keyword in ('阶段 C', 'v4', 'actor_rename', 'media_streams', 'naming_profile'):
        assert keyword in recovery
    readme = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')
    assert '阶段 C' in readme and 'naming_profile' in readme and 'c_stage_quality' in readme

    workflow = (REPO_ROOT / '.github' / 'workflows' / 'test-basic-funcs.yml').read_text(
        encoding='utf-8')
    for name in ('test_phase_a_review.py', 'test_c02_bounded_cache.py',
                 'test_c03_cache_generation.py', 'test_c04_commit_boundary.py',
                 'test_c05_pipeline_limits.py', 'test_c06_translation_dispatch.py',
                 'test_c07_matcher_fallback.py', 'test_c08_actor_registry.py',
                 'test_c09_media_probe.py', 'test_c10_naming_profiles.py',
                 'test_c11_phase_c_release.py'):
        assert name in workflow
        assert (REPO_ROOT / 'unittest' / 'offline' / name).is_file(), name
    bench_source = BENCH_PATH.read_text(encoding='utf-8')
    assert 'c_stage_quality' in bench_source and 'cache_rounds' in bench_source
    cfg_text = (REPO_ROOT / 'config.yml').read_text(encoding='utf-8')
    assert 'naming_profile' in cfg_text and 'max_site_concurrency' in cfg_text


def test_migration_v4_tables_and_version(tmp_path):
    from javsp.storage import db as storage_db
    from javsp.storage.migrations import LIBRARY_LATEST_VERSION
    db = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    try:
        assert db.user_version() == LIBRARY_LATEST_VERSION
        tables = {row[0] for row in db.connection().execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {'works', 'items', 'parts', 'plans', 'field_state', 'file_changes',
                'runs', 'jobs', 'actions', 'events', 'watch_seen',
                'field_decisions', 'actors', 'actor_aliases', 'credits',
                'media_streams'} <= tables
    finally:
        db.close()


def test_c_stage_quality_benchmark_and_summary(tmp_path):
    bench = _load_bench()
    out = tmp_path / 'c_quality'
    record = bench.run_c_stage_quality(out_dir=out)
    assert record['scenario'] == 'c_stage_quality'
    assert record['ok'] is True
    checks = record['artifacts']['checks']
    for name in ('duplicate_hardlink', 'naming_jellyfin', 'probe_degrade',
                 'actors_no_auto_merge', 'pipeline_terminal_once'):
        assert checks[name] is True, name
    saved = json.loads((out / 'c_stage_quality_report.json').read_text(encoding='utf-8'))
    assert saved['ok'] is True
    summary = bench.render_summary([record])
    assert 'C 阶段质量样本' in summary and 'duplicate_hardlink' in summary
