"""cache.db 结构迁移。

时间字段统一为 Unix 纪元秒（INTEGER）。cache.db 可清除重建，不保存唯一数据。
"""


def migrate_v1_initial(conn):
    """初始缓存库：站点结果、译文和图片索引。"""
    conn.execute("""
        CREATE TABLE site_cache (
            cache_key TEXT PRIMARY KEY NOT NULL,
            data_version INTEGER NOT NULL,
            value TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER,
            last_used_at INTEGER NOT NULL
        )
    """)
    conn.execute('CREATE INDEX idx_site_cache_expires ON site_cache (expires_at)')
    conn.execute('CREATE INDEX idx_site_cache_last_used ON site_cache (last_used_at)')

    conn.execute("""
        CREATE TABLE translations (
            cache_key TEXT PRIMARY KEY NOT NULL,
            data_version INTEGER NOT NULL,
            source_text TEXT NOT NULL,
            translated_text TEXT NOT NULL,
            quality_flag TEXT,
            created_at INTEGER NOT NULL,
            expires_at INTEGER,
            last_used_at INTEGER NOT NULL
        )
    """)
    conn.execute('CREATE INDEX idx_translations_expires ON translations (expires_at)')
    conn.execute('CREATE INDEX idx_translations_last_used ON translations (last_used_at)')

    conn.execute("""
        CREATE TABLE image_index (
            cache_key TEXT PRIMARY KEY NOT NULL,
            data_version INTEGER NOT NULL,
            rel_path TEXT NOT NULL,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            expires_at INTEGER,
            last_used_at INTEGER NOT NULL
        )
    """)
    conn.execute('CREATE INDEX idx_image_index_expires ON image_index (expires_at)')
    conn.execute('CREATE INDEX idx_image_index_last_used ON image_index (last_used_at)')


MIGRATIONS = {
    1: migrate_v1_initial,
}
