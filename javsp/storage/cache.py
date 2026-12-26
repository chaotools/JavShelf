"""站点结果与图片缓存（A04）。

- 站点结果键：站点、编号类型、规范查询值、解析器版本、语言和影响结果的作用域标识。
  成功结果按刷新组记录到期时间（基础字段 90 天、简介 180 天、评分 7 天）；
  明确查无缓存 24 小时；暂时失败按短期冷却（120 秒）记录，不计作无结果。
- 图片键：来源标识、变体与处理参数；文件按内容摘要存放，读取前校验存在性与摘要。
- 提供强制刷新（refresh_* / force_refresh）、容量上限 LRU 淘汰、过期清理和命中统计。
- 写入前复制数据、读取返回独立副本；缓存层出错时记录警告并降级为未命中/跳过写入，
  不影响正常整理流程。
"""
from __future__ import annotations

import copy
import hashlib
import itertools
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from javsp.storage.db import DatabaseError

logger = logging.getLogger('javsp.storage.cache')

CACHE_DATA_VERSION = 1
LANGUAGE_DEFAULT = 'zh-CN'
BASE_TTL_SECONDS = 90 * 24 * 3600
PLOT_TTL_SECONDS = 180 * 24 * 3600
SCORE_TTL_SECONDS = 7 * 24 * 3600
NOT_FOUND_TTL_SECONDS = 24 * 3600
TRANSIENT_TTL_SECONDS = 120

_SCORE_FIELDS = {'score'}
_PLOT_FIELDS = {'plot'}
_NON_CACHED_FIELDS = {'success'}
_SUPPORTED_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')
_IMAGE_EXT_SET = frozenset(_SUPPORTED_IMAGE_EXTS)
_IMAGES_DIR = 'images'
_CACHE_OWNER_MARKER = '.javsp_cache_owner'
_ERROR_KEY_PREFIX = 'error:'
_SHARD_IMAGE_RE = re.compile(r'^[0-9a-f]{2}/[0-9a-f]{64}\.[a-z0-9]+$')

_parser_hash_lock = threading.Lock()
_parser_hashes = {}


def normalize_query_value(id_type: str, value) -> str:
    text = str(value or '').strip()
    if id_type == 'dvdid':
        return text.upper()
    if id_type == 'cid':
        return text.lower()
    return text


def make_site_cache_key(site, id_type, value, parser_version='1',
                        language=LANGUAGE_DEFAULT, account_scope='') -> str:
    normalized = normalize_query_value(id_type, value)
    raw = '|'.join([
        'site', str(site), str(id_type), normalized,
        str(parser_version), str(language), str(account_scope),
    ])
    return 'site:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()


def make_image_cache_key(source_id, variant='original', processing='') -> str:
    raw = '|'.join(['image', str(source_id), str(variant), str(processing)])
    return 'image:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()


def site_parser_version(module) -> str:
    """解析器版本：优先模块显式 PARSER_VERSION，否则取源码文件内容摘要。"""
    if module is None:
        return '1'
    version = getattr(module, 'PARSER_VERSION', None)
    if version:
        return str(version)
    path = getattr(module, '__file__', None)
    if path and os.path.isfile(path):
        try:
            st = os.stat(path)
            signature = (st.st_mtime_ns, st.st_size)
            with _parser_hash_lock:
                cached = _parser_hashes.get(path)
                if cached and cached[0] == signature:
                    return cached[1]
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
            with _parser_hash_lock:
                _parser_hashes[path] = (signature, digest)
            return digest
        except OSError:
            pass
    return '1'


def site_result_scope(site=None, cfg=None) -> str:
    """影响站点解析结果但不在查询值里的配置作用域（只存摘要，不含路径/密钥）。"""
    if cfg is None:
        from javsp.config import Cfg
        cfg = Cfg()
    data = {'hardworking': bool(cfg.crawler.hardworking)}
    if site == 'fc2fan':
        mirror = getattr(cfg.crawler, 'fc2fan_local_path', None)
        if mirror:
            mirror_text = os.path.normcase(os.path.abspath(os.path.expanduser(str(mirror))))
            data['local_mirror'] = hashlib.sha256(
                mirror_text.encode('utf-8')).hexdigest()[:16]
        else:
            data['local_mirror'] = ''
    raw = json.dumps(data, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]


