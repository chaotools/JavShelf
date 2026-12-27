"""一次性导入 JavSP 默认状态。仅在临时副本上打开 SQLite，原库连 WAL 也不触碰。"""
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from javsp.storage.migrations import migrations_for


def _check_path(path):
    if path.is_symlink() or path.is_junction():
        raise OSError(f'拒绝跟随状态目录链接: {path}')


def _check_tree(parent, names):
    for name in names:
        _check_path(Path(parent) / name)
    return ()


def _db_files(source, filenames):
    """连同未 checkpoint 的提交一起复制。若旧程序仍在写入，放弃本轮导入。"""
    result = {}
    for filename in filenames:
        for suffix in ('', '-wal', '-journal'):
            path = source / (filename + suffix)
            _check_path(path)
            try:
                st = path.stat()
            except FileNotFoundError:
                continue
            result[path] = (st.st_ino, st.st_size, st.st_mtime_ns)
            if suffix and source / filename not in result:
                raise OSError(f'缺少对应的数据库文件: {filename}')
    return result


def _relocate_paths(conn, source, target):
    # 仅改写本程序管理的备份和暂存路径，不修改影片、输出目录或用户自定义路径。
    def relocate(value, folder):
        if value:
            path = Path(value)
            if path.is_relative_to(source / folder) and '..' not in path.parts:
                return str(target / path.relative_to(source))
        return value

    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_changes'").fetchone():
        return
    rows = conn.execute('SELECT change_id, backup_path, expected_json FROM file_changes')
    for change_id, backup, raw in rows:
        new_backup = relocate(backup, 'backups')
        expected = json.loads(raw) if raw else None
        changed = False
        if isinstance(expected, dict):
            for key, folder in (('backup_path', 'backups'), ('staged_path', 'staging')):
                value = relocate(expected.get(key), folder)
                if value != expected.get(key):
                    expected[key] = value
                    changed = True
        if changed or new_backup != backup:
            conn.execute('UPDATE file_changes SET backup_path=?, expected_json=? WHERE change_id=?',
                         (new_backup, json.dumps(expected, ensure_ascii=False) if changed else raw, change_id))


def _verify_copy(path, kind, source, target):
    with closing(sqlite3.connect(path)) as conn, conn:
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version > max(migrations_for(kind)):
            raise ValueError(f'{path.name} 结构版本过新 (v{version})')
        if conn.execute('PRAGMA integrity_check').fetchone() != ('ok',):
            raise ValueError(f'{path.name} 完整性校验失败')
        if kind == 'library':
            _relocate_paths(conn, source, target)


def import_legacy_state(source, target, databases):
    """调用方持有跨进程锁，成功时同卷重命名发布，不覆盖已有状态。"""
    _check_path(source)
    files = _db_files(source, databases.values())
    if not files:
        return False
    with tempfile.TemporaryDirectory(dir=target.parent, prefix='.JavShelf-import-') as tmp:
        stage = Path(tmp) / 'state'
        stage.mkdir()
        for path in files:
            shutil.copyfile(path, stage / path.name)
        for folder in ('backups', 'staging', 'images'):
            base = source / folder
            _check_path(base)
            if base.exists():
                shutil.copytree(base, stage / folder, ignore=_check_tree)
        for kind, filename in databases.items():
            if (stage / filename).exists():
                _verify_copy(stage / filename, kind, source, target)
        if files != _db_files(source, databases.values()):
            raise OSError('JavSP 数据正在变化，请关闭旧程序后重试')
        if os.path.lexists(target):
            raise FileExistsError(f'目标已存在: {target}')
        stage.rename(target)
    return True
