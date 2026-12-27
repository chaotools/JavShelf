"""V07 打包产物专项：五轮业务整理、故障边界、缺模块反例与 GUI 离屏存活。

构建目录必须通过 JAVSP_EXE_DIR 显式传入；发布任务同时设置 JAVSP_REQUIRE_EXE=1，
缺少产物时失败而非跳过。普通源码环境未传入产物目录时明确跳过打包专项。
"""
from __future__ import annotations

import csv
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
EXE_ENV = 'JAVSP_EXE_DIR'
REQUIRE_ENV = 'JAVSP_REQUIRE_EXE'
FC2_ID = 'FC2-1879420'


def _resolve_exe_dir(env=None):
    env = os.environ if env is None else env
    required = str(env.get(REQUIRE_ENV, '')).strip().lower() in ('1', 'true', 'yes', 'on')
    raw = env.get(EXE_ENV)
    if not raw:
        message = (f'未指定打包产物目录 {EXE_ENV}；普通源码环境跳过 EXE 专项，'
                   f'发布任务必须设置 {REQUIRE_ENV}=1 与 {EXE_ENV}')
        if required:
            pytest.fail(message)
        pytest.skip(message)
    exe_dir = Path(raw).expanduser().resolve()
    exe = exe_dir / 'JavShelf.exe'
    gui = exe_dir / 'JavShelf-GUI.exe'
    if not exe.is_file() or not gui.is_file():
        pytest.fail(f'打包产物缺失或目录错误: {exe_dir}（需要 JavShelf.exe 与 JavShelf-GUI.exe）')
    return exe_dir


@pytest.fixture(scope='session')
def exe_dir():
    directory = _resolve_exe_dir()
    # 显式验证路径确实来自本轮传入的构建目录
    assert Path(os.environ[EXE_ENV]).expanduser().resolve() == directory
    return directory


def _jpeg_bytes(color=(40, 110, 180), size=(160, 120)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG')
    return buf.getvalue()


def _write_mirror(path: Path, title: str, *, cover_bytes=None, with_pics=True):
    path.mkdir(parents=True, exist_ok=True)
    (path / 'cover.jpg').write_bytes(cover_bytes if cover_bytes is not None else _jpeg_bytes())
    slides = ['cover.jpg']
    if with_pics:
        for name, color in (('pic1.jpg', (180, 60, 40)), ('pic2.jpg', (40, 160, 80))):
            (path / name).write_bytes(_jpeg_bytes(color, (120, 80)))
            slides.append(name)
    slide_html = ''.join(f'<li><img src="{name}"></li>' for name in slides)
    html = (
        '<html><head><meta charset="utf-8"></head><body><div class="col-sm-8">'
        f'<h3>{title}</h3>'
        '<h5><strong>影片评分</strong>85</h5>'
        '<h5><strong>资源参数</strong>无码</h5>'
        '<h5><strong>卖家信息</strong><a>shop</a></h5>'
        '<h5><strong>女优名字</strong><a>Actor</a></h5>'
        f'<ul class="slides">{slide_html}</ul></div></body></html>'
    )
    (path / f'{FC2_ID}.html').write_text(html, encoding='utf-8')


def _base_config(library: Path, mirror: Path, state_dir: Path, *, cache_enabled=False,
                 cache_refresh=False, only_missing=False, update_actor_thumbs=False,
                 extra_enabled=False):
    cfg = yaml.safe_load((REPO_ROOT / 'config.yml').read_text(encoding='utf-8'))
    cfg['scanner'].update(input_directory=str(library), manual=False, minimum_size=0,
                          only_ids=[], skip_nfo_dir=True)
    cfg['crawler']['selection'] = {
        key: (['fc2fan'] if key == 'fc2' else [])
        for key in cfg['crawler']['selection']
    }
    cfg['crawler'].update(fc2fan_local_path=str(mirror), sleep_after_scraping='PT0S')
    cfg['translator']['engine'] = None
    cfg['storage'].update(cache_enabled=bool(cache_enabled),
                          cache_refresh=bool(cache_refresh), state_dir=str(state_dir))
    cfg['network'].update(proxy_server=None, proxy_free={}, retry=1, timeout='PT5S')
    cfg['other'].update(workers=1, update_actor_thumbs=bool(update_actor_thumbs),
                        max_site_concurrency=0)
    cfg['summarizer']['move_files'] = True
    cfg['summarizer']['cover']['crop']['engine'] = None
    cfg['summarizer']['cover']['add_label'] = False
    cfg['summarizer']['path']['hard_link'] = False
    cfg['summarizer']['path']['naming_profile'] = 'default'
    cfg['summarizer']['extra_fanarts'].update(
        enabled=bool(extra_enabled), only_missing=bool(only_missing),
        scrap_interval='PT0S')
    cfg['maintenance'].update(min_free_mib=0)
    return cfg


def _write_config(path: Path, cfg) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding='utf-8')
    return path


