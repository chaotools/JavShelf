"""C08 演员中心、显示名修改/撤销与独立目录改名确认离线测试（actor_registry）。"""
import json
from pathlib import Path

import pytest

from javsp.library import actors as actors_mod
from javsp.storage import db as storage_db


def _make_db(tmp_path):
    db = storage_db.prepare_library_database(state_dir=tmp_path / 'state')
    return db


def _insert_item(db, item_id, root, code, actress, nfo_text=None, dir_name=None):
    item_dir = Path(root) / (dir_name or f'[演员] {code}')
    item_dir.mkdir(parents=True, exist_ok=True)
    nfo_file = item_dir / 'movie.nfo'
    if nfo_text is not None:
        nfo_file.write_text(nfo_text, encoding='utf-8')
    now = 1700000000
    metadata = {'dvdid': code, 'title': f'Title {code}', 'actress': actress,
                'actress_pics': {a: f'https://example.invalid/{a}.jpg' for a in actress}}
    with db.write() as conn:
        conn.execute(
            'INSERT OR IGNORE INTO works (work_id, id_type, id_value, display_id, title, '
            'created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (f'w-{code}', 'dvdid', code, code, f'Title {code}', now, now))
        conn.execute(
            'INSERT OR REPLACE INTO items (item_id, work_id, version_key, data_src, dvdid, '
            'title, dir_path, nfo_file, poster_file, fanart_file, json_file, basename, '
            'metadata_json, source, created_at, updated_at, last_seen_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (item_id, f'w-{code}', f'v-{code}', 'normal', code, f'Title {code}',
             str(item_dir), str(nfo_file), str(item_dir / 'poster.jpg'),
             str(item_dir / 'fanart.jpg'), str(item_dir / 'movie.json'), code,
             json.dumps(metadata, ensure_ascii=False), 'scan', now, now, now))
    return item_dir, nfo_file


def test_same_display_name_different_people_not_auto_merged_and_import_idempotent(tmp_path):
    db = _make_db(tmp_path)
    try:
        records = [
            {'item_id': 'i-a', 'name': 'Person A', 'display_name': '同名', 'thumb_url': 'u-a',
             'aliases': ['别名A'], 'position': 0},
            {'item_id': 'i-b', 'name': 'Person B', 'display_name': '同名', 'thumb_url': 'u-b',
             'aliases': ['别名B'], 'position': 0},
        ]
        ids1 = actors_mod.import_actor_records(db, records)
        ids2 = actors_mod.import_actor_records(db, records)
        assert len(set(ids1)) == 2
        assert set(ids1) == set(ids2)
        all_actors = actors_mod.list_actors(db)
        assert len(all_actors) == 2
        same_display = [a for a in all_actors if a['display_name'] == '同名']
        assert len(same_display) == 2
        assert {a['original_name'] for a in same_display} == {'Person A', 'Person B'}
        assert all(a['aliases'] for a in same_display)
        # 每个作品关系独立
        assert len(actors_mod.list_credits(db, item_id='i-a')) == 1
        assert len(actors_mod.list_credits(db, item_id='i-b')) == 1
        assert actors_mod.list_credits(db, item_id='i-a')[0]['actor_id'] != \
            actors_mod.list_credits(db, item_id='i-b')[0]['actor_id']
    finally:
        db.close()


def test_import_from_library_aliases_and_explicit_merge_split(tmp_path):
    db = _make_db(tmp_path)
    try:
        root = tmp_path / 'lib'
        _insert_item(db, 'i-1', root, 'ABC-101', ['女优甲'], nfo_text='<movie><title>x</title></movie>')
        _insert_item(db, 'i-2', root, 'ABC-102', ['女优乙'], nfo_text='<movie><title>y</title></movie>')
        actors_mod.import_actor_registry(db, items=[
            {'item_id': 'i-1', 'metadata': {'actress': ['女优甲'],
                                            'actress_pics': {'女优甲': 'https://x/a.jpg'}}},
            {'item_id': 'i-2', 'metadata': {'actress': ['女优乙'],
                                            'actress_pics': {'女优乙': 'https://x/b.jpg'}}},
        ], alias_groups={'统一甲': ['女优甲', '别名甲'], '统一乙': ['女优乙']},
            zh_map={'女优甲': '中文甲'})
        actor_a = actors_mod.list_credits(db, item_id='i-1')[0]['actor_id']
        actor_b = actors_mod.list_credits(db, item_id='i-2')[0]['actor_id']
        assert actor_a != actor_b

        preview = actors_mod.merge_actors(db, actor_a, [actor_b])
        assert preview['confirmed'] is False and preview['requires_confirmation'] is True
        assert actors_mod.get_actor(db, actor_b) is not None
        merged = actors_mod.merge_actors(db, actor_a, [actor_b], confirm=True)
        assert merged['confirmed'] is True
        assert actors_mod.get_actor(db, actor_b) is None
        assert len(actors_mod.list_credits(db, actor_id=actor_a)) == 2

        split_preview = actors_mod.split_actor(db, actor_a, ['i-2'], new_name='女优乙')
        assert split_preview['confirmed'] is False
        split = actors_mod.split_actor(db, actor_a, ['i-2'], new_name='女优乙', confirm=True)
        assert split['confirmed'] is True
        assert actors_mod.list_credits(db, item_id='i-2')[0]['actor_id'] == split['new_actor_id']
    finally:
        db.close()


