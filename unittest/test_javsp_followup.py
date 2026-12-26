"""JavSP 73f4feb7 二次验收。使用仓库默认 config.yml，从仓库根目录执行
python -m pytest -q path/to/test_javsp_followup.py --tb=short

测试用例使用临时文件和模拟响应。GUI 用例需要 PySide6-Essentials。
"""
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from javsp import __main__ as main
from javsp import datatype as datatype_mod
from javsp.config import Cfg
from javsp.datatype import Movie, MovieInfo
from javsp.file import scan_movies


@pytest.fixture
def library(tmp_path, monkeypatch):
    cfg = Cfg()
    monkeypatch.chdir(tmp_path)
    for section, key, value in [
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'only_ids', []),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'hard_link', False),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.translator, 'engine', None),
        (cfg.other, 'workers', 3),
    ]:
        monkeypatch.setitem(vars(section), key, value)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    cover = tmp_path / 'cover.jpg'
    Image.new('RGB', (320, 180), 'white').save(cover)

    def site(movie):
        info = MovieInfo(movie)
        info.title, info.actress, info.cover = 'Title', ['Actor'], str(cover)
        info.preview_pics = [str(tmp_path / 'invalid.jpg')]
        return {'javbus': info}

    monkeypatch.setattr(main, 'parallel_crawler', site)
    return tmp_path


def test_control_parallel_independent_movies(library):
    ids = ['ABC-123', 'XYZ-999', 'DEF-456']
    for code in ids:
        (library / f'{code}.mp4').write_bytes(code.encode())
    done = main.RunNormalMode(scan_movies(str(library)))
    assert len(done) == 3
    for movie in done:
        assert Path(movie.new_paths[0]).read_bytes() == movie.dvdid.encode()


def test_control_mixed_directory_is_explicitly_rejected(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    mixed = library / 'mixed'
    mixed.mkdir()
    for code in ('ABC-123', 'XYZ-999'):
        (mixed / f'{code}.mp4').touch()
    movies = scan_movies(str(library))
    assert len(movies) == 2
    assert not main.RunNormalMode(movies)
    assert sorted(p.name for p in mixed.iterdir()) == ['ABC-123.mp4', 'XYZ-999.mp4']


def test_retry_after_second_disc_move_error(library, monkeypatch):
    parts = [library / f'ABC-123.CD{i}.mp4' for i in (1, 2)]
    for part in parts:
        part.write_bytes(part.name.encode())
    move = datatype_mod.move_file_no_overwrite

    def fail_on_second(src, dst, *args, **kwargs):
        if Path(src) == parts[1]:
            raise PermissionError('simulated file in use')
        return move(src, dst, *args, **kwargs)

    movies = scan_movies(str(library))
    assert len(movies) == 1 and len(movies[0].files) == 2
    with monkeypatch.context() as patch:
        patch.setattr(datatype_mod, 'move_file_no_overwrite', fail_on_second)
        assert not main.RunNormalMode(movies)
    # 模拟占用已解除，检查视频回滚后能否直接重试。
    assert all(p.read_bytes() == p.name.encode() for p in parts)
    retry = scan_movies(str(library))
    assert len(retry) == 1
    assert len(main.RunNormalMode(retry)) == 1


def test_rescan_rename_denied_is_not_complete(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    source = library / 'old'
    source.mkdir()
    (source / 'ABC-123.mp4').touch()
    rename = os.rename

    def denied(src, dst, *args, **kwargs):
        if Path(src) == source:
            raise PermissionError('simulated directory in use')
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, 'rename', denied)
    movies = scan_movies(str(library))
    assert len(movies) == 1
    completed = main.RunNormalMode(movies)
    assert not completed or Path(completed[0].target_dir, 'ABC-123.mp4').is_file()


def test_bad_preview_response_preserves_existing_picture(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    monkeypatch.setitem(vars(Cfg().summarizer.extra_fanarts), 'enabled', True)
    source = library / 'Actor' / '[ABC-123] Title'
    (source / 'extrafanart').mkdir(parents=True)
    (source / 'ABC-123.mp4').touch()
    old = source / 'extrafanart' / '0.jpg'
    Image.new('RGB', (12, 12), 'blue').save(old)
    before = old.read_bytes()
    (library / 'invalid.jpg').write_bytes(b'<html>unavailable</html>')
    movies = scan_movies(str(library))
    assert len(movies) == 1
    main.RunNormalMode(movies)
    assert old.read_bytes() == before


def test_gui_partial_retry_keeps_unprocessed_id(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(tmp_path))
    pytest.importorskip('PySide6.QtWidgets')
    from javsp import gui

    app = gui.QApplication.instance() or gui.QApplication([])
    win = gui.MainWindow()
    try:
        ids = ['ABC-123', 'XYZ-999']
        win.last_run = dict(mode='normal', folder=str(tmp_path), input_dir=str(tmp_path))
        win.failed_items = [dict(id=code, error='previous') for code in ids]
        win._save_failures()
        win.failed_items = []
        win.last_run['retry_ids'] = ids
        # 只扫描到第二个编号，并成功完成。第一个编号未处理。
        win._handle_log_line('main INFO: 扫描影片文件：共识别 1 部影片，0 个文件无法识别番号')
        win._handle_log_line('main INFO: 正在整理: XYZ-999.mp4')
        win._handle_log_line('main INFO: 整理完成，相关文件已保存到: Actor/[XYZ-999] Title')
        win._handle_log_line('main INFO: 整理结束: 成功 1 部, 失败 0 部')
        win._on_job_finished(0)
        assert [item['id'] for item in win._load_saved_failures()['items']] == ['ABC-123']
    finally:
        win.deleteLater()
        app.processEvents()


def test_fanza_direct_page_rejects_other_cid(monkeypatch):
    from javsp.web import fanza
    from javsp.web.exceptions import CrawlerError

    def parse(info, doc):
        info.cid = 'xyz00999'
        info.title, info.cover = 'Other', 'other.jpg'

    monkeypatch.setattr(fanza.request, 'get', lambda *a, **kw: SimpleNamespace(status_code=200))
    monkeypatch.setattr(fanza, 'resp2html_wrapper', lambda response: object())
    monkeypatch.setattr(fanza, 'parse_videoa_page', parse)
    info = MovieInfo(cid='abc00123')
    try:
        fanza.parse_data(info)
    except (CrawlerError, ValueError):
        return
    assert info.cid == 'abc00123'


def test_unsupported_fanza_result_does_not_discard_normal_site(monkeypatch):
    from javsp.web import fanza
    movie = Movie(cid='abc00123')
    movie.dvdid, movie.data_src = 'ABC-00123', 'cid'
    monkeypatch.setattr(fanza.request, 'get', lambda *a, **kw: SimpleNamespace(status_code=404))
    monkeypatch.setattr(fanza, 'get_urls_of_cid', lambda cid: [dict(type='unsupported', url='offline')])

    def normal(info):
        info.title, info.cover = 'Title', 'cover.jpg'

    for site in Cfg().crawler.selection.normal:
        monkeypatch.setitem(sys.modules, 'javsp.web.' + site.value, SimpleNamespace(parse_data=normal))
    main.reset_crawler_stats()
    try:
        result = main.parallel_crawler(movie)
        assert movie.data_src == 'normal' and any(info.title for info in result.values())
    finally:
        main.reset_crawler_stats()