def _clean_env(sandbox: Path, extra=None):
    system_root = os.environ.get('SystemRoot', r'C:\Windows')
    temp_dir = sandbox / 'Temp'
    local_app = sandbox / 'LocalAppData'
    app_data = sandbox / 'AppData'
    xdg = sandbox / 'XdgData'
    profile = sandbox / 'UserProfile'
    for directory in (temp_dir, local_app, app_data, xdg, profile):
        directory.mkdir(parents=True, exist_ok=True)
    env = {
        'SYSTEMROOT': system_root,
        'WINDIR': os.environ.get('WINDIR', system_root),
        'COMSPEC': os.environ.get('COMSPEC', os.path.join(system_root, 'System32', 'cmd.exe')),
        'PATHEXT': os.environ.get('PATHEXT', '.COM;.EXE;.BAT;.CMD'),
        'PATH': os.path.join(system_root, 'System32') + os.pathsep + system_root,
        'TEMP': str(temp_dir),
        'TMP': str(temp_dir),
        'LOCALAPPDATA': str(local_app),
        'APPDATA': str(app_data),
        'XDG_DATA_HOME': str(xdg),
        'USERPROFILE': str(profile),
        'QT_QPA_PLATFORM': 'offscreen',
    }
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def _run_exe(exe_dir: Path, args, cwd: Path, env, timeout=120):
    cwd.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [str(exe_dir / 'JavShelf.exe'), *args], cwd=str(cwd), env=env,
        capture_output=True, timeout=timeout)
    stdout = proc.stdout.decode('utf-8', errors='replace')
    stderr = proc.stderr.decode('utf-8', errors='replace')
    log_path = cwd / 'JavShelf.log'
    log_text = log_path.read_text(encoding='utf-8', errors='replace') if log_path.is_file() else ''
    return SimpleNamespace(returncode=proc.returncode, stdout=stdout, stderr=stderr,
                           log=log_text, output=stdout + '\n' + stderr + '\n' + log_text)


def _make_library(root: Path, payload: bytes):
    source = root / '输入 目录' / FC2_ID / f'{FC2_ID}.mp4'
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(payload)
    return source


def _find_output(library: Path):
    dirs = [p for p in library.glob('#整理完成/*/*') if p.is_dir()]
    return dirs


def _db_summary(state_dir: Path):
    path = state_dir / 'library.db'
    if not path.is_file():
        return {'exists': False}
    conn = sqlite3.connect(path)
    try:
        actions = conn.execute(
            'SELECT status, action_type FROM actions ORDER BY created_at, rowid').fetchall()
        changes = conn.execute(
            'SELECT status, change_type FROM file_changes ORDER BY created_at, rowid').fetchall()
        event_counts = {}
        for event, status, count in conn.execute(
                'SELECT event, status, COUNT(*) FROM events GROUP BY event, status'):
            event_counts[(event, status)] = count
        return {
            'exists': True,
            'user_version': conn.execute('PRAGMA user_version').fetchone()[0],
            'integrity': conn.execute('PRAGMA integrity_check').fetchone()[0],
            'actions': actions,
            'changes': changes,
            'event_counts': event_counts,
        }
    finally:
        conn.close()