def site_language() -> str:
    try:
        from javsp.web.base import headers
        return headers.get('Accept-Language', LANGUAGE_DEFAULT)
    except Exception:
        return LANGUAGE_DEFAULT


def site_fields_from_info(info) -> dict:
    """提取站点解析结果中可缓存的字段（去空、深拷贝、去掉 success 标记）。"""
    fields = {}
    for key, value in vars(info).items():
        if key in _NON_CACHED_FIELDS or key.startswith('_'):
            continue
        if value is None or value == '' or value == [] or value == {}:
            continue
        fields[key] = copy.deepcopy(value)
    return fields


def _group_expiries(fields: dict, now: float) -> dict:
    has_base = False
    for key, value in fields.items():
        if key in _NON_CACHED_FIELDS or key in _SCORE_FIELDS or key in _PLOT_FIELDS:
            continue
        if value is None or value == '' or value == [] or value == {}:
            continue
        has_base = True
        break
    expiries = {}
    if has_base:
        expiries['base'] = now + BASE_TTL_SECONDS
    if fields.get('plot'):
        expiries['plot'] = now + PLOT_TTL_SECONDS
    if fields.get('score'):
        expiries['score'] = now + SCORE_TTL_SECONDS
    return expiries


class CacheStore:
    """基于 cache.db 的站点/译文/图片缓存，可直接作为当前运行的活动缓存。"""

    def __init__(self, database, max_bytes=None, force_refresh=False, clock=None):
        self.db = database
        self.state_dir = Path(database.path).parent
        self.max_bytes = None if max_bytes is None else max(0, int(max_bytes))
        self.force_refresh = bool(force_refresh)
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._available = True
        self._site_attempt_counter = itertools.count(1)
        self._site_attempts = {}
        self._site_attempts_lock = threading.Lock()
        self._stats = {
            'site_hit': 0,
            'site_miss': 0,
            'site_write': 0,
            'site_not_found_hit': 0,
            'site_error_hit': 0,
            'image_hit': 0,
            'image_miss': 0,
            'image_write': 0,
            'translation_hit': 0,
            'translation_miss': 0,
            'translation_write': 0,
            'evictions': 0,
            'cleanup_removed': 0,
            'errors': 0,
        }

    @property
    def available(self) -> bool:
        return self._available

    def now(self) -> float:
        return float(self._clock())

    def _bump(self, name, delta=1):
        with self._lock:
            self._stats[name] = self._stats.get(name, 0) + delta

    def stats(self) -> dict:
        with self._lock:
            return dict(self._stats)

    def _handle_db_error(self, context, error):
        with self._lock:
            self._stats['errors'] += 1
            first = self._available
            self._available = False
        if first:
            logger.warning('缓存操作失败，已停用本次运行的缓存: %s (%s)', context, type(error).__name__)

    def _is_db_error(self, error) -> bool:
        return isinstance(error, (DatabaseError, sqlite3.Error))

    def release_thread_connection(self) -> bool:
        """释放当前线程的数据库连接，供线程池工作线程收尾调用。"""
        release = getattr(self.db, 'release_thread_connection', None)
        if callable(release):
            try:
                return bool(release())
            except Exception:
                return False
        return False

    # ---------- 站点结果缓存 ----------

    def begin_site_attempt(self, cache_key, token=None):
        """为新一次抓取尝试分配/登记流水号，旧的超时线程回写会因流水号过期被拒绝。"""
        if not cache_key:
            return None
        if token is None:
            token = next(self._site_attempt_counter)
        with self._site_attempts_lock:
            self._site_attempts[str(cache_key)] = token
            if len(self._site_attempts) > 4096:
                # 仅保留当前登记，避免长期运行无限增长；极端旧线程回写将被拒绝
                for key in list(self._site_attempts)[:1024]:
                    self._site_attempts.pop(key, None)
        return token

    def is_current_site_attempt(self, cache_key, token) -> bool:
        if token is None:
            return True
        with self._site_attempts_lock:
            return self._site_attempts.get(str(cache_key)) == token

    @staticmethod
    def _parse_site_row(row):
        try:
            record = json.loads(row['value'])
        except (TypeError, ValueError):
            return None, 'corrupt'
        if int(row['data_version'] or 0) != CACHE_DATA_VERSION or not isinstance(record, dict):
            return None, 'corrupt'
        return record, None

    @staticmethod
    def _site_record_expired(record, row, now) -> bool:
        kind = record.get('kind')
        if kind == 'ok':
            expiries = record.get('expires') or {}
            if not expiries:
                return True
            return any(float(ts) <= now for ts in expiries.values())
        expiry = record.get('expires_at')
        if expiry is None:
            expiry = row['expires_at']
        return float(expiry or 0) <= now

    def _select_site_row(self, conn, key):
        return conn.execute(
            'SELECT data_version, value, expires_at FROM site_cache WHERE cache_key = ?',
            (key,)).fetchone()

    def site_get(self, cache_key):
        if not cache_key:
            return None
        if self.force_refresh:
            self._bump('site_miss')
            return None
        try:
            conn = self.db.connection()
            row = self._select_site_row(conn, cache_key)
            error_row = None
            if row is None:
                error_row = self._select_site_row(conn, _ERROR_KEY_PREFIX + cache_key)
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('读取站点缓存', e)
                return None
            raise
        now = self.now()
        chosen_key = cache_key
        chosen_row = row
        record = None
        if chosen_row is not None:
            record, problem = self._parse_site_row(chosen_row)
            if problem:
                self._delete_site_row(cache_key)
                chosen_row = None
                record = None
            elif self._site_record_expired(record, chosen_row, now):
                chosen_row = None
                record = None
        # 最后成功结果无效/缺失时，才使用临时失败记录（失败刷新不会覆盖成功的有效结果）
        if record is None and error_row is None and chosen_row is None:
            try:
                error_row = self._select_site_row(
                    self.db.connection(), _ERROR_KEY_PREFIX + cache_key)
            except Exception as e:
                if self._is_db_error(e):
                    self._handle_db_error('读取站点缓存失败记录', e)
                else:
                    raise
        if record is None and error_row is not None:
            err_record, problem = self._parse_site_row(error_row)
            if problem:
                self._delete_site_row(_ERROR_KEY_PREFIX + cache_key)
            elif not self._site_record_expired(err_record, error_row, now):
                record = err_record
                chosen_key = _ERROR_KEY_PREFIX + cache_key
                chosen_row = error_row
        if record is None:
            self._bump('site_miss')
            return None
        try:
            with self.db.write() as writer:
                writer.execute(
                    'UPDATE site_cache SET last_used_at = ? WHERE cache_key = ?',
                    (int(now), chosen_key))
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('更新站点缓存访问时间', e)
            else:
                raise
        self._bump('site_hit')
        kind = record.get('kind')
        if kind == 'not_found':
            self._bump('site_not_found_hit')
        elif kind == 'error':
            self._bump('site_error_hit')
        return copy.deepcopy(record)

    def site_put(self, cache_key, kind, fields=None, *, status=None, error_type=None, now=None,
                 attempt=None):
        if not cache_key:
            return False
        if attempt is not None and not self.is_current_site_attempt(cache_key, attempt):
            return False
        now = self.now() if now is None else float(now)
        if kind == 'ok':
            stored_fields = copy.deepcopy(fields or {})
            expiries = _group_expiries(stored_fields, now)
            if not expiries:
                return False
            payload = {'kind': 'ok', 'fields': stored_fields, 'expires': expiries, 'stored_at': now}
            expires_at = max(expiries.values())
            write_key = cache_key
        elif kind == 'not_found':
            expires_at = now + NOT_FOUND_TTL_SECONDS
            payload = {'kind': 'not_found', 'expires_at': expires_at, 'stored_at': now}
            write_key = cache_key
        elif kind == 'error':
            expires_at = now + TRANSIENT_TTL_SECONDS
            payload = {
                'kind': 'error',
                'status': status or 'error',
                'error_type': error_type or 'Exception',
                'expires_at': expires_at,
                'stored_at': now,
            }
            # 临时失败单独存放，失败刷新不覆盖最后成功结果
            write_key = _ERROR_KEY_PREFIX + cache_key
        else:
            raise ValueError(f'未知缓存结果类型: {kind}')
        try:
            value = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=str)
            with self.db.write() as writer:
                writer.execute(
                    'INSERT OR REPLACE INTO site_cache '
                    '(cache_key, data_version, value, created_at, expires_at, last_used_at) '
                    'VALUES (?, ?, ?, ?, ?, ?)',
                    (write_key, CACHE_DATA_VERSION, value, int(now), int(expires_at), int(now)))
                if kind != 'error':
                    writer.execute(
                        'DELETE FROM site_cache WHERE cache_key = ?',
                        (_ERROR_KEY_PREFIX + cache_key,))
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('写入站点缓存', e)
                return False
            raise
        self._bump('site_write')
        self._evict_if_needed()
        return True

    def _delete_site_row(self, cache_key):
        try:
            with self.db.write() as writer:
                writer.execute(
                    'DELETE FROM site_cache WHERE cache_key IN (?, ?)',
                    (cache_key, _ERROR_KEY_PREFIX + cache_key))
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('清理站点缓存', e)
            else:
                raise

    def refresh_site(self, cache_key) -> bool:
        """删除指定站点缓存项（含临时失败记录），下次请求重新抓取。"""
        if not cache_key:
            return False
        try:
            with self.db.write() as writer:
                cursor = writer.execute(
                    'DELETE FROM site_cache WHERE cache_key IN (?, ?)',
                    (cache_key, _ERROR_KEY_PREFIX + cache_key))
                return cursor.rowcount > 0
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('刷新站点缓存', e)
                return False
            raise

    # ---------- 图片缓存 ----------

    def _safe_image_path(self, rel_path):
        if not rel_path:
            return None
        rel = Path(str(rel_path))
        if rel.is_absolute() or '..' in rel.parts:
            return None
        full = (self.state_dir / rel).resolve()
        base = self.state_dir.resolve()
        try:
            if os.path.commonpath([str(full), str(base)]) != str(base):
                return None
        except ValueError:
            return None
        return full

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 16), b''):
                digest.update(chunk)
        return digest.hexdigest()

    def image_get(self, cache_key):
        if not cache_key:
            return None
        if self.force_refresh:
            self._bump('image_miss')
            return None
        try:
            conn = self.db.connection()
            row = conn.execute(
                'SELECT data_version, rel_path, size_bytes, content_digest '
                'FROM image_index WHERE cache_key = ?', (cache_key,)).fetchone()
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('读取图片缓存', e)
                return None
            raise
        if row is None:
            self._bump('image_miss')
            return None
        if int(row['data_version'] or 0) != CACHE_DATA_VERSION or not row['content_digest']:
            self._remove_image_rows_by_key(cache_key)
            self._bump('image_miss')
            return None
        full = self._safe_image_path(row['rel_path'])
        if full is None or not full.is_file():
            self._remove_image_rows_by_key(cache_key, delete_file=False)
            self._bump('image_miss')
            return None
        try:
            if full.stat().st_size != int(row['size_bytes'] or 0):
                raise ValueError('size mismatch')
            if self._sha256_file(full) != row['content_digest']:
                raise ValueError('digest mismatch')
        except (OSError, ValueError):
            self._remove_image_rows_by_rel_path(row['rel_path'])
            self._bump('image_miss')
            return None
        now = self.now()
        try:
            with self.db.write() as writer:
                writer.execute(
                    'UPDATE image_index SET last_used_at = ? WHERE cache_key = ?',
                    (int(now), cache_key))
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('更新图片缓存访问时间', e)
            else:
                raise
        self._bump('image_hit')
        return full

    def image_put(self, cache_key, data, ext='.jpg'):
        if not cache_key:
            return None
        try:
            if isinstance(data, (str, os.PathLike)):
                raw = Path(data).read_bytes()
            else:
                raw = bytes(data)
        except OSError:
            return None
        if not raw:
            return None
        ext = (ext or '.jpg').lower()
        if not ext.startswith('.'):
            ext = '.' + ext
        if ext not in _SUPPORTED_IMAGE_EXTS:
            ext = '.jpg'
        self._ensure_owner_marker()
        digest = hashlib.sha256(raw).hexdigest()
        rel_path = f'{_IMAGES_DIR}/{digest[:2]}/{digest}{ext}'
        full = self._safe_image_path(rel_path)
        if full is None:
            return None
        now = self.now()
        try:
            full.parent.mkdir(parents=True, exist_ok=True)
            need_write = True
            if full.is_file():
                try:
                    need_write = (full.stat().st_size != len(raw)
                                  or self._sha256_file(full) != digest)
                except OSError:
                    need_write = True
            if need_write:
                fd, tmp_path = tempfile.mkstemp(prefix='.javsp_img_', dir=str(full.parent))
                os.close(fd)
                try:
                    with open(tmp_path, 'wb') as f:
                        f.write(raw)
                    os.replace(tmp_path, full)
                finally:
                    try:
                        if os.path.exists(tmp_path):
                            os.remove(tmp_path)
                    except OSError:
                        pass
            with self.db.write() as writer:
                old = writer.execute(
                    'SELECT rel_path FROM image_index WHERE cache_key = ?', (cache_key,)).fetchone()
                writer.execute(
                    'INSERT OR REPLACE INTO image_index '
                    '(cache_key, data_version, rel_path, size_bytes, created_at, expires_at, '
                    ' last_used_at, content_digest) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)',
                    (cache_key, CACHE_DATA_VERSION, rel_path, len(raw),
                     int(now), int(now), digest))
                if old is not None and old['rel_path'] != rel_path:
                    self._delete_unreferenced_image_file(writer, old['rel_path'])
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('写入图片缓存', e)
                return None
            if isinstance(e, OSError):
                logger.debug('写入图片缓存文件失败: %s', type(e).__name__)
                return None
            raise
        self._bump('image_write')
        self._evict_if_needed()
        return full

    def _delete_unreferenced_image_file(self, writer, rel_path):
        if not rel_path:
            return
        row = writer.execute(
            'SELECT COUNT(*) AS count FROM image_index WHERE rel_path = ?', (rel_path,)).fetchone()
        if row is not None and int(row['count']) > 0:
            return
        full = self._safe_image_path(rel_path)
        if full is not None:
            try:
                full.unlink(missing_ok=True)
            except OSError:
                pass

    def _remove_image_rows_by_key(self, cache_key, delete_file=True):
        try:
            with self.db.write() as writer:
                row = writer.execute(
                    'SELECT rel_path FROM image_index WHERE cache_key = ?', (cache_key,)).fetchone()
                writer.execute('DELETE FROM image_index WHERE cache_key = ?', (cache_key,))
                if delete_file and row is not None:
                    self._delete_unreferenced_image_file(writer, row['rel_path'])
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('清理图片缓存', e)
            else:
                raise

    def _remove_image_rows_by_rel_path(self, rel_path):
        try:
            with self.db.write() as writer:
                writer.execute('DELETE FROM image_index WHERE rel_path = ?', (rel_path,))
            full = self._safe_image_path(rel_path)
            if full is not None:
                try:
                    full.unlink(missing_ok=True)
                except OSError:
                    pass
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('清理损坏图片缓存', e)
            else:
                raise

    def refresh_image(self, cache_key) -> bool:
        """删除指定图片缓存项及其未被引用的文件。"""
        if not cache_key:
            return False
        try:
            with self.db.write() as writer:
                row = writer.execute(
                    'SELECT rel_path FROM image_index WHERE cache_key = ?', (cache_key,)).fetchone()
                if row is None:
                    return False
                writer.execute('DELETE FROM image_index WHERE cache_key = ?', (cache_key,))
                self._delete_unreferenced_image_file(writer, row['rel_path'])
                return True
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('刷新图片缓存', e)
                return False
            raise

    # ---------- 译文缓存 ----------

    def translation_get(self, cache_key):
        if not cache_key:
            return None
        if self.force_refresh:
            self._bump('translation_miss')
            return None
        try:
            conn = self.db.connection()
            row = conn.execute(
                'SELECT data_version, source_text, translated_text, quality_flag, payload, expires_at '
                'FROM translations WHERE cache_key = ?', (cache_key,)).fetchone()
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('读取译文缓存', e)
                return None
            raise
        if row is None:
            self._bump('translation_miss')
            return None
        if int(row['data_version'] or 0) != CACHE_DATA_VERSION or not row['translated_text']:
            self._delete_translation_row(cache_key)
            self._bump('translation_miss')
            return None
        now = self.now()
        if row['expires_at'] is not None and float(row['expires_at']) <= now:
            self._bump('translation_miss')
            return None
        payload = {}
        if row['payload']:
            try:
                payload = json.loads(row['payload'])
            except (TypeError, ValueError):
                self._delete_translation_row(cache_key)
                self._bump('translation_miss')
                return None
            if not isinstance(payload, dict):
                self._delete_translation_row(cache_key)
                self._bump('translation_miss')
                return None
        result = copy.deepcopy(payload)
        result['trans'] = row['translated_text']
        if row['quality_flag'] is not None:
            result['quality_flag'] = row['quality_flag']
        try:
            with self.db.write() as writer:
                writer.execute(
                    'UPDATE translations SET last_used_at = ? WHERE cache_key = ?',
                    (int(now), cache_key))
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('更新译文缓存访问时间', e)
            else:
                raise
        self._bump('translation_hit')
        return result

    def translation_put(self, cache_key, source_text, result, quality_flag=None):
        if not cache_key or not isinstance(result, dict):
            return False
        translated = result.get('trans')
        if not isinstance(translated, str) or not translated.strip():
            return False
        if 'error' in result:
            return False
        flag = quality_flag if quality_flag is not None else result.get('quality_flag')
        extras = {k: v for k, v in result.items() if k not in ('trans', 'quality_flag')}
        now = self.now()
        try:
            payload_text = json.dumps(extras, ensure_ascii=False, separators=(',', ':'), default=str)
            with self.db.write() as writer:
                writer.execute(
                    'INSERT OR REPLACE INTO translations '
                    '(cache_key, data_version, source_text, translated_text, quality_flag, '
                    ' created_at, expires_at, last_used_at, payload) '
                    'VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)',
                    (cache_key, CACHE_DATA_VERSION, str(source_text), translated, flag,
                     int(now), int(now), payload_text))
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('写入译文缓存', e)
                return False
            raise
        self._bump('translation_write')
        self._evict_if_needed()
        return True

    def _delete_translation_row(self, cache_key):
        try:
            with self.db.write() as writer:
                writer.execute('DELETE FROM translations WHERE cache_key = ?', (cache_key,))
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('清理译文缓存', e)
            else:
                raise

    def refresh_translation(self, cache_key) -> bool:
        """删除指定译文缓存项，下次重新翻译。"""
        if not cache_key:
            return False
        try:
            with self.db.write() as writer:
                cursor = writer.execute(
                    'DELETE FROM translations WHERE cache_key = ?', (cache_key,))
                return cursor.rowcount > 0
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('刷新译文缓存', e)
                return False
            raise

    # ---------- 容量、清理与统计 ----------

    def usage_bytes(self) -> int:
        try:
            conn = self.db.connection()
            row = conn.execute(
                'SELECT '
                ' (SELECT COALESCE(SUM(LENGTH(CAST(value AS BLOB))), 0) FROM site_cache) + '
                ' (SELECT COALESCE(SUM(LENGTH(CAST(source_text AS BLOB)) + '
                ' LENGTH(CAST(translated_text AS BLOB))), 0) FROM translations) + '
                ' (SELECT COALESCE(SUM(size_bytes), 0) FROM image_index) AS total'
            ).fetchone()
            return int(row['total'] or 0)
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('统计缓存容量', e)
                return 0
            raise

    def _evict_if_needed(self):
        if self.max_bytes is None or not self._available:
            return
        try:
            with self.db.write() as writer:
                rows = writer.execute(
                    "SELECT 'site' AS kind, cache_key AS key, "
                    "LENGTH(CAST(value AS BLOB)) AS size, last_used_at AS used "
                    "FROM site_cache "
                    "UNION ALL "
                    "SELECT 'translation', cache_key, "
                    "LENGTH(CAST(source_text AS BLOB)) + LENGTH(CAST(translated_text AS BLOB)), "
                    "last_used_at FROM translations "
                    "UNION ALL "
                    "SELECT 'image', cache_key, size_bytes, last_used_at FROM image_index "
                    "ORDER BY used ASC, key ASC"
                ).fetchall()
                total = sum(int(row['size'] or 0) for row in rows)
                evicted = 0
                for row in rows:
                    if total <= self.max_bytes:
                        break
                    kind = row['kind']
                    key = row['key']
                    if kind == 'site':
                        writer.execute('DELETE FROM site_cache WHERE cache_key = ?', (key,))
                    elif kind == 'translation':
                        writer.execute('DELETE FROM translations WHERE cache_key = ?', (key,))
                    elif kind == 'image':
                        old = writer.execute(
                            'SELECT rel_path FROM image_index WHERE cache_key = ?', (key,)).fetchone()
                        writer.execute('DELETE FROM image_index WHERE cache_key = ?', (key,))
                        if old is not None:
                            self._delete_unreferenced_image_file(writer, old['rel_path'])
                    total -= int(row['size'] or 0)
                    evicted += 1
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('压缩缓存容量', e)
                return
            raise
        if evicted:
            self._bump('evictions', evicted)

    def _ensure_owner_marker(self):
        """在图片缓存根目录写入归属标记；只处理可证实属于本缓存的旧文件。"""
        marker = self.state_dir / _IMAGES_DIR / _CACHE_OWNER_MARKER
        try:
            if marker.is_file():
                return
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                json.dumps({'owner': 'javsp-cache', 'version': CACHE_DATA_VERSION}),
                encoding='utf-8')
        except OSError:
            pass

    @staticmethod
    def _is_owned_image_rel(rel_path: str) -> bool:
        rel = str(rel_path or '').replace('\\', '/')
        if not rel or rel.startswith('/') or '..' in rel.split('/'):
            return False
        if '/' not in rel:
            # 兼容旧版直接放在 images 根目录的缓存图片；排除隐藏标记/非图片文件
            if rel.startswith('.'):
                return False
            return os.path.splitext(rel)[1].lower() in _IMAGE_EXT_SET
        return bool(_SHARD_IMAGE_RE.match(rel))

    def _owned_image_files(self):
        images_root = self.state_dir / _IMAGES_DIR
        if not images_root.is_dir():
            return []
        owned = []
        for dirpath, _, filenames in os.walk(images_root):
            for name in filenames:
                full = Path(dirpath) / name
                try:
                    rel = full.relative_to(images_root).as_posix()
                except ValueError:
                    continue
                if self._is_owned_image_rel(rel):
                    owned.append((full, f'{_IMAGES_DIR}/{rel}'))
        return owned

    @staticmethod
    def _remove_empty_dirs_under(images_root: Path):
        for dirpath, _, _ in os.walk(images_root, topdown=False):
            if Path(dirpath) == images_root:
                continue
            try:
                if not os.listdir(dirpath):
                    os.rmdir(dirpath)
            except OSError:
                pass

    def cleanup(self, now=None) -> dict:
        """清理过期缓存项和未被索引引用的图片文件。"""
        now = self.now() if now is None else float(now)
        counts = {'site': 0, 'translations': 0, 'images': 0, 'orphan_files': 0}
        try:
            with self.db.write() as writer:
                cur = writer.execute(
                    'DELETE FROM site_cache WHERE expires_at IS NOT NULL AND expires_at <= ?',
                    (int(now),))
                counts['site'] = cur.rowcount
                cur = writer.execute(
                    'DELETE FROM translations WHERE expires_at IS NOT NULL AND expires_at <= ?',
                    (int(now),))
                counts['translations'] = cur.rowcount
                cur = writer.execute(
                    'DELETE FROM image_index WHERE expires_at IS NOT NULL AND expires_at <= ?',
                    (int(now),))
                counts['images'] = cur.rowcount
                referenced = {
                    row['rel_path'] for row in writer.execute(
                        'SELECT DISTINCT rel_path FROM image_index').fetchall()
                }
            images_root = self.state_dir / _IMAGES_DIR
            if images_root.is_dir():
                for full, rel in self._owned_image_files():
                    if rel not in referenced:
                        try:
                            full.unlink()
                            counts['orphan_files'] += 1
                        except OSError:
                            pass
                self._remove_empty_dirs_under(images_root)
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('清理缓存', e)
                return counts
            raise
        removed = counts['site'] + counts['translations'] + counts['images'] + counts['orphan_files']
        if removed:
            self._bump('cleanup_removed', removed)
        return counts

    def refresh_all(self) -> dict:
        """清空全部缓存数据与图片文件。"""
        counts = {'site': 0, 'translations': 0, 'images': 0, 'files': 0}
        try:
            with self.db.write() as writer:
                counts['site'] = writer.execute('DELETE FROM site_cache').rowcount
                counts['translations'] = writer.execute('DELETE FROM translations').rowcount
                counts['images'] = writer.execute('DELETE FROM image_index').rowcount
            images_root = self.state_dir / _IMAGES_DIR
            if images_root.is_dir():
                for full, _rel in self._owned_image_files():
                    try:
                        full.unlink()
                        counts['files'] += 1
                    except OSError:
                        pass
                self._remove_empty_dirs_under(images_root)
        except Exception as e:
            if self._is_db_error(e):
                self._handle_db_error('清空缓存', e)
                return counts
            raise
        return counts

    def log_stats(self):
        stats = self.stats()
        logger.info(
            '缓存统计: 站点命中 %d（查无 %d，暂时失败 %d）/ 未命中 %d，'
            '图片命中 %d / 未命中 %d，译文命中 %d / 未命中 %d，'
            '写入 %d，淘汰 %d，清理 %d，错误 %d',
            stats.get('site_hit', 0), stats.get('site_not_found_hit', 0),
            stats.get('site_error_hit', 0), stats.get('site_miss', 0),
            stats.get('image_hit', 0), stats.get('image_miss', 0),
            stats.get('translation_hit', 0), stats.get('translation_miss', 0),
            stats.get('site_write', 0) + stats.get('image_write', 0)
            + stats.get('translation_write', 0),
            stats.get('evictions', 0), stats.get('cleanup_removed', 0),
            stats.get('errors', 0))


def create_cache_store(database, storage_config=None, **kwargs) -> CacheStore:
    max_bytes = None
    force_refresh = False
    if storage_config is not None:
        mib = int(getattr(storage_config, 'cache_max_mib', 2048) or 0)
        max_bytes = mib * 1024 * 1024
        force_refresh = bool(getattr(storage_config, 'cache_refresh', False))
    return CacheStore(database, max_bytes=max_bytes, force_refresh=force_refresh, **kwargs)


_active_cache = None
import contextvars as _contextvars

_cache_context_var = _contextvars.ContextVar('javsp_active_cache', default=None)


def activate_cache(store):
    """设置当前批次的活动缓存，返回之前的值用于恢复。"""
    global _active_cache
    previous = _active_cache
    _active_cache = store
    return previous


def deactivate_cache(previous):
    global _active_cache
    _active_cache = previous


def current_cache():
    override = _cache_context_var.get()
    if override is not None:
        return override
    return _active_cache


def bind_cache(store):
    """任务上下文缓存绑定（优先于全局活动缓存）。"""
    return _cache_context_var.set(store)


def reset_cache(token):
    _cache_context_var.reset(token)
