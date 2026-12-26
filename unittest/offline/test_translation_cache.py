"""A05 译文缓存与并发请求合并离线测试。

从仓库根目录运行:
    python -m pytest -q unittest/offline/test_translation_cache.py
只使用临时目录、临时数据库和模拟翻译引擎；不访问网络。
"""
import copy
import json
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


def _engine(name='openai', model='mock-1', url='http://127.0.0.1:9/v1/chat/completions',
            api_key='sk-SECRET-KEY'):
    return SimpleNamespace(name=name, model=model, url=url, api_key=api_key)


def _in_context(field, context, func):
    with translation_service.translation_context(field=field, context=context):
        return func()


def test_singleflight_merges_ten_identical_requests(active_store, monkeypatch):
    db, store = active_store
    engine = _engine()
    calls = []
    lock = threading.Lock()
    barrier = threading.Barrier(10)

    def fake_engine(texts, engine, actress=[], prompt=None):
        with lock:
            calls.append(texts)
        time.sleep(0.1)
        return {'trans': '译文', 'orig_break': ['テスト原文'], 'trans_break': ['译文']}

    monkeypatch.setattr(tr, '_translate_engine', fake_engine)
    results = [None] * 10
    errors = []

    def worker(index):
        try:
            with translation_service.translation_context(field='title', context=['演员']):
                barrier.wait(timeout=10)
                results[index] = tr.translate('テスト原文', engine, actress=['演员'])
        except Exception as e:
            errors.append(repr(e))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert len(calls) == 1
    expected = {'trans': '译文', 'orig': 'テスト原文', 'orig_break': ['テスト原文'], 'trans_break': ['译文']}
    assert results == [expected] * 10
    assert len({id(result) for result in results}) == 10
    stats = store.stats()
    assert stats['translation_miss'] == 1
    assert stats['translation_write'] == 1
    assert db.connection().execute('SELECT COUNT(*) FROM translations').fetchone()[0] == 1

    results[0]['trans'] = '被修改'
    results[0]['orig_break'].append('污染')
    assert results[1] == expected
    with translation_service.translation_context(field='title', context=['演员']):
        cached = tr.translate('テスト原文', engine, actress=['演员'])
    assert cached == expected
    assert len(calls) == 1
    assert store.stats()['translation_hit'] == 1


def test_translation_cache_key_policy():
    engine = _engine()
    base = translation_service.make_translation_cache_key(
        field='title', text='テスト原文', engine=engine, prompt=None,
        glossary_revision='1', context=['A'], params={'temperature': 0})
    same = translation_service.make_translation_cache_key(
        field='title', text='テスト原文', engine=_engine(api_key='different-secret'),
        prompt=None, glossary_revision='1', context=['A'], params={'temperature': 0})
    assert base == same
    variants = [
        translation_service.make_translation_cache_key(
            field='plot', text='テスト原文', engine=engine, glossary_revision='1', context=['A']),
        translation_service.make_translation_cache_key(
            field='title', text='另一段', engine=engine, glossary_revision='1', context=['A']),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=_engine(model='mock-2'),
            glossary_revision='1', context=['A']),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=_engine(name='claude'),
            glossary_revision='1', context=['A']),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=_engine(url='http://127.0.0.1:8/v1'),
            glossary_revision='1', context=['A']),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=engine, prompt='自定义提示',
            glossary_revision='1', context=['A']),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=engine,
            glossary_revision='2', context=['A']),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=engine,
            glossary_revision='1', context=['B']),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=engine,
            glossary_revision='1', context=['A'], params={'temperature': 1}),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=engine,
            glossary_revision='1', context=['A'], target_lang='en'),
        translation_service.make_translation_cache_key(
            field='title', text='テスト原文', engine=engine,
            glossary_revision='1', context=['A'], model_version='v2'),
    ]
    assert all(key != base for key in variants)
    assert len(set(variants)) == len(variants)
    assert 'SECRET' not in base


