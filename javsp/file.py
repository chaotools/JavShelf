"""与文件相关的各类功能"""
import os
import time
from pathlib import Path
import re
import ctypes
import logging
import json
from sys import platform
from typing import List


__all__ = ['scan_movies', 'get_fmt_size', 'get_remaining_path_len', 'replace_illegal_chars', 'get_failed_when_scan', 'find_subtitle_in_dir']


from javsp.avid import *
from javsp.core import events as event_mod
from javsp.lib import re_escape
from javsp.config import Cfg
from javsp.datatype import Movie

logger = logging.getLogger(__name__)
failed_items = []


def _detect_ids(filepath: str):
    """提取路径中的 DVDID/CID，单个文件解析异常时记录并返回空，避免中断整批扫描"""
    try:
        return get_id(filepath), get_cid(filepath)
    except Exception as e:
        logger.error(f"识别番号出错: '{filepath}': {e}")
        return '', ''


def _common_char_prefix(names):
    """返回字符串列表的字符级公共前缀。

    仅用于同目录文件名的字符比较，等价替换已弃用的 ``os.path.commonprefix``；
    不做路径组件归一化（区别于 ``os.path.commonpath``）。
    """
    names = list(names)
    if not names:
        return ''
    shortest = min(names, key=len)
    for index, char in enumerate(shortest):
        if any(name[index] != char for name in names):
            return shortest[:index]
    return shortest


def _normalize_slice_files(files):
    """校验并返回按分片顺序排列的文件列表；不符合分片规则时返回 None"""
    if len(files) == 1:
        return list(files)
    dirs = set(os.path.dirname(i) for i in files)
    if len(dirs) > 1:
        return None
    basenames = [os.path.basename(i) for i in files]
    prefix = _common_char_prefix(basenames)
    try:
        pattern_expr = re_escape(prefix) + r'\s*([a-z\d])\s*'
        pattern = re.compile(pattern_expr, flags=re.I)
    except re.error:
        logger.debug(f"正则识别影片分片信息时出错: '{pattern_expr}'")
        return None
    remaining = [pattern.sub(r'\1', i).lower() for i in basenames]
    postfixes = [i[1:] for i in remaining]
    slices = [i[0] for i in remaining]
    if len(set(postfixes)) != 1 or len(slices) != len(set(slices)):
        logger.debug(f"无法识别分片信息: {prefix=}, {remaining=}")
        return None
    sorted_slices = sorted(slices)
    first, last = sorted_slices[0], sorted_slices[-1]
    if first not in ('0', '1', 'a') or ord(last) != (ord(first) + len(sorted_slices) - 1):
        logger.debug(f"无效的分片起始编号或分片编号不连续: {sorted_slices=}")
        return None
    return [files[slices.index(i)] for i in sorted_slices]


def _filter_only_ids(movies: List[Movie]) -> List[Movie]:
    ids = Cfg().scanner.only_ids
    if not ids:
        return movies
    wanted = {i.strip().upper() for i in ids if isinstance(i, str) and i.strip()}

    def _matches(m: Movie) -> bool:
        return any(str(v).strip().upper() in wanted for v in (m.dvdid, m.cid) if v)

    matched = [m for m in movies if _matches(m)]
    logger.info(f'按失败列表重试：共筛选出 {len(matched)} 部影片')
    return matched


def scan_movies_in_place(root: str) -> List[Movie]:
    """原地重刮模式：逐目录识别全部影片，不跳过同番号多版本或同目录多文件"""
    failed_items.clear()
    ignore_folder_name_pattern = re.compile('|'.join(Cfg().scanner.ignored_folder_name_pattern))
    movies: List[Movie] = []
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames.copy():
            if ignore_folder_name_pattern.match(name):
                dirnames.remove(name)
        grouped = {}
        for file in sorted(filenames):
            ext = os.path.splitext(file)[1].lower()
            if ext not in Cfg().scanner.filename_extensions:
                continue
            fullpath = os.path.join(dirpath, file)
            dvdid, cid = _detect_ids(fullpath)
            avid = cid if cid else dvdid
            if avid:
                grouped.setdefault(avid, []).append(fullpath)
            else:
                fail = Movie('无法识别番号')
                fail.files = [fullpath]
                failed_items.append(fail)
                logger.error(f"无法提取影片番号: '{fullpath}'")
        for avid, files in grouped.items():
            src = guess_av_type(avid)
            if src != 'cid':
                mov = Movie(avid)
            else:
                mov = Movie(cid=avid)
                mov.dvdid = _detect_ids(files[0])[0]
            mov.files = files
            mov.data_src = src
            logger.debug(f'影片数据源类型: {avid}: {src} ({os.path.relpath(dirpath, root)})')
            movies.append(mov)
    return movies