def _parse_nfo(path: Path):
    root = ET.fromstring(path.read_text(encoding='utf-8'))
    return {
        'title': root.findtext('title'),
        'uniqueid': root.findtext('uniqueid'),
        'actors': [el.findtext('name') for el in root.findall('actor')],
        'thumbs': [el.findtext('thumb') for el in root.findall('actor')],
    }


def test_javsp_exe_help(exe_dir):
    env = _clean_env(Path(os.environ.get('TEMP', '.')) / 'javsp_help_env')
    result = _run_exe(exe_dir, ['-h'], Path(os.environ.get('TEMP', '.')) / 'javsp_help_cwd', env,
                      timeout=60)
    assert result.returncode == 0, result.output[-1500:]
    assert 'usage: JavShelf' in result.output and '汇总多站点数据' in result.output


def test_javshelf_product(exe_dir, tmp_path):
    result = _run_exe(exe_dir, ['--version'], tmp_path, _clean_env(tmp_path / 'env'))
    assert result.returncode == 0
    assert 'JavShelf ' in result.output
    assert (exe_dir / 'image' / 'JavShelf.ico').is_file()
    assert not (exe_dir / 'JavSP.exe').exists()


def test_missing_artifact_policy(tmp_path):
    """发布任务缺产物必须失败；普通源码环境未指定产物时明确跳过。"""
    env = dict(os.environ)
    env.pop(EXE_ENV, None)
    env.pop(REQUIRE_ENV, None)
    node = f'{Path(__file__).resolve()}::test_javsp_exe_help'
    base_cmd = [sys.executable, '-m', 'pytest', '-q', '-rs', node, '-p', 'no:cacheprovider']
    skipped = subprocess.run(base_cmd, cwd=str(tmp_path), env=env,
                             capture_output=True, text=True, timeout=90)
    assert skipped.returncode == 0, skipped.stdout + skipped.stderr
    assert '1 skipped' in skipped.stdout and 'JAVSP_EXE_DIR' in skipped.stdout
    missing = dict(env, **{REQUIRE_ENV: '1', EXE_ENV: str(tmp_path / 'missing-dist')})
    failed = subprocess.run(base_cmd, cwd=str(tmp_path), env=missing,
                            capture_output=True, text=True, timeout=90)
    assert failed.returncode != 0, failed.stdout + failed.stderr
    assert '1 skipped' not in failed.stdout
    assert '打包产物缺失' in (failed.stdout + failed.stderr)


