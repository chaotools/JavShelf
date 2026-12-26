"""第四轮验收，适用于 JavSP 80627615。

从仓库根目录使用原版 config.yml 运行 python -m pytest -q unittest/test_javsp_round4.py
仅使用临时目录、虚拟数据和模拟请求。Qt 测试使用离屏模式。
"""
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from javsp import __main__ as main
from javsp import datatype as datatype_mod
from javsp.config import Cfg
from javsp.datatype import Movie, MovieInfo
from javsp.file import scan_movies


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Cfg()
    for owner, name, value in [
        (cfg.scanner, 'input_directory', tmp_path),
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'manual', False),
        (cfg.scanner, 'only_ids', []),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'hard_link', False),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.translator, 'engine', None),
        (cfg.other, 'workers', 3),
    ]:
        monkeypatch.setitem(vars(owner), name, value)
    cover = tmp_path / 'blank.jpg'
    Image.new('RGB', (160, 120), 'white').save(cover)

    def site(movie):
        info = MovieInfo(movie)
        info.title, info.actress, info.cover = 'Title', ['Actor'], str(cover)
        return {'javbus': info}

    monkeypatch.setattr(main, 'parallel_crawler', site)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    return tmp_path


@pytest.mark.parametrize('move_files', [True, False])
def test_r18_scan_does_not_abort_batch(library, monkeypatch, move_files):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', move_files)
    for code in ('R18-123', 'ABC-123'):
        (library / code).mkdir()
        (library / code / f'{code}.mp4').touch()
    assert sorted(m.dvdid for m in scan_movies(str(library))) == ['ABC-123', 'R18-123']


@pytest.mark.parametrize('named', [True, False])
def test_short_last_disc_under_id_folder(library, monkeypatch, named):
    monkeypatch.setitem(vars(Cfg().scanner), 'minimum_size', 10)
    folder = library / 'ABC-123'
    folder.mkdir()
    prefix = 'ABC-123.' if named else ''
    (folder / f'{prefix}CD1.mp4').write_bytes(b'a' * 12)
    (folder / f'{prefix}CD2.mp4').write_bytes(b'b' * 4)
    movies = scan_movies(str(library))
    assert len(movies) == 1 and movies[0].dvdid == 'ABC-123'
    assert [Path(f).name for f in movies[0].files] == [f'{prefix}CD1.mp4', f'{prefix}CD2.mp4']


@pytest.mark.parametrize('workers,hardlink', [(1, False), (3, False), (8, False), (3, True)])
def test_parallel_batch_associations(library, monkeypatch, workers, hardlink):
    """24 部共 32 个分片文件共享同一分类目录，核对视频及两种元数据。"""
    monkeypatch.setitem(vars(Cfg().other), 'workers', workers)
    monkeypatch.setitem(vars(Cfg().summarizer.path), 'hard_link', hardlink)
    expected = {}
    for number in range(101, 125):
        code = f'ABC-{number}'
        folder = library / '输入' / code
        folder.mkdir(parents=True)
        files = [f'{code}.mp4'] if number % 3 else [f'{code}.CD1.mp4', f'{code}.CD2.mp4']
        expected[code] = [folder / name for name in files]
        for path in expected[code]:
            path.write_bytes(path.name.encode())
    completed = main.RunNormalMode(scan_movies(str(library)))
    assert len(completed) == len(expected)
    assert {m.dvdid for m in completed} == set(expected)
    for movie in completed:
        original = expected[movie.dvdid]
        assert len(movie.new_paths) == len(original)
        for src, dest in zip(original, movie.new_paths):
            assert Path(dest).read_bytes() == src.name.encode()
            if hardlink:
                assert src.samefile(dest)
            else:
                assert not src.exists()
        nfo = Path(movie.nfo_file)
        assert from_nfo(nfo) == movie.dvdid
        assert json.loads(nfo.with_suffix('.json').read_text(encoding='utf8'))['dvdid'] == movie.dvdid
        assert main.valid_pic(movie.fanart_file) and main.valid_pic(movie.poster_file)
    assert not list(library.rglob('.javsp_stage_*'))