def scan_movies(root: str, events=None) -> List[Movie]:
    """获取文件夹内的所有影片的列表（自动探测同一文件夹内的分片）"""
    started = time.perf_counter()
    try:
        movies = _scan_movies(root)
    except BaseException as e:
        event_mod.emit_scan_finished(events, started, 'failed', error_type=type(e).__name__)
        raise
    if events is not None:
        for movie in movies:
            event_mod.ensure_movie_identity(movie)
        failed = get_failed_when_scan()
        for movie in failed:
            event_mod.ensure_movie_identity(movie)
        event_mod.emit_scan_finished(
            events, started, 'ok',
            movies_recognized=len(movies), files_failed=len(failed))
    return movies


def _scan_movies(root: str) -> List[Movie]:
    """获取文件夹内的所有影片的列表（自动探测同一文件夹内的分片）"""
    failed_items.clear()
    if not Cfg().summarizer.move_files:
        return _filter_only_ids(scan_movies_in_place(root))
    # 由于实现的限制: 
    # 1. 以数字编号最多支持10个分片，字母编号最多支持26个分片
    # 2. 允许分片间的编号有公共的前导符（如编号01, 02, 03），因为求prefix时前导符也会算进去

    # 扫描所有影片文件并获取它们的番号
    dic = {}    # avid: [abspath1, abspath2...]
    small_video_files = []
    ignore_folder_name_pattern = re.compile('|'.join(Cfg().scanner.ignored_folder_name_pattern))
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames.copy():
            if ignore_folder_name_pattern.match(name):
                dirnames.remove(name)
                continue
            # 移除有nfo的文件夹
            if Cfg().scanner.skip_nfo_dir:
                try:
                    entries = os.listdir(os.path.join(dirpath, name))
                except OSError as e:
                    logger.debug(f"无法读取文件夹内容: '{os.path.join(dirpath, name)}': {e}")
                    entries = []
                if any(file.lower().endswith(".nfo") for file in entries if isinstance(file, str)):
                    print(f"skip file {name}")
                    dirnames.remove(name)

        for file in filenames:
            ext = os.path.splitext(file)[1].lower()
            if ext in Cfg().scanner.filename_extensions:
                fullpath = os.path.join(dirpath, file)
                # 忽略小于指定大小的文件
                try:
                    filesize = os.path.getsize(fullpath)
                except OSError as e:
                    logger.debug(f"无法获取文件大小: '{fullpath}': {e}")
                    continue
                if filesize < Cfg().scanner.minimum_size:
                    small_video_files.append(fullpath)
                    continue
                dvdid, cid = _detect_ids(fullpath)
                # 如果文件名能匹配到cid，那么将cid视为有效id，因为此时dvdid多半是错的
                avid = cid if cid else dvdid
                if avid:
                    if avid in dic:
                        dic[avid].append(fullpath)
                    else:
                        dic[avid] = [fullpath]
                else:
                    fail = Movie('无法识别番号')
                    fail.files = [fullpath]
                    failed_items.append(fail)
                    logger.error(f"无法提取影片番号: '{fullpath}'")
    # 多分片影片容易有文件大小低于阈值的子片：先按(编号, 目录)收齐候选，再对整组校验分片结构
    has_avid = {}
    small_groups = {}
    skipped_small = []
    for fullpath in small_video_files:
        dvdid, cid = _detect_ids(fullpath)
        avid = cid if cid else dvdid
        if avid and avid in dic:
            small_groups.setdefault((avid, os.path.dirname(fullpath)), []).append(fullpath)
        else:
            skipped_small.append(fullpath)
    for (avid, dirname), candidates in small_groups.items():
        same_dir = [f for f in dic[avid] if os.path.dirname(f) == dirname]
        if same_dir and _normalize_slice_files(same_dir + candidates) is not None:
            dic[avid].extend(candidates)
            continue
        skipped_small.extend(candidates)
    for fullpath in skipped_small:
        name_dvdid, name_cid = _detect_ids(os.path.basename(fullpath))
        name_avid = name_cid if name_cid else name_dvdid
        if name_avid:
            has_avid[fullpath] = name_avid
    # 对于前面忽略的视频生成一个简单的提示
    skipped_files = sorted(skipped_small)
    skipped_cnt = len(skipped_files)
    if skipped_cnt > 0:
        if len(has_avid) > 0:
            logger.info(f"跳过了 {', '.join(sorted(set(has_avid.values())))} 等{skipped_cnt}个小于指定大小的视频文件")
        else:
            logger.info(f"跳过了{skipped_cnt}个小于指定大小的视频文件")
        logger.debug('跳过的视频文件如下:\n' + '\n'.join(skipped_files))
    # 检查是否有多部影片对应同一个番号
    non_slice_dup = {}  # avid: [abspath1, abspath2...]
    for avid, files in dic.copy().items():
        # 一一对应的直接略过
        if len(files) == 1:
            continue
        ordered = _normalize_slice_files(files)
        if ordered is None:
            non_slice_dup[avid] = files
            del dic[avid]
            continue
        dic[avid] = ordered

    # 汇总输出错误提示信息
    msg = ''
    for avid, files in non_slice_dup.items():
        msg += f'{avid}: \n'
        for f in files:
            msg += ('  ' + os.path.relpath(f, root) + '\n')
    if msg:
        logger.error("下列番号对应多部影片文件且不符合分片规则，已略过整理，请手动处理后重新运行脚本: \n" + msg)
    # 转换数据的组织格式
    movies: List[Movie] = []
    for avid, files in dic.items():
        src = guess_av_type(avid)
        if src != 'cid':
            mov = Movie(avid)
        else:
            mov = Movie(cid=avid)
            # 即使初步识别为cid，也存储dvdid以供误识别时退回到dvdid模式进行抓取
            mov.dvdid = _detect_ids(files[0])[0]
        mov.files = files
        mov.data_src = src
        logger.debug(f'影片数据源类型: {avid}: {src}')
        movies.append(mov)
    return _filter_only_ids(movies)


