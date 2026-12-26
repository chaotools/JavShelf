"""FFprobe 只读媒体探测与按文件身份缓存（C09）。

- 只读探测视频/音频/字幕流、时长、编码、分辨率与音轨；绝不修改媒体文件。
- 缺少 FFprobe 时明确降级（available=False / degraded=True），不阻断体检与整理。
- 超时与取消会终止子进程并抛出可捕获异常；成功结果按分片/文件身份 + 探测版本缓存。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time

from javsp.core.transaction import CancelToken, TaskCancelled
from javsp.library.fileid import file_identity, normalize_path

logger = logging.getLogger('javsp.services.probe')

PROBE_VERSION = '1'
DEFAULT_TIMEOUT = 30.0
FFPROBE_ENV = 'JAVSP_FFPROBE'


class ProbeError(RuntimeError):
    pass


class ProbeUnavailableError(ProbeError):
    pass


class ProbeTimeoutError(ProbeError):
    pass


class ProbeCancelledError(ProbeError):
    pass


def find_ffprobe(binary=None):
    if binary:
        return str(binary)
    env_value = os.environ.get(FFPROBE_ENV)
    if env_value:
        return env_value
    return shutil.which('ffprobe')


def _identity_key(ident: dict) -> str:
    return f'{ident.get("file_key")}|{ident.get("size")}|{ident.get("mtime_ns")}'


def _degraded_result(path, ident, error, error_type=None, probe_version=PROBE_VERSION):
    return {
        'ok': True,
        'available': False,
        'degraded': True,
        'error': error,
        'error_type': error_type or error,
        'probe_version': probe_version,
        'path': normalize_path(path) if path else None,
        'file_key': ident.get('file_key'),
        'size': ident.get('size'),
        'mtime_ns': ident.get('mtime_ns'),
        'identity': _identity_key(ident),
        'format': {},
        'streams': [],
        'summary': {
            'duration': None, 'video_codec': None, 'width': None, 'height': None,
            'audio_streams': [], 'subtitle_streams': [],
            'audio_count': 0, 'subtitle_count': 0,
        },
        'cached': False,
    }


def _default_runner(cmd, timeout, cancel_token=None):
    """运行 ffprobe 子进程，轮询取消/超时并在需要时终止进程。"""
    deadline = time.monotonic() + float(timeout or DEFAULT_TIMEOUT)
    popen_kwargs = {}
    if os.name == 'nt':
        popen_kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding='utf-8', errors='replace', **popen_kwargs)
    except OSError as e:
        raise ProbeUnavailableError(f'无法启动 FFprobe: {e}') from e
    timed_out = False
    cancelled = False
    out, err = '', ''
    try:
        # 子进程运行期间持续排空 stdout/stderr（communicate 带超时重试），
        # 避免大输出填满管道导致父子进程互相等待而被误判超时。
        while True:
            if cancel_token is not None and cancel_token.is_cancelled():
                cancelled = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                out, err = proc.communicate(timeout=min(0.05, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        if timed_out or cancelled:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                gathered = proc.communicate(timeout=2)
                if isinstance(gathered, tuple) and len(gathered) == 2:
                    out, err = gathered
            except Exception:
                pass
            if cancelled:
                raise ProbeCancelledError('FFprobe 探测已取消')
            raise ProbeTimeoutError(f'FFprobe 探测超时（{timeout}s）')
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
    if proc.returncode != 0:
        raise ProbeError(f'FFprobe 执行失败（{proc.returncode}）: {(err or "").strip()[:200]}')
    try:
        data = json.loads(out or '{}')
    except (TypeError, ValueError) as e:
        raise ProbeError(f'FFprobe 输出不是有效 JSON: {e}') from e
    if not isinstance(data, dict):
        raise ProbeError('FFprobe 输出格式无效')
    return data


def _normalize_streams(raw_streams, duration_hint=None):
    streams = []
    for index, stream in enumerate(raw_streams or []):
        if not isinstance(stream, dict):
            continue
        codec_type = str(stream.get('codec_type') or 'unknown')
        disposition = stream.get('disposition') if isinstance(stream.get('disposition'), dict) else {}
        duration = stream.get('duration')
        try:
            duration_value = float(duration) if duration not in (None, '') else None
        except (TypeError, ValueError):
            duration_value = None
        if duration_value is None:
            duration_value = duration_hint
        bit_rate = stream.get('bit_rate')
        try:
            bit_rate_value = int(bit_rate) if bit_rate not in (None, '') else None
        except (TypeError, ValueError):
            bit_rate_value = None
        channels = stream.get('channels')
        try:
            channels_value = int(channels) if channels not in (None, '') else None
        except (TypeError, ValueError):
            channels_value = None
        normalized = {
            'stream_index': int(stream.get('index', index)),
            'codec_type': codec_type,
            'codec_name': stream.get('codec_name'),
            'width': stream.get('width'),
            'height': stream.get('height'),
            'duration': duration_value,
            'bit_rate': bit_rate_value,
            'language': stream.get('tags', {}).get('language') if isinstance(stream.get('tags'), dict) else None,
            'channels': channels_value,
            'channel_layout': stream.get('channel_layout'),
            'title': stream.get('tags', {}).get('title') if isinstance(stream.get('tags'), dict) else None,
            'disposition': disposition,
            'raw': stream,
        }
        streams.append(normalized)
    return streams


def summarize_probe(format_info, streams):
    format_info = format_info if isinstance(format_info, dict) else {}
    duration = format_info.get('duration')
    try:
        duration_value = float(duration) if duration not in (None, '') else None
    except (TypeError, ValueError):
        duration_value = None
    videos = [s for s in streams if s.get('codec_type') == 'video']
    audio = [s for s in streams if s.get('codec_type') == 'audio']
    subtitles = [s for s in streams if s.get('codec_type') == 'subtitle']
    video = videos[0] if videos else None
    if duration_value is None and video and video.get('duration') is not None:
        duration_value = video.get('duration')
    return {
        'duration': duration_value,
        'video_codec': video.get('codec_name') if video else None,
        'width': video.get('width') if video else None,
        'height': video.get('height') if video else None,
        'audio_codecs': [s.get('codec_name') for s in audio],
        'audio_languages': [s.get('language') for s in audio],
        'subtitle_codecs': [s.get('codec_name') for s in subtitles],
        'subtitle_languages': [s.get('language') for s in subtitles],
        'audio_streams': [
            {'index': s.get('stream_index'), 'codec': s.get('codec_name'),
             'language': s.get('language'), 'channels': s.get('channels'),
             'channel_layout': s.get('channel_layout'), 'title': s.get('title')}
            for s in audio
        ],
        'subtitle_streams': [
            {'index': s.get('stream_index'), 'codec': s.get('codec_name'),
             'language': s.get('language'), 'title': s.get('title'),
             'default': bool((s.get('disposition') or {}).get('default'))}
            for s in subtitles
        ],
        'audio_count': len(audio),
        'subtitle_count': len(subtitles),
        'video_stream_count': len(videos),
    }


def probe_media(path, *, ffprobe=None, timeout=DEFAULT_TIMEOUT, cancel_token=None,
                runner=None, probe_version=PROBE_VERSION):
    """只读探测单个媒体文件；缺少 FFprobe 时降级返回，超时/取消抛异常。"""
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    ident = file_identity(path, force_hash=False)
    ident_dict = {'file_key': ident.get('file_key'), 'size': ident.get('size'),
                  'mtime_ns': ident.get('mtime_ns')}
    if not ident.get('exists'):
        return _degraded_result(path, ident_dict, 'file_missing', 'FileNotFoundError',
                                probe_version=probe_version)
    if not ident.get('readable'):
        return _degraded_result(path, ident_dict, 'file_unreadable', 'PermissionError',
                                probe_version=probe_version)
    binary = find_ffprobe(ffprobe)
    if binary is None and runner is None:
        return _degraded_result(path, ident_dict, 'ffprobe_missing', 'ProbeUnavailableError',
                                probe_version=probe_version)
    if runner is None and binary and not os.path.isfile(binary) and not shutil.which(binary):
        return _degraded_result(path, ident_dict, 'ffprobe_missing', 'ProbeUnavailableError',
                                probe_version=probe_version)
    cmd = [binary or 'ffprobe', '-v', 'error', '-print_format', 'json',
           '-show_format', '-show_streams', normalize_path(path)]
    try:
        if runner is not None:
            data = runner(cmd, timeout, cancel_token)
            if cancel_token is not None and cancel_token.is_cancelled():
                raise ProbeCancelledError('FFprobe 探测已取消')
        else:
            data = _default_runner(cmd, timeout, cancel_token)
    except ProbeTimeoutError:
        raise
    except ProbeCancelledError:
        raise
    except TaskCancelled:
        raise ProbeCancelledError('FFprobe 探测已取消')
    except ProbeUnavailableError as e:
        return _degraded_result(path, ident_dict, 'ffprobe_missing', type(e).__name__,
                                probe_version=probe_version)
    except Exception as e:
        logger.debug('FFprobe 探测失败，降级: %s', e)
        return _degraded_result(path, ident_dict, f'probe_failed:{type(e).__name__}',
                                type(e).__name__, probe_version=probe_version)
    if not isinstance(data, dict):
        return _degraded_result(path, ident_dict, 'probe_invalid_output', 'ProbeError',
                                probe_version=probe_version)
    format_info = data.get('format') if isinstance(data.get('format'), dict) else {}
    duration_hint = None
    try:
        duration_hint = float(format_info.get('duration')) if format_info.get('duration') not in (None, '') else None
    except (TypeError, ValueError):
        duration_hint = None
    streams = _normalize_streams(data.get('streams'), duration_hint=duration_hint)
    summary = summarize_probe(format_info, streams)
    return {
        'ok': True,
        'available': True,
        'degraded': False,
        'error': None,
        'error_type': None,
        'probe_version': probe_version,
        'path': normalize_path(path),
        'file_key': ident_dict['file_key'],
        'size': ident_dict['size'],
        'mtime_ns': ident_dict['mtime_ns'],
        'identity': _identity_key(ident_dict),
        'format': format_info,
        'streams': streams,
        'summary': summary,
        'cached': False,
    }


def _stream_id(cache_key, probe_version, stream_index):
    raw = f'{cache_key}|{probe_version}|{stream_index}'
    return 'ms-' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]


def _read_cached_probe(db, cache_key, probe_version, identity):
    try:
        rows = db.connection().execute(
            'SELECT * FROM media_streams WHERE part_id = ? AND probe_version = ? '
            'ORDER BY stream_index', (cache_key, probe_version)).fetchall()
    except Exception:
        return None
    if not rows:
        return None
    rows = [dict(r) for r in rows]
    format_row = next((r for r in rows if r.get('codec_type') == 'format'), None)
    if format_row is None:
        return None
    try:
        payload = json.loads(format_row.get('raw_json') or '{}')
    except (TypeError, ValueError):
        return None
    if payload.get('identity') != identity:
        return None
    summary = payload.get('summary')
    format_info = payload.get('format')
    streams = []
    for row in rows:
        if row.get('codec_type') == 'format':
            continue
        disposition = {}
        try:
            disposition = json.loads(row.get('disposition_json') or '{}')
        except (TypeError, ValueError):
            disposition = {}
        streams.append({
            'stream_index': row.get('stream_index'),
            'codec_type': row.get('codec_type'),
            'codec_name': row.get('codec_name'),
            'width': row.get('width'),
            'height': row.get('height'),
            'duration': row.get('duration'),
            'bit_rate': row.get('bit_rate'),
            'language': row.get('language'),
            'channels': row.get('channels'),
            'channel_layout': row.get('channel_layout'),
            'title': row.get('title'),
            'disposition': disposition,
            'raw': {},
        })
    if summary is None:
        summary = summarize_probe(format_info, streams)
    return {
        'ok': True,
        'available': True,
        'degraded': False,
        'error': None,
        'error_type': None,
        'probe_version': probe_version,
        'file_key': format_row.get('file_key'),
        'format': format_info or {},
        'streams': streams,
        'summary': summary,
        'cached': True,
    }


def _store_probe(db, cache_key, probe_version, result, now=None):
    from javsp.storage.jobs import _dump
    now = int(time.time() if now is None else now)
    format_row = {
        'stream_index': -1,
        'codec_type': 'format',
        'codec_name': None,
        'width': None,
        'height': None,
        'duration': result.get('summary', {}).get('duration'),
        'bit_rate': result.get('format', {}).get('bit_rate'),
        'language': None,
        'channels': None,
        'channel_layout': None,
        'title': None,
        'disposition': {},
        'raw': {},
    }
    payload = {
        'identity': result.get('identity'),
        'summary': result.get('summary'),
        'format': result.get('format'),
    }
    streams = [format_row] + list(result.get('streams') or [])
    with db.write() as conn:
        conn.execute(
            'DELETE FROM media_streams WHERE part_id = ? AND probe_version = ?',
            (cache_key, probe_version))
        for index, stream in enumerate(streams):
            stream_index = -1 if index == 0 else stream.get('stream_index', index - 1)
            conn.execute(
                'INSERT OR REPLACE INTO media_streams (stream_id, part_id, file_key, '
                'probe_version, stream_index, codec_type, codec_name, width, height, '
                'duration, bit_rate, language, channels, channel_layout, title, '
                'disposition_json, raw_json, probed_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (_stream_id(cache_key, probe_version, stream_index), cache_key,
                 result.get('file_key'), probe_version, int(stream_index),
                 stream.get('codec_type'), stream.get('codec_name'),
                 stream.get('width'), stream.get('height'), stream.get('duration'),
                 stream.get('bit_rate'), stream.get('language'), stream.get('channels'),
                 stream.get('channel_layout'), stream.get('title'),
                 _dump(stream.get('disposition') or {}),
                 _dump(payload if index == 0 else stream.get('raw') or {}), now, now))


def probe_part(db, path, *, part_id=None, force=False, ffprobe=None, timeout=DEFAULT_TIMEOUT,
               cancel_token=None, runner=None, probe_version=PROBE_VERSION, clock=None,
               store=True):
    """探测分片并按文件身份缓存；同一 part_id 文件变化会重新探测。"""
    ident = file_identity(path, force_hash=False)
    ident_dict = {
        'file_key': ident.get('file_key'),
        'size': ident.get('size'),
        'mtime_ns': ident.get('mtime_ns'),
    }
    identity = _identity_key(ident_dict)
    cache_key = str(part_id) if part_id else f'file:{ident.get("file_key") or normalize_path(path)}'
    if db is not None and not force:
        cached = _read_cached_probe(db, cache_key, probe_version, identity)
        if cached is not None:
            cached.update({
                'path': normalize_path(path),
                'size': ident.get('size'),
                'mtime_ns': ident.get('mtime_ns'),
                'identity': identity,
                'cache_key': cache_key,
            })
            return cached
    result = probe_media(
        path, ffprobe=ffprobe, timeout=timeout, cancel_token=cancel_token, runner=runner,
        probe_version=probe_version)
    result['cache_key'] = cache_key
    if db is not None and store and result.get('available'):
        try:
            _store_probe(db, cache_key, probe_version, result, now=clock() if callable(clock) else clock)
        except Exception as e:
            logger.warning('写入媒体流探测缓存失败，继续返回探测结果: %s', e)
    return result


def list_media_streams(db, part_id=None, probe_version=PROBE_VERSION):
    conn = db.connection()
    if part_id is None:
        rows = conn.execute(
            'SELECT * FROM media_streams WHERE probe_version = ? ORDER BY part_id, stream_index',
            (probe_version,)).fetchall()
    else:
        rows = conn.execute(
            'SELECT * FROM media_streams WHERE part_id = ? AND probe_version = ? '
            'ORDER BY stream_index', (part_id, probe_version)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        if item.get('codec_type') == 'format':
            continue
        try:
            item['disposition'] = json.loads(item.pop('disposition_json') or '{}')
        except (TypeError, ValueError):
            item['disposition'] = {}
        result.append(item)
    return result


def clear_probe_cache(db, part_id=None, probe_version=PROBE_VERSION):
    with db.write() as conn:
        if part_id is None:
            cur = conn.execute('DELETE FROM media_streams WHERE probe_version = ?', (probe_version,))
        else:
            cur = conn.execute(
                'DELETE FROM media_streams WHERE part_id = ? AND probe_version = ?',
                (part_id, probe_version))
        return cur.rowcount
