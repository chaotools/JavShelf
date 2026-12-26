"""A07 翻译质量、词典与本地服务生命周期离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_translation_service.py
只使用临时目录、临时数据库和模拟引擎/进程；不访问网络。
"""
import copy
import threading
import time
from types import SimpleNamespace

import pytest

from javsp.config import Cfg
from javsp.datatype import MovieInfo
from javsp.services import translation as translation_service
from javsp.storage import cache as cache_mod
from javsp.storage import db as storage_db
from javsp.web import translate as tr


@pytest.fixture
def active_store(tmp_path):
    db = storage_db.open_cache_database(state_dir=tmp_path / 'state')
    db.prepare()
    store = cache_mod.CacheStore(db)
    previous = cache_mod.activate_cache(store)
    try:
        yield db, store
    finally:
        cache_mod.deactivate_cache(previous)
        db.close()


def _engine():
    return SimpleNamespace(name='openai', model='mock', url='http://127.0.0.1:9/v1',
                           api_key='sk-SECRET')


def _row_count(db):
    return db.connection().execute('SELECT COUNT(*) FROM translations').fetchone()[0]


def test_translation_runtime_config_defaults():
    runtime = Cfg().translation_runtime
    assert runtime.max_inflight == 1
    assert runtime.idle_minutes == 10
    assert runtime.glossary_revision == '1'
    assert runtime.model_version == ''


def test_pure_chinese_skipped_by_default_and_can_force_translate(active_store, monkeypatch):
    db, store = active_store
    engine = _engine()
    calls = []

    def fake_engine(texts, engine, actress=[], prompt=None):
        calls.append(texts)
        return {'trans': '强译结果' if texts == '纯汉字标题' else f'译:{texts}'}

    monkeypatch.setattr(tr, '_translate_engine', fake_engine)
    with translation_service.translation_context(field='title', context=[]):
        skipped = tr.translate('纯汉字标题', engine)
    assert skipped['trans'] == '纯汉字标题'
    assert skipped['skipped'] == 'chinese'
    assert skipped['orig'] == '纯汉字标题'
    assert calls == []
    assert _row_count(db) == 0

    with translation_service.translation_context(field='title', context=[], force_translate=True):
        forced = tr.translate('纯汉字标题', engine)
    assert forced['trans'] == '强译结果'
    assert 'skipped' not in forced
    assert calls == ['纯汉字标题']
    assert _row_count(db) == 1

    # 强制翻译结果可被普通调用复用
    with translation_service.translation_context(field='title', context=[]):
        cached = tr.translate('纯汉字标题', engine)
    assert cached['trans'] == '强译结果'
    assert calls == ['纯汉字标题']

    # 含假名或拉丁字符的内容不算纯中文，正常翻译
    with translation_service.translation_context(field='title', context=[]):
        jp = tr.translate('日本語タイトル', engine)
    assert jp['trans'] == '译:日本語タイトル'
    with translation_service.translation_context(field='title', context=[]):
        mixed = tr.translate('ABC-123 标题', engine)
    assert mixed['trans'] == '译:ABC-123 标题'


def test_translate_movie_info_skips_chinese_and_honors_fields(active_store, monkeypatch):
    db, store = active_store
    engine = _engine()
    calls = []
    monkeypatch.setitem(vars(Cfg().translator), 'engine', engine)
    monkeypatch.setitem(vars(Cfg().translator.fields), 'title', True)
    monkeypatch.setitem(vars(Cfg().translator.fields), 'plot', False)
    monkeypatch.setitem(vars(Cfg().translator.fields), 'actress', False)

    def fake_engine(texts, engine, actress=[], prompt=None):
        calls.append(texts)
        return {'trans': f'译:{texts}'}

    monkeypatch.setattr(tr, '_translate_engine', fake_engine)
    info = MovieInfo('ABC-123')
    info.title, info.plot, info.actress = '纯汉字标题', '日本語のあらすじ', []
    tr.translate_movie_info(info)
    assert info.title == '纯汉字标题'
    assert info.plot == '日本語のあらすじ'  # plot 字段关闭
    assert not info.ori_title
    assert not getattr(info, 'ori_plot', None)
    assert calls == []

    with translation_service.translation_context(force_translate=True):
        tr.translate_movie_info(info)
    assert info.title == '译:纯汉字标题'
    assert info.ori_title == '纯汉字标题'
    assert info.plot == '日本語のあらすじ'
    assert calls == ['纯汉字标题']

    info2 = MovieInfo('ABC-124')
    info2.title, info2.plot, info2.actress = '日本語タイトル', '日本語のあらすじ', []
    monkeypatch.setitem(vars(Cfg().translator.fields), 'plot', True)
    tr.translate_movie_info(info2)
    assert info2.title == '译:日本語タイトル'
    assert info2.plot == '译:日本語のあらすじ'
    assert info2.ori_title == '日本語タイトル'
    assert info2.ori_plot == '日本語のあらすじ'
    assert calls == ['纯汉字标题', '日本語タイトル', '日本語のあらすじ']
    assert _row_count(db) == 3  # 标题强制译文 + info2 标题/简介