def test_five_rounds_titles_cache_mirror_and_force_refresh(tmp_path, exe_dir):
    sandbox = tmp_path / '五轮 业务'
    state = sandbox / '状态 目录'
    mirror1 = sandbox / '镜像 一'
    mirror2 = sandbox / '镜像 二'
    _write_mirror(mirror1, 'First')
    _write_mirror(mirror2, 'Second')
    rounds = [
        ('r1_old_config', mirror1, False, False, 'First'),
        ('r2_cache_cold', mirror1, True, False, 'First'),
        ('r3_cache_hot', mirror1, True, False, 'First'),
        ('r4_switch_refresh', mirror2, True, True, 'Second'),
        ('r5_cache_second', mirror2, True, False, 'Second'),
    ]
    titles = []
    cache_modes = []
    for index, (name, mirror, cache_enabled, refresh, expected_title) in enumerate(rounds, start=1):
        if name == 'r3_cache_hot':
            # 同路径镜像内容改成 Changed：命中缓存时应仍输出 First
            _write_mirror(mirror1, 'Changed')
        library = sandbox / f'库 {index}' / '媒体 库'
        payload = f'第{index}轮视频-{expected_title}-中文内容'.encode('utf-8')
        source = _make_library(library, payload)
        config = _write_config(
            sandbox / f'配置 第{index}轮.yml',
            _base_config(library, mirror, state, cache_enabled=cache_enabled,
                         cache_refresh=refresh))
        events_file = sandbox / f'events-round{index}.jsonl'
        cwd = sandbox / f'工作目录 {index}'
        env = _clean_env(sandbox / '运行环境', {'JAVSP_EVENTS_FILE': events_file})
        result = _run_exe(exe_dir, ['-c', str(config)], cwd, env)
        assert result.returncode == 0, (name, result.output[-2000:])
        outputs = _find_output(library)
        assert len(outputs) == 1, (name, outputs)
        folder = outputs[0]
        assert folder.name == f'[{FC2_ID}] {expected_title}'
        moved = folder / f'{FC2_ID}.mp4'
        assert moved.read_bytes() == payload and not source.exists()
        nfo = folder / 'movie.nfo'
        assert nfo.is_file()
        fields = _parse_nfo(nfo)
        assert fields['title'] == f'{FC2_ID} {expected_title}'
        assert fields['uniqueid'] == FC2_ID and fields['actors'] == ['Actor']
        sidecar = json.loads((folder / 'movie.json').read_text(encoding='utf-8'))
        assert sidecar['title'] == expected_title and sidecar['dvdid'] == FC2_ID
        poster = folder / 'poster.jpg'
        assert poster.is_file()
        with Image.open(poster) as img:
            img.verify()
        with Image.open(poster) as img:
            assert img.size == (84, 120)
        summary = _db_summary(state)
        assert summary['integrity'] == 'ok' and summary['user_version'] == 4
        assert summary['actions'] == [('committed', 'ingest')] * index
        assert all(status == 'committed' for status, _ in summary['changes'])
        assert summary['event_counts'].get(('action_intent', 'intent')) == index
        assert summary['event_counts'].get(('action_committed', 'ok')) == index
        assert summary['event_counts'].get(('action_recovered_committed', 'ok'), 0) == 0
        assert summary['event_counts'].get(('file_published', 'ok')) == 5 * index
        records = [json.loads(line) for line in
                   events_file.read_text(encoding='utf-8').splitlines() if line.strip()]
        assert sum(1 for r in records if r.get('event') == 'run_finished'
                   and r.get('status') == 'succeeded') == 1
        site_events = [r for r in records
                       if r.get('event') == 'site_finished' and r.get('site') == 'fc2fan']
        cache_values = [r.get('cache') for r in site_events]
        cache_modes.append((name, cache_values))
        titles.append(fields['title'].replace(f'{FC2_ID} ', ''))
    assert titles == ['First', 'First', 'First', 'Second', 'Second']
    by_name = dict(cache_modes)
    assert 'miss' in by_name['r2_cache_cold']
    assert 'hit' in by_name['r3_cache_hot']
    assert 'hit' in by_name['r5_cache_second']


def test_invalid_cover_exits_nonzero_and_preserves_source(tmp_path, exe_dir):
    sandbox = tmp_path / '缺图 测试'
    library = sandbox / '媒体 库'
    mirror = sandbox / '镜像 缺图'
    state = sandbox / '状态'
    _write_mirror(mirror, 'Broken', cover_bytes=b'not-a-valid-image', with_pics=False)
    payload = b'source-must-stay-intact'
    source = _make_library(library, payload)
    config = _write_config(sandbox / '配置.yml', _base_config(library, mirror, state))
    cwd = sandbox / '工作目录'
    result = _run_exe(exe_dir, ['-c', str(config)], cwd,
                      _clean_env(sandbox / '运行环境'))
    assert result.returncode != 0
    assert source.is_file() and source.read_bytes() == payload
    assert not _find_output(library)
    assert not list(library.rglob('*.nfo'))
    assert '下载封面图片失败' in result.output or '整理失败' in result.output
    summary = _db_summary(state)
    if summary.get('exists'):
        assert not [a for a in summary['actions'] if a[0] == 'committed']


