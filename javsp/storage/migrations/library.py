"""library.db 结构迁移。

时间字段统一为 Unix 纪元秒（INTEGER）。
v1: 媒体索引（works/items/parts）
v2: 预览计划、字段保护状态与文件变更记录
v3: 任务历史、动作、事件与监控去重
"""


def migrate_v1_library_index(conn):
    conn.execute("""
        CREATE TABLE works (
            work_id TEXT PRIMARY KEY NOT NULL,
            id_type TEXT NOT NULL,
            id_value TEXT NOT NULL,
            display_id TEXT,
            title TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE (id_type, id_value)
        )
    """)
    conn.execute('CREATE INDEX idx_works_display_id ON works (display_id)')

    conn.execute("""
        CREATE TABLE items (
            item_id TEXT PRIMARY KEY NOT NULL,
            work_id TEXT NOT NULL REFERENCES works (work_id) ON DELETE CASCADE,
            version_key TEXT NOT NULL,
            data_src TEXT NOT NULL DEFAULT 'normal',
            dvdid TEXT,
            cid TEXT,
            filename_id TEXT,
            metadata_id TEXT,
            title TEXT,
            dir_path TEXT,
            nfo_file TEXT,
            poster_file TEXT,
            fanart_file TEXT,
            json_file TEXT,
            basename TEXT,
            metadata_json TEXT,
            source TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            last_seen_at INTEGER
        )
    """)
    conn.execute('CREATE INDEX idx_items_work ON items (work_id)')
    conn.execute('CREATE INDEX idx_items_version ON items (work_id, version_key)')
    conn.execute('CREATE INDEX idx_items_dvdid ON items (dvdid)')
    conn.execute('CREATE INDEX idx_items_cid ON items (cid)')
    conn.execute('CREATE INDEX idx_items_dir_path ON items (dir_path)')

    conn.execute("""
        CREATE TABLE parts (
            part_id TEXT PRIMARY KEY NOT NULL,
            item_id TEXT NOT NULL REFERENCES items (item_id) ON DELETE CASCADE,
            part_index INTEGER NOT NULL,
            path TEXT NOT NULL,
            rel_path TEXT,
            file_key TEXT,
            device TEXT,
            inode TEXT,
            size INTEGER,
            mtime_ns INTEGER,
            content_sha256 TEXT,
            missing INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE (item_id, part_index)
        )
    """)
    conn.execute('CREATE INDEX idx_parts_item ON parts (item_id)')
    conn.execute('CREATE INDEX idx_parts_file_key ON parts (file_key)')
    conn.execute('CREATE INDEX idx_parts_path ON parts (path)')

    conn.execute("""
        CREATE TABLE library_meta (
            key TEXT PRIMARY KEY NOT NULL,
            value TEXT
        )
    """)


def migrate_v2_plans_fields_changes(conn):
    conn.execute("""
        CREATE TABLE plans (
            plan_id TEXT PRIMARY KEY NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            kind TEXT NOT NULL DEFAULT 'repair',
            root TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            config_hash TEXT,
            plan_json TEXT NOT NULL,
            result_json TEXT,
            applied_at INTEGER,
            undo_of TEXT
        )
    """)
    conn.execute('CREATE INDEX idx_plans_created ON plans (created_at)')
    conn.execute('CREATE INDEX idx_plans_status ON plans (status)')
    conn.execute('CREATE INDEX idx_plans_undo_of ON plans (undo_of)')

    conn.execute("""
        CREATE TABLE field_state (
            item_id TEXT NOT NULL,
            field TEXT NOT NULL,
            value TEXT,
            origin TEXT NOT NULL DEFAULT 'program',
            locked INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (item_id, field)
        )
    """)

    conn.execute("""
        CREATE TABLE file_changes (
            change_id TEXT PRIMARY KEY NOT NULL,
            action_id TEXT NOT NULL,
            job_id TEXT,
            item_id TEXT,
            path TEXT NOT NULL,
            target_path TEXT,
            change_type TEXT NOT NULL,
            before_json TEXT,
            expected_json TEXT,
            after_json TEXT,
            backup_path TEXT,
            backup_expires_at INTEGER,
            status TEXT NOT NULL DEFAULT 'intent',
            seq INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute('CREATE INDEX idx_file_changes_action ON file_changes (action_id)')
    conn.execute('CREATE INDEX idx_file_changes_job ON file_changes (job_id)')
    conn.execute('CREATE INDEX idx_file_changes_item ON file_changes (item_id)')


def migrate_v3_jobs_events_watch(conn):
    conn.execute("""
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY NOT NULL,
            kind TEXT NOT NULL,
            root TEXT,
            plan_id TEXT,
            status TEXT NOT NULL,
            config_hash TEXT,
            started_at INTEGER NOT NULL,
            finished_at INTEGER,
            summary_json TEXT
        )
    """)
    conn.execute('CREATE INDEX idx_runs_started ON runs (started_at)')
    conn.execute('CREATE INDEX idx_runs_plan ON runs (plan_id)')

    conn.execute("""
        CREATE TABLE jobs (
            job_id TEXT PRIMARY KEY NOT NULL,
            run_id TEXT,
            plan_id TEXT,
            item_id TEXT,
            work_id TEXT,
            kind TEXT,
            status TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 1,
            checkpoint_json TEXT,
            error TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            finished_at INTEGER
        )
    """)
    conn.execute('CREATE INDEX idx_jobs_status ON jobs (status)')
    conn.execute('CREATE INDEX idx_jobs_run ON jobs (run_id)')
    conn.execute('CREATE INDEX idx_jobs_plan ON jobs (plan_id)')
    conn.execute('CREATE INDEX idx_jobs_item ON jobs (item_id)')

    conn.execute("""
        CREATE TABLE actions (
            action_id TEXT PRIMARY KEY NOT NULL,
            job_id TEXT,
            run_id TEXT,
            item_id TEXT,
            work_id TEXT,
            action_type TEXT NOT NULL,
            idempotency_key TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            attempt INTEGER NOT NULL DEFAULT 0,
            checkpoint_json TEXT,
            intent_at INTEGER,
            committed_at INTEGER,
            before_json TEXT,
            after_json TEXT,
            error TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute(
        'CREATE UNIQUE INDEX idx_actions_idempotency ON actions (idempotency_key) '
        'WHERE idempotency_key IS NOT NULL')
    conn.execute('CREATE INDEX idx_actions_job ON actions (job_id)')
    conn.execute('CREATE INDEX idx_actions_run ON actions (run_id)')
    conn.execute('CREATE INDEX idx_actions_status ON actions (status)')

    conn.execute("""
        CREATE TABLE events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            job_id TEXT,
            item_id TEXT,
            stage TEXT NOT NULL,
            event TEXT NOT NULL,
            status TEXT,
            payload_json TEXT,
            time_utc TEXT NOT NULL,
            UNIQUE (run_id, seq)
        )
    """)
    conn.execute('CREATE INDEX idx_events_run_seq ON events (run_id, seq)')

    conn.execute("""
        CREATE TABLE watch_seen (
            watch_key TEXT PRIMARY KEY NOT NULL,
            first_seen_at INTEGER NOT NULL,
            stable_at INTEGER,
            last_seen_at INTEGER NOT NULL,
            payload_json TEXT
        )
    """)


MIGRATIONS = {
    1: migrate_v1_library_index,
    2: migrate_v2_plans_fields_changes,
    3: migrate_v3_jobs_events_watch,
}
