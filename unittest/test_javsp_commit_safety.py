"""第三轮离线测试。使用默认 config.yml，从仓库根目录运行
python -m pytest -q unittest/test_javsp_commit_safety.py --tb=short
所有文件都在临时目录内生成。网络和故障均为模拟。
"""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from lxml.html import fromstring
from PIL import Image

from javsp import __main__ as main
from javsp.config import Cfg
from javsp.datatype import MovieInfo
from javsp.file import scan_movies


@pytest.fixture
def library(tmp_path, monkeypatch):
    cfg = Cfg()
    monkeypatch.chdir(tmp_path)
    for section, key, value in [
        (cfg.scanner, 'input_directory', tmp_path),
        (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'only_ids', []),
        (cfg.scanner, 'manual', False),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'hard_link', False),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.translator, 'engine', None),
    ]:
        monkeypatch.setitem(vars(section), key, value)
    cover = tmp_path / 'blank.jpg'
    Image.new('RGB', (160, 120), 'white').save(cover)

    def site(movie):
        info = MovieInfo(movie)
        info.title, info.actress, info.cover = 'Title', ['Actor'], str(cover)
        info.preview_pics = [str(cover)]
        return {'javbus': info}

    monkeypatch.setattr(main, 'parallel_crawler', site)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    return tmp_path


def process(root):
    movies = scan_movies(str(root))
    assert len(movies) == 1
    return main.RunNormalMode(movies)


def block_publish(monkeypatch, filename):
    publish = main._publish_file_no_overwrite

    def guarded(src, dst):
        if Path(dst).name == filename and '.javsp_stage_' not in str(dst):
            raise PermissionError('simulated destination in use')
        return publish(src, dst)

    monkeypatch.setattr(main, '_publish_file_no_overwrite', guarded)


@pytest.mark.parametrize('nested, hardlink', [(False, False), (True, True), (True, False)])
def test_publish_failure_restores_video(library, monkeypatch, nested, hardlink):
    monkeypatch.setitem(vars(Cfg().summarizer.path), 'hard_link', hardlink)
    folder = library / 'incoming' if nested else library
    folder.mkdir(exist_ok=True)
    source = folder / 'ABC-123.mp4'
    source.write_bytes(b'original')
    with monkeypatch.context() as patch:
        block_publish(patch, 'movie.json')
        assert not process(library)
    assert source.is_file(), list(library.rglob('*.mp4'))
    assert source.read_bytes() == b'original'
    assert not list(library.rglob('.javsp_stage_*'))
    assert len(process(library)) == 1


def test_failed_preview_publish_does_not_prevent_retry(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer.extra_fanarts), 'enabled', True)
    source = library / 'ABC-123.mp4'
    source.write_bytes(b'original')
    with monkeypatch.context() as patch:
        block_publish(patch, '0.jpg')
        assert not process(library)
    assert source.read_bytes() == b'original'
    assert len(process(library)) == 1


def test_publish_does_not_overwrite_late_arrival(library, monkeypatch):
    source = library / 'ABC-123.mp4'
    source.write_bytes(b'original')
    commit = main._commit_stage
    late = []

    def concurrent_creation(stage, final):
        other = Path(final) / 'movie.nfo'
        other.write_bytes(b'created by another process')
        late.append(other)
        return commit(stage, final)

    monkeypatch.setattr(main, '_commit_stage', concurrent_creation)
    process(library)
    assert late and late[0].read_bytes() == b'created by another process'


def test_stage_enumeration_error_must_not_report_success(library, monkeypatch):
    source = library / 'ABC-123.mp4'
    source.write_bytes(b'original')
    scandir = os.scandir

    def inaccessible(path):
        if '.javsp_stage_' in str(path):
            raise PermissionError('temporary read failure')
        return scandir(path)

    commit = main._commit_stage

    def commit_with_read_failure(stage, final):
        with monkeypatch.context() as patch:
            patch.setattr(os, 'scandir', inaccessible)
            return commit(stage, final)

    monkeypatch.setattr(main, '_commit_stage', commit_with_read_failure)
    done = process(library)
    if done:
        assert Path(done[0].nfo_file).is_file()
        assert Path(done[0].poster_file).is_file()
    else:
        assert source.read_bytes() == b'original'