def test_extra_fanart_fill_is_idempotent(tmp_path, exe_dir):
    sandbox = tmp_path / '补图 测试'
    library = sandbox / '媒体 库'
    mirror = sandbox / '镜像'
    state = sandbox / '状态'
    _write_mirror(mirror, 'FanartTitle')
    _make_library(library, b'fanart-video')
    organize_cfg = _write_config(
        sandbox / '整理配置.yml', _base_config(library, mirror, state))
    first_run = _run_exe(exe_dir, ['-c', str(organize_cfg)], sandbox / '工作目录 1',
                         _clean_env(sandbox / '运行环境 1'))
    assert first_run.returncode == 0, first_run.output[-1500:]
    folder, = _find_output(library)
    fill_cfg = _write_config(
        sandbox / '补图配置.yml',
        _base_config(library, mirror, state, only_missing=True, extra_enabled=True))
    run1 = _run_exe(exe_dir, ['-c', str(fill_cfg)], sandbox / '工作目录 2',
                    _clean_env(sandbox / '运行环境 2'))
    assert run1.returncode == 0, run1.output[-1500:]
    fanart_dir = folder / 'extrafanart'
    files1 = sorted(p.name for p in fanart_dir.iterdir())
    assert files1 == ['0.jpg', '1.jpg', '2.jpg']
    bytes1 = {p.name: p.read_bytes() for p in fanart_dir.iterdir()}
    assert bytes1['0.jpg'] == (mirror / 'cover.jpg').read_bytes()
    assert all(not p.name.endswith('.part') for p in fanart_dir.iterdir())
    run2 = _run_exe(exe_dir, ['-c', str(fill_cfg)], sandbox / '工作目录 3',
                    _clean_env(sandbox / '运行环境 3'))
    assert run2.returncode == 0, run2.output[-1500:]
    files2 = sorted(p.name for p in fanart_dir.iterdir())
    assert files2 == files1
    assert {p.name: p.read_bytes() for p in fanart_dir.iterdir()} == bytes1
    assert '整理结束: 成功 0 部, 失败 0 部' in run2.output


def test_actor_thumb_maintenance_updates_once_and_is_idempotent(tmp_path, exe_dir):
    sandbox = tmp_path / '演员 维护'
    library = sandbox / '媒体 库'
    mirror = sandbox / '镜像'
    state = sandbox / '状态'
    _write_mirror(mirror, 'ActorTitle')
    _make_library(library, b'actor-video')
    organize_cfg = _write_config(
        sandbox / '整理配置.yml', _base_config(library, mirror, state))
    result = _run_exe(exe_dir, ['-c', str(organize_cfg)], sandbox / '工作目录 1',
                      _clean_env(sandbox / '运行环境 1'))
    assert result.returncode == 0, result.output[-1500:]
    folder, = _find_output(library)
    sidecar = folder / 'movie.json'
    data = json.loads(sidecar.read_text(encoding='utf-8'))
    data['actress_pics'] = {'Actor': 'https://pics.dmm.co.jp/mono/actor/actor.jpg'}
    sidecar.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    nfo = folder / 'movie.nfo'
    assert _parse_nfo(nfo)['thumbs'] == [None]
    thumbs_cfg = _write_config(
        sandbox / '演员配置.yml',
        _base_config(library, mirror, state, update_actor_thumbs=True))
    run1 = _run_exe(exe_dir, ['-c', str(thumbs_cfg)], sandbox / '工作目录 2',
                    _clean_env(sandbox / '运行环境 2'))
    assert run1.returncode == 0, run1.output[-1500:]
    assert _parse_nfo(nfo)['thumbs'] == ['https://pics.dmm.co.jp/mono/actor/actor.jpg']
    after_first = nfo.read_bytes()
    run2 = _run_exe(exe_dir, ['-c', str(thumbs_cfg)], sandbox / '工作目录 3',
                    _clean_env(sandbox / '运行环境 3'))
    assert run2.returncode == 0, run2.output[-1500:]
    assert nfo.read_bytes() == after_first
    assert '头像链接已是最新' in run2.output


