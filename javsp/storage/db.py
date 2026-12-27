"""本机 SQLite 数据库与迁移机制（A03）。

- 缓存库（cache.db）与持久任务库（library.db）分库保存在可写状态目录。
- 默认状态目录：Windows 为 `%LOCALAPPDATA%/JavShelf`，Linux 为用户数据目录
  （`$XDG_DATA_HOME/JavShelf` 或 `~/.local/share/JavShelf`），容器（存在 `/state` 目录）为 `/state`；
  可通过 `storage.state_dir` 显式指定。
- 每个库用 `PRAGMA user_version` 跟踪结构版本，版本过新时拒绝写入。
- 升级前用 SQLite 备份接口生成一致快照并校验；迁移在事务内执行，失败时回滚并恢复快照。
- 每线程使用独立连接，写操作在进程内串行化；跨进程由 SQLite 事务与忙等待处理。
- 缓存库损坏时可重建；任务库不可重建。
"""
from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path


@contextlib.contextmanager
def _exclusive_prepare_lock(path: Path):
    """跨线程/进程串行化首次初始化与迁移，避免并发建库/切 WAL 竞态。"""
    lock_path = Path(str(path) + '.lock')
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Windows 字节锁要求文件至少 1 字节；在无锁状态下先创建/补字节
        if os.name == 'nt':
            deadline_init = time.monotonic() + 2.0
            while True:
                try:
                    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
                    try:
                        if os.fstat(fd).st_size == 0:
                            os.write(fd, b'0')
                    finally:
                        os.close(fd)
                    break
                except OSError:
                    if time.monotonic() >= deadline_init:
                        raise
                    time.sleep(0.005)
        handle = open(lock_path, 'r+b' if os.name == 'nt' else 'a+b')
    except OSError as e:
        raise DatabaseUnavailableError(f'无法创建数据库锁文件: {lock_path}') from e
    locked = False
    try:
        if os.name == 'nt':
            import msvcrt
            try:
                deadline = time.monotonic() + _BUSY_TIMEOUT_MS / 1000.0
                delay = 0.01
                while True:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise DatabaseUnavailableError(f'等待数据库初始化锁超时: {lock_path}')
                        time.sleep(delay)
                        delay = min(delay * 2, 0.1)
            except DatabaseUnavailableError:
                raise
            except OSError as e:
                raise DatabaseUnavailableError(f'数据库初始化加锁失败: {lock_path}') from e
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            locked = True
        yield
    finally:
        if locked:
            try:
                if os.name == 'nt':
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            handle.close()
        except OSError:
            pass

from javsp.storage.legacy import import_legacy_state
from javsp.storage.migrations import migrations_for

logger = logging.getLogger('javsp.storage.db')

APP_DIR_NAME = 'JavShelf'
CONTAINER_STATE_DIR = '/state'
DATABASE_FILES = {
    'cache': 'cache.db',
    'library': 'library.db',
}
BACKUP_DIR_NAME = 'backups'
_BUSY_TIMEOUT_MS = 30000
_thread_prepare_locks = {}
_thread_prepare_locks_guard = threading.Lock()


def _thread_prepare_lock(path):
    key = os.path.normcase(os.path.abspath(str(path)))
    with _thread_prepare_locks_guard:
        lock = _thread_prepare_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _thread_prepare_locks[key] = lock
        return lock


class DatabaseError(RuntimeError):
    """存储层错误基类。"""


class DatabaseUnavailableError(DatabaseError):
    """数据目录不可写或数据库无法打开。"""


class DatabaseCorruptError(DatabaseUnavailableError):
    """数据库文件损坏或不是有效的 SQLite 数据库。"""


class SchemaTooNewError(DatabaseError):
    """数据库结构版本高于当前程序支持的版本。"""


class MigrationError(DatabaseError):
    """结构迁移或备份校验失败。"""


def default_state_dir() -> Path:
    """按平台返回默认状态目录。"""
    if sys.platform == 'win32':
        local_app_data = os.environ.get('LOCALAPPDATA')
        if local_app_data:
            return Path(local_app_data) / APP_DIR_NAME
        return Path.home() / 'AppData' / 'Local' / APP_DIR_NAME
    container_state = Path(CONTAINER_STATE_DIR)
    if container_state.is_dir():
        return container_state
    xdg_data_home = os.environ.get('XDG_DATA_HOME')
    if xdg_data_home:
        return Path(xdg_data_home) / APP_DIR_NAME
    return Path.home() / '.local' / 'share' / APP_DIR_NAME


