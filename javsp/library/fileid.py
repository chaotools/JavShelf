"""文件身份与内容指纹工具（B01/B03/B04/B06 共用）。

优先使用卷和设备/文件 ID（st_dev + st_ino）标识物理文件；身份不可靠（inode 为 0）
或需要校验内容变化时补充 SHA-256。硬链接指向同一物理文件时得到相同 file_key。
"""
from __future__ import annotations

import hashlib
import os

DEFAULT_HASH_LIMIT = 16 * 1024 * 1024  # 16 MiB
_FINGERPRINT_FIELDS = ('exists', 'readable', 'file_key', 'size', 'mtime_ns', 'sha256')


def normalize_path(path) -> str:
    return os.path.abspath(os.path.normpath(os.fspath(path)))


def path_key(path) -> str:
    return os.path.normcase(normalize_path(path))


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 16), b''):
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def file_identity(path, *, hash_limit=None, force_hash=False) -> dict:
    """返回单个路径的身份信息；不抛出文件系统异常，用 error/error_type 表达。"""
    abs_path = normalize_path(path)
    result = {
        'path': abs_path,
        'exists': False,
        'readable': False,
        'file_key': None,
        'device': None,
        'inode': None,
        'size': None,
        'mtime_ns': None,
        'sha256': None,
        'error': None,
        'error_type': None,
    }
    try:
        st = os.stat(abs_path)
    except FileNotFoundError:
        result['error'] = 'missing'
        return result
    except PermissionError as e:
        result['exists'] = os.path.lexists(abs_path)
        result['error'] = 'unreadable'
        result['error_type'] = type(e).__name__
        return result
    except OSError as e:
        result['exists'] = os.path.lexists(abs_path)
        result['error'] = 'unreadable'
        result['error_type'] = type(e).__name__
        return result

    result.update({
        'exists': True,
        'readable': True,
        'device': int(st.st_dev),
        'inode': int(st.st_ino) if st.st_ino is not None else None,
        'size': int(st.st_size),
        'mtime_ns': int(st.st_mtime_ns),
    })
    inode_known = bool(result['inode'])
    need_hash = force_hash or not inode_known
    if not need_hash and hash_limit is not None and result['size'] <= hash_limit:
        need_hash = True
    if need_hash:
        try:
            result['sha256'] = sha256_file(abs_path)
        except FileNotFoundError:
            result['exists'] = False
            result['readable'] = False
            result['error'] = 'missing'
            return result
        except OSError as e:
            result['readable'] = False
            result['error'] = 'unreadable'
            result['error_type'] = type(e).__name__
            return result
    if inode_known:
        result['file_key'] = f'{result["device"]}:{result["inode"]}'
    elif result['sha256']:
        result['file_key'] = f'hash:{result["sha256"]}'
    return result


def fingerprint_file(path, hash_limit=DEFAULT_HASH_LIMIT) -> dict:
    """用于计划前置条件和变更前后校验的指纹（小文件含 SHA-256）。"""
    data = file_identity(path, hash_limit=hash_limit)
    data.pop('error', None)
    data.pop('error_type', None)
    data.pop('device', None)
    data.pop('inode', None)
    return data


def fingerprints_equal(a, b) -> bool:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    for field in _FINGERPRINT_FIELDS:
        if a.get(field) != b.get(field):
            return False
    return True


def fingerprint_diff(before, after) -> dict:
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {'before': before, 'after': after}
    return {
        field: {'before': before.get(field), 'after': after.get(field)}
        for field in _FINGERPRINT_FIELDS
        if before.get(field) != after.get(field)
    }


def file_exists(path) -> bool:
    try:
        return os.path.exists(path)
    except OSError:
        return False


def sample_digest(path, size=None, sample_bytes=65536) -> str:
    """只读抽样摘要：读取文件头、中、尾各至多样本字节，避免整文件读取。"""
    digest = hashlib.sha256()
    try:
        st = os.stat(path)
        total = int(st.st_size if size is None else size)
    except OSError:
        return ''
    try:
        with open(path, 'rb') as f:
            if total <= 0:
                return digest.hexdigest()
            chunk = max(1, int(sample_bytes or 1))
            offsets = [0]
            if total > chunk:
                middle = max(0, (total // 2) - (chunk // 2))
                if middle not in offsets:
                    offsets.append(middle)
                tail = max(0, total - chunk)
                if tail not in offsets:
                    offsets.append(tail)
            digest.update(str(total).encode('ascii'))
            for offset in offsets:
                f.seek(offset)
                data = f.read(min(chunk, total - offset))
                digest.update(offset.to_bytes(8, 'big', signed=False))
                digest.update(data)
    except OSError:
        return ''
    return digest.hexdigest()