def test_high_version_task_db_rejects_write_and_keeps_source(tmp_path, exe_dir):
    sandbox = tmp_path / '高版本 任务库'
    library = sandbox / '媒体 库'
    mirror = sandbox / '镜像'
    state = sandbox / '状态'
    state.mkdir(parents=True)
    _write_mirror(mirror, 'FutureTitle')
    payload = b'high-version-db-source'
    source = _make_library(library, payload)
    conn = sqlite3.connect(state / 'library.db')
    conn.execute('PRAGMA user_version=99')
    conn.close()
    config = _write_config(sandbox / '配置.yml', _base_config(library, mirror, state))
    result = _run_exe(exe_dir, ['-c', str(config)], sandbox / '工作目录',
                      _clean_env(sandbox / '运行环境'))
    assert result.returncode != 0
    assert source.is_file() and source.read_bytes() == payload
    assert not _find_output(library)
    assert not list(library.rglob('*.nfo'))
    assert '任务库不可用' in result.output or '数据库版本 99' in result.output
    conn = sqlite3.connect(state / 'library.db')
    try:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 99
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    finally:
        conn.close()


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
        return dst
    except OSError:
        shutil.copy2(src, dst)
        return dst


def test_missing_module_artifact_fails_business_even_if_help_passes(tmp_path, exe_dir):
    isolated = tmp_path / '隔离 产物'
    shutil.copytree(exe_dir, isolated, copy_function=_link_or_copy)
    module = isolated / 'lib' / 'javsp' / 'web' / 'fc2fan.pyc'
    assert module.is_file()
    module.unlink()
    help_result = _run_exe(isolated, ['-h'], tmp_path / 'help_cwd',
                           _clean_env(tmp_path / 'help_env'))
    assert help_result.returncode == 0
    sandbox = tmp_path / '反例 业务'
    library = sandbox / '媒体 库'
    mirror = sandbox / '镜像'
    state = sandbox / '状态'
    _write_mirror(mirror, 'ShouldNotSucceed')
    payload = b'missing-module-source'
    source = _make_library(library, payload)
    config = _write_config(sandbox / '配置.yml', _base_config(library, mirror, state))
    result = _run_exe(isolated, ['-c', str(config)], sandbox / '工作目录',
                      _clean_env(sandbox / '运行环境'))
    assert result.returncode != 0
    assert source.is_file() and source.read_bytes() == payload
    assert not _find_output(library)
    assert '配置的抓取器无效' in result.output or '整理失败' in result.output
    assert (exe_dir / 'lib' / 'javsp' / 'web' / 'fc2fan.pyc').is_file()


def _javsp_pids():
    try:
        out = subprocess.check_output(['tasklist', '/FO', 'CSV', '/NH'], timeout=15)
    except Exception:
        return set()
    pids = set()
    for row in csv.reader(io.StringIO(out.decode('mbcs', errors='replace'))):
        if len(row) >= 2 and row[0].lower() in ('javsp.exe', 'javsp-gui.exe'):
            pids.add((row[0].lower(), row[1]))
    return pids


def test_frozen_gui_offscreen_alive_and_clean_exit(tmp_path, exe_dir):
    cwd = tmp_path / 'gui 工作目录'
    cwd.mkdir(parents=True)
    before = _javsp_pids()
    env = _clean_env(tmp_path / 'gui 环境')
    proc = subprocess.Popen(
        [str(exe_dir / 'JavShelf-GUI.exe')], cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        time.sleep(2.5)
        assert proc.poll() is None, proc.stderr.read().decode('utf-8', errors='replace')[:1000]
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=10)
    time.sleep(0.5)
    after = _javsp_pids()
    assert not (after - before), after - before