def test_glossary_terms_locked_and_revision_invalidates(active_store, monkeypatch):
    db, store = active_store
    engine = _engine()
    glossary = {'三上悠亜': '三上悠亚', '相沢みなみ': '相泽南'}
    monkeypatch.setattr(translation_service, 'load_glossary', lambda: dict(glossary))
    seen_inputs = []

    def fake_engine(texts, engine, actress=[], prompt=None):
        seen_inputs.append(texts)
        return {
            'trans': f'译:{texts}',
            'orig_break': [texts],
            'trans_break': [f'译:{texts}'],
        }

    monkeypatch.setattr(tr, '_translate_engine', fake_engine)
    with translation_service.translation_context(field='title', context=[]):
        result = tr.translate('三上悠亜の作品', engine)
    assert '__JAVSP_TERM_' in seen_inputs[0]
    assert '三上悠亜' not in seen_inputs[0]
    assert '三上悠亚' in result['trans']
    assert '__JAVSP_TERM_' not in result['trans']
    assert result['orig_break'] == ['三上悠亜の作品']
    assert '三上悠亚' in result['trans_break'][0]
    assert result['orig'] == '三上悠亜の作品'
    assert _row_count(db) == 1

    with translation_service.translation_context(field='title', context=[]):
        cached = tr.translate('三上悠亜の作品', engine)
    assert cached == result
    assert len(seen_inputs) == 1

    monkeypatch.setitem(vars(Cfg().translation_runtime), 'glossary_revision', '2')
    with translation_service.translation_context(field='title', context=[]):
        tr.translate('三上悠亜の作品', engine)
    assert len(seen_inputs) == 2
    assert isinstance(translation_service.load_glossary(), dict)


@pytest.mark.parametrize('translated,expected_issue', [
    ('', 'empty_output'),
    ('    ', 'empty_output'),
    ('一行目だけ', 'missing_segments'),
    ('重复内容重复内容重复内容重复内容', 'abnormal_repetition'),
    ('同じです。同じです。同じです。同じです。', 'abnormal_repetition'),
])
def test_quality_flags_bad_translations_for_review(
        active_store, monkeypatch, translated, expected_issue):
    db, store = active_store
    engine = _engine()
    source = '一行目のテスト\n二行目のテスト' if expected_issue == 'missing_segments' else 'テスト文'
    monkeypatch.setattr(tr, '_translate_engine',
                        lambda texts, engine, actress=[], prompt=None: {'trans': translated})
    with translation_service.translation_context(field=f'q-{expected_issue}', context=[]):
        result = tr.translate(source, engine)
    assert result['quality_flag'] == 'needs_review'
    assert expected_issue in result['quality_issues']
    if not translated.strip():
        assert _row_count(db) == 0
    else:
        row = db.connection().execute(
            'SELECT quality_flag FROM translations').fetchone()
        assert row['quality_flag'] == 'needs_review'


def test_quality_break_mismatch_and_good_translation(active_store, monkeypatch):
    db, store = active_store
    engine = _engine()

    def mismatch(texts, engine, actress=[], prompt=None):
        return {'trans': 'A B', 'orig_break': ['a', 'b'], 'trans_break': ['A']}

    monkeypatch.setattr(tr, '_translate_engine', mismatch)
    with translation_service.translation_context(field='title', context=[]):
        result = tr.translate('テスト文', engine)
    assert result['quality_flag'] == 'needs_review'
    assert 'missing_segments' in result['quality_issues']

    def good(texts, engine, actress=[], prompt=None):
        return {'trans': '正常译文'}

    monkeypatch.setattr(tr, '_translate_engine', good)
    with translation_service.translation_context(field='plot', context=[]):
        good_result = tr.translate('テスト文', engine)
    assert 'quality_flag' not in good_result
    assert good_result['trans'] == '正常译文'
    assert good_result['orig'] == 'テスト文'
    rows = db.connection().execute(
        'SELECT quality_flag FROM translations ORDER BY cache_key').fetchall()
    assert any(row['quality_flag'] == 'needs_review' for row in rows)
    assert any(row['quality_flag'] is None for row in rows)


class _FakeProc:
    def __init__(self):
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.returncode = -9


