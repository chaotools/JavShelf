"""V09：历史 v3 数据升级到 v4、中文/锁定字段/未决动作保留，以及临时挂载失联与恢复演练。"""
import copy
import json
import sqlite3
from pathlib import Path

from javsp.config import Cfg
from javsp.library import index
from javsp.storage import db as storage_db
from javsp.storage.migrations import LIBRARY_MIGRATIONS


def _create_v3_library_db(state_dir: Path):
    state_dir.mkdir(parents=True, exist_ok=True)
    v3 = {1: LIBRARY_MIGRATIONS[1], 2: LIBRARY_MIGRATIONS[2], 3: LIBRARY_MIGRATIONS[3]}
    db = storage_db.Database('library', state_dir / 'library.db', migrations=v3)
    db.prepare()
    now = 1_760_000_000
    with db.write() as conn:
        conn.execute(
            'INSERT INTO works (work_id, id_type, id_value, display_id, title, created_at, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            ('w-zh', 'dvdid', 'ABC-123', 'ABC-123', '中文 作品 标题', now, now))
        conn.execute(
            'INSERT INTO items (item_id, work_id, version_key, data_src, dvdid, title, dir_path, '
            'nfo_file, poster_file, fanart_file, json_file, basename, metadata_json, source, '
            'created_at, updated_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('i-zh', 'w-zh', 'default', 'normal', 'ABC-123', '中文 作品 标题',
             'D:/媒体库/中文 目录', 'D:/媒体库/中文 目录/movie.nfo', 'D:/媒体库/中文 目录/poster.jpg',
             'D:/媒体库/中文 目录/fanart.jpg', 'D:/媒体库/中文 目录/movie.json', 'ABC-123',
             json.dumps({'title': '中文 作品 标题', 'actress': ['中文 演员']}, ensure_ascii=False),
             'scan', now, now, now))
        conn.execute(
            'INSERT INTO parts (part_id, item_id, part_index, path, rel_path, file_key, size, '
            'missing, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('p-zh', 'i-zh', 1, 'D:/媒体库/中文 目录/ABC-123.mp4', '中文 目录/ABC-123.mp4',
             '1:2', 1234, 0, now, now))
        conn.execute(
            'INSERT INTO field_state (item_id, field, value, origin, locked, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            ('i-zh', 'title', '人工 锁定 标题', 'manual', 1, now))
        plan = {
            'plan_id': 'p-zh', 'root': 'D:/媒体库', 'summary': {'title': '中文 计划'},
            'actions': [{'action_id': 'a-zh', 'type': 'update_fields',
                         'item_id': 'i-zh', 'title': '中文 动作'}],
        }
        conn.execute(
            'INSERT INTO plans (plan_id, version, kind, root, status, created_at, updated_at, '
            'config_hash, plan_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('p-zh', 1, 'repair', 'D:/媒体库', 'preview', now, now, 'hash-zh',
             json.dumps(plan, ensure_ascii=False)))
        conn.execute(
            'INSERT INTO runs (run_id, kind, root, plan_id, status, started_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            ('r-zh', 'normal', 'D:/媒体库', 'p-zh', 'running', now))
        conn.execute(
            'INSERT INTO jobs (job_id, run_id, plan_id, item_id, work_id, kind, status, attempt, '
            'created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('j-zh', 'r-zh', 'p-zh', 'i-zh', 'w-zh', 'ingest', 'running', 1, now, now))
        conn.execute(
            'INSERT INTO actions (action_id, job_id, run_id, item_id, work_id, action_type, '
            'idempotency_key, status, attempt, checkpoint_json, intent_at, before_json, '
            'created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('a-zh', 'j-zh', 'r-zh', 'i-zh', 'w-zh', 'ingest', 'r-zh|i-zh|ingest', 'intent', 1,
             '{}', now, json.dumps({'title': '中文 原值'}, ensure_ascii=False), now, now))
        conn.execute(
            'INSERT INTO file_changes (change_id, action_id, job_id, item_id, path, target_path, '
            'change_type, before_json, expected_json, status, seq, created_at, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('a-zh:1', 'a-zh', 'j-zh', 'i-zh', 'D:/媒体库/输入/ABC-123.mp4',
             'D:/媒体库/中文 目录/ABC-123.mp4', 'rename_file',
             json.dumps({'exists': True, 'size': 1234}, ensure_ascii=False),
             json.dumps({'exists': True, 'size': 1234}, ensure_ascii=False),
             'intent', 1, now, now))
        conn.execute(
            'INSERT INTO events (run_id, seq, job_id, item_id, stage, event, status, '
            'payload_json, time_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('r-zh', 1, 'j-zh', 'i-zh', 'run', 'run_started', 'running', '{}',
             '2026-01-01T00:00:00.000Z'))
    db.close()