def test_rescan_interrupted_json_write_preserves_original(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    folder = library / 'old'
    folder.mkdir()
    (folder / 'ABC-123.mp4').touch()
    metadata = folder / 'movie.json'
    metadata.write_bytes(b'{"title":"old"}')
    dump = json.dump

    def interrupted(data, fp, *args, **kwargs):
        if isinstance(data, dict) and data.get('dvdid') == 'ABC-123':
            fp.write('{"title":')
            raise OSError('simulated write failure')
        return dump(data, fp, *args, **kwargs)

    monkeypatch.setattr(json, 'dump', interrupted)
    assert not process(library)
    assert metadata.read_bytes() == b'{"title":"old"}'


def test_rescan_preserves_ignored_empty_directories(library, monkeypatch):
    monkeypatch.setitem(vars(Cfg().summarizer), 'move_files', False)
    protected = library / '#不要扫描' / 'reserved'
    protected.mkdir(parents=True)
    folder = library / 'old'
    folder.mkdir()
    (folder / 'ABC-123.mp4').touch()
    monkeypatch.setattr(main, 'import_crawlers', lambda: None)
    monkeypatch.setattr(main, 'setup_logging', lambda: None)
    monkeypatch.setattr(main.colorama, 'init', lambda **kw: None)
    with pytest.raises(SystemExit) as result:
        main.entry()
    assert result.value.code == 0
    assert protected.is_dir()


def test_gui_early_failure_keeps_previous_record(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(tmp_path))
    pytest.importorskip('PySide6.QtWidgets')
    from javsp import gui
    app = gui.QApplication.instance() or gui.QApplication([])
    win = gui.MainWindow()
    try:
        win.last_run = dict(mode='normal', folder=str(tmp_path), input_dir=str(tmp_path), retry_ids=None)
        win.failed_items = [dict(id='ABC-123', error='old failure')]
        win._save_failures()
        win.failed_items = []
        # 同一目录再次启动普通任务，子进程在输出扫描结果前非零退出。
        win._on_job_finished(1)
        assert win._load_saved_failures()['items']
    finally:
        win.deleteLater()
        app.processEvents()


def fanza_page(cid, rating=''):
    return fromstring(f"""
        <div class="hreview"><h1>Title</h1></div>
        <table class="mg-b12"><tr><td>
          <div id="sample-video"><a href="cover.jpg">image</a></div>
          <table><tr><td>収録時間：</td><td>90</td></tr>
          <tr><td>品番：</td><td>{cid}</td></tr></table>
          <div class="mg-b20 lh4">Plot</div>{rating}
        </td></tr></table>
    """)


def test_rejected_fanza_page_does_not_leak_score(monkeypatch):
    from javsp.web import fanza
    monkeypatch.setitem(vars(Cfg().crawler), 'hardworking', False)
    pages = {'first': fanza_page('xyz00999', '<p class="d-review__average"><strong>4.5</strong></p>'),
             'second': fanza_page('abc00123')}
    monkeypatch.setattr(fanza.request, 'get', lambda url, **kw: SimpleNamespace(
        status_code=200 if url in pages else 404, url=url))
    monkeypatch.setattr(fanza, 'get_urls_of_cid', lambda _: [dict(type='videoa', url=k) for k in pages])
    monkeypatch.setattr(fanza, 'resp2html_wrapper', lambda response: pages[response.url])
    info = MovieInfo(cid='abc00123')
    fanza.parse_data(info)
    assert info.cid == 'abc00123' and info.url == 'second'
    assert not info.score


def test_optional_preview_script_missing(monkeypatch):
    from javsp.web import fanza
    monkeypatch.setitem(vars(Cfg().crawler), 'hardworking', True)
    monkeypatch.setattr(fanza.request, 'get_html', lambda _: fromstring('<div>No preview</div>'))
    info = MovieInfo(cid='abc00123')
    fanza.parse_videoa_page(info, fanza_page('abc00123'))
    assert info.title == 'Title' and info.cover == 'cover.jpg'
