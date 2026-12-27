"""A08 加速版本发布验收离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_acceleration_release.py
覆盖旧 YAML/环境变量/CLI/GUI、策略与缓存基准、站点汇总和发布文档。
"""
import importlib.util
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from PIL import Image

from javsp import __main__ as main
from javsp.config import Cfg, CrawlerID
from javsp.crawler import strategy as strategy_mod
from javsp.file import scan_movies

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_PATH = REPO_ROOT / 'tools' / 'bench.py'


def _load_bench():
    spec = importlib.util.spec_from_file_location('javsp_bench_release', BENCH_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bench = _load_bench()


def _run_python(code, args=(), env=None):
    proc = subprocess.run(
        [sys.executable, '-c', code, *args],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8', timeout=120,
        env=env or {**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    return proc


def test_legacy_yaml_and_env_overrides_and_cli_help(tmp_path):
    cfg_data = yaml.safe_load((REPO_ROOT / 'config.yml').read_text(encoding='utf-8'))
    cfg_data['crawler'].pop('strategy', None)
    cfg_data.pop('storage', None)
    cfg_data.pop('translation_runtime', None)
    legacy = tmp_path / 'legacy-config.yml'
    legacy.write_text(yaml.safe_dump(cfg_data, allow_unicode=True), encoding='utf-8')
    code = (
        "import sys; sys.argv=['javsp','-c',sys.argv[1]]; "
        "from javsp.config import Cfg; c=Cfg(); "
        "print(c.crawler.strategy, c.storage.cache_enabled, c.translation_runtime.max_inflight, "
        "c.translation_runtime.idle_minutes)"
    )
    proc = _run_python(code, [str(legacy)])
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == 'full False 1 10'

    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8',
           'JAVSP_crawler.strategy': 'fast',
           'JAVSP_storage.cache_enabled': 'true',
           'JAVSP_translation_runtime.idle_minutes': '2'}
    proc = _run_python(code, [str(legacy)], env=env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == 'fast True 1 2'

    help_proc = subprocess.run(
        [sys.executable, '-m', 'javsp', '-h'], cwd=REPO_ROOT,
        capture_output=True, text=True, encoding='utf-8', timeout=120,
        env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    assert help_proc.returncode == 0
    assert 'usage: JavShelf' in help_proc.stdout


@pytest.fixture
def entry_sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Cfg()
    cover = tmp_path / 'cover.jpg'
    Image.new('RGB', (160, 120), (40, 110, 180)).save(cover)
    for owner, name, value in [
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'manual', False),
        (cfg.scanner, 'only_ids', []),
        (cfg.scanner, 'input_directory', tmp_path),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'hard_link', False),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.translator, 'engine', None),
        (cfg.other, 'workers', 1),
        (cfg.network, 'retry', 1),
        (cfg.crawler, 'strategy', 'balanced'),
        (cfg.storage, 'cache_enabled', True),
        (cfg.storage, 'cache_refresh', False),
        (cfg.storage, 'state_dir', tmp_path / 'state'),
    ]:
        monkeypatch.setitem(vars(owner), name, value)
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal', [CrawlerID.javbus])

    def parse_data(info):
        info.title = 'Title'
        info.actress = ['Actor']
        info.cover = str(cover)
        info.genre = ['Drama']
        info.plot = 'Plot'

    monkeypatch.setitem(sys.modules, 'javsp.web.javbus', SimpleNamespace(parse_data=parse_data))
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    monkeypatch.setattr(main, 'import_crawlers', lambda: None)
    monkeypatch.setattr(main, 'setup_logging', lambda: None)
    monkeypatch.setattr(main.colorama, 'init', lambda **kw: None)
    monkeypatch.setenv('JAVSP_EVENTS_FILE', str(tmp_path / 'events.jsonl'))
    main.reset_crawler_stats()
    strategy_mod.reset_metrics()
    try:
        yield tmp_path
    finally:
        main.reset_crawler_stats()
        strategy_mod.reset_metrics()


def test_cli_entry_runs_with_strategy_cache_and_logs_site_summary(
        entry_sandbox, caplog, monkeypatch):
    lib = entry_sandbox / 'lib'
    folder = lib / '输入' / 'ABC-123'
    folder.mkdir(parents=True)
    (folder / 'ABC-123.mp4').write_bytes(b'video')
    monkeypatch.setitem(vars(Cfg().scanner), 'input_directory', lib)
    os.chdir(lib)
    caplog.set_level(logging.INFO, logger='main')
    with pytest.raises(SystemExit) as result:
        main.entry()
    assert result.value.code == 0
    assert (lib / '#整理完成' / 'Actor' / '[ABC-123] Title' / 'movie.nfo').is_file()
    state_dir = entry_sandbox / 'state'
    assert (state_dir / 'cache.db').is_file()
    assert any('站点汇总' in record.message for record in caplog.records)
    events = (entry_sandbox / 'events.jsonl').read_text(encoding='utf-8')
    assert 'javbus' in events and 'cache' in events


def test_strategy_and_cache_benchmark_contract(tmp_path):
    out = tmp_path / 'out'
    result = bench.run_benchmark(
        scenarios=['strategy_compare', 'cache_rounds'], repeat=1, warmup=0, out_dir=out)
    records = {record['run_id']: record for record in result['records']}
    assert set(records) == {
        'strategy_compare_full_r1', 'strategy_compare_balanced_r1',
        'strategy_compare_fast_r1', 'cache_rounds_disabled_r1',
        'cache_rounds_cold_r1', 'cache_rounds_hot_r1',
    }
    movies = 8
    full = records['strategy_compare_full_r1']
    balanced = records['strategy_compare_balanced_r1']
    fast = records['strategy_compare_fast_r1']
    assert full['requests']['crawler'] == {
        'javbus': movies, 'javdb': movies, 'javlib': movies, 'jav321': movies}
    assert balanced['requests']['crawler'] == {'javbus': movies, 'javdb': movies}
    assert fast['requests']['crawler'] == {'javbus': movies}
    assert full['artifacts']['fields_sha256'] == balanced['artifacts']['fields_sha256']
    assert full['artifacts']['fields_sha256'] != fast['artifacts']['fields_sha256']
    assert all(item['score'] == '8.50' for item in full['artifacts']['fields'].values())
    assert all(item['score'] == '8.50' for item in balanced['artifacts']['fields'].values())
    assert all(item['score'] is None for item in fast['artifacts']['fields'].values())
    full_crawl = sum(full['requests']['crawler'].values())
    balanced_crawl = sum(balanced['requests']['crawler'].values())
    assert balanced_crawl <= full_crawl * 0.75
    for record in (full, balanced, fast):
        assert record['artifacts']['movies_completed'] == movies
        assert 'site_summary' in record
        assert set(record['site_summary']) == set(record['requests']['crawler'])
    assert balanced['site_summary']['javbus']['fields']

    disabled = records['cache_rounds_disabled_r1']
    cold = records['cache_rounds_cold_r1']
    hot = records['cache_rounds_hot_r1']
    assert disabled['requests']['total'] == 16
    assert cold['requests']['total'] == 16
    assert hot['requests']['total'] == 0
    assert disabled['cache_stats'] is None
    assert cold['cache_stats']['site_miss'] == movies
    assert cold['cache_stats']['site_write'] == movies
    assert cold['cache_stats']['image_miss'] == movies
    assert cold['cache_stats']['image_write'] == movies
    assert hot['cache_stats']['site_hit'] == movies
    assert hot['cache_stats']['image_hit'] == movies
    assert disabled['artifacts']['fields_sha256'] == cold['artifacts']['fields_sha256']
    assert cold['artifacts']['fields_sha256'] == hot['artifacts']['fields_sha256']
    assert disabled['artifacts']['manifest_sha256'] == cold['artifacts']['manifest_sha256']
    assert cold['artifacts']['manifest_sha256'] == hot['artifacts']['manifest_sha256']
    assert hot['site_summary']['javbus']['cache_hits'] == movies
    assert cold['site_summary']['javbus']['cache_misses'] == movies

    summary = (out / 'summary.md').read_text(encoding='utf-8')
    assert '## 站点汇总（策略与缓存场景）' in summary
    assert 'strategy_compare' in summary and 'cache_rounds' in summary


def test_site_summary_records_supplements_and_cache_hits(caplog, monkeypatch):
    cfg = Cfg()
    monkeypatch.setitem(vars(cfg.crawler), 'strategy', 'fast')
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal',
                        [CrawlerID.javbus, CrawlerID.javdb])
    monkeypatch.setitem(vars(cfg.network), 'retry', 1)
    calls = []

    def bus(info):
        calls.append('javbus')
        info.title = 'Bus'

    def db(info):
        calls.append('javdb')
        info.title, info.cover = 'DB', 'https://x/db.jpg'

    monkeypatch.setitem(sys.modules, 'javsp.web.javbus', SimpleNamespace(parse_data=bus))
    monkeypatch.setitem(sys.modules, 'javsp.web.javdb', SimpleNamespace(parse_data=db))
    strategy_mod.reset_metrics()
    main.reset_crawler_stats()
    try:
        result = main.parallel_crawler(main.Movie('ABC-123'))
        assert sorted(calls) == ['javbus', 'javdb']
        summary = strategy_mod.global_metrics().site_summary()
        assert summary['javdb']['supplements'] == 1
        caplog.set_level(logging.INFO, logger='javsp.crawler.strategy')
        strategy_mod.log_site_summary()
        assert any('站点汇总' in record.message and '补抓1' in record.message
                   for record in caplog.records)
        assert result
    finally:
        strategy_mod.reset_metrics()
        main.reset_crawler_stats()