def test_model_prompt_context_field_change_retranslates(active_store, monkeypatch):
    db, store = active_store
    calls = []

    def fake_engine(texts, engine, actress=[], prompt=None):
        calls.append((texts, getattr(engine, 'model', None), prompt))
        return {'trans': f"译:{getattr(engine, 'model', '')}:{texts}"}

    monkeypatch.setattr(tr, '_translate_engine', fake_engine)
    engine = _engine(model='model-a')
    other_model = _engine(model='model-b')

    def call(engine_obj, field='title', context=('A',), prompt=None):
        with translation_service.translation_context(field=field, context=list(context)):
            return tr.translate('テスト原文', engine_obj, prompt=prompt)

    assert call(engine)['trans'] == '译:model-a:テスト原文'
    assert call(engine)['trans'] == '译:model-a:テスト原文'
    assert len(calls) == 1
    assert call(other_model)['trans'] == '译:model-b:テスト原文'
    assert len(calls) == 2
    assert call(engine)['trans'] == '译:model-a:テスト原文'
    assert len(calls) == 2
    assert call(engine, context=('B',))['trans'] == '译:model-a:テスト原文'
    assert len(calls) == 3
    assert call(engine, field='plot')['trans'] == '译:model-a:テスト原文'
    assert len(calls) == 4
    assert call(engine, prompt='提示一')['trans'] == '译:model-a:テスト原文'
    assert len(calls) == 5
    assert call(engine, prompt='提示一')['trans'] == '译:model-a:テスト原文'
    assert len(calls) == 5
    monkeypatch.setitem(vars(Cfg().translation_runtime), 'glossary_revision', '2')
    assert call(engine)['trans'] == '译:model-a:テスト原文'
    assert len(calls) == 6
    monkeypatch.setenv('JAVSP_TRANSLATION_MODEL_VERSION', 'weights-2')
    assert call(engine)['trans'] == '译:model-a:テスト原文'
    assert len(calls) == 7


def test_waiter_timeout_exits_and_owner_completes(active_store, monkeypatch):
    db, store = active_store
    engine = _engine()
    started = threading.Event()
    release = threading.Event()
    calls = []
    lock = threading.Lock()

    def slow_engine(texts, engine, actress=[], prompt=None):
        with lock:
            calls.append(texts)
        started.set()
        release.wait(3.0)
        return {'trans': '完成'}

    monkeypatch.setattr(tr, '_translate_engine', slow_engine)
    monkeypatch.setattr(translation_service, 'DEFAULT_WAIT_TIMEOUT', 0.05)
    owner_result = {}
    waiter_result = {}

    def owner():
        owner_result['value'] = _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))

    def waiter():
        waiter_result['value'] = _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))

    owner_thread = threading.Thread(target=owner)
    owner_thread.start()
    assert started.wait(1.0)
    waiter_thread = threading.Thread(target=waiter)
    waiter_thread.start()
    waiter_thread.join(timeout=1.0)
    assert not waiter_thread.is_alive()
    assert 'error' in waiter_result['value']
    assert translation_service.inflight_count() == 1

    release.set()
    owner_thread.join(timeout=2.0)
    assert owner_result['value'] == {'trans': '完成', 'orig': 'テスト原文'}
    assert len(calls) == 1
    assert translation_service.inflight_count() == 0
    cached = _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))
    assert cached == {'trans': '完成', 'orig': 'テスト原文'}
    assert len(calls) == 1


