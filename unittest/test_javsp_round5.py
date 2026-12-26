"""JavSP 补充离线用例。在仓库根目录运行 python -m pytest -q unittest/test_javsp_round5.py
使用仓库默认 config.yml、临时目录及模拟请求，不访问真实站点。
"""
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from lxml import etree
from PIL import Image

from javsp import __main__ as main
from javsp import datatype as datatype_mod
from javsp.config import Cfg
from javsp.datatype import Movie, MovieInfo, rollback_moved_files
from javsp.file import scan_movies


@pytest.fixture
def single_site(monkeypatch):
    cfg = Cfg()
    site = cfg.crawler.selection.normal[0]
    monkeypatch.setitem(vars(cfg.crawler.selection), 'normal', [site])
    monkeypatch.setitem(vars(cfg.network), 'retry', 2)
    main.reset_crawler_stats()
    try:
        yield site.value
    finally:
        main.reset_crawler_stats()


def test_retry_does_not_keep_fields_from_failed_attempt(single_site, monkeypatch):
    calls = []
    def parse(info):
        calls.append(info.dvdid)
        if len(calls) == 1:
            info.score = '4.00'
            raise requests.ReadTimeout('interrupted during first attempt')
        info.title, info.cover = 'Second response', 'cover.jpg'

    monkeypatch.setitem(sys.modules, 'javsp.web.' + single_site, SimpleNamespace(parse_data=parse))
    info = main.parallel_crawler(Movie('ABC-123'))[single_site]
    assert len(calls) == 2 and info.title == 'Second response'
    assert not info.score


@pytest.mark.parametrize('suffix', ['', '-C'])
def test_raw_site_genre_is_a_snapshot(tmp_path, single_site, monkeypatch, suffix):
    def parse(info):
        info.title, info.cover = 'Example', 'cover.jpg'
        info.genre = ['Original']

    monkeypatch.setitem(sys.modules, 'javsp.web.' + single_site, SimpleNamespace(parse_data=parse))
    movie = Movie('ABC-123')
    movie.files = [str(tmp_path / f'ABC-123{suffix}.mp4')]
    data = main.parallel_crawler(movie)
    assert main.info_summary(movie, data)
    out = tmp_path / 'movie.json'
    main.write_movie_json(movie, str(out))
    result = json.loads(out.read_text(encoding='utf8'))
    if suffix:
        assert '内嵌字幕' in result['genre']
    assert result['sources'][single_site]['genre'] == ['Original']


@pytest.mark.parametrize('normalized', [False, True])
def test_local_genres_survive_nfo_normalization(tmp_path, normalized):
    movie = Movie('ABC-123')
    movie.files = [str(tmp_path / 'ABC-123-UC.mp4')]
    info = MovieInfo(movie)
    info.title, info.cover = 'Title', 'cover.jpg'
    info.genre = ['Original']
    if normalized:
        info.genre_norm = ['Normalized']
    assert main.info_summary(movie, {'javbus': info})
    nfo = tmp_path / 'movie.nfo'
    main.write_nfo(movie.info, str(nfo))
    genres = etree.parse(str(nfo)).xpath('/movie/genre/text()')
    assert ('Normalized' if normalized else 'Original') in genres
    assert '内嵌字幕' in genres and '无码流出/破解' in genres


@pytest.mark.parametrize('query', ['?v=1', '?v=1.2', '#part'])
def test_cover_extension_ignores_query_and_fragment(tmp_path, query):
    target = tmp_path / 'fanart.jpg'
    url = 'https://example.invalid/cover.jpg' + query
    assert Path(main.get_pic_path(str(target), url)) == target


