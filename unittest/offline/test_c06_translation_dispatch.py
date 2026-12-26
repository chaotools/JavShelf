"""C06 翻译并发限流、单飞合并与译文复核可见性离线测试（translation_dispatch）。"""
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _maintenance_helpers import (
    close_env,
    default_metadata,
    default_nfo,
    make_library,
)

from javsp.config import Cfg
from javsp.core import events as event_mod
from javsp.library import repair
from javsp.nfo import read_nfo_fields
from javsp.services import translation as ts
from javsp.storage import cache as cache_mod
from javsp.storage import db as storage_db
from javsp.storage import jobs as jobs_mod
from javsp.web import translate as tr


@pytest.fixture
def active_store(tmp_path, monkeypatch):
    db = storage_db.open_cache_database(state_dir=tmp_path / 'cache-state')
    db.prepare()
    store = cache_mod.CacheStore(db)
    previous = cache_mod.activate_cache(store)
    try:
        yield db, store
    finally:
        cache_mod.deactivate_cache(previous)
        db.close()


@pytest.mark.parametrize('limit', [1, 3])
def test_max_inflight_limit_applied_at_real_translation_dispatch(tmp_path, monkeypatch, limit):
    cfg = Cfg()
    monkeypatch.setitem(vars(cfg.translation_runtime), 'max_inflight', limit)
    engine = SimpleNamespace(name='sakura', model='test', url='http://127.0.0.1')
    lock, gate, release = threading.Lock(), threading.Barrier(3), threading.Event()
    peak = active = 0

    def fake_sakura(text, *args, **kwargs):
        nonlocal peak, active
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 3:
                release.set()
        release.wait(0.5)
        with lock:
            active -= 1
        return '译文'

    monkeypatch.setattr(tr, 'sakura_translate', fake_sakura)

    def translate(index):
        gate.wait(4)
        return tr.translate(f'テスト{index}', engine)['trans']

    with ts.translation_context(field='title', context=[]):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(translate, range(3)))
    assert results == ['译文'] * 3
    assert 1 <= peak <= limit
    if limit == 1:
        assert peak == 1


def test_same_text_concurrent_requests_dispatch_only_once(active_store, monkeypatch):
    engine = SimpleNamespace(name='openai', model='mock', url='http://127.0.0.1:9/v1',
                             api_key='sk-test')
    calls = []
    entered = threading.Event()
    release = threading.Event()

    def fake_engine(texts, engine, actress=[], prompt=None):
        calls.append(texts)
        entered.set()
        release.wait(2)
        return {'trans': f'译文:{texts}'}

    monkeypatch.setattr(tr, '_translate_engine', fake_engine)
    results = []
    errors = []
    barrier = threading.Barrier(5)

    def worker():
        try:
            barrier.wait(3)
            with ts.translation_context(field='title', context=[]):
                results.append(tr.translate('同じテキスト', engine))
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    assert entered.wait(2)
    time.sleep(0.05)
    release.set()
    for thread in threads:
        thread.join(5)
    assert not errors
    assert len(calls) == 1
    assert len(results) == 5
    assert all(r.get('trans') == '译文:同じテキスト' for r in results)