def from_nfo(path):
    from lxml import etree
    return etree.parse(str(path)).findtext('uniqueid')


def test_part_rollback_never_replaces_new_source(library, monkeypatch):
    parts = [library / f'ABC-123.CD{i}.mp4' for i in (1, 2)]
    for src in parts:
        src.write_bytes(b'original')
    movie = Movie('ABC-123')
    movie.files = list(map(str, parts))
    out = library / 'out'
    out.mkdir()
    movie.save_dir, movie.basename = str(out), 'ABC-123'
    move = datatype_mod.move_file_no_overwrite

    def second_fails(src, dst, *args, **kwargs):
        if Path(src) == parts[1]:
            # 第一片刚移走，同步工具在原位置写入另一份文件。
            parts[0].write_bytes(b'new arrival')
            raise PermissionError('second file busy')
        return move(src, dst, *args, **kwargs)

    monkeypatch.setattr(datatype_mod, 'move_file_no_overwrite', second_fails)
    with pytest.raises(OSError):
        movie.rename_files()
    assert parts[0].read_bytes() == b'new arrival'
    assert (out / 'ABC-123-CD1.mp4').read_bytes() == b'original'


def test_nfo_created_after_last_check_is_not_overwritten(library, monkeypatch):
    stage, out = library / 'stage', library / 'out'
    stage.mkdir()
    out.mkdir()
    (stage / 'movie.nfo').write_bytes(b'from stage')
    dst = out / 'movie.nfo'
    publish = main._publish_file_no_overwrite
    injected = False

    def interleaved(src, target):
        nonlocal injected
        if Path(target) == dst:
            dst.write_bytes(b'external edit')
            injected = True
        return publish(src, target)

    monkeypatch.setattr(main, '_publish_file_no_overwrite', interleaved)
    try:
        main._commit_stage(str(stage), str(out))
    except FileExistsError:
        pass
    assert injected
    assert dst.read_bytes() == b'external edit'


def test_actor_update_preserves_nfo_on_write_error(library, monkeypatch):
    path = library / 'movie.nfo'
    original = b'<movie><actor><name>A</name><thumb>old</thumb></actor></movie>'
    path.write_bytes(original)
    real_open = open

    def fail_if_direct(file, mode='r', *args, **kwargs):
        if Path(file) == path and 'w' in mode:
            with real_open(file, mode, *args, **kwargs) as fp:
                fp.write('<movie>')
                raise OSError('simulated short write')
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(main, 'open', fail_if_direct, raising=False)
    try:
        main._update_actor_thumbs_in_nfo(str(path), {'A': 'new'})
    except OSError:
        assert path.read_bytes() == original
    else:
        assert b'<thumb>new</thumb>' in path.read_bytes()


def test_fill_does_not_delete_unreadable_custom_image(library, monkeypatch):
    (library / 'movie.json').write_text('{"dvdid":"ABC-123","preview_pics":[]}', encoding='utf8')
    directory = library / 'extrafanart'
    directory.mkdir()
    original = directory / 'custom.jpg'
    shutil.copyfile(library / 'blank.jpg', original)
    assert main.valid_pic(str(original))
    # 模拟读取短暂失败。没有可用的替换下载地址。
    def busy(*args, **kwargs):
        raise PermissionError('busy')
    with monkeypatch.context() as patch:
        patch.setattr(Image, 'open', busy)
        main.fill_missing_fanarts(str(library))
    assert original.exists() and main.valid_pic(str(original))


@pytest.mark.parametrize('tool', ['fill_missing_fanarts', 'update_actor_thumbs'])
def test_malformed_sidecar_isolated_per_movie(library, tool):
    for name in ('bad', 'good'):
        folder = library / name
        folder.mkdir()
        (folder / 'movie.nfo').write_text('<movie><actor><name>A</name></actor></movie>', encoding='utf8')
    (library / 'bad' / 'movie.json').write_text('[]', encoding='utf8')
    valid = dict(dvdid='XYZ-999', preview_pics=[str(library / 'blank.jpg')],
                 actress_pics={'A': 'https://pics.dmm.co.jp/test.jpg'})
    (library / 'good' / 'movie.json').write_text(json.dumps(valid), encoding='utf8')
    getattr(main, tool)(str(library))
    if tool == 'fill_missing_fanarts':
        assert (library / 'good' / 'extrafanart' / '0.jpg').is_file()
    else:
        assert 'test.jpg' in (library / 'good' / 'movie.nfo').read_text(encoding='utf8')