def test_display_rename_updates_selected_relations_nfo_and_undo_restores_locks(tmp_path):
    db = _make_db(tmp_path)
    try:
        root = tmp_path / 'lib'
        nfo1 = ('<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n'
                '<movie><title>One</title><custom>keep-1</custom>'
                '<actor><name>旧显示名</name><thumb>https://x/a.jpg</thumb></actor></movie>')
        nfo2 = ('<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>\n'
                '<movie><title>Two</title><custom>keep-2</custom>'
                '<actor><name>旧显示名</name><thumb>https://x/b.jpg</thumb></actor></movie>')
        dir1, path1 = _insert_item(db, 'i-1', root, 'ABC-101', ['旧显示名'], nfo_text=nfo1,
                                   dir_name='[旧显示名] ABC-101')
        dir2, path2 = _insert_item(db, 'i-2', root, 'ABC-102', ['旧显示名'], nfo_text=nfo2,
                                   dir_name='[旧显示名] ABC-102')
        actors_mod.import_actor_records(db, [
            {'item_id': 'i-1', 'name': '旧显示名', 'position': 0},
            {'item_id': 'i-2', 'name': '旧显示名', 'position': 0},
        ], zh_map={'旧显示名': '旧显示名'})
        actors = actors_mod.list_actors(db)
        assert len(actors) == 1
        actor_id = actors[0]['actor_id']
        actors_mod.set_actor_lock(db, actor_id, True)
        actors_mod.set_credit_lock(db, 'i-1', actor_id, True)

        before_bytes = {str(path1): path1.read_bytes(), str(path2): path2.read_bytes()}
        preview = actors_mod.rename_actor_display(db, actor_id, '新显示名', item_ids=['i-1'])
        assert preview['applied'] is False and preview['requires_confirmation'] is True
        assert [u['item_id'] for u in preview['nfo_updates']] == ['i-1']
        assert path1.read_bytes() == before_bytes[str(path1)]
        assert actors_mod.get_actor(db, actor_id)['display_name'] == '旧显示名'
        # 仅预览，不发生目录改名
        assert dir1.is_dir() and dir2.is_dir()

        result = actors_mod.rename_actor_display(db, actor_id, '新显示名', item_ids=['i-1'],
                                                 apply=True, state_dir=tmp_path / 'state')
        assert result['applied'] is True
        assert actors_mod.get_actor(db, actor_id)['display_name'] == '新显示名'
        credits = {c['item_id']: c for c in actors_mod.list_credits(db, actor_id=actor_id)}
        assert credits['i-1']['display_name_snapshot'] == '新显示名'
        assert credits['i-2']['display_name_snapshot'] == '旧显示名'
        assert credits['i-1']['locked'] is True
        text1 = path1.read_text(encoding='utf-8')
        text2 = path2.read_text(encoding='utf-8')
        assert '<name>新显示名</name>' in text1 and '<custom>keep-1</custom>' in text1
        assert '<name>旧显示名</name>' in text2 and path2.read_bytes() == before_bytes[str(path2)]
        # 目录名未因显示名修改而自动改动
        assert dir1.is_dir() and dir2.is_dir()
        dir_preview = actors_mod.preview_actor_directory_renames(db, actor_id, root)
        assert dir_preview['requires_separate_confirmation'] is True
        # 需要单独确认
        not_applied = actors_mod.apply_actor_directory_renames(db, actor_id, root, confirm=False)
        assert not_applied['confirmed'] is False
        assert dir1.is_dir()

        undo = actors_mod.undo_actor_display_rename(db, result['plan_id'])
        assert undo['ok'] is True
        actor_after = actors_mod.get_actor(db, actor_id)
        assert actor_after['display_name'] == '旧显示名'
        assert actor_after['locked'] is True
        credits_after = {c['item_id']: c for c in actors_mod.list_credits(db, actor_id=actor_id)}
        assert credits_after['i-1']['display_name_snapshot'] == '旧显示名'
        assert credits_after['i-1']['locked'] is True
        assert path1.read_bytes() == before_bytes[str(path1)]
        assert path2.read_bytes() == before_bytes[str(path2)]
        assert actors_mod.list_actors(db)[0]['display_name'] == '旧显示名'
    finally:
        db.close()
