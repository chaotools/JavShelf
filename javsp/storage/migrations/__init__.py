"""数据库结构迁移注册表。

每个数据库按 `PRAGMA user_version` 跟踪结构版本；迁移脚本按版本号递增注册，
已发布的脚本只增不改。迁移函数接收一个处于事务中的 sqlite3.Connection。
"""
from javsp.storage.migrations.cache import MIGRATIONS as CACHE_MIGRATIONS
from javsp.storage.migrations.library import MIGRATIONS as _LIBRARY_MIGRATIONS

LIBRARY_MIGRATIONS: dict = dict(_LIBRARY_MIGRATIONS)

CACHE_LATEST_VERSION = max(CACHE_MIGRATIONS)
LIBRARY_LATEST_VERSION = max(LIBRARY_MIGRATIONS)

_REGISTRY = {
    'cache': CACHE_MIGRATIONS,
    'library': LIBRARY_MIGRATIONS,
}


def migrations_for(kind: str) -> dict:
    """返回指定数据库类型的迁移表（版本号 -> 迁移函数）。"""
    return dict(_REGISTRY.get(kind, {}))
