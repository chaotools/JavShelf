import json
import os

import pytest

from javsp import __main__ as main_mod
from javsp.config import Cfg
from javsp.datatype import Movie, MovieInfo
from javsp.file import scan_movies
from javsp.nfo import write_movie_json
import javsp.web.translate as translate_mod


@pytest.fixture
def in_place_mode():
    summarizer = Cfg().summarizer
    old = summarizer.move_files
    object.__setattr__(summarizer, 'move_files', False)
    yield
    object.__setattr__(summarizer, 'move_files', old)


def _touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, 'wb').close()


def test_scan_movies_in_place_keeps_variants_and_multi_files(tmp_path, in_place_mode):
    root = tmp_path / '#整理完成'
    _touch(root / 'A' / '[IPZZ-348-C] old' / 'IPZZ-348-C.mp4')
    _touch(root / 'B' / '[IPZZ-348-UC] old' / 'IPZZ-348-UC.mp4')
    _touch(root / 'C' / '[FWAY-022] old' / 'FWAY-022.mkv')
    _touch(root / 'C' / '[FWAY-022] old' / 'FWAY-022.mp4')
    movies = scan_movies(str(root))
    assert len(movies) == 3
    assert sorted(m.attr_str for m in movies) == ['', '-C', '-UC']
    fway = [m for m in movies if m.dvdid == 'FWAY-022'][0]
    assert len(fway.files) == 2


def test_translate_title_when_ori_title_from_javdb(monkeypatch):
    calls = []

    def fake_translate(text, engine, actress=[], prompt=None):
        calls.append(text)
        return {'trans': '中文标题'}

    monkeypatch.setattr(translate_mod, 'translate', fake_translate)
    monkeypatch.setattr(translate_mod, 'translate_actress_names', lambda names, engine: {})
    info = MovieInfo('SSIS-365')
    info.title = '日本語タイトル'
    info.ori_title = '日本語タイトル'
    info.actress = ['三上悠亜']
    translate_mod.translate_movie_info(info)
    assert info.title == '中文标题'
    assert info.ori_title == '日本語タイトル'
    assert calls


def test_generate_names_rescrape_target_and_normalize(tmp_path, in_place_mode):
    root = tmp_path / '#整理完成'
    old_dir = root / '旧女优' / '[SSIS-365-UC] old title'
    _touch(old_dir / 'SSIS-365-UC.mp4')
    mov = Movie('SSIS-365')
    mov.files = [str(old_dir / 'SSIS-365-UC.mp4')]
    mov.data_src = 'normal'
    info = MovieInfo(mov)
    info.dvdid = 'SSIS-365'
    info.title = '中文标题'
    info.ori_title = '日本語タイトル'
    info.plot = '剧情'
    info.actress = ['三上悠亚']
    info.actress_pics = {}
    info.genre = ['剧情']
    mov.info = info
    old_cwd = os.getcwd()
    os.chdir(str(root))
    try:
        main_mod.generate_names(mov)
        assert mov.save_dir == str(old_dir)
        expected = root / '三上悠亚' / '[SSIS-365-UC] 中文标题'
        assert os.path.normcase(mov.target_dir) == os.path.normcase(str(expected))
        for path in (mov.nfo_file, mov.fanart_file, mov.poster_file):
            open(path, 'wb').close()
        main_mod.normalize_in_place_folder(mov)
    finally:
        os.chdir(old_cwd)
    assert expected.is_dir()
    assert (expected / 'SSIS-365-UC.mp4').is_file()
    assert (expected / 'movie.nfo').is_file()
    assert not (root / '旧女优').exists()


def test_scan_movies_only_ids(tmp_path, in_place_mode):
    root = tmp_path / '#整理完成'
    _touch(root / 'A' / '[ABC-123] one' / 'ABC-123.mp4')
    _touch(root / 'B' / '[XYZ-999] two' / 'XYZ-999.mp4')
    scanner = Cfg().scanner
    old = scanner.only_ids
    object.__setattr__(scanner, 'only_ids', ['abc-123'])
    try:
        movies = scan_movies(str(root))
    finally:
        object.__setattr__(scanner, 'only_ids', old)
    assert [m.dvdid for m in movies] == ['ABC-123']