def test_owner_failure_releases_waiters_and_not_cached(active_store, monkeypatch):
    db, store = active_store
    engine = _engine()
    started = threading.Event()
    release = threading.Event()
    calls = []
    lock = threading.Lock()
    should_fail = [True]

    def flaky_engine(texts, engine, actress=[], prompt=None):
        with lock:
            calls.append(texts)
        if should_fail[0]:
            started.set()
            release.wait(3.0)
            return {'error': '模拟失败'}
        return {'trans': '成功译文'}

    monkeypatch.setattr(tr, '_translate_engine', flaky_engine)
    monkeypatch.setattr(translation_service, 'DEFAULT_WAIT_TIMEOUT', 1.0)
    owner_result = {}
    waiter_result = {}

    def owner():
        owner_result['value'] = _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))

    def waiter():
        waiter_result['value'] = _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))

    owner_thread = threading.Thread(target=owner)
    owner_thread.start()
    assert started.wait(1.0)
    waiter_thread = threading.Thread(target=waiter)
    waiter_thread.start()
    time.sleep(0.05)
    release.set()
    owner_thread.join(timeout=2.0)
    waiter_thread.join(timeout=2.0)
    assert not waiter_thread.is_alive()
    assert owner_result['value'] == {'error': '模拟失败'}
    assert waiter_result['value'] == {'error': '模拟失败'}
    assert translation_service.inflight_count() == 0
    assert db.connection().execute('SELECT COUNT(*) FROM translations').fetchone()[0] == 0

    should_fail[0] = False
    result = _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))
    assert result == {'trans': '成功译文', 'orig': 'テスト原文'}
    assert len(calls) == 2
    assert db.connection().execute('SELECT COUNT(*) FROM translations').fetchone()[0] == 1


def test_failed_empty_identity_results_not_cached(tmp_path, monkeypatch):
    db = storage_db.open_cache_database(state_dir=tmp_path / 'state')
    db.prepare()
    store = cache_mod.CacheStore(db)
    previous = cache_mod.activate_cache(store)
    try:
        engine = _engine()
        monkeypatch.setitem(vars(Cfg().translator), 'engine', engine)
        monkeypatch.setitem(vars(Cfg().translator.fields), 'title', True)
        monkeypatch.setitem(vars(Cfg().translator.fields), 'plot', True)
        monkeypatch.setitem(vars(Cfg().translator.fields), 'actress', False)
        monkeypatch.setattr(tr, '_translate_engine',
                            lambda texts, engine, actress=[], prompt=None: {'error': 'offline'})
        info = MovieInfo('ABC-123')
        info.title, info.plot, info.actress = 'テスト原标题', 'テスト原简介', []
        tr.translate_movie_info(info)
        assert info.title == 'テスト原标题' and info.plot == 'テスト原简介'
        assert not hasattr(info, 'ori_plot')
        assert db.connection().execute('SELECT COUNT(*) FROM translations').fetchone()[0] == 0

        for result in ({'trans': ''}, {'trans': 'テスト原标题'}):
            calls = []

            def dispatch(texts, engine, actress=[], prompt=None, _result=result):
                calls.append(texts)
                return copy.deepcopy(_result)

            monkeypatch.setattr(tr, '_translate_engine', dispatch)
            with translation_service.translation_context(field='title', context=[]):
                assert tr.translate('テスト原标题', engine)['trans'] == result['trans']
            with translation_service.translation_context(field='title', context=[]):
                tr.translate('テスト原标题', engine)
            assert len(calls) == 2
        assert db.connection().execute('SELECT COUNT(*) FROM translations').fetchone()[0] == 0
    finally:
        cache_mod.deactivate_cache(previous)
        db.close()


def test_translation_success_caches_fields_and_breaks(tmp_path, monkeypatch):
    db = storage_db.open_cache_database(state_dir=tmp_path / 'state')
    db.prepare()
    store = cache_mod.CacheStore(db)
    previous = cache_mod.activate_cache(store)
    try:
        engine = _engine()
        monkeypatch.setitem(vars(Cfg().translator), 'engine', engine)
        monkeypatch.setitem(vars(Cfg().translator.fields), 'title', True)
        monkeypatch.setitem(vars(Cfg().translator.fields), 'plot', True)
        monkeypatch.setitem(vars(Cfg().translator.fields), 'actress', False)
        calls = []

        def dispatch(texts, engine, actress=[], prompt=None):
            calls.append(texts)
            return {'trans': '中文' + texts, 'orig_break': [texts], 'trans_break': ['中文' + texts]}

        monkeypatch.setattr(tr, '_translate_engine', dispatch)
        info1 = MovieInfo('ABC-123')
        info1.title, info1.plot, info1.actress = 'テスト标题原文', 'テスト简介原文', []
        tr.translate_movie_info(info1)
        assert info1.title == '中文テスト标题原文'
        assert info1.plot == '中文テスト简介原文'
        assert info1.ori_title == 'テスト标题原文'
        assert info1.ori_title_break == ['テスト标题原文']
        assert info1.title_break == ['中文テスト标题原文']
        assert len(calls) == 2

        info2 = MovieInfo('ABC-124')
        info2.title, info2.plot, info2.actress = 'テスト标题原文', 'テスト简介原文', []
        tr.translate_movie_info(info2)
        assert info2.title == '中文テスト标题原文' and info2.plot == '中文テスト简介原文'
        assert info2.ori_title_break == ['テスト标题原文']
        assert info2.title_break == ['中文テスト标题原文']
        assert len(calls) == 2
        stats = store.stats()
        assert stats['translation_write'] == 2
        assert stats['translation_hit'] == 2
        assert stats['translation_miss'] == 2
    finally:
        cache_mod.deactivate_cache(previous)
        db.close()