def resolve_state_dir(storage_config=None) -> Path:
    """解析状态目录：显式配置优先，否则使用平台默认目录。"""
    configured = getattr(storage_config, 'state_dir', None)
    if configured:
        return Path(os.path.abspath(os.path.expanduser(str(configured))))
    target = Path(os.path.abspath(str(default_state_dir())))
    if target.name != APP_DIR_NAME or os.path.lexists(target):
        return target
    legacy = target.with_name('JavSP')
    if legacy.is_dir():
        lock = target.with_name('.JavShelf-import')
        with _thread_prepare_lock(lock), _exclusive_prepare_lock(lock):
            if not os.path.lexists(target):
                try:
                    if import_legacy_state(legacy, target, DATABASE_FILES):
                        logger.info('已从 JavSP 复制状态到 %s，旧目录保持不变', target)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    raise MigrationError(f'无法导入 JavSP 数据，已停止。请关闭旧程序并检查状态目录: {exc}') from exc
    return target


def database_path(kind: str, state_dir=None) -> Path:
    """返回指定数据库类型在状态目录下的文件路径。"""
    filename = DATABASE_FILES.get(kind)
    if filename is None:
        raise ValueError(f'未知数据库类型: {kind}')
    base = Path(state_dir) if state_dir is not None else resolve_state_dir()
    return base / filename