def test_write_movie_json(tmp_path):
    mov = Movie('SSIS-365')
    mov.files = [str(tmp_path / 'SSIS-365-UC.mp4')]
    mov.crawler_sources = {'javbus': {'success': True, 'title': '原始日文标题'}}
    info = MovieInfo(mov)
    info.dvdid = 'SSIS-365'
    info.title = '中文标题'
    info.ori_title = '原始日文标题'
    info.ori_plot = '原始日文简介'
    info.publisher = '发行商'
    info.magnet = 'magnet:?xt=urn:btih:xxx'
    mov.info = info
    out = tmp_path / 'movie.json'
    write_movie_json(mov, str(out))
    data = json.loads(out.read_text(encoding='utf-8'))
    assert data['title'] == '中文标题'
    assert data['ori_plot'] == '原始日文简介'
    assert data['publisher'] == '发行商'
    assert data['magnet'].startswith('magnet:')
    assert data['sources']['javbus']['title'] == '原始日文标题'


def test_crawler_circuit_breaker_and_stats(caplog):
    main_mod.reset_crawler_stats()
    try:
        assert not main_mod._crawler_is_disabled('airav')
        for _ in range(main_mod._CRAWLER_FAILURE_THRESHOLD):
            main_mod._crawler_failure('airav', 'network_error')
        assert main_mod._crawler_is_disabled('airav')
        main_mod._crawler_record('airav', 'skipped')
        with caplog.at_level('INFO', logger='main'):
            main_mod.log_crawler_stats()
        assert '站点统计' in caplog.text
        assert 'airav' in caplog.text
        assert '本轮熔断冷却中的站点' in caplog.text
        # 冷却到期后自动恢复
        main_mod._CRAWLER_DISABLED['airav']['until'] = 0
        assert not main_mod._crawler_is_disabled('airav')
    finally:
        main_mod.reset_crawler_stats()


def test_resource_path_frozen(tmp_path, monkeypatch):
    import sys
    from javsp import lib
    exe = tmp_path / 'dist' / 'JavSP.exe'
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(exe))
    assert lib.resource_path('image/unc_mark.png') == str(exe.parent / 'image' / 'unc_mark.png')


def test_javbus_empty_page_raises_website_error(monkeypatch):
    import lxml.html
    from javsp.web import javbus
    from javsp.web.exceptions import WebsiteError

    class Resp:
        url = 'https://www.javbus.com/ABC-123'
        status_code = 200
        text = ''

    monkeypatch.setattr(javbus, 'request_get', lambda *a, **k: Resp())
    monkeypatch.setattr(javbus, 'resp2html', lambda resp: lxml.html.fromstring(
        '<html><head><title>ok</title></head><body></body></html>'))
    movie = MovieInfo('ABC-123')
    with pytest.raises(WebsiteError):
        javbus.parse_data(movie)


def test_javdb_duplicate_uses_first_and_tolerates_login_redirect(monkeypatch):
    import lxml.html
    from javsp.web import javdb
    from javsp.web.exceptions import CredentialError

    search_html = lxml.html.fromstring('''
    <html><body>
      <a class="box" href="/v/AAA" title="Title1">
        <div class="video-title"><strong>ABC-123</strong></div>
        <div class="score"><span><span>8.5分</span></span></div>
        <div class="meta">2024-01-01</div>
        <div><img src="https://example.com/1.jpg"></div>
      </a>
      <a class="box" href="/v/BBB" title="Title2">
        <div class="video-title"><strong>ABC-123</strong></div>
      </a>
    </body></html>''')

    def fake_get(url, _retried=False):
        if '/search' in url:
            return search_html
        raise CredentialError('need login')

    monkeypatch.setattr(javdb, 'get_html_wrapper', fake_get)
    movie = MovieInfo('ABC-123')
    javdb.parse_data(movie)
    assert movie.title == 'Title1'
    assert movie.cover == 'https://example.com/1.jpg'
    assert movie.publish_date == '2024-01-01'


def test_translate_plot_keeps_original_on_empty_result(monkeypatch):
    info = MovieInfo('SSIS-365')
    info.title = '原标题'
    info.plot = '原始简介'
    info.actress = []

    def empty_translate(text, engine, actress=[], prompt=None):
        return {'trans': ''}

    monkeypatch.setattr(translate_mod, 'translate', empty_translate)
    translate_mod.translate_movie_info(info)
    assert info.title == '原标题'
    assert info.plot == '原始简介'
    assert not hasattr(info, 'ori_plot')