def test_force_refresh_retranslates_and_updates_cache(active_store, monkeypatch):
    db, store = active_store
    engine = _engine()
    answers = ['旧译', '新译']
    calls = []

    def dispatch(texts, engine, actress=[], prompt=None):
        calls.append(texts)
        return {'trans': answers[min(len(calls) - 1, len(answers) - 1)]}

    monkeypatch.setattr(tr, '_translate_engine', dispatch)
    assert _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))['trans'] == '旧译'
    assert len(calls) == 1
    store.force_refresh = True
    assert _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))['trans'] == '新译'
    assert len(calls) == 2
    store.force_refresh = False
    assert _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))['trans'] == '新译'
    assert len(calls) == 2


def test_translation_cache_persists_across_store_restart(tmp_path, monkeypatch):
    state_dir = tmp_path / 'state'
    engine = _engine()
    calls = []

    def dispatch(texts, engine, actress=[], prompt=None):
        calls.append(texts)
        return {'trans': '中文译文', 'orig_break': [texts], 'trans_break': ['中文译文']}

    monkeypatch.setattr(tr, '_translate_engine', dispatch)
    db1 = storage_db.open_cache_database(state_dir=state_dir)
    db1.prepare()
    store1 = cache_mod.CacheStore(db1)
    previous = cache_mod.activate_cache(store1)
    try:
        first = _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))
        assert first['trans'] == '中文译文'
        assert len(calls) == 1
    finally:
        cache_mod.deactivate_cache(previous)
        db1.close()

    db2 = storage_db.open_cache_database(state_dir=state_dir)
    db2.prepare()
    store2 = cache_mod.CacheStore(db2)
    previous = cache_mod.activate_cache(store2)
    try:
        second = _in_context('title', ['A'], lambda: tr.translate('テスト原文', engine))
        assert second == {'trans': '中文译文', 'orig': 'テスト原文', 'orig_break': ['テスト原文'], 'trans_break': ['中文译文']}
        assert len(calls) == 1
        assert store2.stats()['translation_hit'] == 1
    finally:
        cache_mod.deactivate_cache(previous)
        db2.close()


def test_unavailable_translation_cache_degrades(tmp_path, monkeypatch, caplog):
    class BrokenDB:
        path = tmp_path / 'broken' / 'cache.db'

        def connection(self):
            raise storage_db.DatabaseUnavailableError('broken')

        def write(self):
            raise storage_db.DatabaseUnavailableError('broken')

    store = cache_mod.CacheStore(BrokenDB())
    previous = cache_mod.activate_cache(store)
    monkeypatch.setattr(tr, '_translate_engine',
                        lambda texts, engine, actress=[], prompt=None: {'trans': '中文'})
    caplog.set_level('WARNING', logger='javsp.storage.cache')
    try:
        with translation_service.translation_context(field='title', context=['A']):
            assert tr.translate('テスト原文', _engine())['trans'] == '中文'
            assert tr.translate('テスト原文', _engine())['trans'] == '中文'
        assert store.available is False
        assert store.stats()['errors'] >= 2
        assert any('缓存操作失败' in record.message for record in caplog.records)
    finally:
        cache_mod.deactivate_cache(previous)