def test_glossary_missing_flagged_and_review_visible_in_sidecar_and_events(tmp_path, monkeypatch):
    monkeypatch.setattr(ts, 'load_glossary', lambda: {'山田': '固定译名'})
    result = ts.translate_cached(
        '山田です', SimpleNamespace(name='sakura'),
        dispatch=lambda text: {'trans': '你好'}, field='title', force_refresh=True)
    assert result.get('quality_flag') == 'needs_review'
    assert 'glossary_term_missing' in result.get('quality_issues', [])
    # 占位符被吞掉时不会静默替换成错误文本而不标记
    assert result.get('trans') == '你好'

    # 正常整理流程中复核原因写入 movie.json 侧车与结构化事件
    from javsp import __main__ as main
    from javsp.config import CrawlerID, UseJavDBCover
    from javsp.datatype import Movie, MovieInfo
    from javsp.file import scan_movies
    from javsp.core import transaction as transaction_mod
    from PIL import Image

    root = tmp_path / 'lib'
    folder = root / '输入' / 'ABC-123'
    folder.mkdir(parents=True)
    (folder / 'ABC-123.mp4').write_bytes(b'video')
    cover = tmp_path / 'cover.jpg'
    Image.new('RGB', (80, 60), 'white').save(cover, format='JPEG')
    cfg = Cfg()
    for owner, name, value in [
        (cfg.scanner, 'input_directory', root), (cfg.scanner, 'minimum_size', 0),
        (cfg.scanner, 'manual', False), (cfg.scanner, 'only_ids', []),
        (cfg.summarizer, 'move_files', True),
        (cfg.summarizer.path, 'output_folder_pattern', '#整理完成/{actress}/[{num}] {title}'),
        (cfg.summarizer.path, 'basename_pattern', '{num}'),
        (cfg.summarizer.extra_fanarts, 'enabled', False),
        (cfg.other, 'workers', 1), (cfg.network, 'retry', 1),
        (cfg.storage, 'state_dir', tmp_path / 'state'), (cfg.storage, 'cache_enabled', False),
        (cfg.crawler.selection, 'normal', [CrawlerID.javbus]),
        (cfg.crawler, 'use_javdb_cover', UseJavDBCover.fallback),
        (cfg.translator, 'engine', SimpleNamespace(
            name='sakura', model='test', url='http://127.0.0.1')),
        (cfg.translator.fields, 'title', True),
        (cfg.translator.fields, 'plot', False),
        (cfg.translator.fields, 'actress', False),
    ]:
        monkeypatch.setitem(vars(owner), name, value)

    def fake_parser(movie, *args, **kwargs):
        info = MovieInfo(movie)
        info.title, info.actress, info.cover = 'テストのタイトル', ['Actor'], str(cover)
        return {'javbus': info}

    monkeypatch.setattr(main, 'parallel_crawler', fake_parser)
    monkeypatch.setattr(main.time, 'sleep', lambda _: None)
    monkeypatch.setattr(ts, 'load_glossary', lambda: {})
    monkeypatch.setattr(tr, 'sakura_translate', lambda *a, **k: '重复。' * 5)
    events = event_mod.EventLog()
    task = transaction_mod.create_task_context(
        root=root, cfg=cfg, run_id=events.run_id, events=events, with_db=False)
    try:
        with transaction_mod.task_scope(task):
            movies = scan_movies(str(root))
        processed = main.RunNormalMode(movies, events=events, context=task)
        assert len(processed) == 1
        sidecar = Path(processed[0].nfo_file).with_suffix('.json').read_text(encoding='utf-8')
        assert 'needs_review' in sidecar and 'abnormal_repetition' in sidecar
        assert any(e.get('event') == 'translation_quality_review'
                   and e.get('quality_flag') == 'needs_review' for e in events.events)
    finally:
        task.close()


def test_retranslate_only_selected_field_respects_lock_and_flags_bad_translation(
        tmp_path, monkeypatch):
    env = make_library(
        tmp_path, monkeypatch, translator='mock',
        metadata=default_metadata(title='日本語タイトル', plot='日本語のあらすじ',
                                  score='8.5'),
        nfo=default_nfo(title='ABC-123 日本語タイトル', plot='日本語のあらすじ',
                        extra_xml='<custom>keep-me</custom>'))
    calls = []

    def bad_translate(field, source, metadata, cfg):
        calls.append((field, source))
        return {'trans': '重复。' * 5, 'quality_flag': 'needs_review',
                'quality_issues': ['abnormal_repetition']}

    plan = repair.create_plan(env.db, env.root, env.cfg, selected=['retranslate:title'])
    rt_actions = [a for a in plan['actions'] if a['type'] == 'retranslate']
    assert len(rt_actions) == 1 and rt_actions[0]['fields'][0]['field'] == 'title'
    before_nfo = env.nfo_path.read_bytes()
    before_json = env.json_path.read_bytes()
    result = repair.apply_plan(env.db, plan, env.cfg, translator_fn=bad_translate)
    assert result['ok'] and result['status'] == 'applied', result.get('errors')
    assert calls == [('title', '日本語タイトル')]
    # 异常译文不静默覆盖现有文件，保留原值并写入复核原因
    assert env.nfo_path.read_bytes() == before_nfo
    assert env.json_path.read_bytes() == before_json
    events = jobs_mod.list_events(env.db)
    assert any(e.get('event') == 'translation_quality_review' for e in events)
    action_row = jobs_mod.get_action(env.db, rt_actions[0]['action_id'])
    assert action_row['checkpoint']['quality_flag'] == 'needs_review'
    assert 'abnormal_repetition' in action_row['checkpoint']['quality_issues']

    # 人工锁定字段：重译计划拒绝覆盖
    jobs_mod.lock_field(env.db, env.item_id, 'title', value='人工标题', locked=True)
    locked_plan = repair.create_plan(env.db, env.root, env.cfg, selected=['retranslate:title'])
    assert not [a for a in locked_plan['actions'] if a['type'] == 'retranslate']
    assert any(c.get('reason') == 'locked_field' and c.get('field') == 'title'
               for c in locked_plan.get('conflicts') or [])
    close_env(env)