def test_fill_missing_fanarts(tmp_path, monkeypatch):
    done = tmp_path / '#整理完成'
    folder = done / '女优' / '[ABC-123] title'
    folder.mkdir(parents=True)
    (folder / 'movie.json').write_text(json.dumps({
        'dvdid': 'ABC-123',
        'preview_pics': ['https://x/0.jpg', 'https://x/1.jpg'],
    }, ensure_ascii=False), encoding='utf-8')
    full_dir = done / '女优' / '[DEF-456] has fanart'
    (full_dir / 'extrafanart').mkdir(parents=True)
    (full_dir / 'extrafanart' / '0.jpg').write_bytes(b'existing')
    (full_dir / 'movie.json').write_text(json.dumps({
        'dvdid': 'DEF-456',
        'preview_pics': ['https://x/0.jpg'],
    }), encoding='utf-8')

    calls = []

    def fake_download(url, dest):
        calls.append((url, dest))
        open(dest, 'wb').write(b'fakeimg')

    monkeypatch.setattr(main_mod, 'download', fake_download)
    monkeypatch.setattr(main_mod, 'valid_pic', lambda p: os.path.getsize(p) > 0)
    monkeypatch.setattr(main_mod.time, 'sleep', lambda seconds: None)
    main_mod.fill_missing_fanarts(str(done))
    assert len(calls) == 2
    assert (folder / 'extrafanart' / '0.jpg').read_bytes() == b'fakeimg'
    assert (folder / 'extrafanart' / '1.jpg').read_bytes() == b'fakeimg'

    # only_ids 过滤：已有效果后清掉，只补匹配的番号
    for f in (folder / 'extrafanart').iterdir():
        f.unlink()
    scanner = Cfg().scanner
    old = scanner.only_ids
    object.__setattr__(scanner, 'only_ids', ['other-999'])
    try:
        calls.clear()
        main_mod.fill_missing_fanarts(str(done))
        assert calls == []
    finally:
        object.__setattr__(scanner, 'only_ids', old)


def test_update_actor_thumbs(tmp_path):
    root = tmp_path / '#整理完成'
    folder = root / '女优' / '[ABC-123] title'
    folder.mkdir(parents=True)
    data = {
        'dvdid': 'ABC-123',
        'actress': ['中文名'],
        'actress_pics': {'中文名': 'https://www.javbus.com/pics/actress/x.jpg'},
        'sources': {
            'javbus': {'actress_pics': {'日文名': 'https://www.javbus.com/pics/actress/x.jpg'}},
            'jav321': {'actress_pics': {'日文名': 'https://pics.dmm.co.jp/mono/actjpgs/x.jpg'}},
        },
    }
    (folder / 'movie.json').write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    nfo = ('<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n'
           '<movie><title>t</title>'
           '<actor><name>中文名</name><thumb>https://www.javbus.com/pics/actress/x.jpg</thumb></actor>'
           '</movie>')
    (folder / 'movie.nfo').write_text(nfo, encoding='utf-8')
    main_mod.update_actor_thumbs(str(root))
    updated = (folder / 'movie.nfo').read_text(encoding='utf-8')
    assert 'https://pics.dmm.co.jp/mono/actjpgs/x.jpg' in updated
    assert 'javbus.com/pics/actress' not in updated


def test_info_summary_prefers_dmm_actress_pics():
    movie = Movie('ABC-123')
    bus = MovieInfo(movie)
    bus.title = '标题'
    bus.cover = 'https://example.com/cover.jpg'
    bus.actress = ['日文名']
    bus.actress_pics = {'日文名': 'https://www.javbus.com/pics/actress/x.jpg'}
    dmm = MovieInfo(movie)
    dmm.actress_pics = {'日文名': 'https://pics.dmm.co.jp/mono/actjpgs/x.jpg'}
    assert main_mod.info_summary(movie, {'javbus': bus, 'jav321': dmm})
    assert movie.info.actress_pics['日文名'] == 'https://pics.dmm.co.jp/mono/actjpgs/x.jpg'