def test_full_rescan_leaves_unrelated_folders_alone(library, monkeypatch):
    from javsp.web import translate as tr
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    monkeypatch.setitem(vars(Cfg().translator), 'engine', SimpleNamespace(name='offline'))
    monkeypatch.setitem(vars(Cfg().translator.fields), 'actress', True)
    monkeypatch.setattr(main, 'translate_movie_info', lambda info: True)
    monkeypatch.setattr(tr, 'get_actress_translation_cache', lambda: {'Unrelated': 'Renamed'})
    monkeypatch.setattr(main, 'setup_logging', lambda: None)
    monkeypatch.setattr(main.colorama, 'init', lambda **kw: None)
    monkeypatch.setattr(main, 'import_crawlers', lambda: None)
    other = library / 'Unrelated'
    other.mkdir()
    (other / 'notes.txt').write_text('keep', encoding='utf8')
    folder = library / 'incoming'
    folder.mkdir()
    (folder / 'ABC-123.mp4').touch()
    with pytest.raises(SystemExit) as result:
        main.entry()
    assert result.value.code == 0
    assert (other / 'notes.txt').is_file()


def test_zero_retries_still_attempts_one_request(monkeypatch):
    cfg = Cfg()
    calls = []
    def parser(info):
        calls.append(info.dvdid)
        info.title, info.cover = 'Title', 'image.jpg'
    monkeypatch.setitem(vars(cfg.network), 'retry', 0)
    site = cfg.crawler.selection.normal[0]
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal', [site])
    monkeypatch.setitem(sys.modules, 'javsp.web.' + site.value, SimpleNamespace(parse_data=parser))
    main.reset_crawler_stats()
    try:
        result = main.parallel_crawler(Movie('ABC-123'))
        assert calls == ['ABC-123'] and result
    finally:
        main.reset_crawler_stats()


def test_fanza_unavailable_first_detail_tries_next(monkeypatch):
    from javsp.web import fanza
    def get(url, **kwargs):
        if url == 'removed':
            raise requests.HTTPError('404', response=SimpleNamespace(status_code=404))
        return SimpleNamespace(status_code=200 if url == 'live' else 404)
    def parse(info, doc):
        info.title = 'valid title'
        info.cover = 'cover.jpg'
    monkeypatch.setattr(fanza.request, 'get', get)
    monkeypatch.setattr(fanza, 'get_urls_of_cid', lambda cid: [
        dict(type='videoa', url='removed'), dict(type='videoa', url='live')])
    monkeypatch.setattr(fanza, 'resp2html_wrapper', lambda response: object())
    monkeypatch.setattr(fanza, 'parse_videoa_page', parse)
    info = MovieInfo(cid='abc00123')
    fanza.parse_data(info)
    assert info.title == 'valid title' and info.url == 'live'


@pytest.mark.parametrize('point', ['before_scan', 'after_count'])
def test_crash_before_first_result_keeps_retry_list(tmp_path, monkeypatch, point):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(tmp_path))
    pytest.importorskip('PySide6.QtWidgets')
    from javsp import gui
    app = gui.QApplication.instance() or gui.QApplication([])
    win = gui.MainWindow()
    try:
        win.last_run = dict(mode='normal', folder=str(tmp_path), input_dir=str(tmp_path), retry_ids=None)
        win.failed_items = [dict(id='ABC-123', error='previous failure')]
        win._save_failures()
        win.failed_items = []
        if point == 'after_count':
            win._handle_log_line('main INFO: 扫描影片文件：共识别 1 部影片，0 个文件无法识别番号')
            assert win.total == 1
        win._on_job_finished(1)
        assert win._load_saved_failures()['items']
    finally:
        win.deleteLater()
        app.processEvents()