def test_real_poster_save_with_dotted_query(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    movie = Movie('ABC-123')
    movie.files = [str(tmp_path / 'ABC-123.mp4')]
    movie.info = MovieInfo(movie)
    movie.info.title, movie.info.actress = 'Title', ['Actor']
    movie.info.covers = ['https://example.invalid/c.jpg?version=1.2']
    movie.info.big_covers = []
    monkeypatch.setattr(main, 'parallel_crawler', lambda movie: {'mock': movie.info})
    monkeypatch.setattr(main, 'info_summary', lambda movie, data: True)
    monkeypatch.setitem(vars(Cfg().translator), 'engine', None)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    def download(url, dest):
        Image.new('RGB', (120, 80), 'white').save(dest, format='JPEG')
        return {'elapsed': 1, 'rate': 1}
    monkeypatch.setattr(main, 'download', download)
    Path(movie.files[0]).write_bytes(b'example')
    assert main.RunNormalMode([movie])
    assert main.valid_pic(movie.poster_file)


def test_gui_displays_non_main_warning(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(tmp_path))
    pytest.importorskip('PySide6.QtWidgets')
    from javsp import gui
    app = gui.QApplication.instance() or gui.QApplication([])
    win = gui.MainWindow()
    try:
        win._handle_log_line('2026-01-01 10:00:00 javsp.web.translate WARNING: TEST_TRANSLATION_TIMEOUT')
        assert 'TEST_TRANSLATION_TIMEOUT' in win.log_view.toPlainText()
    finally:
        win.deleteLater()
        app.processEvents()


@pytest.mark.parametrize('order,large', [((1, 2, 3), 1), ((1, 3, 2), 1), ((1, 2, 3), 3)])
def test_small_parts_independent_of_walk_order(tmp_path, monkeypatch, order, large):
    folder = tmp_path / 'ABC-123'
    folder.mkdir()
    for i in (1, 2, 3):
        (folder / f'CD{i}.mp4').write_bytes(b'a' * (12 if i == large else 4))
    monkeypatch.setitem(vars(Cfg().scanner), 'minimum_size', 10)
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', True)
    real_walk = os.walk

    def ordered_walk(root, *args, **kw):
        for dirname, dirs, files in real_walk(root, *args, **kw):
            if Path(dirname) == folder:
                files = [f'CD{i}.mp4' for i in order]
            yield dirname, dirs, files

    monkeypatch.setattr(os, 'walk', ordered_walk)
    movies = scan_movies(str(tmp_path))
    assert len(movies) == 1
    assert [Path(f).name for f in movies[0].files] == ['CD1.mp4', 'CD2.mp4', 'CD3.mp4']


def test_concurrent_metadata_creation_at_link(tmp_path, monkeypatch):
    src, dst = tmp_path / 'staged.nfo', tmp_path / 'final.nfo'
    src.write_bytes(b'staged')
    link = os.link

    def race(a, b):
        dst.write_bytes(b'external')
        return link(a, b)

    monkeypatch.setattr(os, 'link', race)
    with pytest.raises(FileExistsError):
        main._publish_file_no_overwrite(src, dst)
    assert dst.read_bytes() == b'external'
    assert src.read_bytes() == b'staged'


def test_link_success_source_unlink_denied(tmp_path, monkeypatch):
    stage = tmp_path / 'stage'
    out = tmp_path / 'final'
    stage.mkdir()
    out.mkdir()
    src = stage / 'movie.nfo'
    dst = out / 'movie.nfo'
    src.write_bytes(b'metadata')
    remove = os.remove

    def temporarily_locked(path, *args, **kw):
        if Path(path) == src:
            raise PermissionError('source still busy after linking')
        return remove(path, *args, **kw)

    monkeypatch.setattr(os, 'remove', temporarily_locked)
    try:
        main._commit_stage(str(stage), str(out))
    except OSError:
        assert not dst.exists(), '发布失败却在目标目录留下了元数据，下一次整理会被拒绝'
    else:
        assert dst.read_bytes() == b'metadata'


def test_video_created_at_move_is_preserved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / 'input.mp4'
    src.write_bytes(b'original')
    out = tmp_path / 'final'
    out.mkdir()
    movie = Movie('ABC-123')
    movie.files = [str(src)]
    movie.save_dir, movie.basename = str(out), 'ABC-123'
    dst = out / 'ABC-123.mp4'
    move = datatype_mod.move_file_no_overwrite
    created = []

    def race(a, b, *args, **kwargs):
        if Path(b) == dst:
            dst.write_bytes(b'external')
            created.append(dst)
        return move(a, b, *args, **kwargs)

    monkeypatch.setattr(datatype_mod, 'move_file_no_overwrite', race)
    try:
        movie.rename_files()
    except OSError:
        pass
    if not created:
        pytest.skip('视频移动实现已变化，请在新操作处模拟同名写入')
    assert dst.read_bytes() == b'external'
    assert src.read_bytes() == b'original'


def test_source_created_at_rollback_is_preserved(tmp_path, monkeypatch):
    src, dst = tmp_path / 'input.mp4', tmp_path / 'output.mp4'
    dst.write_bytes(b'original')
    move = datatype_mod.move_file_no_overwrite
    created = []

    def race(a, b, *args, **kwargs):
        if Path(b) == src:
            src.write_bytes(b'external')
            created.append(src)
        return move(a, b, *args, **kwargs)

    monkeypatch.setattr(datatype_mod, 'move_file_no_overwrite', race)
    conflicts = rollback_moved_files([(str(src), str(dst))], False)
    if not created:
        pytest.skip('回滚实现已变化，请在新操作处模拟同名写入')
    assert src.read_bytes() == b'external'
    assert dst.read_bytes() == b'original'
    assert conflicts


def test_hardlink_rollback_keeps_external_replacement(tmp_path):
    src, dst = tmp_path / 'input.mp4', tmp_path / 'output.mp4'
    src.write_bytes(b'original')
    os.link(src, dst)
    replacement = tmp_path / 'other.mp4'
    replacement.write_bytes(b'external')
    os.replace(replacement, dst)
    assert not os.path.samefile(src, dst)
    rollback_moved_files([(str(src), str(dst))], True)
    assert src.read_bytes() == b'original'
    assert dst.is_file() and dst.read_bytes() == b'external'


def test_metadata_rollback_keeps_external_replacement(tmp_path, monkeypatch):
    stage, out = tmp_path / 'staged', tmp_path / 'final'
    stage.mkdir()
    out.mkdir()
    for name in ['movie.nfo', 'movie.json']:
        (stage / name).write_bytes(b'staged')
    publish = main._publish_file_no_overwrite
    published = []

    def replace_first_and_fail_second(src, dst):
        if not published:
            publish(src, dst)
            published.append(Path(dst))
            return
        replacement = tmp_path / 'other'
        replacement.write_bytes(b'external')
        os.replace(replacement, published[0])
        raise PermissionError('second write denied')

    monkeypatch.setattr(main, '_publish_file_no_overwrite', replace_first_and_fail_second)
    with pytest.raises(PermissionError):
        main._commit_stage(str(stage), str(out))
    assert published[0].is_file() and published[0].read_bytes() == b'external'


@pytest.mark.parametrize('site', ['javbus', 'javdb'])
def test_ci_does_not_swallow_crawler_assertions(monkeypatch, site):
    test_path = Path(main.__file__).resolve().parents[1] / 'unittest' / 'test_crawlers.py'
    spec = importlib.util.spec_from_file_location('crawler_ci_check', test_path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    spec.loader.exec_module(module)
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')

    def mismatch(*args):
        raise AssertionError('title mismatch')

    monkeypatch.setattr(module, 'compare', mismatch)
    with pytest.raises(AssertionError, match='title mismatch'):
        module.test_crawler(('ABC-123', site, 'unused.json'))
