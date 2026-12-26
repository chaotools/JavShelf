"""JavSP 离线回归测试。用仓库默认 config.yml，在仓库根目录运行
python -m pytest -q path/to/test_javsp_review.py
测试断言描述期望行为。使用临时目录、模拟站点及本地生成的空白测试图。
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image
from javsp import __main__ as main
from javsp.config import Cfg
from javsp.datatype import Movie, MovieInfo
from javsp.file import scan_movies


@pytest.fixture
def library(tmp_path, monkeypatch):
    cfg = Cfg()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(vars(cfg.scanner), 'minimum_size', 0)
    monkeypatch.setitem(vars(cfg.scanner), 'manual', False)
    monkeypatch.setitem(vars(cfg.scanner), 'skip_nfo_dir', True)
    monkeypatch.setitem(vars(cfg.scanner), 'only_ids', [])
    monkeypatch.setitem(vars(cfg.other), 'workers', 1)
    monkeypatch.setitem(vars(cfg.summarizer), 'move_files', True)
    monkeypatch.setitem(vars(cfg.summarizer.path), 'hard_link', False)
    monkeypatch.setitem(vars(cfg.summarizer.extra_fanarts), 'enabled', False)
    monkeypatch.setitem(vars(cfg.translator), 'engine', None)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    cover = tmp_path / 'blank.jpg'
    Image.new('RGB', (320, 180), 'white').save(cover)

    def fake_site(movie):
        info = MovieInfo(movie)
        info.title = 'Title'
        info.actress = ['Actor']
        info.cover = str(cover)
        return {'javbus': info}

    monkeypatch.setattr(main, 'parallel_crawler', fake_site)
    return tmp_path


def test_ignore_directory_with_nfo(library):
    hidden = library / '#整理完成'
    hidden.mkdir()
    (hidden / 'movie.nfo').touch()
    (library / 'ABC-123.mp4').touch()
    assert [m.dvdid for m in scan_movies(str(library))] == ['ABC-123']


def test_relative_scan_root(library, monkeypatch):
    folder = library / 'incoming'
    folder.mkdir()
    (folder / 'ABC-123.mp4').touch()
    monkeypatch.setitem(vars(Cfg().scanner), 'input_directory', Path('incoming'))
    monkeypatch.setattr(main, 'import_crawlers', lambda: None)
    seen = []
    def collect(movies):
        seen.extend(movies)
        return movies
    monkeypatch.setattr(main, 'RunNormalMode', collect)
    monkeypatch.setattr(main, 'setup_logging', lambda: None)
    monkeypatch.setattr(main.colorama, 'init', lambda **kw: None)
    with pytest.raises(SystemExit) as result:
        main.entry()
    assert result.value.code == 0 and [m.dvdid for m in seen] == ['ABC-123']


def test_shared_folder_must_not_move_unselected_movie(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    monkeypatch.setitem(vars(Cfg().scanner), 'only_ids', ['ABC-123'])
    folder = library / 'shared'
    folder.mkdir()
    (folder / 'ABC-123.mp4').touch()
    other = folder / 'XYZ-999.mp4'
    other.write_bytes(b'other')
    movies = scan_movies(str(library))
    assert [m.dvdid for m in movies] == ['ABC-123']
    main.RunNormalMode(movies)
    assert other.is_file() and other.read_bytes() == b'other'


def test_rescan_two_ids_never_report_success_for_missing_files(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    folder = library / 'shared'
    folder.mkdir()
    for name in ['ABC-123.mp4', 'XYZ-999.mp4']:
        (folder / name).touch()
    movies = scan_movies(str(library))
    assert len(movies) == 2
    done = main.RunNormalMode(movies)
    missing = [f for movie in done for f in movie.files if not Path(f).is_file()]
    assert not missing


def test_existing_video_protects_metadata(library):
    (library / 'ABC-123.mp4').write_bytes(b'incoming')
    target = library / '#整理完成' / 'Actor' / '[ABC-123] Title'
    target.mkdir(parents=True)
    (target / 'ABC-123.mp4').write_bytes(b'existing')
    nfo = target / 'movie.nfo'
    nfo.write_bytes(b'my edits')
    assert main.RunNormalMode(scan_movies(str(library))) == []
    assert nfo.read_bytes() == b'my edits'


def test_second_disc_conflict_must_not_split_movie(library):
    movie = Movie('ABC-123')
    sources = [library / f'part{i}.mp4' for i in (1, 2)]
    for f in sources:
        f.touch()
    movie.files = list(map(str, sources))
    out = library / 'out'
    out.mkdir()
    movie.save_dir, movie.basename = str(out), 'ABC-123'
    (out / 'ABC-123-CD2.mp4').touch()
    with pytest.raises(FileExistsError):
        movie.rename_files()
    assert all(f.exists() for f in sources)


def test_highres_timeout_try_regular_cover(library, monkeypatch):
    def fake_download(url, dest):
        if url == 'hd.jpg':
            raise requests.ReadTimeout('simulated')
        Image.new('RGB', (30, 30)).save(dest, format='JPEG')
        return {'elapsed': 1, 'rate': 1}
    monkeypatch.setattr(main, 'download', fake_download)
    result = main.download_cover(['regular.jpg'], str(library / 'new.jpg'), ['hd.jpg'])
    assert result and result[0] == 'regular.jpg'


def test_interrupted_download_preserves_old_fanart(library, monkeypatch):
    old = library / 'fanart.jpg'
    Image.new('RGB', (20, 20)).save(old)
    original = old.read_bytes()
    class Response:
        headers = {}
        def close(self):
            pass
        def raise_for_status(self):
            pass
        def iter_content(self, chunk_size):
            yield b'partial'
            raise requests.ConnectionError('simulated')
    monkeypatch.setattr(requests, 'get', lambda *a, **kw: Response())
    assert not main.download_cover(['https://example.invalid/art.jpg'], str(old))
    assert old.read_bytes() == original


def test_unselected_fanart_must_be_untouched(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().scanner), 'only_ids', ['XYZ-999'])
    (library / 'movie.json').write_text(json.dumps({'dvdid': 'ABC-123', 'preview_pics': ['a.jpg']}))
    folder = library / 'extrafanart'
    folder.mkdir()
    image = folder / 'custom.jpg'
    image.write_bytes(b'incomplete')
    main.fill_missing_fanarts(str(library))
    assert image.exists()


def test_retry_by_cid_when_dvdid_also_present(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    (library / 'abc00123.mp4').touch()
    movies = scan_movies(str(library))
    assert len(movies) == 1 and movies[0].cid and movies[0].dvdid
    monkeypatch.setitem(vars(Cfg().scanner), 'only_ids', [movies[0].cid])
    assert len(scan_movies(str(library))) == 1


def test_failed_cid_parser_must_not_discard_successful_normal_site(monkeypatch):
    movie = Movie(cid='abc00123')
    movie.dvdid, movie.data_src = 'ABC-00123', 'cid'
    def failed(info):
        info.title = 'partial'
        raise ValueError('simulated parse failure')
    def good(info):
        info.title, info.cover = 'ok', 'regular.jpg'
    selection = Cfg().crawler.selection
    for site in selection.cid + selection.normal:
        parser = failed if site in selection.cid else good
        monkeypatch.setitem(sys.modules, 'javsp.web.' + site.value, SimpleNamespace(parse_data=parser))
    main.reset_crawler_stats()
    try:
        result = main.parallel_crawler(movie)
        assert result and movie.data_src == 'normal'
    finally:
        main.reset_crawler_stats()


def test_fanza_search_must_keep_requested_cid(monkeypatch):
    from javsp.web import fanza
    from lxml.html import fromstring

    links = ''.join(
        f'<li><div><p><a href="https://example.invalid/digital/videoa/-/detail/=/cid={cid}/">x</a></p></div></li>'
        for cid in ['abc00123', 'xyz00999']
    )
    doc = fromstring(f'<ul id="list">{links}</ul>')
    monkeypatch.setattr(fanza.request, 'get', lambda *a, **kw: SimpleNamespace(status_code=200, raise_for_status=lambda: None))
    monkeypatch.setattr(fanza, 'resp2html_wrapper', lambda _: doc)
    urls = fanza.get_urls_of_cid('abc00123')
    assert urls and all('cid=abc00123/' in item['url'] for item in urls)


@pytest.mark.parametrize('rating', [
    '<p class="d-review__average"><strong>4.5</strong></p>',
    '<table><tr><td>平均評価：</td><td><img src="/ratings/45.gif"></td></tr></table>',
], ids=['decimal', 'image'])
def test_fanza_score_is_ten_point_string(library, monkeypatch, rating):
    from javsp.web import fanza
    from lxml.html import fromstring

    monkeypatch.setitem(vars(Cfg().crawler), 'hardworking', False)
    doc = fromstring(f"""
        <div class="hreview"><h1>Title</h1></div>
        <table class="mg-b12"><tr><td>
          <div id="sample-video"><a href="cover.jpg">image</a></div>
          <table><tr><td>収録時間：</td><td>90</td></tr>
          <tr><td>品番：</td><td>abc00123</td></tr></table>
          <div class="mg-b20 lh4">Plot</div>{rating}
        </td></tr></table>
    """)
    movie = Movie(cid='abc00123')
    movie.files = [str(library / 'abc00123.mp4')]
    movie.info = MovieInfo(movie)
    fanza.parse_videoa_page(movie.info, doc)
    main.generate_names(movie)
    assert isinstance(movie.info.score, str) and float(movie.info.score) == 9.0


def test_curated_translation_has_priority(monkeypatch):
    from javsp.web import translate as tr
    monkeypatch.setattr(tr, '_load_actress_cache', lambda: {'Name': '旧译'})
    monkeypatch.setattr(tr, '_load_curated_zh', lambda: {'Name': '校对译名'})
    monkeypatch.setattr(tr, '_save_actress_cache', lambda data: None)
    monkeypatch.setattr(tr, 'translate', lambda *a, **kw: {'error': 'offline'})
    assert tr.translate_actress_names(['Name'], Cfg().translator.engine)['Name'] == '校对译名'


@pytest.mark.parametrize('name', ['baidu', 'bing'])
def test_translation_timeout_keeps_original(monkeypatch, name):
    from javsp.web import translate as tr
    engine = SimpleNamespace(name=name, app_id='unused', api_key='unused')
    monkeypatch.setitem(vars(Cfg().translator), 'engine', engine)
    def timeout(*args, **kwargs):
        raise requests.ReadTimeout('simulated')
    monkeypatch.setattr(requests, 'post', timeout)
    info = MovieInfo('ABC-123')
    info.title, info.actress = 'Original', []
    tr.translate_movie_info(info)
    assert info.title == 'Original'


def test_single_movie_end_to_end_control(library):
    (library / 'ABC-123.mp4').write_bytes(b'video')
    done = main.RunNormalMode(scan_movies(str(library)))
    assert len(done) == 1
    output = Path(done[0].save_dir)
    assert (output / 'ABC-123.mp4').read_bytes() == b'video'
    assert (output / 'movie.nfo').is_file()
    assert (output / 'movie.json').is_file()
    assert main.valid_pic(str(output / 'fanart.jpg'))


def test_failed_maintenance_returns_nonzero(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().scanner), 'input_directory', library)
    monkeypatch.setitem(vars(Cfg().summarizer.extra_fanarts), 'only_missing', True)
    monkeypatch.setattr(main, 'setup_logging', lambda: None)
    monkeypatch.setattr(main.colorama, 'init', lambda **kw: None)
    (library / 'movie.json').write_text(json.dumps({'dvdid': 'ABC-123', 'preview_pics': ['missing.jpg']}))
    with pytest.raises(SystemExit) as result:
        main.entry()
    assert result.value.code != 0


@pytest.mark.parametrize('mode', ['normal', 'fill_fanarts'])
def test_gui_retry_history_after_job(tmp_path, monkeypatch, mode):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(tmp_path))
    pytest.importorskip('PySide6.QtWidgets')
    from javsp import gui
    app = gui.QApplication.instance() or gui.QApplication([])
    win = gui.MainWindow()
    try:
        win.last_run = {'folder': str(tmp_path), 'input_dir': str(tmp_path), 'mode': mode}
        win.failed_items = [{'id': 'ABC-123', 'error': 'old failure'}]
        win._save_failures()
        win.failed_items = []
        if mode == 'normal':
            # 重试刚开始就中止，尚未处理任何条目。
            win.stop_requested = True
            win._on_job_finished(1)
            assert win._load_saved_failures()['items']
        else:
            # 上次唯一失败的补图任务，本次已重试成功。
            win.total = 1
            win.done = 1
            win.summary = '成功 1 部，失败 0 部'
            win._on_job_finished(0)
            assert not (win._load_saved_failures() or {}).get('items')
    finally:
        win.deleteLater()
        app.processEvents()
