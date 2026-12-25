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
        assert '本轮已熔断跳过' in caplog.text
    finally:
        main_mod.reset_crawler_stats()
