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


def migrate_v4_c_metadata_registry(conn):
    """C 阶段：字段决策证据、演员中心与媒体流探测缓存。"""
    conn.execute("""
        CREATE TABLE field_decisions (
            decision_id TEXT PRIMARY KEY NOT NULL,
            item_id TEXT,
            field TEXT NOT NULL,
            chosen_source TEXT,
            value_json TEXT,
            candidates_json TEXT,
            reasons_json TEXT,
            rule_version TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute('CREATE INDEX idx_field_decisions_item ON field_decisions (item_id)')
    conn.execute('CREATE INDEX idx_field_decisions_field ON field_decisions (field)')

    conn.execute("""
        CREATE TABLE actors (
            actor_id TEXT PRIMARY KEY NOT NULL,
            display_name TEXT NOT NULL,
            original_name TEXT,
            thumb_url TEXT,
            locked INTEGER NOT NULL DEFAULT 0,
            source TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    conn.execute('CREATE INDEX idx_actors_display_name ON actors (display_name)')
    conn.execute('CREATE INDEX idx_actors_original_name ON actors (original_name)')

    conn.execute("""
        CREATE TABLE actor_aliases (
            alias_id TEXT PRIMARY KEY NOT NULL,
            actor_id TEXT NOT NULL REFERENCES actors (actor_id) ON DELETE CASCADE,
            alias TEXT NOT NULL,
            normalized_alias TEXT NOT NULL,
            source TEXT,
            created_at INTEGER NOT NULL,
            UNIQUE (actor_id, normalized_alias, alias)
        )
    """)
    conn.execute('CREATE INDEX idx_actor_aliases_lookup ON actor_aliases (normalized_alias)')
    conn.execute('CREATE INDEX idx_actor_aliases_actor ON actor_aliases (actor_id)')

    conn.execute("""
        CREATE TABLE credits (
            item_id TEXT NOT NULL,
            actor_id TEXT NOT NULL REFERENCES actors (actor_id) ON DELETE CASCADE,
            role TEXT NOT NULL DEFAULT 'actress',
            position INTEGER NOT NULL DEFAULT 0,
            display_name_snapshot TEXT,
            locked INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (item_id, actor_id, role)
        )
    """)
    conn.execute('CREATE INDEX idx_credits_actor ON credits (actor_id)')
    conn.execute('CREATE INDEX idx_credits_item ON credits (item_id)')

    conn.execute("""
        CREATE TABLE media_streams (
            stream_id TEXT PRIMARY KEY NOT NULL,
            part_id TEXT,
            file_key TEXT,
            probe_version TEXT NOT NULL,
            stream_index INTEGER NOT NULL,
            codec_type TEXT,
            codec_name TEXT,
            width INTEGER,
            height INTEGER,
            duration REAL,
            bit_rate INTEGER,
            language TEXT,
            channels INTEGER,
            channel_layout TEXT,
            title TEXT,
            disposition_json TEXT,
            raw_json TEXT,
            probed_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE (part_id, stream_index, probe_version)
        )
    """)
    conn.execute('CREATE INDEX idx_media_streams_part ON media_streams (part_id)')
    conn.execute('CREATE INDEX idx_media_streams_file_key ON media_streams (file_key)')


MIGRATIONS = {
    1: migrate_v1_library_index,
    2: migrate_v2_plans_fields_changes,
    3: migrate_v3_jobs_events_watch,
    4: migrate_v4_c_metadata_registry,
}