class Database:
    """单个 SQLite 数据库文件：每线程独立连接、写操作串行化、版本检查与迁移。"""

    def __init__(self, kind: str, path, migrations=None):
        self.kind = kind
        self.path = Path(path)
        if migrations is None:
            migrations = migrations_for(kind)
        self.migrations = {int(version): func for version, func in migrations.items()}
        self.latest_version = max(self.migrations, default=0)
        self._local = threading.local()
        self._prepare_lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._conn_lock = threading.Lock()
        self._connections = []
        self._generation = 0
        self._prepared = False

    @property
    def prepared(self) -> bool:
        return self._prepared

    def _open_connection(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                str(self.path), timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute(f'PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}')
            conn.execute('PRAGMA foreign_keys = ON')
        except sqlite3.Error as e:
            raise self._translate_error(e) from e
        return conn

    def _translate_error(self, error: Exception) -> DatabaseError:
        if isinstance(error, DatabaseError):
            return error
        message = str(error)
        lowered = message.lower()
        if 'not a database' in lowered or 'malformed' in lowered or 'encrypted' in lowered:
            return DatabaseCorruptError(f'数据库文件损坏或不是有效的 SQLite 数据库: {self.path}')
        if isinstance(error, (sqlite3.Error, OSError)):
            return DatabaseUnavailableError(f'数据库不可用: {self.path} ({message})')
        return DatabaseError(f'数据库错误: {self.path} ({message})')

    @staticmethod
    def _user_version(conn) -> int:
        row = conn.execute('PRAGMA user_version').fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _is_busy_error(error) -> bool:
        if not isinstance(error, sqlite3.OperationalError):
            return False
        message = str(error).lower()
        return 'locked' in message or 'busy' in message

    def user_version(self) -> int:
        try:
            return self._user_version(self.connection())
        except sqlite3.Error as e:
            raise self._translate_error(e) from e

    def prepare(self) -> 'Database':
        """创建目录、检查版本、按需备份并迁移；可重复调用。"""
        with self._prepare_lock:
            if self._prepared:
                return self
            self._prepare_locked()
            self._prepared = True
            return self

    def _prepare_locked(self):
        parent = self.path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise DatabaseUnavailableError(f'无法创建状态目录: {parent}') from e
        if not parent.is_dir():
            raise DatabaseUnavailableError(f'状态目录不可用: {parent}')
        if self.path.exists() and self.path.is_dir():
            raise DatabaseUnavailableError(f'数据库路径是目录: {self.path}')
        probe = parent / f'.{self.path.name}.write-test-{os.getpid()}-{threading.get_ident()}'
        try:
            with open(probe, 'wb') as f:
                f.write(b'x')
            probe.unlink()
        except OSError as e:
            try:
                if probe.exists():
                    probe.unlink()
            except OSError:
                pass
            raise DatabaseUnavailableError(f'状态目录不可写: {parent}') from e
        with _thread_prepare_lock(self.path), _exclusive_prepare_lock(self.path):
            existed_before = self.path.exists()
            deadline = time.monotonic() + _BUSY_TIMEOUT_MS / 1000.0
            delay = 0.01
            while True:
                conn = None
                try:
                    conn = self._open_connection()
                    self._configure_and_migrate(conn, existed_before)
                    return
                except DatabaseError as e:
                    if not (self._is_busy_error(e.__cause__) and time.monotonic() < deadline):
                        raise
                except sqlite3.Error as e:
                    if not (self._is_busy_error(e) and time.monotonic() < deadline):
                        raise self._translate_error(e) from e
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except sqlite3.Error:
                            pass
                time.sleep(delay)
                delay = min(delay * 2, 0.2)

    def _configure_and_migrate(self, conn, existed_before: bool):
        try:
            # 先切换到 WAL 并确认数据库可写；只读文件或损坏文件会在这里失败
            conn.execute('PRAGMA journal_mode = WAL').fetchone()
        except sqlite3.Error as e:
            raise self._translate_error(e) from e
        while True:
            version = self._user_version(conn)
            if version > self.latest_version:
                raise SchemaTooNewError(
                    f'数据库版本 {version} 高于本程序支持的版本 {self.latest_version}，拒绝写入: {self.path}')
            if version == self.latest_version:
                return
            # 备份必须在事务外通过 SQLite 备份接口生成一致快照
            backup_path = None
            if version > 0:
                backup_path = self._create_backup(conn, version)
            try:
                conn.execute('BEGIN IMMEDIATE')
                # 重新读取版本：其他连接/进程可能已完成迁移
                current = self._user_version(conn)
                if current > self.latest_version:
                    raise SchemaTooNewError(
                        f'数据库版本 {current} 高于本程序支持的版本 {self.latest_version}，拒绝写入: {self.path}')
                if current != version:
                    conn.execute('ROLLBACK')
                    continue
                while current < self.latest_version:
                    next_version = current + 1
                    migrate = self.migrations.get(next_version)
                    if migrate is None:
                        raise MigrationError(f'缺少版本 {next_version} 的迁移脚本')
                    migrate(conn)
                    conn.execute(f'PRAGMA user_version = {next_version}')
                    current = next_version
                check = conn.execute('PRAGMA integrity_check').fetchone()
                if not check or check[0] != 'ok':
                    raise MigrationError(f'迁移后完整性检查失败: {self.path}')
                conn.execute('COMMIT')
            except Exception as e:
                try:
                    if conn.in_transaction:
                        conn.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
                if isinstance(e, sqlite3.Error) and self._is_busy_error(e):
                    raise self._translate_error(e) from e
                self._recover_after_migration_failure(conn, backup_path, existed_before, version, e)
                if isinstance(e, DatabaseError):
                    raise
                if isinstance(e, sqlite3.Error):
                    translated = self._translate_error(e)
                    if isinstance(translated, DatabaseUnavailableError):
                        raise translated from e
                raise MigrationError(
                    f'数据库迁移失败（{self.path.name}）: {type(e).__name__}: {e}') from e
            logger.info('数据库已迁移: %s -> v%d', self.path.name, self.latest_version)
            return

    def _recover_after_migration_failure(self, conn, backup_path, existed_before: bool,
                                         old_version: int, error):
        if backup_path is not None:
            try:
                self._restore_backup(backup_path, conn, old_version)
                logger.warning('数据库迁移失败，已恢复备份快照: %s', backup_path.name)
            except Exception as restore_error:
                raise MigrationError(
                    f'数据库迁移失败且恢复备份失败: {self.path}') from restore_error
            return
        if not existed_before:
            # 新建数据库首次迁移失败：清理半成品，便于修复后重试
            try:
                conn.close()
            except sqlite3.Error:
                pass
            for suffix in ('', '-wal', '-shm'):
                try:
                    Path(str(self.path) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass

    def _create_backup(self, conn, version: int) -> Path:
        backup_dir = self.path.parent / BACKUP_DIR_NAME
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise DatabaseUnavailableError(f'无法创建备份目录: {backup_dir}') from e
        stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
        base_name = f'{self.path.stem}-v{version}-{stamp}'
        backup_path = backup_dir / f'{base_name}.db'
        counter = 2
        while backup_path.exists():
            backup_path = backup_dir / f'{base_name}-{counter}.db'
            counter += 1
        try:
            dest = sqlite3.connect(str(backup_path))
        except sqlite3.Error as e:
            raise DatabaseUnavailableError(f'无法创建备份文件: {backup_path}') from e
        try:
            conn.backup(dest)
            check = dest.execute('PRAGMA integrity_check').fetchone()
            if not check or check[0] != 'ok':
                raise MigrationError(f'备份快照校验失败: {backup_path.name}')
            backup_version = self._user_version(dest)
            if backup_version != version:
                raise MigrationError(f'备份快照版本不一致: {backup_version} != {version}')
        except Exception:
            try:
                dest.close()
            except sqlite3.Error:
                pass
            try:
                backup_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        dest.close()
        logger.info('已创建数据库备份: %s (v%d)', backup_path.name, version)
        return backup_path

    def _restore_backup(self, backup_path: Path, conn, expected_version=None):
        src = sqlite3.connect(str(backup_path))
        try:
            src.backup(conn)
            check = conn.execute('PRAGMA integrity_check').fetchone()
            if not check or check[0] != 'ok':
                raise MigrationError(f'恢复备份后完整性检查失败: {self.path}')
            if expected_version is not None and self._user_version(conn) != expected_version:
                raise MigrationError(f'恢复备份后版本不一致: {self.path}')
        finally:
            src.close()

    def connection(self) -> sqlite3.Connection:
        """返回当前线程的独立连接（读操作可直接使用）。"""
        self.prepare()
        generation = self._generation
        conn = getattr(self._local, 'connection', None)
        if conn is not None and getattr(self._local, 'generation', None) == generation:
            return conn
        conn = self._open_connection()
        with self._conn_lock:
            self._connections.append(conn)
        self._local.connection = conn
        self._local.generation = generation
        return conn

    @contextlib.contextmanager
    def write(self):
        """在写锁和 SQLite 事务中执行写操作，异常自动回滚。"""
        with self._write_lock:
            conn = self.connection()
            try:
                conn.execute('BEGIN IMMEDIATE')
            except sqlite3.Error as e:
                raise self._translate_error(e) from e
            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    try:
                        conn.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
                raise
            else:
                if conn.in_transaction:
                    try:
                        conn.execute('COMMIT')
                    except sqlite3.Error as e:
                        try:
                            conn.execute('ROLLBACK')
                        except sqlite3.Error:
                            pass
                        raise self._translate_error(e) from e

    def release_thread_connection(self) -> bool:
        """释放当前线程持有的连接（线程池工作线程结束时调用，防止连接随任务累积）。"""
        conn = getattr(self._local, 'connection', None)
        if conn is None:
            return False
        self._local.connection = None
        self._local.generation = None
        with self._conn_lock:
            try:
                self._connections.remove(conn)
            except ValueError:
                pass
        try:
            conn.close()
            return True
        except sqlite3.Error:
            return False

    @property
    def connection_count(self) -> int:
        with self._conn_lock:
            return len(self._connections)

    def close(self):
        """关闭本对象创建的全部连接；再次使用时会按需重新打开。"""
        with self._prepare_lock:
            with self._conn_lock:
                connections = self._connections
                self._connections = []
            self._generation += 1
            for conn in connections:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._local = threading.local()

    def rebuild(self) -> 'Database':
        """删除并重建缓存库；任务库不允许重建。"""
        if self.kind != 'cache':
            raise DatabaseError(f'仅缓存库允许重建: {self.kind}')
        with self._prepare_lock:
            self.close()
            for suffix in ('', '-wal', '-shm'):
                target = Path(str(self.path) + suffix)
                try:
                    target.unlink(missing_ok=True)
                except OSError as e:
                    raise DatabaseUnavailableError(f'无法清理缓存库文件: {target}') from e
            self._prepared = False
            return self.prepare()


def open_cache_database(storage_config=None, state_dir=None) -> Database:
    """构造 cache.db 对象（不自动建库/迁移）。"""
    base = Path(state_dir) if state_dir is not None else resolve_state_dir(storage_config)
    return Database('cache', base / DATABASE_FILES['cache'])


def open_library_database(storage_config=None, state_dir=None) -> Database:
    """构造 library.db 对象（不自动建库/迁移）。"""
    base = Path(state_dir) if state_dir is not None else resolve_state_dir(storage_config)
    return Database('library', base / DATABASE_FILES['library'])


def prepare_library_database(storage_config=None, state_dir=None) -> Database:
    """准备持久任务库；不可用或损坏时抛出 DatabaseError，由维护入口明确拒绝继续。"""
    library = open_library_database(storage_config, state_dir)
    try:
        library.prepare()
    except DatabaseError:
        library.close()
        raise
    logger.debug('任务数据库就绪: %s', library.path)
    return library


def prepare_cache_database(storage_config=None, state_dir=None):
    """按配置准备缓存库。

    未启用缓存或缓存不可用时返回 None 并记录警告，调用方绕过缓存继续原有流程。
    """
    if storage_config is not None and not getattr(storage_config, 'cache_enabled', False):
        return None
    cache = open_cache_database(storage_config, state_dir)
    try:
        cache.prepare()
    except DatabaseError as e:
        logger.warning('缓存数据库不可用，已绕过缓存继续整理: %s', e)
        cache.close()
        return None
    logger.debug('缓存数据库就绪: %s', cache.path)
    return cache