def get_failed_when_scan():
    """获取扫描影片过程中无法自动识别番号的条目"""
    return failed_items


_PARDIR_REPLACE = re.compile(r'\.{2,}')
def replace_illegal_chars(name):
    """将不能用于文件名的字符替换为形近的字符"""
    # 非法字符列表 https://stackoverflow.com/a/31976060/6415337
    if platform == 'win32': 
        # http://www.unicode.org/Public/security/latest/confusables.txt
        charmap = {'<': '❮',
                   '>': '❯',
                   ':': '：',
                   '"': '″',
                   '/': '／',
                   '\\': '＼',
                   '|': '｜',
                   '?': '？',
                   '*': '꘎'}
        for c, rep in charmap.items():
            name = name.replace(c, rep)
    elif platform == "darwin":  # MAC OS X
        name = name.replace(':', '：')
    else:   # 其余都当做Linux处理
        name = name.replace('/', '／')
    # 处理连续多个英文句点.
    if os.pardir in name:
        name = _PARDIR_REPLACE.sub('…', name)
    return name


def is_remote_drive(path: str):
    """判断一个路径是否为远程映射到本地"""
    #TODO: 当前仅支持Windows平台
    if platform != 'win32':
        return False
    DRIVE_REMOTE = 0x4
    drive = os.path.splitdrive(os.path.abspath(path))[0] + os.sep
    result = ctypes.windll.kernel32.GetDriveTypeW(drive)
    return result == DRIVE_REMOTE


def get_remaining_path_len(path):
    """计算当前系统支持的最大路径长度与给定路径长度的差值"""
    #TODO: 支持不同的操作系统
    fullpath = os.path.abspath(path)
    # Windows: If the length exceeds ~256 characters, you will be able to see the path/files via Windows/File Explorer, but may not be able to delete/move/rename these paths/files
    length = len(fullpath.encode('utf-8')) if Cfg().summarizer.path.length_by_byte else len(fullpath)
    remaining = Cfg().summarizer.path.length_maximum - length
    return remaining


def get_fmt_size(file_or_size) -> str:
    """获取格式化后的文件大小

    Args:
        file_or_size (str or int): 文件路径或者文件大小

    Returns:
        str: e.g. 20.21 MiB
    """
    if isinstance(file_or_size, (int, float)):
        size = file_or_size
    else:
        size = os.path.getsize(file_or_size)
    for unit in ['','Ki','Mi','Gi','Ti']:
        # 1023.995: to avoid rounding bug when format str, e.g. 1048571 -> 1024.0 KiB
        if abs(size) < 1023.995:
            return f"{size:3.2f} {unit}B"
        size /= 1024.0


_sub_files = {}
SUB_EXTENSIONS = ('.srt', '.ass')
def find_subtitle_in_dir(folder: str, dvdid: str):
    """在folder内寻找是否有匹配dvdid的字幕"""
    folder_data = _sub_files.get(folder)
    if folder_data is None:
        # 此文件夹从未检查过时
        folder_data = {}
        for dirpath, dirnames, filenames in os.walk(folder):
            for file in filenames:
                basename, ext = os.path.splitext(file)
                if ext in SUB_EXTENSIONS:
                    match_id = get_id(basename)
                    if match_id:
                        folder_data[match_id.upper()] = os.path.join(dirpath, file)
        _sub_files[folder] = folder_data
    sub_file = folder_data.get(dvdid.upper())
    return sub_file


if __name__ == "__main__":
    p = "C:/Windows\\System32//PerceptionSimulation\\..\\Assets\\/ClosedHand.png"
    print(get_remaining_path_len(p))