def test_local_service_prewarm_idle_release_and_shutdown():
    clock = [100.0]
    health = [False]
    starts = []

    def start_process():
        proc = _FakeProc()
        starts.append(proc)
        return proc

    def fake_sleep(seconds):
        clock[0] += seconds
        if clock[0] >= 100.5:
            health[0] = True

    service = translation_service.LocalTranslationService(
        health_check=lambda: health[0],
        start_process=start_process,
        clock=lambda: clock[0],
        sleep=fake_sleep,
        max_inflight=1,
        idle_minutes=1,
        prewarm_timeout=5,
    )
    assert service.prewarm() is True
    assert service.owned is True
    assert service.ready is True
    assert len(starts) == 1
    proc = starts[0]

    assert service.idle_expired() is False
    clock[0] += 30
    assert service.release_if_idle() is False
    assert service.owned is True
    clock[0] += 31
    assert service.release_if_idle() is True
    assert proc.terminated is True
    assert service.owned is False
    assert service.shutdown() is False

    # 启动失败/超时时清理本次启动的进程
    bad_health = [False]
    bad_starts = []

    def bad_start():
        proc = _FakeProc()
        bad_starts.append(proc)
        return proc

    bad_clock = [200.0]

    def bad_sleep(seconds):
        bad_clock[0] += seconds

    bad_service = translation_service.LocalTranslationService(
        health_check=lambda: bad_health[0],
        start_process=bad_start,
        clock=lambda: bad_clock[0],
        sleep=bad_sleep,
        prewarm_timeout=0.5,
    )
    assert bad_service.prewarm() is False
    assert bad_starts and bad_starts[0].terminated is True
    assert bad_service.owned is False

    # 外部已启动的模型服务不接管、不停止
    external_stops = []
    external = translation_service.LocalTranslationService(
        health_check=lambda: True,
        start_process=lambda: (_ for _ in ()).throw(AssertionError('不应启动')),
        stop_process=lambda proc: external_stops.append(proc),
        clock=lambda: 300.0,
    )
    assert external.prewarm() is True
    assert external.owned is False
    assert external.shutdown() is False
    assert external_stops == []


def test_local_service_shutdown_respects_active_tasks_and_limits_concurrency():
    clock = [400.0]
    proc = _FakeProc()
    stops = []
    health = [False]

    def start_owned():
        health[0] = True
        return proc

    service = translation_service.LocalTranslationService(
        health_check=lambda: health[0],
        start_process=start_owned,
        stop_process=lambda p: stops.append(p),
        clock=lambda: clock[0],
        max_inflight=1,
        idle_minutes=1,
    )
    assert service.prewarm() is True
    assert service.owned is True
    entered = []
    release = threading.Event()

    def worker(index):
        with service.task():
            entered.append(index)
            if index == 1:
                release.wait(2.0)

    first = threading.Thread(target=worker, args=(1,))
    first.start()
    deadline = time.time() + 2.0
    while not entered and time.time() < deadline:
        time.sleep(0.01)
    assert entered == [1]
    second = threading.Thread(target=worker, args=(2,))
    second.start()
    time.sleep(0.05)
    assert entered == [1]
    assert service.active_tasks == 1
    assert service.max_observed_active == 1
    clock[0] += 120
    assert service.release_if_idle() is False
    assert service.shutdown() is False
    assert service.owned is True
    assert stops == []

    release.set()
    first.join(timeout=2.0)
    second.join(timeout=2.0)
    assert entered == [1, 2]
    assert service.active_tasks == 0
    assert service.max_observed_active == 1
    assert service.shutdown() is True
    assert stops == [proc]
    assert service.owned is False


def test_gui_translation_service_integration(tmp_path, monkeypatch):
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    (tmp_path / 'config.yml').write_text(
        'translation_runtime:\n  max_inflight: 2\n  idle_minutes: 5\n', encoding='utf-8')
    monkeypatch.setenv('JAVSP_GUI_APP_DIR', str(tmp_path))
    pytest.importorskip('PySide6.QtWidgets')
    from javsp import gui

    runtime = gui._load_translation_runtime_config(tmp_path)
    assert runtime == {'max_inflight': 2, 'idle_minutes': 5}
    app = gui.QApplication.instance() or gui.QApplication([])
    win = gui.MainWindow()
    try:
        assert win.translation_service.max_inflight == 2
        assert win.translation_service.idle_minutes == 5

        clock = [500.0]
        proc = _FakeProc()
        stops = []
        win.translation_service = translation_service.LocalTranslationService(
            health_check=lambda: True,
            start_process=lambda: proc,
            stop_process=lambda p: stops.append(p),
            clock=lambda: clock[0],
            idle_minutes=1,
        )
        assert win._start_translation_server() is True
        assert win.translation_service.owned is True
        win.translation_service.mark_ready()
        clock[0] += 61
        win._on_idle_tick()
        assert stops == [proc]
        assert win.translation_service.owned is False
        assert win.service_label.text() == '翻译服务：已停止'
    finally:
        win.deleteLater()
        app.processEvents()