def test_gui_strategy_and_refresh_controls(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    cfg_data = yaml.safe_load((REPO_ROOT / 'config.yml').read_text(encoding='utf-8'))
    cfg_data['crawler']['strategy'] = 'fast'
    cfg_data['storage']['cache_enabled'] = True
    cfg_data['storage']['cache_refresh'] = True
    cfg_data['translation_runtime']['max_inflight'] = 2
    (tmp_path / 'config.yml').write_text(
        yaml.safe_dump(cfg_data, allow_unicode=True, sort_keys=False), encoding='utf-8')
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(tmp_path))
    pytest.importorskip('PySide6.QtWidgets')
    from javsp import gui

    app = gui.QApplication.instance() or gui.QApplication([])
    win = gui.MainWindow()
    try:
        assert win.strategy_combo.currentData() == 'fast'
        assert win.cache_check.isChecked() is True
        assert win.refresh_check.isChecked() is True
        assert win.translation_service.max_inflight == 2
        win.strategy_combo.setCurrentIndex(win.strategy_combo.findData('balanced'))
        win.refresh_check.setChecked(False)
        cfg_path = win._prepare_config(tmp_path / 'lib', False)
        prepared = yaml.safe_load(Path(cfg_path).read_text(encoding='utf-8'))
        assert prepared['crawler']['strategy'] == 'balanced'
        assert prepared['storage']['cache_enabled'] is True
        assert prepared['storage']['cache_refresh'] is False
        assert prepared['translation_runtime']['max_inflight'] == 2
        assert prepared['scanner']['input_directory'] == str(tmp_path / 'lib')
        os.remove(cfg_path)

        # 维护模式禁用策略/缓存控制
        win.fill_fanarts_check.setChecked(True)
        assert win.strategy_combo.isEnabled() is False
        assert win.cache_check.isEnabled() is False
        assert win.refresh_check.isEnabled() is False
    finally:
        win.deleteLater()
        app.processEvents()


def test_release_docs_and_readme_present():
    release_doc = REPO_ROOT / 'docs' / 'releases' / 'phase-a.md'
    assert release_doc.is_file()
    text = release_doc.read_text(encoding='utf-8')
    for keyword in ('策略', '缓存', '冷启动', '热缓存', '回切', '均衡', '限制'):
        assert keyword in text
    readme = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')
    for keyword in ('crawler.strategy', 'cache_enabled', 'cache_refresh', 'translation_runtime'):
        assert keyword in readme