def test_v3_database_with_chinese_locked_fields_and_pending_action_upgrades(tmp_path):
    state_dir = tmp_path / '状态 目录'
    _create_v3_library_db(state_dir)
    raw = sqlite3.connect(state_dir / 'library.db')
    try:
        assert raw.execute('PRAGMA user_version').fetchone()[0] == 3
    finally:
        raw.close()
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        assert db.user_version() == 4
        conn = db.connection()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        backups = sorted((state_dir / 'backups').glob('library-v3-*.db'))
        assert len(backups) == 1
        backup = sqlite3.connect(backups[0])
        try:
            assert backup.execute('PRAGMA user_version').fetchone()[0] == 3
            assert backup.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            assert backup.execute('SELECT title FROM works WHERE work_id=?', ('w-zh',)).fetchone()[0] == '中文 作品 标题'
        finally:
            backup.close()
        # 中文内容、手工锁定字段、未决计划/动作/文件变更与事件完整保留
        assert conn.execute('SELECT title, dir_path FROM items WHERE item_id=?', ('i-zh',)).fetchone()[0] == '中文 作品 标题'
        locked = conn.execute(
            'SELECT value, origin, locked FROM field_state WHERE item_id=? AND field=?',
            ('i-zh', 'title')).fetchone()
        assert tuple(locked) == ('人工 锁定 标题', 'manual', 1)
        action = conn.execute(
            'SELECT status, before_json FROM actions WHERE action_id=?', ('a-zh',)).fetchone()
        assert action['status'] == 'intent'
        assert json.loads(action['before_json'])['title'] == '中文 原值'
        change = conn.execute(
            'SELECT status, path, target_path FROM file_changes WHERE change_id=?',
            ('a-zh:1',)).fetchone()
        assert change['status'] == 'intent' and '中文 目录' in change['target_path']
        plan_row = conn.execute('SELECT plan_json FROM plans WHERE plan_id=?', ('p-zh',)).fetchone()
        assert json.loads(plan_row['plan_json'])['summary']['title'] == '中文 计划'
        assert conn.execute('SELECT COUNT(*) FROM events WHERE run_id=?', ('r-zh',)).fetchone()[0] == 1
        # v4 新表与外键/级联关系
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {'field_decisions', 'actors', 'actor_aliases', 'credits', 'media_streams'} <= tables
        now = 1_760_000_001
        with db.write() as conn:
            conn.execute(
                'INSERT INTO actors (actor_id, display_name, original_name, locked, source, '
                'created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('act-zh', '中文 演员', '原始 名', 0, 'test', now, now))
            conn.execute(
                'INSERT INTO actor_aliases (alias_id, actor_id, alias, normalized_alias, source, '
                'created_at) VALUES (?, ?, ?, ?, ?, ?)',
                ('alias-zh', 'act-zh', '中文 别名', '中文 别名', 'test', now))
            conn.execute(
                'INSERT INTO credits (item_id, actor_id, role, position, display_name_snapshot, '
                'locked, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('i-zh', 'act-zh', 'actress', 0, '中文 演员', 0, now))
        conn = db.connection()
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute(
            'SELECT a.display_name FROM credits c JOIN actors a ON a.actor_id=c.actor_id '
            'WHERE c.item_id=?', ('i-zh',)).fetchone()[0] == '中文 演员'
        with db.write() as conn:
            conn.execute('DELETE FROM actors WHERE actor_id=?', ('act-zh',))
        conn = db.connection()
        assert conn.execute('SELECT COUNT(*) FROM actor_aliases').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM credits').fetchone()[0] == 0
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    finally:
        db.close()


def test_mount_loss_preserves_index_and_recovery_does_not_duplicate(tmp_path):
    root = tmp_path / '媒体 挂载'
    folder = root / '输入 目录' / 'FC2-1879420'
    folder.mkdir(parents=True)
    video = folder / 'FC2-1879420.mp4'
    video.write_bytes(b'mount-video-bytes')
    state_dir = tmp_path / '状态 目录'
    cfg = copy.deepcopy(Cfg())
    vars(cfg.scanner).update(input_directory=root, minimum_size=0, manual=False, only_ids=[],
                             skip_nfo_dir=False)
    vars(cfg.storage).update(state_dir=state_dir, cache_enabled=False)
    db = storage_db.prepare_library_database(state_dir=state_dir)
    try:
        first = index.sync_library_index(db, root, cfg=cfg)
        assert first['available'] is True and first['scanned_items'] == 1
        items_first = index.list_items(db, root=root)
        assert len(items_first) == 1
        item_id = items_first[0]['item_id']
        # 模拟挂载失联：根路径不可用，索引保留且不产生删除/新增
        unmounted = tmp_path / '媒体 挂载_已卸载'
        root.rename(unmounted)
        lost = index.sync_library_index(db, root, cfg=cfg)
        assert lost['available'] is False
        assert len(lost['items']) == 1 and lost['items'][0]['item_id'] == item_id
        assert index.list_items(db, root=root)[0]['item_id'] == item_id
        conn = db.connection()
        assert conn.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM parts').fetchone()[0] == 1
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        # 恢复挂载：同一索引条目恢复可用，不重复建条目
        unmounted.rename(root)
        back = index.sync_library_index(db, root, cfg=cfg)
        assert back['available'] is True and back['scanned_items'] == 1
        items_back = index.list_items(db, root=root)
        assert len(items_back) == 1 and items_back[0]['item_id'] == item_id
        conn = db.connection()
        assert conn.execute('SELECT COUNT(*) FROM works').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM parts').fetchone()[0] == 1
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        db.close()
