import os
import re
import sys
import copy
import json
import time
import shutil
import logging
import tempfile
import contextvars
from urllib.parse import urlsplit
from PIL import Image
from lxml import etree
from pydantic import ValidationError
from pydantic_extra_types.pendulum_dt import Duration
import requests
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List

sys.stdout.reconfigure(encoding='utf-8')

import colorama
import pretty_errors
from colorama import Fore, Style
from tqdm import tqdm


pretty_errors.configure(display_link=True)


from javshelf import __version__
from javsp.print import TqdmOut
from javsp.cropper import Cropper, get_cropper, report_crop_outcome


logger = logging.getLogger('main')

_CRAWLER_STATS_LOCK = threading.Lock()
_CRAWLER_STATS = {}
_CRAWLER_CONSECUTIVE_FAILURES = {}
_CRAWLER_DISABLED = {}
_TARGET_CLAIMS = set()
_TARGET_CLAIMS_LOCK = threading.Lock()
_CRAWLER_FAILURE_THRESHOLD = 3
_CRAWLER_COOLDOWN_SECONDS = 120
_CRAWLER_OUTCOME_LABELS = {
    'success': '成功',
    'not_found': '未找到',
    'network_error': '网络失败',
    'blocked': '受限/风控',
    'error': '异常',
    'duplicate': '重复',
    'skipped': '已跳过',
}


def reset_crawler_stats():
    with _CRAWLER_STATS_LOCK:
        _CRAWLER_STATS.clear()
        _CRAWLER_CONSECUTIVE_FAILURES.clear()
        _CRAWLER_DISABLED.clear()


def _crawler_record(site, outcome):
    with _CRAWLER_STATS_LOCK:
        stats = _CRAWLER_STATS.setdefault(site, {})
        stats[outcome] = stats.get(outcome, 0) + 1


def _crawler_success(site, outcome='success'):
    with _CRAWLER_STATS_LOCK:
        stats = _CRAWLER_STATS.setdefault(site, {})
        stats[outcome] = stats.get(outcome, 0) + 1
        _CRAWLER_CONSECUTIVE_FAILURES[site] = 0


def _crawler_failure(site, outcome):
    disabled_now = False
    with _CRAWLER_STATS_LOCK:
        stats = _CRAWLER_STATS.setdefault(site, {})
        stats[outcome] = stats.get(outcome, 0) + 1
        count = _CRAWLER_CONSECUTIVE_FAILURES.get(site, 0) + 1
        _CRAWLER_CONSECUTIVE_FAILURES[site] = count
        if count >= _CRAWLER_FAILURE_THRESHOLD and site not in _CRAWLER_DISABLED:
            _CRAWLER_DISABLED[site] = {'until': time.time() + _CRAWLER_COOLDOWN_SECONDS, 'outcome': outcome}
            disabled_now = True
    if disabled_now:
        label = _CRAWLER_OUTCOME_LABELS.get(outcome, outcome)
        logger.warning(f'{site}: 连续 {_CRAWLER_FAILURE_THRESHOLD} 次{label}，暂停 {_CRAWLER_COOLDOWN_SECONDS} 秒后重试该站点')


def _crawler_is_disabled(site):
    expired = False
    with _CRAWLER_STATS_LOCK:
        entry = _CRAWLER_DISABLED.get(site)
        if not entry:
            return False
        if time.time() < entry['until']:
            return True
        del _CRAWLER_DISABLED[site]
        _CRAWLER_CONSECUTIVE_FAILURES[site] = 0
        expired = True
    if expired:
        logger.info(f'{site}: 熔断冷却结束，恢复尝试')
    return False


def log_crawler_stats():
    with _CRAWLER_STATS_LOCK:
        stats = {site: dict(counts) for site, counts in _CRAWLER_STATS.items()}
        disabled = dict(_CRAWLER_DISABLED)
    if not stats:
        return
    order = ('success', 'not_found', 'network_error', 'blocked', 'error', 'duplicate', 'skipped')
    parts = []
    for site in sorted(stats):
        counts = stats[site]
        detail = '/'.join(f'{_CRAWLER_OUTCOME_LABELS.get(k, k)}{counts[k]}' for k in order if counts.get(k))
        parts.append(f'{site}（{detail}）')
    logger.info('站点统计: ' + '；'.join(parts))
    if disabled:
        skipped = '、'.join(
            f"{site}（{_CRAWLER_OUTCOME_LABELS.get(info.get('outcome'), info.get('outcome'))}）"
            for site, info in sorted(disabled.items()))
        logger.info('本轮熔断冷却中的站点: ' + skipped)


def setup_logging():
    """配置日志：控制台输出INFO以上，JavShelf.log记录DEBUG以上"""
    root_logger = logging.getLogger()
    if any(isinstance(h, logging.FileHandler) for h in root_logger.handlers):
        return
    root_logger.setLevel(logging.DEBUG)
    console_handler = logging.StreamHandler(stream=TqdmOut)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter('%(message)s'))
    root_logger.addHandler(console_handler)
    try:
        file_handler = logging.FileHandler('JavShelf.log', mode='a', encoding='utf-8')
    except OSError:
        logger.warning('无法创建日志文件 JavShelf.log，仅输出到控制台')
        return
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(
        '%(asctime)s %(name)s %(levelname)s: %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    root_logger.addHandler(file_handler)


from javsp.lib import resource_path
from javsp.core import events as event_mod
from javsp.storage import db as storage_db
from javsp.storage import cache as storage_cache
from javsp.storage import jobs as jobs_mod
from javsp.library.fileid import fingerprint_file, path_key, normalize_path
from javsp.crawler import strategy as crawl_strategy
from javsp.core import matcher as matcher_mod
from javsp.core import transaction as transaction_mod
from javsp.core import scheduler as scheduler_mod
from javsp.core.transaction import current_task, current_task_root
from javsp.nfo import write_nfo, write_movie_json, _atomic_write_text
from javsp.file import *
from javsp.func import *
from javsp.image import *
from javsp.datatype import Movie, MovieInfo, rollback_moved_files
from javsp.web.base import download
from javsp.web.exceptions import *
from javsp.web.translate import translate_movie_info

from javsp.config import Cfg, CrawlerID, UseJavDBCover, get_cli_args
from javsp.prompt import prompt

actressAliasMap = {}

def resolve_alias(name):
    """将别名解析为固定的名字"""
    for fixedName, aliases in actressAliasMap.items():
        if name in aliases:
            return fixedName
    return name  # 如果找不到别名对应的固定名字，则返回原名


def import_crawlers():
    """按配置文件的抓取器顺序导入配置中指定的抓取器模块"""
    unknown_mods = []
    for _, mods in Cfg().crawler.selection.items():
        for name in mods:
            try:
                __import__('javsp.web.' + name)
            except ModuleNotFoundError:
                unknown_mods.append(name)
    if unknown_mods:
        logger.warning('配置的抓取器无效: ' + ', '.join(map(str, unknown_mods)))


# 爬虫是IO密集型任务，可以通过多线程提升效率
def parallel_crawler(movie: Movie, tqdm_bar=None, events=None, cache=None,
                     strategy_metrics=None, only_sites=None):
    """使用多线程抓取不同网站的数据（支持 full/balanced/fast 策略与共享截止时间）

    only_sites 仅用于封面不可用时对剩余站点的补充抓取：按给定站点一次性并发执行。
    """
    if events is None:
        events = getattr(movie, '_event_log', None)
    cache_store = cache if cache is not None else storage_cache.current_cache()
    metrics = strategy_metrics if strategy_metrics is not None else crawl_strategy.global_metrics()
    try:
        scheduler_mod.configure_from_config(Cfg())
    except Exception:
        pass
    active = threading.Event()
    active.set()

    def _emit_site(active_event, event_name, site_name, status, attempt, started_at,
                   error_type=None, cache_hit=None):
        if events is None or active_event is None or not active_event.is_set():
            return
        elapsed = None if started_at is None else (time.perf_counter() - started_at) * 1000.0
        event_mod.emit_site(events, movie, site_name, event_name, status, attempt, elapsed, error_type,
                            cache=cache_hit)

    def _new_attempt_info(template: MovieInfo) -> MovieInfo:
        """按原始编号构建独立对象，避免失败尝试的残留字段影响重试"""
        if template.cid and template.dvdid:
            attempt = MovieInfo(template.dvdid)
            attempt.cid = template.cid
        elif template.cid:
            attempt = MovieInfo(cid=template.cid)
        else:
            attempt = MovieInfo(template.dvdid)
        return attempt

    def _record_metrics(site_name, outcome, started_at, info_obj=None):
        if metrics is None:
            return
        try:
            elapsed_ms = None
            if started_at is not None:
                elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            fields = None
            if outcome == 'success' and info_obj is not None:
                fields = {
                    key for key, value in vars(info_obj).items()
                    if key != 'success' and value not in (None, '', [], {})
                }
            metrics.record(site_name, outcome, elapsed_ms=elapsed_ms, fields=fields)
        except Exception:
            pass

    def wrapper(parser, info: MovieInfo, retry, site=None, cache_key=None, wave_active=None,
                attempt_token=None):
        """对抓取器函数进行包装，便于更新提示信息和自动重试"""
        crawler_name = threading.current_thread().name
        site_name = site or crawler_name
        active_event = wave_active if wave_active is not None else active

        def emit(event_name, status, attempt, started_at, error_type=None, cache_hit=None):
            _emit_site(active_event, event_name, site_name, status, attempt, started_at,
                       error_type, cache_hit)

        use_cache = cache_store is not None and bool(cache_key)
        if use_cache:
            cached = cache_store.site_get(cache_key)
            if cached:
                if metrics is not None:
                    metrics.record_cache(site_name, True)
                kind = cached.get('kind')
                if kind == 'ok':
                    for key, value in (cached.get('fields') or {}).items():
                        setattr(info, key, copy.deepcopy(value))
                    setattr(info, 'success', True)
                    _crawler_success(site_name)
                    if isinstance(tqdm_bar, tqdm):
                        tqdm_bar.set_description(f'{crawler_name}: 缓存命中')
                    emit('site_finished', 'success', 1, time.perf_counter(), cache_hit='hit')
                    return
                if kind == 'not_found':
                    _crawler_success(site_name, 'not_found')
                    emit('site_finished', 'not_found', 1, time.perf_counter(), cache_hit='hit')
                    return
                if kind == 'error':
                    cached_status = cached.get('status') or 'network_error'
                    # 错误缓存的命中只记录结果，不重复累加站点连续失败次数；
                    # 熔断计数仅由实际发起的新请求更新。
                    _crawler_record(site_name, cached_status)
                    emit('site_finished', cached_status, 1, time.perf_counter(),
                         cached.get('error_type'), cache_hit='hit')
                    return
            if metrics is not None:
                metrics.record_cache(site_name, False)
        if _crawler_is_disabled(site_name):
            _crawler_record(site_name, 'skipped')
            emit('site_finished', 'skipped', 0, None)
            return
        cache_label = 'miss' if use_cache else None
        attempts = max(1, int(retry))
        site_started = time.perf_counter()

        def _cache_put(kind, *args, **kwargs):
            if not use_cache:
                return
            cache_store.site_put(cache_key, kind, *args, attempt=attempt_token, **kwargs)

        task_cancel = None
        try:
            active_task = current_task()
            task_cancel = active_task.cancel_token if active_task is not None else None
        except Exception:
            task_cancel = None
        for cnt in range(attempts):
            attempt_no = cnt + 1
            attempt_started = time.perf_counter()
            attempt_info = _new_attempt_info(info)
            try:
                with scheduler_mod.site_limiter().slot(site_name, cancel_token=task_cancel):
                    parser(attempt_info)
                conflict = matcher_mod.find_id_conflict(info, attempt_info)
                if conflict:
                    logger.warning(f'{crawler_name}: 返回编号与目标不一致，已拦截: {conflict}')
                    _crawler_record(site_name, 'error')
                    _record_metrics(site_name, 'error', site_started)
                    emit('site_finished', 'error', attempt_no, attempt_started, 'MovieIDMismatch')
                    break
                for key, value in vars(attempt_info).items():
                    setattr(info, key, value)
                movie_id = info.dvdid or info.cid
                logger.debug(f"{crawler_name}: 抓取成功: '{movie_id}': '{info.url}'")
                setattr(info, 'success', True)
                _crawler_success(site_name)
                _record_metrics(site_name, 'success', site_started, info)
                if isinstance(tqdm_bar, tqdm):
                    tqdm_bar.set_description(f'{crawler_name}: 抓取完成')
                if use_cache:
                    _cache_put('ok', storage_cache.site_fields_from_info(info))
                emit('site_finished', 'success', attempt_no, attempt_started, cache_hit=cache_label)
                break
            except MovieNotFoundError as e:
                logger.debug(e)
                _crawler_success(site_name, 'not_found')
                _record_metrics(site_name, 'not_found', site_started)
                if use_cache:
                    _cache_put('not_found')
                emit('site_finished', 'not_found', attempt_no, attempt_started,
                     type(e).__name__, cache_hit=cache_label)
                break
            except MovieDuplicateError as e:
                logger.exception(e)
                _crawler_success(site_name, 'duplicate')
                _record_metrics(site_name, 'duplicate', site_started)
                emit('site_finished', 'duplicate', attempt_no, attempt_started, type(e).__name__)
                break
            except (SiteBlocked, SitePermissionError, CredentialError) as e:
                logger.error(e)
                _crawler_failure(site_name, 'blocked')
                _record_metrics(site_name, 'blocked', site_started)
                if use_cache:
                    _cache_put('error', status='blocked', error_type=type(e).__name__)
                emit('site_finished', 'blocked', attempt_no, attempt_started,
                     type(e).__name__, cache_hit=cache_label)
                break
            except requests.exceptions.RequestException as e:
                logger.debug(f'{crawler_name}: 网络错误，正在重试 ({cnt+1}/{attempts}): \n{repr(e)}')
                if isinstance(tqdm_bar, tqdm):
                    tqdm_bar.set_description(f'{crawler_name}: 网络错误，正在重试')
                if cnt + 1 >= attempts:
                    _crawler_failure(site_name, 'network_error')
                    _record_metrics(site_name, 'network_error', site_started)
                    if use_cache:
                        _cache_put('error', status='network_error', error_type=type(e).__name__)
                    emit('site_finished', 'network_error', attempt_no, attempt_started,
                         type(e).__name__, cache_hit=cache_label)
                else:
                    emit('site_retry', 'retry', attempt_no, attempt_started, type(e).__name__)
            except transaction_mod.TaskCancelled as e:
                _crawler_record(site_name, 'skipped')
                emit('site_finished', 'cancelled', attempt_no, attempt_started, type(e).__name__)
                break
            except Exception as e:
                logger.exception(e)
                _crawler_record(site_name, 'error')
                _record_metrics(site_name, 'error', site_started)
                emit('site_finished', 'error', attempt_no, attempt_started, type(e).__name__)
                break

    def _cache_key_for(site_name, info_obj, mod_obj):
        if cache_store is None:
            return None
        try:
            if info_obj.dvdid:
                id_type, value = 'dvdid', info_obj.dvdid
            else:
                id_type, value = 'cid', info_obj.cid
            return storage_cache.make_site_cache_key(
                site_name, id_type, value,
                parser_version=storage_cache.site_parser_version(mod_obj),
                language=storage_cache.site_language(),
                account_scope=storage_cache.site_result_scope(site_name))
        except Exception:
            return None

    def _resolve_site(site_name):
        mod = f'javsp.web.{site_name}'
        mod_obj = sys.modules.get(mod)
        if mod_obj is None or not hasattr(mod_obj, 'parse_data'):
            logger.warning(f'抓取器模块无效或加载失败: {mod}')
            return None
        parser = getattr(mod_obj, 'parse_clean_data', None) or getattr(mod_obj, 'parse_data')
        return mod_obj, parser, mod

    def _worker_entry(parser, info_obj, retries, site_name, cache_key, wave_active,
                      attempt_token):
        try:
            wrapper(parser, info_obj, retries, site_name, cache_key, wave_active, attempt_token)
        finally:
            if cache_store is not None:
                cache_store.release_thread_connection()

    def _run_wave(entries, deadline):
        """并发运行一批站点，共享截止时间；返回(已完成站点, 已启动站点)"""
        wave_active = threading.Event()
        wave_active.set()
        threads = []
        for site_name, info_obj in entries:
            resolved = _resolve_site(site_name)
            if resolved is None:
                continue
            mod_obj, parser, mod = resolved
            cache_key = _cache_key_for(site_name, info_obj, mod_obj)
            attempt_token = None
            if cache_store is not None and cache_key:
                try:
                    attempt_token = cache_store.begin_site_attempt(cache_key)
                except Exception:
                    attempt_token = None
            # 抓取器带有 parse_data_raw 时已自行重试，重试次数设为 1
            retries = 1 if hasattr(mod_obj, 'parse_data_raw') else Cfg().network.retry
            worker_ctx = contextvars.copy_context()
            thread = threading.Thread(
                target=worker_ctx.run, name=mod,
                args=(_worker_entry, parser, info_obj, retries, site_name, cache_key,
                      wave_active, attempt_token),
                daemon=True)
            thread.start()
            threads.append((thread, site_name))
        for thread, _ in threads:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                thread.join(timeout=remaining)
        wave_active.clear()  # 超时后仍在运行的线程不再追加本轮事件
        completed = []
        started = []
        for thread, site_name in threads:
            started.append(site_name)
            if thread.is_alive():
                logger.debug(f'{site_name}: 抓取超时，忽略其未完成的结果')
            else:
                completed.append(site_name)
        return completed, started

    # 根据影片的数据源获取对应的抓取器
    crawler_mods: List[CrawlerID] = Cfg().crawler.selection[movie.data_src]
    site_names = []
    allowed_sites = None
    if only_sites is not None:
        allowed_sites = {str(s) for s in only_sites}
    for item in crawler_mods:
        name = getattr(item, 'value', str(item))
        if allowed_sites is not None and name not in allowed_sites:
            continue
        if name not in site_names:
            site_names.append(name)
    if allowed_sites is not None:
        for item in Cfg().crawler.selection.normal:
            name = getattr(item, 'value', str(item))
            if name in allowed_sites and name not in site_names:
                crawler_mods = list(crawler_mods) + [item]
                site_names.append(name)
    configured_strategy = crawl_strategy.normalize_strategy(
        getattr(Cfg().crawler, 'strategy', crawl_strategy.DEFAULT_STRATEGY))
    if only_sites is not None:
        configured_strategy = 'full'
    plan = crawl_strategy.build_plan(
        site_names, configured_strategy, metrics=metrics, id_type=movie.data_src)
    attempts = max(1, int(Cfg().network.retry))
    timeout = attempts * Cfg().network.timeout.total_seconds()
    deadline = time.monotonic() + timeout

    if plan.strategy == 'full':
        all_info = {}
        for item in crawler_mods:
            name = getattr(item, 'value', str(item))
            if name not in all_info:
                all_info[name] = MovieInfo(movie)
        # 番号为cid但同时也有有效的dvdid时，也尝试使用普通模式进行抓取
        if movie.data_src == 'cid' and movie.dvdid:
            crawler_mods = crawler_mods + Cfg().crawler.selection.normal
            for item in all_info.values():
                item.dvdid = None
            for item in Cfg().crawler.selection.normal:
                all_info[getattr(item, 'value', str(item))] = MovieInfo(movie.dvdid)
        completed, started = _run_wave(list(all_info.items()), deadline)
        completed_set = set(completed)
        started_set = set(started)
        for name in list(all_info):
            if name in started_set and name not in completed_set:
                all_info.pop(name, None)
        # 根据抓取结果更新影片类型判定（只统计成功完成、编号匹配且有有效标题的结果）
        if movie.data_src == 'cid' and movie.dvdid:
            cid_names = [getattr(i, 'value', str(i)) for i in Cfg().crawler.selection[movie.data_src]]
            normal_names = [getattr(i, 'value', str(i)) for i in Cfg().crawler.selection.normal]
            requested_cid = str(movie.cid or '').strip().lower()

            def _cid_result_ok(name):
                info_obj = all_info.get(name)
                if info_obj is None or not hasattr(info_obj, 'success'):
                    return False
                if not (getattr(info_obj, 'title', None) or '').strip():
                    return False
                found_cid = getattr(info_obj, 'cid', None)
                if found_cid and str(found_cid).strip().lower() != requested_cid:
                    return False
                return True

            cid_success = any(_cid_result_ok(name) for name in cid_names)
            if cid_success:
                movie.dvdid = None
                all_info = {k: v for k, v in all_info.items() if k in cid_names}
            else:
                logger.debug(f'自动更正影片数据源类型: {movie.dvdid} ({movie.cid}): normal')
                movie.data_src = 'normal'
                movie.cid = None
                all_info = {k: v for k, v in all_info.items() if k in normal_names}
    else:
        # 普通编号的 fast / balanced 分阶段抓取：所有阶段共享整片截止时间
        required_fields = [getattr(field, 'value', str(field))
                           for field in Cfg().crawler.required_keys]
        target_fields = list(required_fields)
        if plan.strategy == 'balanced':
            for field in crawl_strategy.BALANCED_OPTIONAL_FIELDS:
                if field not in target_fields:
                    target_fields.append(field)
        site_infos = {}
        completed_names = set()
        tried = set()

        def run_planned(names, supplement=False):
            entries = []
            for name in names:
                if name in tried:
                    continue
                tried.add(name)
                if supplement and metrics is not None:
                    metrics.record_supplement(name)
                info_obj = MovieInfo(movie)
                site_infos[name] = info_obj
                entries.append((name, info_obj))
            if not entries:
                return
            completed, _ = _run_wave(entries, deadline)
            completed_names.update(completed)

        def available_fields():
            fields = set()
            for name in plan.order:
                if name not in completed_names:
                    continue
                info_obj = site_infos.get(name)
                if info_obj is None or not hasattr(info_obj, 'success'):
                    continue
                for field in target_fields:
                    if field == 'cover' and name == 'javdb' and \
                            Cfg().crawler.use_javdb_cover == UseJavDBCover.no:
                        # 已配置禁用 javdb 封面：不能视为封面字段已满足
                        continue
                    if getattr(info_obj, field, None):
                        fields.add(field)
            return fields

        def remaining_sites():
            return [name for name in plan.order if name not in tried]

        run_planned(list(plan.primary))
        # 必要字段缺失：继续按缺失字段补抓，直到补齐、无候选或截止时间用尽
        while time.monotonic() < deadline:
            available = available_fields()
            missing_required = [field for field in required_fields if field not in available]
            if not missing_required:
                break
            remaining = remaining_sites()
            if not remaining:
                break
            picks = crawl_strategy.select_supplemental(
                remaining, missing_required, metrics=metrics, static_order=plan.order,
                fallback_all=True)
            if not picks:
                break
            run_planned(list(picks), supplement=True)
        # 均衡模式：再按缺少的简介、演员、封面、评分等字段补抓一次
        if plan.strategy == 'balanced' and time.monotonic() < deadline:
            available = available_fields()
            missing_optional = [field for field in target_fields if field not in available]
            remaining = remaining_sites()
            if missing_optional and remaining:
                picks = crawl_strategy.select_supplemental(
                    remaining, missing_optional, metrics=metrics, static_order=plan.order)
                if picks:
                    run_planned(list(picks), supplement=True)

        all_info = {}
        # 最终合并始终按配置优先级（selection 的顺序），调度排名不影响结果优先级
        for name in site_names:
            if name in completed_names and name in site_infos:
                all_info[name] = site_infos[name]

    # 删除抓取失败的站点对应的数据（先把各站点原始数据保存到movie上，供 movie.json 使用）
    raw_sources = {}
    for name, info_obj in all_info.items():
        data = {}
        for key, value in vars(info_obj).items():
            if key == 'success':
                continue
            if value is None or value == '' or value == [] or value == {}:
                continue
            data[key] = copy.deepcopy(value)
        raw_sources[name] = {'success': hasattr(info_obj, 'success'), **data}
    movie.crawler_sources = raw_sources
    all_info = {k: v for k, v in all_info.items() if hasattr(v, 'success')}
    for info in all_info.values():
        del info.success
    return all_info


def info_summary(movie: Movie, all_info: Dict[str, MovieInfo]):
    """汇总多个来源的在线数据生成最终数据"""
    final_info = MovieInfo(movie)
    ########## 部分字段配置了专门的选取逻辑，先处理这些字段 ##########
    # genre
    if 'javdb' in all_info and all_info['javdb'].genre:
        final_info.genre = list(all_info['javdb'].genre)
    # javdb的剧照图床通常比其它站点更稳定，优先使用
    if 'javdb' in all_info and all_info['javdb'].preview_pics:
        final_info.preview_pics = all_info['javdb'].preview_pics

    # 演员头像优先使用 jav321 的 DMM 图片（Jellyfin 可经代理直接下载，javbus 图片无 Referer 会 403）
    if 'jav321' in all_info and all_info['jav321'].actress_pics:
        final_info.actress_pics = dict(all_info['jav321'].actress_pics)
    ########## 移除所有抓取器数据中，标题尾部的女优名 ##########
    if Cfg().summarizer.title.remove_trailing_actor_name:
        for name, data in all_info.items():
            data.title = remove_trail_actor_in_title(data.title, data.actress)
    ########## 然后检查所有字段，如果某个字段还是默认值，则按照优先级选取数据 ##########
    # parser直接更新了all_info中的项目，而初始all_info是按照优先级生成的，已经符合配置的优先级顺序了
    # 按照优先级取出各个爬虫获取到的信息
    attrs = [i for i in dir(final_info) if not i.startswith('_')]
    covers, big_covers = [], []
    for name, data in all_info.items():
        absorbed = []
        # 遍历所有属性，如果某一属性当前值为空而爬取的数据中含有该属性，则采用爬虫的属性
        for attr in attrs:
            incoming = getattr(data, attr)
            current = getattr(final_info, attr)
            if attr == 'cover':
                if incoming and (incoming not in covers):
                    covers.append(incoming)
                    absorbed.append(attr)
            elif attr == 'big_cover':
                if incoming and (incoming not in big_covers):
                    big_covers.append(incoming)
                    absorbed.append(attr)
            elif attr == 'uncensored':
                if (current is None) and (incoming is not None):
                    setattr(final_info, attr, incoming)
                    absorbed.append(attr)
            elif attr == 'actress_pics':
                if incoming:
                    current_pics = dict(getattr(final_info, attr) or {})
                    added = False
                    for k, v in incoming.items():
                        if v and k not in current_pics:
                            current_pics[k] = v
                            added = True
                    if added:
                        setattr(final_info, attr, current_pics)
                        absorbed.append(attr)
            else:
                if (not current) and (incoming):
                    setattr(final_info, attr, incoming)
                    absorbed.append(attr)
        if absorbed:
            logger.debug(f"从'{name}'中获取了字段: " + ' '.join(absorbed))
    # 使用网站的番号作为番号
    if Cfg().crawler.respect_site_avid:
        id_weight = {}
        for name, data in all_info.items():
            if data.title:
                if movie.dvdid:
                    id_weight.setdefault(data.dvdid, []).append(name)
                else:
                    id_weight.setdefault(data.cid, []).append(name)
        # 根据权重选择最终番号
        if id_weight:
            id_weight = {k:v for k, v in sorted(id_weight.items(), key=lambda x:len(x[1]), reverse=True)}
            final_id = list(id_weight.keys())[0]
            if movie.dvdid:
                final_info.dvdid = final_id
            else:
                final_info.cid = final_id
    # javdb封面有水印，优先采用其他站点的封面
    javdb_cover = getattr(all_info.get('javdb'), 'cover', None)
    if javdb_cover is not None:
        match Cfg().crawler.use_javdb_cover:
            case UseJavDBCover.fallback:
                if javdb_cover in covers:
                    covers.remove(javdb_cover)
                covers.append(javdb_cover)
            case UseJavDBCover.no:
                if javdb_cover in covers:
                    covers.remove(javdb_cover)

    setattr(final_info, 'covers', covers)
    setattr(final_info, 'big_covers', big_covers)
    # 对cover和big_cover赋值，避免后续检查必须字段时出错
    if covers:
        final_info.cover = covers[0]
    if big_covers:
        final_info.big_cover = big_covers[0]
    ########## 部分字段放在最后进行检查 ##########
    # 特殊的 genre：标准分类优先，合并本地识别标记并去重，不影响来源快照
    if final_info.genre is None:
        final_info.genre = []
    else:
        final_info.genre = list(final_info.genre)
    if final_info.genre_norm is not None:
        final_info.genre_norm = list(final_info.genre_norm)
    local_genres = []
    if movie.hard_sub:
        local_genres.append('内嵌字幕')
    if movie.uncensored:
        local_genres.append('无码流出/破解')
    if local_genres:
        final_info.genre = list(dict.fromkeys(final_info.genre + local_genres))
        if final_info.genre_norm:
            final_info.genre_norm = list(dict.fromkeys(final_info.genre_norm + local_genres))

    # 女优别名固定
    if Cfg().crawler.normalize_actress_name and final_info.actress:
        final_info.actress = [resolve_alias(i) for i in final_info.actress]
        if final_info.actress_pics:
            final_info.actress_pics = {
                resolve_alias(key): value for key, value in final_info.actress_pics.items()
            }

    # 检查是否所有必需的字段都已经获得了值
    for attr in Cfg().crawler.required_keys:
        if not getattr(final_info, attr, None):
            logger.error(f"所有抓取器均未获取到字段: '{attr}'，抓取失败")
            return False
    # 必需字段均已获得了值：将最终的数据附加到movie
    movie.info = final_info
    try:
        movie.field_decisions = matcher_mod.build_field_decisions(
            movie, all_info, final_info, cfg=Cfg())
    except Exception:
        movie.field_decisions = []
    return True

def _in_place_target_dir(relative_pattern: str, root=None) -> str:
    """原地重刮模式：根据命名模板计算基于扫描根目录的规范目标文件夹"""
    cwd = os.path.abspath(root or os.getcwd())
    if os.path.isabs(relative_pattern):
        return os.path.normpath(relative_pattern)
    rel = os.path.normpath(relative_pattern).strip()
    parts = rel.split(os.sep)
    if len(parts) > 1 and os.path.basename(cwd) == parts[0]:
        return os.path.normpath(os.path.join(os.path.dirname(cwd), rel))
    if len(parts) > 1:
        return os.path.normpath(os.path.join(cwd, *parts[1:]))
    return os.path.normpath(os.path.join(cwd, rel))


def generate_names(movie: Movie, root=None):
    """按照模板生成相关文件的文件名"""

    def legalize_path(path: str):
        """
            Windows下文件名中不能包含换行 #467
            所以这里对文件路径进行合法化
        """
        return ''.join(c for c in path if c not in {'\n'})

    info = movie.info
    # 准备用来填充命名模板的字典
    d = info.get_info_dic()

    if info.actress and len(info.actress) > Cfg().summarizer.path.max_actress_count:
        logging.debug('女优人数过多，按配置保留了其中的前n个: ' + ','.join(info.actress))
        actress = info.actress[:Cfg().summarizer.path.max_actress_count] + ['…']
    else:
        actress = info.actress
    d['actress'] = ','.join(actress) if actress else Cfg().summarizer.default.actress

    # 保存label供后面判断裁剪图片的方式使用
    setattr(info, 'label', d['label'].upper())
    # 处理字段：替换不能作为文件名的字符，移除首尾的空字符
    for k, v in d.items():
        d[k] = replace_illegal_chars(v.strip())

    # 生成nfo文件中的影片标题
    nfo_title = Cfg().summarizer.nfo.title_pattern.format(**d)
    setattr(info, 'nfo_title', nfo_title)
    
    # 使用字典填充模板，生成相关文件的路径（多分片影片要考虑CD-x部分）
    if hasattr(info, 'title_break'):
        title_break = info.title_break
    else:
        title_break = split_by_punc(d['title'])
    if hasattr(info, 'ori_title_break'):
        ori_title_break = info.ori_title_break
    else:
        ori_title_break = split_by_punc(d['rawtitle'])
    copyd = d.copy()

    def legalize_info():
        for attr in ('save_dir', 'nfo_file', 'fanart_file', 'poster_file', 'target_dir'):
            value = getattr(movie, attr, None)
            if value is not None:
                setattr(movie, attr, legalize_path(value))
        if d['title'] != copyd['title']:
            logger.info(f"自动截短标题为:\n{copyd['title']}")
        if d['rawtitle'] != copyd['rawtitle']:
            logger.info(f"自动截短原始标题为:\n{copyd['rawtitle']}")
        return

    task_root = root if root is not None else current_task_root()

    def build_paths():
        if Cfg().summarizer.move_files:
            pattern_dir = Cfg().summarizer.path.output_folder_pattern.format(**copyd)
            if task_root and not os.path.isabs(pattern_dir):
                pattern_dir = os.path.join(task_root, pattern_dir)
            save_dir = os.path.normpath(pattern_dir).strip()
            basename = os.path.normpath(Cfg().summarizer.path.basename_pattern.format(**copyd)).strip()
            target_dir = None
        else:
            # 原地重刮：文件先写到原目录，生成规范目标目录后将整个影片文件夹改名/迁移过去
            save_dir = os.path.dirname(movie.files[0])
            filebasename = os.path.basename(movie.files[0])
            ext = os.path.splitext(filebasename)[1]
            basename = filebasename[:-len(ext)] if ext else filebasename
            target_dir = _in_place_target_dir(
                Cfg().summarizer.path.output_folder_pattern.format(**copyd), root=task_root)
        check_dir = save_dir if target_dir is None else target_dir
        remaining = get_remaining_path_len(os.path.abspath(os.path.join(check_dir, basename + longest_ext)))
        return save_dir, basename, target_dir, remaining

    copyd['num'] = copyd['num'] + movie.attr_str
    longest_ext = max((os.path.splitext(i)[1] for i in movie.files), key=len)
    matched = build_paths()
    if matched[3] <= 0:
        found = False
        for end in range(len(ori_title_break), 0, -1):
            copyd['rawtitle'] = replace_illegal_chars(''.join(ori_title_break[:end]).strip())
            for sub_end in range(len(title_break), 0, -1):
                copyd['title'] = replace_illegal_chars(''.join(title_break[:sub_end]).strip())
                matched = build_paths()
                if matched[3] > 0:
                    found = True
                    break
            if found:
                break
        # 以防万一，当整理路径非常深或者标题起始很长一段没有标点符号时，逐字硬性截短
        while not found and matched[3] <= 0 and (copyd['title'] or copyd['rawtitle']):
            if copyd['title']:
                copyd['title'] = copyd['title'][:-1].rstrip()
            else:
                copyd['rawtitle'] = copyd['rawtitle'][:-1].rstrip()
            matched = build_paths()
    save_dir, basename, target_dir, _ = matched
    movie.save_dir = save_dir
    movie.basename = basename
    movie.target_dir = target_dir
    movie.nfo_file = os.path.join(save_dir, Cfg().summarizer.nfo.basename_pattern.format(**copyd) + '.nfo')
    movie.fanart_file = os.path.join(save_dir, Cfg().summarizer.fanart.basename_pattern.format(**copyd) + '.jpg')
    movie.poster_file = os.path.join(save_dir, Cfg().summarizer.cover.basename_pattern.format(**copyd) + '.jpg')
    return legalize_info()

def reviewMovieID(all_movies, root):
    """人工检查每一部影片的番号"""
    count = len(all_movies)
    logger.info('进入手动模式检查番号: ')
    for i, movie in enumerate(all_movies, start=1):
        id = repr(movie)[7:-2]
        print(f'[{i}/{count}]\t{Fore.LIGHTMAGENTA_EX}{id}{Style.RESET_ALL}, 对应文件:')
        relpaths = [os.path.relpath(i, root) for i in movie.files]
        print('\n'.join(['  '+i for i in relpaths]))
        s = prompt("回车确认当前番号，或直接输入更正后的番号（如'ABC-123'或'cid:sqte00300'）", "更正后的番号")
        if not s:
            logger.info(f"已确认影片番号: {','.join(relpaths)}: {id}")
        else:
            s = s.strip()
            s_lc = s.lower()
            if s_lc.startswith(('cid:', 'cid=')):
                new_movie = Movie(cid=s_lc[4:])
                new_movie.data_src = 'cid'
                new_movie.files = movie.files
            elif s_lc.startswith('fc2'):
                new_movie = Movie(s)
                new_movie.data_src = 'fc2'
                new_movie.files = movie.files
            else:
                new_movie = Movie(s)
                new_movie.data_src = 'normal'
                new_movie.files = movie.files
            new_movie.item_id = getattr(movie, 'item_id', None)
            new_movie.part_ids = list(getattr(movie, 'part_ids', None) or [])
            all_movies[i-1] = new_movie
            new_id = repr(new_movie)[7:-2]
            logger.info(f"已更正影片番号: {','.join(relpaths)}: {id} -> {new_id}")
        print()


SUBTITLE_MARK_FILE = Image.open(os.path.abspath(resource_path('image/sub_mark.png')))
UNCENSORED_MARK_FILE = Image.open(os.path.abspath(resource_path('image/unc_mark.png')))

def process_poster(movie: Movie):
    def should_use_ai_crop_match(label):
        for r in Cfg().summarizer.cover.crop.on_id_pattern:
            if re.match(r, label):
                return True
        return False
    crop_engine = None
    if (movie.info.uncensored or
       movie.data_src == 'fc2' or
       should_use_ai_crop_match(movie.info.label.upper())):
        crop_engine = Cfg().summarizer.cover.crop.engine
    cropper = get_cropper(crop_engine)
    fanart_image = Image.open(movie.fanart_file)
    fanart_cropped, crop_report = cropper.crop_report(fanart_image)
    report_crop_outcome(crop_report, logger)

    if Cfg().summarizer.cover.add_label:
        if movie.hard_sub:
            fanart_cropped = add_label_to_poster(fanart_cropped, SUBTITLE_MARK_FILE, LabelPostion.BOTTOM_RIGHT)
        if movie.uncensored:
            fanart_cropped = add_label_to_poster(fanart_cropped, UNCENSORED_MARK_FILE, LabelPostion.BOTTOM_LEFT)
    # 部分站点的封面虽然URL后缀是.jpg，实际是带透明通道的PNG，直接保存JPEG会报错
    if fanart_cropped.mode != 'RGB':
        rgba = fanart_cropped.convert('RGBA')
        background = Image.new('RGB', rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[3])
        fanart_cropped = background
    fanart_cropped.save(movie.poster_file)


def normalize_in_place_folder(movie: Movie, root=None):
    """原地重刮后，将影片文件夹改名/迁移到规范目录结构（#整理完成/{女优}/[{num}] {title}）"""
    dst_dir = getattr(movie, 'target_dir', None)
    src_dir = movie.save_dir
    if not dst_dir or not src_dir:
        return
    src_dir = os.path.normpath(src_dir)
    dst_dir = os.path.normpath(dst_dir)
    if os.path.normcase(os.path.abspath(src_dir)) == os.path.normcase(os.path.abspath(dst_dir)):
        return
    root = os.path.abspath(root or current_task_root() or os.getcwd())
    if os.path.exists(dst_dir):
        raise FileExistsError(f'目标文件夹已存在，无法改名: {dst_dir}')
    os.makedirs(os.path.dirname(dst_dir), exist_ok=True)
    try:
        os.rename(src_dir, dst_dir)
    except OSError as e:
        logger.warning(f'重命名影片文件夹失败: {src_dir} -> {dst_dir}: {e}')
        raise OSError(f'重命名影片文件夹失败: {src_dir} -> {dst_dir}: {e}') from e
    logger.info(f"重命名文件夹: '{os.path.relpath(src_dir, root)}' -> '{os.path.relpath(dst_dir, root)}'")
    for attr in ('nfo_file', 'fanart_file', 'poster_file'):
        value = getattr(movie, attr)
        if value and value.startswith(src_dir + os.sep):
            setattr(movie, attr, dst_dir + value[len(src_dir):])
    movie.files = [dst_dir + f[len(src_dir):] if f.startswith(src_dir + os.sep) else f for f in movie.files]
    movie.save_dir = dst_dir
    # 原女优目录搬空后清理
    old_parent = os.path.dirname(src_dir)
    try:
        if os.path.abspath(old_parent) != root and os.path.commonpath([root, os.path.abspath(old_parent)]) == root:
            if not os.listdir(old_parent):
                os.rmdir(old_parent)
    except (OSError, ValueError):
        pass


def _read_movie_json_sidecar(dirpath: str):
    """读取并校验 movie.json，异常或根对象不是字典时记录警告并返回 None"""
    path = os.path.join(dirpath, 'movie.json')
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        logger.warning(f'读取 movie.json 失败: {dirpath}: {e}')
        return None
    if not isinstance(data, dict):
        logger.warning(f'movie.json 格式无效（根对象不是字典），已跳过: {dirpath}')
        return None
    return data


def _actor_thumb_map_from_json(data):
    """根据 movie.json 构建 演员名 -> DMM 头像链接 的映射"""
    if not isinstance(data, dict):
        return {}
    src = data.get('sources')
    if not isinstance(src, dict):
        src = {}
    jav321 = src.get('jav321')
    dmm = {}
    if isinstance(jav321, dict) and isinstance(jav321.get('actress_pics'), dict):
        dmm = dict(jav321['actress_pics'])
    actress_pics = data.get('actress_pics')
    if not isinstance(actress_pics, dict):
        actress_pics = {}
    for name, url in actress_pics.items():
        if isinstance(url, str) and 'pics.dmm.co.jp' in url and name not in dmm:
            dmm[name] = url
    if not dmm:
        return {}
    url_to_name = {}
    for site_data in src.values():
        if not isinstance(site_data, dict):
            continue
        pics = site_data.get('actress_pics')
        if isinstance(pics, dict):
            for name, url in pics.items():
                if isinstance(url, str) and url:
                    url_to_name.setdefault(url, name)
    result = dict(dmm)
    # 通过最终 actress_pics 里的中文名 -> 旧头像 URL -> 原始日文名 -> DMM 链接
    for cn_name, url in actress_pics.items():
        if cn_name in result:
            continue
        jp_name = url_to_name.get(url)
        if jp_name and jp_name in dmm:
            result[cn_name] = dmm[jp_name]
    return result


def _update_actor_thumbs_in_nfo(nfo_file, thumb_map):
    tree = etree.parse(nfo_file)
    root = tree.getroot()
    changed = False
    for actor in root.findall('actor'):
        name_el = actor.find('name')
        if name_el is None or not (name_el.text or '').strip():
            continue
        dmm = thumb_map.get(name_el.text.strip())
        if not dmm:
            continue
        thumb_el = actor.find('thumb')
        if thumb_el is None:
            thumb_el = etree.SubElement(actor, 'thumb')
            thumb_el.text = dmm
            changed = True
        elif (thumb_el.text or '').strip() != dmm:
            thumb_el.text = dmm
            changed = True
    if not changed:
        return False
    out = etree.tostring(root, encoding='unicode', pretty_print=True,
                         doctype='<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>')
    etree.fromstring(out.encode('utf-8'))  # 校验生成的 XML 可以正常解析
    _atomic_write_text(nfo_file, out)
    return True


def update_actor_thumbs(root: str):
    """仅更新已有 NFO 里的演员头像链接为 DMM 链接（读取 movie.json，不重新刮削）"""
    only_ids = {i.strip().upper() for i in Cfg().scanner.only_ids if isinstance(i, str) and i.strip()}
    tasks = []
    skipped = 0
    for dirpath, dirnames, filenames in os.walk(root):
        if 'movie.json' not in filenames or 'movie.nfo' not in filenames:
            continue
        data = _read_movie_json_sidecar(dirpath)
        if data is None:
            continue
        try:
            thumb_map = _actor_thumb_map_from_json(data)
            if not thumb_map:
                skipped += 1
                continue
            matched = re.match(r'^\[([^\]]+)\]', os.path.basename(dirpath))
            folder_id = matched.group(1) if matched else None
            id_candidates = {str(data[k]).upper() for k in ('dvdid', 'cid') if data.get(k)}
            if folder_id:
                id_candidates.add(folder_id.upper())
            if only_ids and not (id_candidates & only_ids):
                continue
            movie_id = data.get('dvdid') or data.get('cid') or folder_id or os.path.basename(dirpath)
            tasks.append((movie_id, dirpath, os.path.join(dirpath, 'movie.nfo'), thumb_map))
        except Exception as e:
            logger.warning(f'解析 movie.json 失败，已跳过: {dirpath}: {e}')
            continue
    if skipped:
        logger.info(f'有 {skipped} 部影片没有可用的 DMM 演员头像链接，已跳过')
    logger.info(f'更新演员头像链接：共 {len(tasks)} 部影片')
    success = 0
    failed = 0
    for movie_id, folder, nfo_file, thumb_map in tasks:
        try:
            if _update_actor_thumbs_in_nfo(nfo_file, thumb_map):
                logger.info(f'整理完成 [{movie_id}]，相关文件已保存到: {folder}\n')
            else:
                logger.info(f'整理完成 [{movie_id}]，头像链接已是最新: {folder}\n')
            success += 1
        except Exception as e:
            failed += 1
            logger.error(f'整理失败 [{movie_id}]: {e}')
    logger.info(f'整理结束: 成功 {success} 部, 失败 {failed} 部')
    return success, failed


def fill_missing_fanarts(root: str):
    """只补缺失剧照：扫描已有 movie.json 的影片文件夹，只为缺少 extrafanart 的影片下载剧照"""
    interval = Cfg().summarizer.extra_fanarts.scrap_interval.total_seconds()
    only_ids = {i.strip().upper() for i in Cfg().scanner.only_ids if isinstance(i, str) and i.strip()}
    tasks = []
    skipped_no_urls = 0
    for dirpath, dirnames, filenames in os.walk(root):
        if 'movie.json' not in filenames:
            continue
        data = _read_movie_json_sidecar(dirpath)
        if data is None:
            continue
        try:
            # 先按 only_ids 过滤，未选中的影片目录不做任何删除/下载操作
            matched = re.match(r'^\[([^\]]+)\]', os.path.basename(dirpath))
            folder_id = matched.group(1) if matched else None
            id_candidates = {str(data[k]).upper() for k in ('dvdid', 'cid') if data.get(k)}
            if folder_id:
                id_candidates.add(folder_id.upper())
            if only_ids and not (id_candidates & only_ids):
                continue
            fanart_dir = os.path.join(dirpath, 'extrafanart')
            if os.path.isdir(fanart_dir):
                # 扫描阶段只读取，不自动删除无法读取或自定义的图片
                has_valid = False
                for f in os.listdir(fanart_dir):
                    fp = os.path.join(fanart_dir, f)
                    if not os.path.isfile(fp) or not f.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
                        continue
                    if valid_pic(fp):
                        has_valid = True
                        break
                if has_valid:
                    continue
            pics = data.get('preview_pics') or []
            if not isinstance(pics, list):
                logger.warning(f'movie.json 中 preview_pics 字段格式无效，已跳过: {dirpath}')
                skipped_no_urls += 1
                continue
            pics = [p for p in pics if isinstance(p, str) and p.strip()]
            if not pics:
                skipped_no_urls += 1
                continue
            movie_id = data.get('dvdid') or data.get('cid') or folder_id or os.path.basename(dirpath)
            tasks.append((movie_id, dirpath, pics))
        except Exception as e:
            logger.warning(f'解析 movie.json 失败，已跳过: {dirpath}: {e}')
            continue
    if skipped_no_urls:
        logger.warning(f'有 {skipped_no_urls} 部影片没有可用的剧照链接，已跳过')
    logger.info(f'补缺失剧照：共 {len(tasks)} 部缺少剧照的影片')
    if not tasks:
        logger.info('整理结束: 成功 0 部, 失败 0 部')
        return 0, 0

    def fill_one(task):
        movie_id, folder, pics = task
        target_dir = os.path.join(folder, 'extrafanart')
        os.makedirs(target_dir, exist_ok=True)
        ok_any = False
        for i, pic_url in enumerate(pics):
            ext = os.path.splitext(pic_url.split('?')[0])[1] or '.jpg'
            dest = os.path.join(target_dir, f'{i}{ext}')
            tmp_dest = dest + '.part'
            try:
                download(pic_url, tmp_dest)
                if valid_pic(tmp_dest):
                    os.replace(tmp_dest, dest)
                    ok_any = True
                else:
                    logger.warning(f'下载剧照{i}: {pic_url}失败（图片无效）')
                    try:
                        os.remove(tmp_dest)
                    except OSError:
                        pass
            except Exception as e:
                logger.warning(f'下载剧照{i}: {pic_url}失败: {e}')
                try:
                    os.remove(tmp_dest)
                except OSError:
                    pass
            if interval > 0:
                time.sleep(interval)
        if not ok_any:
            try:
                if not os.listdir(target_dir):
                    os.rmdir(target_dir)
            except OSError:
                pass
            raise Exception('所有剧照下载均失败')

    workers = max(1, min(int(Cfg().other.workers), len(tasks)))
    success = 0
    failed = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_task = {executor.submit(fill_one, t): t for t in tasks}
        for future in as_completed(future_to_task):
            movie_id, folder, _ = future_to_task[future]
            try:
                future.result()
                success += 1
                logger.info(f'整理完成 [{movie_id}]，相关文件已保存到: {folder}\n')
            except Exception as e:
                failed += 1
                logger.error(f'整理失败 [{movie_id}]: {e}')
    logger.info(f'整理结束: 成功 {success} 部, 失败 {failed} 部')
    return success, failed


def _claim_target_dirs(*paths):
    """为本次任务占用目标目录，避免并发任务同时通过冲突检查并写入同一目录"""
    keys = []
    try:
        for path in paths:
            if not path:
                continue
            key = os.path.normcase(os.path.abspath(path))
            if key in keys:
                continue
            with _TARGET_CLAIMS_LOCK:
                if key in _TARGET_CLAIMS:
                    raise FileExistsError(f'目标文件夹已被本次其他任务占用: {path}')
                _TARGET_CLAIMS.add(key)
            keys.append(key)
    except Exception:
        with _TARGET_CLAIMS_LOCK:
            for key in keys:
                _TARGET_CLAIMS.discard(key)
        raise
    return keys


def _release_target_dirs(keys):
    with _TARGET_CLAIMS_LOCK:
        for key in keys:
            _TARGET_CLAIMS.discard(key)


def _in_place_folder_conflict(movie: Movie, root=None):
    """原地重刮时检查影片所在目录能否整体迁移：混放多部影片、含子目录视频或位于扫描根目录时返回冲突原因"""
    if not movie.files:
        return '影片没有关联文件'
    src_dir = os.path.abspath(os.path.dirname(movie.files[0]))
    root = os.path.abspath(root or current_task_root() or os.getcwd())
    if os.path.normcase(src_dir) == os.path.normcase(root):
        return '影片直接位于扫描根目录，禁止整目录迁移'
    my_files = {os.path.normcase(os.path.abspath(f)) for f in movie.files}
    video_exts = {e.lower() for e in Cfg().scanner.filename_extensions}
    try:
        entries = os.listdir(src_dir)
    except OSError as e:
        return f'无法读取影片目录: {e}'
    for name in entries:
        full = os.path.join(src_dir, name)
        if os.path.isfile(full):
            if os.path.splitext(name)[1].lower() in video_exts and os.path.normcase(os.path.abspath(full)) not in my_files:
                return f'目录内存在其他影片文件: {name}'
        elif os.path.isdir(full):
            for _, _, filenames in os.walk(full):
                if any(os.path.splitext(f)[1].lower() in video_exts for f in filenames):
                    return f'目录内子文件夹包含影片文件: {name}'
    return None


def _download_pic_safely(url, dest_path):
    """下载图片到临时文件，确认有效后再替换目标，失败时保留原图片"""
    directory = os.path.dirname(os.path.abspath(dest_path)) or '.'
    os.makedirs(directory, exist_ok=True)
    ext = os.path.splitext(dest_path)[1] or '.jpg'
    fd, tmp_path = tempfile.mkstemp(prefix='.javsp_pic_', suffix=ext, dir=directory)
    os.close(fd)
    cache_store = storage_cache.current_cache()
    cache_key = None
    try:
        if cache_store is not None:
            try:
                cache_key = storage_cache.make_image_cache_key(url, variant='original')
                cached = cache_store.image_get(cache_key)
            except Exception:
                cached = None
            if cached is not None:
                try:
                    shutil.copyfile(cached, tmp_path)
                    if valid_pic(tmp_path):
                        os.replace(tmp_path, dest_path)
                        size = os.path.getsize(dest_path)
                        return {'total': size, 'elapsed': 0.0, 'rate': 0.0}
                    cache_store.refresh_image(cache_key)
                except OSError:
                    pass
        info = download(url, tmp_path)
        if not valid_pic(tmp_path):
            return None
        if cache_store is not None and cache_key:
            try:
                cache_store.image_put(cache_key, tmp_path, ext=os.path.splitext(url.split('?')[0])[1] or ext)
            except Exception:
                pass
        os.replace(tmp_path, dest_path)
        return info
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def _ensure_dirs(path):
    """创建目录并返回本次新建的目录列表（从外到内），用于失败时清理空目录"""
    abs_path = os.path.abspath(path)
    missing = []
    cur = abs_path
    while cur and not os.path.exists(cur):
        missing.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    created = []
    for d in reversed(missing):
        try:
            os.makedirs(d, exist_ok=True)
        except FileExistsError:
            continue
        created.append(d)
    return created


def _remove_empty_dirs(created):
    for d in reversed(created or []):
        try:
            os.rmdir(d)
        except OSError:
            pass


def _cleanup_empty_source_dir(movie: Movie, root=None):
    """全部产物提交成功后再清理已搬空的源目录"""
    if not movie.files:
        return
    src_dir = os.path.dirname(movie.files[0])
    root = os.path.abspath(root or current_task_root() or os.getcwd())
    if not src_dir or os.path.abspath(src_dir) == root:
        return
    try:
        if os.path.isdir(src_dir) and not os.listdir(src_dir):
            os.rmdir(src_dir)
    except OSError:
        pass


def _file_identity(path):
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino, st.st_ctime_ns)
    except OSError:
        return None


def _remove_own_file(path, identity):
    """仅当目标仍是本任务创建的文件（身份一致）时才删除"""
    if identity is None:
        return False
    try:
        st = os.stat(path)
    except OSError:
        return False
    if (st.st_dev, st.st_ino, st.st_ctime_ns) != identity:
        return False
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def _remove_published_files(entries):
    """按发布时记录的身份清理产物，已被外部替换的文件保留现场并返回路径"""
    kept = []
    for entry in reversed(entries or []):
        if isinstance(entry, tuple):
            dst, identity = entry
            if _remove_own_file(dst, identity):
                continue
            if os.path.exists(dst):
                kept.append(dst)
        else:
            try:
                os.remove(entry)
            except OSError:
                pass
    return kept


def _publish_file_no_overwrite(src, dst):
    """把完成后的临时文件发布到目标路径；目标已存在时原子失败，绝不覆盖"""
    if os.path.exists(dst):
        raise FileExistsError(f'目标文件已存在，拒绝覆盖: {dst}')
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError:
        # 某些文件系统不支持硬链接：Windows 下 os.rename 目标已存在会失败
        if os.name == 'nt':
            os.rename(src, dst)
            return
    else:
        # 目标已创建；暂存文件清理失败只告警，避免目标残留却未登记为已发布
        try:
            os.remove(src)
        except OSError as e:
            logger.warning(f'清理暂存文件失败（目标已发布，稍后清理）: {src}: {e}')
        return
    # POSIX 兜底：独占创建目标后写入内容
    fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with os.fdopen(fd, 'wb') as out_fp:
            with open(src, 'rb') as in_fp:
                shutil.copyfileobj(in_fp, out_fp)
    except BaseException:
        try:
            os.remove(dst)
        except OSError:
            pass
        raise
    try:
        os.remove(src)
    except OSError as e:
        logger.warning(f'清理暂存文件失败（目标已发布，稍后清理）: {src}: {e}')


def _commit_stage(stage_dir, final_dir, on_published=None):
    """把临时目录里的产物提交到最终目录，返回[(已提交目标路径, 文件身份)]用于失败回滚"""
    moved = []
    created_dirs = []

    def _raise_walk_error(err):
        raise err

    try:
        entries = []
        for dirpath, dirnames, filenames in os.walk(stage_dir, onerror=_raise_walk_error):
            rel_dir = os.path.relpath(dirpath, stage_dir)
            target_dir = final_dir if rel_dir == '.' else os.path.join(final_dir, rel_dir)
            for name in filenames:
                entries.append((os.path.join(dirpath, name), os.path.join(target_dir, name), target_dir))
        entries.sort(key=lambda item: item[1])
        # 先检查全部目标，任何已存在的文件都不覆盖
        for _, dst, _ in entries:
            if os.path.exists(dst):
                raise FileExistsError(f'目标文件已存在，拒绝覆盖: {dst}')
        for src, dst, target_dir in entries:
            created_dirs.extend(_ensure_dirs(target_dir))
            _publish_file_no_overwrite(src, dst)
            identity = _file_identity(dst)
            moved.append((dst, identity))
            if on_published is not None:
                on_published(dst, identity)
    except BaseException as e:
        if not isinstance(e, transaction_mod.SimulatedInterruption):
            kept = _remove_published_files(moved)
            if kept:
                logger.warning('回滚元数据时发现目标已被其他程序替换，保留现场: ' + '; '.join(kept))
            _remove_empty_dirs(created_dirs)
        raise
    return moved


def _published_video_matches(before_fp, path):
    """确认目标仍是本次移动前记录的同一内容，再允许回滚，防止覆盖外部替换文件。"""
    current = fingerprint_file(path)
    if not current.get('exists'):
        return False
    if before_fp.get('sha256') and current.get('sha256'):
        return before_fp.get('sha256') == current.get('sha256')
    if before_fp.get('file_key') and current.get('file_key') == before_fp.get('file_key'):
        return before_fp.get('size') is None or current.get('size') == before_fp.get('size')
    # 跨盘复制：物理身份变化，但同盘移动/跨盘复制会保留大小与修改时间
    return (before_fp.get('sha256') is None and before_fp.get('size') is not None
            and current.get('size') == before_fp.get('size')
            and current.get('mtime_ns') == before_fp.get('mtime_ns'))


def _rollback_renamed_videos(movie: Movie, use_hardlink: bool, expected_identities=None):
    """元数据提交失败时，把已移动的视频文件移回原位置；目标被替换时保留现场并返回冲突。"""
    new_paths = getattr(movie, 'new_paths', None) or []
    if len(new_paths) != len(movie.files):
        return []
    pairs = list(zip(movie.files, new_paths))
    if expected_identities is not None and len(expected_identities) == len(pairs):
        safe = []
        conflicts = []
        for (src, dst), before_fp in zip(pairs, expected_identities):
            if not os.path.exists(dst):
                continue
            if not _published_video_matches(before_fp, dst):
                conflicts.append(f'文件保留在 "{dst}"（已被外部替换，拒绝覆盖源 "{src}"）')
                continue
            safe.append((src, dst))
        pairs = safe
    else:
        conflicts = []
    remaining = rollback_moved_files(pairs, use_hardlink)
    conflicts.extend(remaining)
    if conflicts:
        logger.error('回滚视频文件失败，请手动核对: ' + '; '.join(conflicts))
    return conflicts


def _cover_probe_candidates(movie):
    candidates = []
    for url in list(getattr(movie.info, 'big_covers', None) or []) + \
            list(getattr(movie.info, 'covers', None) or []) + \
            ([movie.info.cover] if getattr(movie.info, 'cover', None) else []):
        if isinstance(url, str) and url and url not in candidates:
            candidates.append(url)
    return candidates


def _probe_available_cover(movie, temp_dir):
    """按候选顺序探测封面能否下载并解码；成功时保留临时文件供提交复用。"""
    retry = max(1, int(Cfg().network.retry))
    for index, url in enumerate(_cover_probe_candidates(movie)):
        ext = get_pic_path(os.path.join(temp_dir, 'probe.jpg'), url)
        ext = os.path.splitext(ext)[1] or '.jpg'
        dest = os.path.join(temp_dir, f'probe_{index}{ext}')
        for _ in range(retry):
            try:
                info = _download_pic_safely(url, dest)
            except requests.exceptions.HTTPError:
                break
            except Exception:
                continue
            if info is not None and os.path.isfile(dest) and valid_pic(dest):
                return {'url': url, 'path': dest, 'info': info}
            break
    return None


def _publish_preloaded_cover(movie, probe):
    pic_path = get_pic_path(movie.fanart_file, probe['url'])
    directory = os.path.dirname(os.path.abspath(pic_path)) or '.'
    os.makedirs(directory, exist_ok=True)
    shutil.copyfile(probe['path'], pic_path)
    info = probe.get('info') or {}
    try:
        filesize = get_fmt_size(pic_path)
        width, height = get_pic_size(pic_path)
        elapsed = time.strftime("%M:%S", time.gmtime(info.get('elapsed', 0)))
        speed = get_fmt_size(info.get('rate') or 0) + '/s'
        logger.info(f"已下载封面: {width}x{height}, {filesize} [{elapsed}, {speed}]")
    except Exception:
        pass
    return probe['url'], pic_path


def _remaining_configured_sites(movie, tried):
    sites = []
    for item in Cfg().crawler.selection[movie.data_src]:
        name = getattr(item, 'value', str(item))
        if name not in tried and name not in sites:
            sites.append(name)
    return sites


def _task_commit_journal(task_ctx):
    if task_ctx is None or getattr(task_ctx, 'db', None) is None:
        return None
    maintenance = getattr(getattr(task_ctx, 'config', None), 'maintenance', None)
    retention = int(getattr(maintenance, 'backup_retention_days', 14) or 0)
    return transaction_mod.CommitJournal(
        task_ctx.db, task_ctx.state_dir, clock=getattr(task_ctx, 'clock', None),
        failpoint=getattr(task_ctx, 'failpoint', None), retention_days=retention)


def _normal_action_id(run_id, item_id):
    raw = f'{run_id}|{item_id}|ingest'
    return 'act-' + __import__('hashlib').sha256(raw.encode('utf-8')).hexdigest()[:20]


def _prepare_normal_commit(journal, task_ctx, movie, stage_dir, final_abs):
    """在发布任何正式文件前登记提交意图、逐文件期望与可恢复身份。"""
    run_id = task_ctx.run_id
    item_id = getattr(movie, 'item_id', None) or movie.dvdid or movie.cid or 'unknown'
    job_id = getattr(movie, 'job_id', None)
    action_id = _normal_action_id(run_id, item_id)
    changes = []
    target_map = {}
    seq = 0
    for dirpath, _dirnames, filenames in os.walk(stage_dir):
        for name in sorted(filenames):
            src = os.path.join(dirpath, name)
            rel = os.path.relpath(src, stage_dir)
            dst = normalize_path(os.path.join(final_abs, rel))
            fp = fingerprint_file(src)
            before = fingerprint_file(dst)
            seq += 1
            change = transaction_mod.file_change_record(
                action_id, seq, path=dst, target_path=dst,
                change_type='update' if before.get('exists') else 'create',
                before=before,
                expected={'exists': True, 'sha256': fp.get('sha256'), 'size': fp.get('size')})
            changes.append(change)
            target_map[path_key(dst)] = change
    video_changes = []
    for src, dst in movie.planned_file_moves():
        src_abs = normalize_path(src)
        dst_abs = normalize_path(dst)
        fp = fingerprint_file(src_abs)
        seq += 1
        change = transaction_mod.file_change_record(
            action_id, seq, path=src_abs, target_path=dst_abs, change_type='rename_file',
            before={**fp, 'path': src_abs},
            expected={'exists': True, 'sha256': fp.get('sha256'), 'size': fp.get('size')})
        changes.append(change)
        video_changes.append(change)
    action = {
        'action_id': action_id,
        'item_id': item_id,
        'work_id': getattr(movie, 'work_id', None),
        'type': 'ingest',
        'idempotency_key': f'{run_id}|{item_id}|ingest',
        'before': {'dvdid': getattr(movie.info, 'dvdid', None),
                   'cid': getattr(movie.info, 'cid', None),
                   'src_files': list(movie.files)},
    }
    existing = jobs_mod.get_action(task_ctx.db, action_id)
    if existing and existing.get('status') in jobs_mod.COMMITTED_ACTION_STATUSES:
        raise transaction_mod.JournalError(f'该条目的本次提交已确认，拒绝重复发布: {action_id}')
    journal.record_intent(action, job_id, run_id, changes)
    return action_id, changes, target_map, video_changes


def _prepare_in_place_commit(journal, task_ctx, movie, stage_dir, source_dir, final_dir,
                             move_folder):
    """原地重刮：在任何正式写入/目录迁移前登记意图、备份与暂存产物。"""
    run_id = task_ctx.run_id
    item_id = getattr(movie, 'item_id', None) or movie.dvdid or movie.cid or 'unknown'
    job_id = getattr(movie, 'job_id', None)
    action_id = _normal_action_id(run_id, item_id)
    existing = jobs_mod.get_action(task_ctx.db, action_id)
    if existing and existing.get('status') in jobs_mod.COMMITTED_ACTION_STATUSES:
        raise transaction_mod.JournalError(f'该条目的本次提交已确认，拒绝重复发布: {action_id}')
    changes = []
    target_map = {}
    staged_entries = []
    video_changes = []
    seq = 0
    if move_folder:
        for src in movie.files:
            src_abs = normalize_path(src)
            dst_abs = normalize_path(os.path.join(final_dir, os.path.basename(src_abs)))
            fp = fingerprint_file(src_abs)
            seq += 1
            change = transaction_mod.file_change_record(
                action_id, seq, path=src_abs, target_path=dst_abs, change_type='rename_file',
                before={**fp, 'path': src_abs},
                expected={'exists': True, 'sha256': fp.get('sha256'), 'size': fp.get('size')})
            changes.append(change)
            video_changes.append(change)
    backup_plan = f'normal-{run_id}'
    for dirpath, _dirnames, filenames in os.walk(stage_dir):
        for name in sorted(filenames):
            staged = os.path.join(dirpath, name)
            rel = os.path.relpath(staged, stage_dir)
            dst = normalize_path(os.path.join(final_dir, rel))
            existing_path = normalize_path(os.path.join(source_dir, rel)) if move_folder else dst
            before = fingerprint_file(existing_path)
            staged_fp = fingerprint_file(staged)
            # 真正无变化（内容与大小一致）的已有文件不重复发布/覆盖
            if (before.get('exists') and before.get('sha256') and staged_fp.get('sha256')
                    and before.get('sha256') == staged_fp.get('sha256')
                    and before.get('size') == staged_fp.get('size')):
                continue
            seq += 1
            backup = None
            if before.get('exists'):
                backup = journal.create_backup(existing_path, backup_plan, action_id, seq)
            change = transaction_mod.file_change_record(
                action_id, seq, path=dst, target_path=dst,
                change_type='update' if before.get('exists') else 'create',
                before=before,
                expected={'exists': True, 'sha256': staged_fp.get('sha256'),
                          'size': staged_fp.get('size')},
                backup=backup)
            changes.append(change)
            target_map[path_key(dst)] = change
            staged_entries.append({'stage': staged, 'dst': dst, 'change': change,
                                   'existed': bool(before.get('exists')),
                                   'backup_path': backup.get('backup_path') if backup else None})
    action = {
        'action_id': action_id,
        'item_id': item_id,
        'work_id': getattr(movie, 'work_id', None),
        'type': 'ingest',
        'idempotency_key': f'{run_id}|{item_id}|ingest',
        'before': {'dvdid': getattr(movie.info, 'dvdid', None),
                   'cid': getattr(movie.info, 'cid', None),
                   'src_files': list(movie.files),
                   'in_place': True},
    }
    journal.record_intent(action, job_id, run_id, changes)
    return action_id, changes, target_map, video_changes, staged_entries


def RunNormalMode(all_movies, events=None, context=None):
    """普通整理模式（按 other.workers 配置并发处理多部影片）

    context 可显式传入不可变 TaskContext（库根、配置、运行 ID、缓存与取消令牌）；
    未传入时按旧入口行为创建临时上下文，配置/事件/缓存兼容原有全局用法。
    """
    owns_task = False
    if context is None:
        active_task = current_task()
        if active_task is not None:
            task_ctx = active_task
            if events is None:
                events = task_ctx.events or event_mod.current_log() or event_mod.new_event_log()
        else:
            if events is None:
                events = event_mod.current_log() or event_mod.new_event_log()
            cfg_now = Cfg()
            use_db = bool(getattr(getattr(cfg_now, 'storage', None), 'state_dir', None))
            if use_db:
                # 正式写入必须具备可用的持久任务库；打开失败时停止，不以无提交记录方式继续
                task_ctx = transaction_mod.create_task_context(
                    root=current_task_root() or os.getcwd(), cfg=cfg_now,
                    run_id=getattr(events, 'run_id', None), events=events,
                    cache=storage_cache.current_cache(), with_db=True)
            else:
                task_ctx = transaction_mod.create_task_context(
                    root=current_task_root() or os.getcwd(), cfg=cfg_now,
                    run_id=getattr(events, 'run_id', None), events=events,
                    cache=storage_cache.current_cache(), with_db=False)
            owns_task = task_ctx.owns_db
    else:
        task_ctx = context
        if events is None:
            events = task_ctx.events or event_mod.current_log() or event_mod.new_event_log()
        if task_ctx.events is None:
            task_ctx = task_ctx.with_changes(events=events)
    root_base = task_ctx.root

    def process_movie(movie: Movie) -> Movie:
        """整理单部影片的完整流程，失败时抛出异常由调用方捕获"""
        task_ctx.check_cancelled()
        filenames = [os.path.split(i)[1] for i in movie.files]
        logger.info('正在整理: ' + ', '.join(filenames))
        if not Cfg().summarizer.move_files:
            conflict = _in_place_folder_conflict(movie, root=root_base)
            if conflict:
                raise Exception(f'原地重刮目录存在冲突，已跳过: {conflict}')

        crawl_started = time.perf_counter()
        movie._event_log = events
        try:
            all_info = parallel_crawler(movie)
        except BaseException as e:
            event_mod.emit_stage(events, movie, 'crawl', crawl_started, 'failed', error_type=type(e).__name__)
            raise
        finally:
            movie.__dict__.pop('_event_log', None)
        if not all_info:
            event_mod.emit_stage(events, movie, 'crawl', crawl_started, 'failed', sites_ok=0)
            raise Exception(f'为其配置的{len(Cfg().crawler.selection[movie.data_src])}个抓取器均未获取到影片信息\n')
        event_mod.emit_stage(events, movie, 'crawl', crawl_started, 'ok', sites_ok=len(all_info))

        summary_started = time.perf_counter()
        try:
            summarized = info_summary(movie, all_info)
        except BaseException as e:
            event_mod.emit_stage(events, movie, 'summary', summary_started, 'failed', error_type=type(e).__name__)
            raise
        if not summarized:
            event_mod.emit_stage(events, movie, 'summary', summary_started, 'failed')
            raise Exception('汇总影片信息失败\n')
        event_mod.emit_stage(events, movie, 'summary', summary_started, 'ok')

        # 极速/均衡模式下，若当前封面过期/解码失败且仍有未尝试站点，
        # 在剩余预算内补抓备用站；探测成功的封面文件复用到提交阶段，避免重复下载。
        probe_cover = None
        probe_dir = None
        strategy_name = crawl_strategy.normalize_strategy(
            getattr(Cfg().crawler, 'strategy', crawl_strategy.DEFAULT_STRATEGY))
        if strategy_name in ('fast', 'balanced') and movie.data_src == 'normal':
            remaining = _remaining_configured_sites(movie, set(all_info.keys()))
            if remaining:
                probe_dir = tempfile.mkdtemp(prefix='.javsp_cover_probe_')
                try:
                    probe_cover = _probe_available_cover(movie, probe_dir)
                except Exception:
                    probe_cover = None
                if probe_cover is None:
                    previous_sources = dict(getattr(movie, 'crawler_sources', None) or {})
                    try:
                        extra = parallel_crawler(movie, events=events, only_sites=remaining)
                    except Exception as e:
                        logger.debug(f'备用站点补抓失败: {e}')
                        extra = {}
                    if extra:
                        extra_sources = dict(getattr(movie, 'crawler_sources', None) or {})
                        combined = dict(all_info)
                        combined.update(extra)
                        ordered = {}
                        for item in Cfg().crawler.selection.normal:
                            name = getattr(item, 'value', str(item))
                            if name in combined and name not in ordered:
                                ordered[name] = combined[name]
                        for name, value in combined.items():
                            if name not in ordered:
                                ordered[name] = value
                        all_info = ordered
                        merged_sources = dict(previous_sources)
                        merged_sources.update(extra_sources)
                        movie.crawler_sources = merged_sources
                        if info_summary(movie, all_info):
                            try:
                                probe_cover = _probe_available_cover(movie, probe_dir)
                            except Exception:
                                probe_cover = None

        translate_started = time.perf_counter()
        if Cfg().translator.engine:
            try:
                translate_movie_info(movie.info)
            except BaseException as e:
                event_mod.emit_stage(events, movie, 'translate', translate_started, 'failed', error_type=type(e).__name__)
                raise
            event_mod.emit_stage(events, movie, 'translate', translate_started, 'ok')
        else:
            event_mod.emit_stage(events, movie, 'translate', translate_started, 'skipped')

        generate_names(movie, root=root_base)
        if not movie.save_dir:
            raise Exception('无法按命名规则生成目标文件夹\n')
        final_save_dir = movie.save_dir
        target_dir = getattr(movie, 'target_dir', None)
        claimed = _claim_target_dirs(final_save_dir, target_dir)
        stage_dir = None
        created_dirs = []
        journal = None
        journal_action_id = None
        journal_changes = []
        journal_target_map = {}
        journal_video_changes = []
        commit_lock_obj = None
        commit_lock_held = False
        rollback_conflicts = []
        preserve_stage = False
        in_place_source_dir = None
        in_place_original_meta = {}
        try:
            if Cfg().summarizer.move_files:
                # 写入任何内容前先一次性检查全部视频/分片目标以及已有文件
                movie.check_rename_targets()
                if os.path.isdir(final_save_dir) and os.listdir(final_save_dir):
                    raise FileExistsError(f'目标文件夹已存在内容，无法整理: {final_save_dir}')
                final_parent = os.path.dirname(os.path.abspath(final_save_dir)) or os.getcwd()
                created_dirs.extend(_ensure_dirs(final_parent))
                # 在目标同一文件系统下准备独立临时目录，全部产物校验通过后再提交
                stage_dir = tempfile.mkdtemp(prefix='.javsp_stage_', dir=final_parent)
                movie.save_dir = stage_dir
                movie.nfo_file = os.path.join(stage_dir, os.path.basename(movie.nfo_file))
                movie.fanart_file = os.path.join(stage_dir, os.path.basename(movie.fanart_file))
                movie.poster_file = os.path.join(stage_dir, os.path.basename(movie.poster_file))
            else:
                if target_dir and os.path.normcase(os.path.abspath(target_dir)) != os.path.normcase(os.path.abspath(movie.save_dir)) and os.path.exists(target_dir):
                    raise FileExistsError(f'目标文件夹已存在: {target_dir}')
                in_place_source_dir = os.path.abspath(movie.save_dir)
                in_place_original_meta = {
                    'nfo': os.path.basename(movie.nfo_file),
                    'fanart': os.path.basename(movie.fanart_file),
                    'poster': os.path.basename(movie.poster_file),
                }
                os.makedirs(in_place_source_dir, exist_ok=True)
                stage_parent = os.path.dirname(in_place_source_dir) or os.getcwd()
                os.makedirs(stage_parent, exist_ok=True)
                # 原地重刮同样先写独立暂存目录，全部产物校验后再登记、备份并发布
                stage_dir = tempfile.mkdtemp(prefix='.javsp_stage_', dir=stage_parent)
                movie.save_dir = stage_dir
                movie.nfo_file = os.path.join(stage_dir, in_place_original_meta['nfo'])
                movie.fanart_file = os.path.join(stage_dir, in_place_original_meta['fanart'])
                movie.poster_file = os.path.join(stage_dir, in_place_original_meta['poster'])

            download_started = time.perf_counter()
            try:
                if probe_cover is not None:
                    cover_dl = _publish_preloaded_cover(movie, probe_cover)
                elif Cfg().summarizer.cover.highres:
                    cover_dl = download_cover(movie.info.covers, movie.fanart_file, movie.info.big_covers)
                else:
                    cover_dl = download_cover(movie.info.covers, movie.fanart_file)
                if not cover_dl:
                    raise Exception('下载封面图片失败\n')
                cover, pic_path = cover_dl
                # 确保实际下载的封面的url与即将写入到movie.info中的一致
                if cover != movie.info.cover:
                    movie.info.cover = cover
                # 根据实际下载的封面的格式更新fanart/poster等图片的文件名
                if pic_path != movie.fanart_file:
                    movie.fanart_file = pic_path
                    actual_ext = os.path.splitext(pic_path)[1]
                    movie.poster_file = os.path.splitext(movie.poster_file)[0] + actual_ext
            except BaseException as e:
                event_mod.emit_stage(events, movie, 'download', download_started, 'failed', error_type=type(e).__name__)
                raise
            event_mod.emit_stage(events, movie, 'download', download_started, 'ok', phase='cover')

            process_started = time.perf_counter()
            try:
                process_poster(movie)
            except BaseException as e:
                event_mod.emit_stage(events, movie, 'process', process_started, 'failed', error_type=type(e).__name__)
                raise
            event_mod.emit_stage(events, movie, 'process', process_started, 'ok')

            if Cfg().summarizer.extra_fanarts.enabled:
                fanart_started = time.perf_counter()
                try:
                    scrape_interval = Cfg().summarizer.extra_fanarts.scrap_interval.total_seconds()
                    failed_fanarts = 0
                    total_fanarts = 0
                    if movie.info.preview_pics:
                        extrafanartdir = os.path.join(movie.save_dir, 'extrafanart')
                        os.makedirs(extrafanartdir, exist_ok=True)
                        for (i, pic_url) in enumerate(movie.info.preview_pics):
                            total_fanarts += 1
                            ext = os.path.splitext(pic_url.split('?')[0])[1] or '.jpg'
                            fanart_destination = os.path.join(extrafanartdir, f"{i}{ext}")
                            try:
                                info = _download_pic_safely(pic_url, fanart_destination)
                                if info is not None:
                                    filesize = get_fmt_size(fanart_destination)
                                    width, height = get_pic_size(fanart_destination)
                                    elapsed = time.strftime("%M:%S", time.gmtime(info['elapsed']))
                                    speed = get_fmt_size(info['rate'] or 0) + '/s'
                                    logger.info(f"已下载剧照{pic_url} {i}{ext}: {width}x{height}, {filesize} [{elapsed}, {speed}]")
                                else:
                                    failed_fanarts += 1
                                    logger.warning(f"下载剧照{i}: {pic_url}失败（图片无效），保留原有图片")
                            except Exception as e:
                                failed_fanarts += 1
                                logger.warning(f"下载剧照{i}: {pic_url}失败: {e}，保留原有图片")
                            if scrape_interval > 0:
                                time.sleep(scrape_interval)
                    if failed_fanarts:
                        logger.warning(f'剧照下载失败 {failed_fanarts}/{total_fanarts} 张')
                        event_mod.emit_warning(events, movie, 'download', 'fanart_download_failed',
                                               failed=failed_fanarts, total=total_fanarts)
                except BaseException as e:
                    event_mod.emit_stage(events, movie, 'download', fanart_started, 'failed', error_type=type(e).__name__)
                    raise
                event_mod.emit_stage(events, movie, 'download', fanart_started, 'ok', phase='fanarts',
                                     fanarts_total=total_fanarts, fanarts_failed=failed_fanarts)

            commit_started = time.perf_counter()
            try:
                write_nfo(movie.info, movie.nfo_file)
                write_movie_json(movie, os.path.splitext(movie.nfo_file)[0] + '.json')
                if Cfg().summarizer.move_files:
                    rel_nfo = os.path.relpath(movie.nfo_file, stage_dir)
                    rel_fanart = os.path.relpath(movie.fanart_file, stage_dir)
                    rel_poster = os.path.relpath(movie.poster_file, stage_dir)
                    rel_json = os.path.relpath(os.path.splitext(movie.nfo_file)[0] + '.json', stage_dir)
                    required_rel = (rel_nfo, rel_fanart, rel_poster, rel_json)
                    missing_stage = [rel for rel in required_rel if not os.path.isfile(os.path.join(stage_dir, rel))]
                    if missing_stage:
                        raise RuntimeError('临时目录缺少必要产物: ' + ', '.join(missing_stage))
                    movie.save_dir = final_save_dir
                    movie.nfo_file = os.path.join(final_save_dir, rel_nfo)
                    movie.fanart_file = os.path.join(final_save_dir, rel_fanart)
                    movie.poster_file = os.path.join(final_save_dir, rel_poster)
                    final_abs = os.path.abspath(final_save_dir)
                    created_dirs.extend(_ensure_dirs(final_abs))
                    use_hardlink = Cfg().summarizer.path.hard_link
                    # 每库提交区串行：提交意图必须在任何正式发布前落库
                    commit_lock_obj = scheduler_mod.library_commit_lock(root_base)
                    commit_lock_obj.acquire()
                    commit_lock_held = True
                    task_ctx.check_cancelled()
                    journal = _task_commit_journal(task_ctx)
                    if journal is not None:
                        (journal_action_id, journal_changes, journal_target_map,
                         journal_video_changes) = _prepare_normal_commit(
                            journal, task_ctx, movie, stage_dir, final_abs)
                    video_before = [fingerprint_file(src) for src in movie.files]

                    def _on_metadata_published(dst, identity):
                        if journal is None:
                            return
                        change = journal_target_map.get(path_key(dst))
                        if change is None:
                            return
                        journal.record_file_published(
                            journal_action_id, change['change_id'], task_ctx.run_id,
                            job_id=getattr(movie, 'job_id', None),
                            item_id=getattr(movie, 'item_id', None),
                            after=fingerprint_file(dst), index=change['seq'], path=dst)

                    try:
                        # 视频改名与逐文件记账纳入同一恢复边界：任何一步失败都先按身份核验回滚
                        movie.rename_files(use_hardlink)
                        if journal is not None:
                            for index, change in enumerate(journal_video_changes):
                                after = fingerprint_file(change['target_path'])
                                journal.record_file_published(
                                    journal_action_id, change['change_id'], task_ctx.run_id,
                                    job_id=getattr(movie, 'job_id', None),
                                    item_id=getattr(movie, 'item_id', None),
                                    after=after, index=index, path=change['target_path'])
                        if journal is not None:
                            moved = _commit_stage(stage_dir, final_abs,
                                                  on_published=_on_metadata_published)
                        else:
                            moved = _commit_stage(stage_dir, final_abs)
                        missing_final = [rel for rel in required_rel if not os.path.isfile(os.path.join(final_abs, rel))]
                        if missing_final:
                            kept = _remove_published_files(moved)
                            if kept:
                                logger.warning('清理提交产物时发现目标已被其他程序替换，保留现场: ' + '; '.join(kept))
                            raise RuntimeError('提交后缺少必要产物: ' + ', '.join(missing_final))
                    except transaction_mod.SimulatedInterruption:
                        raise
                    except Exception:
                        rollback_conflicts = _rollback_renamed_videos(
                            movie, use_hardlink, video_before)
                        if rollback_conflicts:
                            preserve_stage = True
                        raise
                    if journal is not None:
                        # 字段证据先于最终确认落库，中断恢复后仍可从最终条目追溯到决策原因
                        try:
                            decisions = getattr(movie, 'field_decisions', None) or []
                            if decisions:
                                matcher_mod.persist_field_decisions(
                                    task_ctx.db, getattr(movie, 'item_id', None), decisions)
                        except Exception:
                            logger.debug('字段决策证据写入失败', exc_info=True)
                        journal.record_action_committed(
                            journal_action_id, task_ctx.run_id,
                            job_id=getattr(movie, 'job_id', None),
                            item_id=getattr(movie, 'item_id', None),
                            after={'files': len(journal_changes)},
                            result={'type': 'ingest', 'files': len(journal_changes)},
                            changes=[c['change_id'] for c in journal_changes])
                        journal_action_id = None
                    _cleanup_empty_source_dir(movie, root=root_base)
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    stage_dir = None
                    created_dirs = []
                    logger.info(f'整理完成 [{movie.dvdid or movie.cid}]，相关文件已保存到: {movie.save_dir}\n')
                else:
                    # 原地重刮：暂存产物 + 可选目录迁移统一走意图/备份/逐文件发布/确认
                    use_hardlink = Cfg().summarizer.path.hard_link
                    source_abs = os.path.abspath(in_place_source_dir)
                    target_abs = os.path.abspath(target_dir) if target_dir else source_abs
                    move_folder = os.path.normcase(target_abs) != os.path.normcase(source_abs)
                    final_dir = target_abs if move_folder else source_abs
                    commit_lock_obj = scheduler_mod.library_commit_lock(root_base)
                    commit_lock_obj.acquire()
                    commit_lock_held = True
                    task_ctx.check_cancelled()
                    journal = _task_commit_journal(task_ctx)
                    staged_entries = []
                    published_entries = []
                    if journal is not None:
                        (journal_action_id, journal_changes, journal_target_map,
                         journal_video_changes, staged_entries) = _prepare_in_place_commit(
                            journal, task_ctx, movie, stage_dir, source_abs, final_dir,
                            move_folder)
                    else:
                        for dirpath, _dirnames, filenames in os.walk(stage_dir):
                            for name in sorted(filenames):
                                staged = os.path.join(dirpath, name)
                                rel = os.path.relpath(staged, stage_dir)
                                dst = normalize_path(os.path.join(final_dir, rel))
                                existing_path = (normalize_path(os.path.join(source_abs, rel))
                                                 if move_folder else dst)
                                staged_entries.append({
                                    'stage': staged, 'dst': dst, 'change': None,
                                    'existed': os.path.isfile(existing_path),
                                    'backup_path': None,
                                })
                    try:
                        if move_folder:
                            movie.save_dir = source_abs
                            normalize_in_place_folder(movie, root=root_base)
                            if journal is not None:
                                for index, change in enumerate(journal_video_changes):
                                    journal.record_file_published(
                                        journal_action_id, change['change_id'], task_ctx.run_id,
                                        job_id=getattr(movie, 'job_id', None),
                                        item_id=getattr(movie, 'item_id', None),
                                        after=fingerprint_file(change['target_path']),
                                        index=index, path=change['target_path'])
                        for entry in staged_entries:
                            dst = entry['dst']
                            overwrite = bool(entry['existed'])
                            after = transaction_mod.publish_staged_file(
                                entry['stage'], dst, overwrite=overwrite)
                            if entry.get('change'):
                                expected = entry['change'].get('expected') or {}
                            else:
                                expected = fingerprint_file(entry['stage'])
                            if expected.get('sha256') and after.get('sha256') not in (
                                    None, expected.get('sha256')):
                                raise RuntimeError(f'发布内容校验失败: {dst}')
                            published_entries.append(entry)
                            if journal is not None and entry.get('change'):
                                journal.record_file_published(
                                    journal_action_id, entry['change']['change_id'],
                                    task_ctx.run_id, job_id=getattr(movie, 'job_id', None),
                                    item_id=getattr(movie, 'item_id', None),
                                    after=fingerprint_file(dst),
                                    index=entry['change']['seq'], path=dst)
                    except transaction_mod.SimulatedInterruption:
                        raise
                    except BaseException:
                        # 逆序撤销已发布元数据；再尝试把整个文件夹迁回原位置
                        for entry in reversed(published_entries):
                            dst = entry['dst']
                            try:
                                if entry['existed'] and entry.get('backup_path') and os.path.isfile(
                                        entry['backup_path']):
                                    transaction_mod.restore_backup_file(
                                        entry['backup_path'], dst)
                                elif not entry['existed'] and os.path.isfile(dst):
                                    expected = (entry['change'].get('expected')
                                                if entry.get('change') else
                                                fingerprint_file(entry['stage']))
                                    transaction_mod.remove_file_verified(dst, expected)
                            except Exception as exc:
                                rollback_conflicts.append(f'保留 "{dst}"（回滚失败: {exc}）')
                        if move_folder and os.path.isdir(final_dir) and not os.path.exists(source_abs):
                            try:
                                os.rename(final_dir, source_abs)
                            except OSError as exc:
                                rollback_conflicts.append(
                                    f'保留目录 "{final_dir}"（迁移回滚失败: {exc}）')
                        if rollback_conflicts:
                            preserve_stage = True
                        raise
                    if journal is not None:
                        try:
                            decisions = getattr(movie, 'field_decisions', None) or []
                            if decisions:
                                matcher_mod.persist_field_decisions(
                                    task_ctx.db, getattr(movie, 'item_id', None), decisions)
                        except Exception:
                            logger.debug('字段决策证据写入失败', exc_info=True)
                        journal.record_action_committed(
                            journal_action_id, task_ctx.run_id,
                            job_id=getattr(movie, 'job_id', None),
                            item_id=getattr(movie, 'item_id', None),
                            after={'files': len(journal_changes), 'in_place': True},
                            result={'type': 'ingest', 'files': len(journal_changes),
                                    'in_place': True},
                            changes=[c['change_id'] for c in journal_changes])
                        journal_action_id = None
                    movie.save_dir = final_dir
                    movie.nfo_file = os.path.join(final_dir, in_place_original_meta['nfo'])
                    movie.fanart_file = os.path.join(final_dir, in_place_original_meta['fanart'])
                    movie.poster_file = os.path.join(final_dir, in_place_original_meta['poster'])
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    stage_dir = None
                    created_dirs = []
                    logger.info(f'整理完成 [{movie.dvdid or movie.cid}]，相关文件已保存到: {movie.save_dir}\n')
            except BaseException as e:
                event_mod.emit_stage(events, movie, 'commit', commit_started, 'failed', error_type=type(e).__name__)
                raise
            event_mod.emit_stage(events, movie, 'commit', commit_started, 'ok')
            # 正式提交和必要清理完成后先释放每库提交锁，再执行可取消的抓取间隔等待
            if commit_lock_held and commit_lock_obj is not None:
                try:
                    commit_lock_obj.release()
                except RuntimeError:
                    pass
                commit_lock_held = False

            if Cfg().crawler.sleep_after_scraping > Duration(0):
                time.sleep(Cfg().crawler.sleep_after_scraping.total_seconds())
            return movie
        except BaseException as e:
            if stage_dir:
                if preserve_stage:
                    logger.error('视频回滚不完整，保留暂存目录供恢复核对: %s; %s',
                                 stage_dir, '; '.join(rollback_conflicts))
                else:
                    shutil.rmtree(stage_dir, ignore_errors=True)
            _remove_empty_dirs(created_dirs)
            if journal is not None and journal_action_id is not None and not isinstance(
                    e, (transaction_mod.SimulatedInterruption, KeyboardInterrupt,
                        transaction_mod.TaskCancelled)):
                try:
                    journal.record_action_failed(
                        journal_action_id, task_ctx.run_id,
                        job_id=getattr(movie, 'job_id', None),
                        item_id=getattr(movie, 'item_id', None), error=e,
                        status='needs_review' if preserve_stage else 'failed')
                except Exception:
                    pass
            raise
        finally:
            if commit_lock_held and commit_lock_obj is not None:
                try:
                    commit_lock_obj.release()
                except RuntimeError:
                    pass
            if probe_dir:
                shutil.rmtree(probe_dir, ignore_errors=True)
            _release_target_dirs(claimed)

    def _task_db_finish(status, summary=None, payload=None):
        if task_ctx.db is None:
            return
        try:
            jobs_mod.finish_run(task_ctx.db, task_ctx.run_id, status, summary=summary,
                                event_payload=payload)
        except Exception:
            pass

    def run_job(movie: Movie) -> Movie:
        job_id = getattr(movie, 'job_id', None)
        db_job = False
        if task_ctx.db is not None and job_id:
            try:
                jobs_mod.upsert_job(
                    task_ctx.db, job_id, run_id=task_ctx.run_id,
                    item_id=getattr(movie, 'item_id', None),
                    work_id=getattr(movie, 'work_id', None), kind='ingest',
                    status='running', attempt=event_mod.attempt_of(movie),
                    now=int(time.time()))
                db_job = True
            except Exception:
                db_job = False
        event_mod.emit_job(events, movie, 'job_started', status='running')
        started = time.perf_counter()
        try:
            result = process_movie(movie)
        except BaseException as e:
            status = 'cancelled' if isinstance(e, (KeyboardInterrupt, transaction_mod.TaskCancelled)) else 'failed'
            event_mod.emit_job(events, movie, 'job_finished', status=status,
                               elapsed_ms=(time.perf_counter() - started) * 1000.0,
                               error_type=type(e).__name__)
            if db_job:
                try:
                    jobs_mod.upsert_job(
                        task_ctx.db, job_id, run_id=task_ctx.run_id,
                        item_id=getattr(movie, 'item_id', None),
                        work_id=getattr(movie, 'work_id', None), kind='ingest',
                        status=status, attempt=event_mod.attempt_of(movie),
                        error=str(e)[:500] if not isinstance(
                            e, transaction_mod.SimulatedInterruption) else None,
                        now=int(time.time()), finished=True)
                except Exception:
                    pass
            raise
        event_mod.emit_job(events, movie, 'job_finished', status='succeeded',
                           elapsed_ms=(time.perf_counter() - started) * 1000.0)
        if db_job:
            try:
                jobs_mod.upsert_job(
                    task_ctx.db, job_id, run_id=task_ctx.run_id,
                    item_id=getattr(movie, 'item_id', None),
                    work_id=getattr(movie, 'work_id', None), kind='ingest',
                    status='succeeded', attempt=event_mod.attempt_of(movie),
                    now=int(time.time()), finished=True)
            except Exception:
                pass
        return result

    scope = transaction_mod.task_scope(task_ctx)
    scope.__enter__()
    try:
        if task_ctx.db is not None:
            try:
                jobs_mod.create_run(task_ctx.db, 'normal', root_base, now=int(time.time()),
                                    run_id=task_ctx.run_id)
            except Exception as e:
                logger.debug('初始化任务库运行记录失败: %s', e)
        reset_crawler_stats()
        with _TARGET_CLAIMS_LOCK:
            _TARGET_CLAIMS.clear()
        total = len(all_movies)
        events.start_run(movies_total=total)
        for movie in all_movies:
            event_mod.assign_job_identity(movie, events.run_id)
            event_mod.emit_job(events, movie, 'job_queued', status='queued')
        if total == 0:
            logger.info('整理结束: 成功 0 部, 失败 0 部')
            events.finish_run('succeeded', jobs_total=0, jobs_succeeded=0, jobs_failed=0,
                              jobs_partial=0, jobs_cancelled=0)
            _task_db_finish('succeeded', {'jobs_total': 0, 'jobs_succeeded': 0, 'jobs_failed': 0})
            return []
        workers = max(1, min(int(Cfg().other.workers), total))
        return_movies = []
        bar = tqdm(total=total, desc='整理影片', ascii=True, leave=False)
        try:
            if workers == 1:
                for movie in all_movies:
                    try:
                        return_movies.append(run_job(movie))
                    except Exception as e:
                        logger.debug(e, exc_info=True)
                        logger.error(f"整理失败 [{movie.dvdid or movie.cid}]: {e}")
                    finally:
                        bar.update(1)
            else:
                logger.info(f'并发整理: {workers} 个线程同时处理 {total} 部影片')
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    future_to_movie = {}
                    for movie in all_movies:
                        job_ctx = contextvars.copy_context()
                        future_to_movie[executor.submit(job_ctx.run, run_job, movie)] = movie
                    for future in as_completed(future_to_movie):
                        movie = future_to_movie[future]
                        try:
                            return_movies.append(future.result())
                        except Exception as e:
                            logger.debug(e, exc_info=True)
                            logger.error(f"整理失败 [{movie.dvdid or movie.cid}]: {e}")
                        finally:
                            bar.update(1)
        finally:
            bar.close()
        failed_count = total - len(return_movies)
        logger.info(f'整理结束: 成功 {len(return_movies)} 部, 失败 {failed_count} 部')
        log_crawler_stats()
        crawl_strategy.log_site_summary(logger)
        succeeded = len(return_movies)
        if failed_count == 0:
            run_status = 'succeeded'
        elif succeeded == 0:
            run_status = 'failed'
        else:
            run_status = 'partial'
        events.finish_run(run_status, jobs_total=total, jobs_succeeded=succeeded,
                          jobs_failed=failed_count, jobs_partial=0, jobs_cancelled=0)
        _task_db_finish(run_status, {
            'jobs_total': total, 'jobs_succeeded': succeeded, 'jobs_failed': failed_count,
            'jobs_partial': 0, 'jobs_cancelled': 0,
        })
        return return_movies
    except BaseException as e:
        events.finish_run('failed', error_type=type(e).__name__)
        _task_db_finish('failed', {'error_type': type(e).__name__})
        raise
    finally:
        events.close()
        scope.__exit__(None, None, None)
        if owns_task:
            task_ctx.close()


def rename_actress_dirs(root):
    """原地重刮完成后，把输出目录下仍为日文女优名的文件夹改为缓存中的中文名"""
    from javsp.web.translate import get_actress_translation_cache
    cache = get_actress_translation_cache()
    if not cache:
        return
    renamed = 0
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        zh = cache.get(name)
        if not zh or zh == name:
            continue
        zh = replace_illegal_chars(zh.strip())
        target = os.path.join(root, zh)
        if os.path.exists(target):
            logger.warning(f'女优目录改名跳过（目标已存在）: {name} -> {zh}')
            continue
        try:
            os.rename(path, target)
            renamed += 1
            logger.info(f'女优目录已中文化: {name} -> {zh}')
        except OSError as e:
            logger.warning(f'女优目录改名失败: {name} -> {zh}: {e}')
    if renamed:
        logger.info(f'共重命名 {renamed} 个女优目录')


def cleanup_empty_dirs(root):
    """清理整理目录下没有任何文件的空文件夹（跳过扫描排除规则中的目录）"""
    root = os.path.abspath(root)
    ignore_folder_name_pattern = re.compile('|'.join(Cfg().scanner.ignored_folder_name_pattern))
    removed = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if os.path.abspath(dirpath) == root:
            continue
        rel_parts = os.path.relpath(dirpath, root).split(os.sep)
        if any(ignore_folder_name_pattern.match(p) for p in rel_parts):
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
                removed += 1
        except OSError:
            pass
    if removed:
        logger.info(f'清理空文件夹 {removed} 个')


def download_cover(covers, fanart_path, big_covers=[]):
    """下载封面图片（下载到临时文件并校验通过后才替换原图片）"""
    retry = max(1, int(Cfg().network.retry))
    # 优先下载高清封面
    for url in big_covers:
        pic_path = get_pic_path(fanart_path, url)
        for _ in range(retry):
            try:
                info = _download_pic_safely(url, pic_path)
            except requests.exceptions.HTTPError:
                # HTTPError通常说明猜测的高清封面地址实际不可用，因此不再重试
                break
            except Exception as e:
                logger.debug(e, exc_info=True)
                continue
            if info is not None:
                filesize = get_fmt_size(pic_path)
                width, height = get_pic_size(pic_path)
                elapsed = time.strftime("%M:%S", time.gmtime(info['elapsed']))
                speed = get_fmt_size(info['rate'] or 0) + '/s'
                logger.info(f"已下载高清封面: {width}x{height}, {filesize} [{elapsed}, {speed}]")
                return (url, pic_path)
            logger.debug(f"图片无效或已损坏: '{url}'，尝试更换下载地址")
            break
    # 如果没有高清封面或高清封面下载失败
    for url in covers:
        pic_path = get_pic_path(fanart_path, url)
        for _ in range(retry):
            try:
                info = _download_pic_safely(url, pic_path)
            except Exception as e:
                logger.debug(e, exc_info=True)
                continue
            if info is not None:
                logger.debug(f"已下载封面: '{url}'")
                return (url, pic_path)
            logger.debug(f"图片无效或已损坏: '{url}'，尝试更换下载地址")
            break
    logger.error(f"下载封面图片失败")
    logger.debug('big_covers:'+str(big_covers) + ', covers'+str(covers))
    return None

_SUPPORTED_PIC_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')


def get_pic_path(fanart_path, url):
    fanart_base, fanart_ext = os.path.splitext(fanart_path)
    if url.startswith(('http://', 'https://', '//')):
        url_path = urlsplit(url).path
    else:
        url_path = url.split('?', 1)[0].split('#', 1)[0]
    ext = os.path.splitext(url_path)[1].lower()
    if ext not in _SUPPORTED_PIC_EXTS:
        ext = fanart_ext.lower() if fanart_ext.lower() in _SUPPORTED_PIC_EXTS else '.jpg'
    return fanart_base + ext

def error_exit(success, err_info):
    """检查业务逻辑是否成功完成，如果失败则报错退出程序"""
    if not success:
        logger.error(err_info)
        sys.exit(1)


def entry():
    setup_logging()
    try:
        Cfg()
    except ValidationError as e:
        print(e.errors())
        exit(1)

    global actressAliasMap
    if Cfg().crawler.normalize_actress_name:
        actressAliasFilePath = resource_path("data/actress_alias.json")
        with open(actressAliasFilePath, "r", encoding="utf-8") as file:
            actressAliasMap = json.load(file)

    colorama.init(autoreset=True)

    cli_args = get_cli_args()
    if getattr(cli_args, 'action', None):
        from javsp.library.maintenance import run_maintenance_cli
        sys.exit(run_maintenance_cli(cli_args, Cfg()))

    version_info = 'JavShelf ' + __version__
    logger.debug(version_info.center(60, '='))
    root = get_scan_dir(Cfg().scanner.input_directory)
    error_exit(root, '未选择要扫描的文件夹')
    if Cfg().other.update_actor_thumbs:
        os.chdir(root)
        _, failed = update_actor_thumbs(root)
        sys.exit(0 if failed == 0 else 1)
    if Cfg().summarizer.extra_fanarts.only_missing:
        os.chdir(root)
        _, failed = fill_missing_fanarts(root)
        sys.exit(0 if failed == 0 else 1)
    # 导入抓取器，必须在chdir之前
    import_crawlers()
    # 事件文件路径按启动目录解析（与 JavShelf.log 一致），必须在 chdir(root) 之前创建
    session = event_mod.new_event_log()
    previous_log = event_mod.activate_log(session)
    cache_db = None
    cache_store = None
    previous_cache = None
    task_ctx = None
    try:
        session.start_run()
        # 缓存库不可用时返回 None，正常整理流程绕过缓存继续
        cache_db = storage_db.prepare_cache_database(Cfg().storage)
        if cache_db is not None:
            cache_store = storage_cache.create_cache_store(cache_db, Cfg().storage)
            previous_cache = storage_cache.activate_cache(cache_store)
        os.chdir(root)
        try:
            task_ctx = transaction_mod.create_task_context(
                root=root, cfg=Cfg(), run_id=session.run_id, events=session,
                cache=cache_store, with_db=True)
        except Exception as e:
            # 缓存库仍可降级绕过；正式写入所需的持久任务库不可用时停止，避免无记录改动媒体
            logger.error('任务库不可用，已停止整理（需要可用的提交记录库）: %s', e)
            session.finish_run('failed', error_type=type(e).__name__)
            sys.exit(1)

        print(f'扫描影片文件...')
        recognized = scan_movies(root, events=session)
        failed = get_failed_when_scan()
        movies = recognized + failed if Cfg().scanner.manual else recognized
        if failed and not Cfg().scanner.manual:
            logger.warning(f'有 {len(failed)} 个文件无法识别番号，已跳过')
        if not movies:
            logger.error('未找到影片文件')
            session.finish_run('failed', jobs_total=0, jobs_succeeded=0, jobs_failed=0,
                               jobs_partial=0, jobs_cancelled=0)
            sys.exit(1)
        logger.info(f'扫描影片文件：共识别 {len(recognized)} 部影片，{len(failed)} 个文件无法识别番号')
        if Cfg().scanner.manual:
            reviewMovieID(movies, root)
        with transaction_mod.task_scope(task_ctx):
            processed = RunNormalMode(movies)
        session.finish_run('succeeded' if processed else 'failed')
        sys.exit(0 if processed else 1)
    except SystemExit:
        raise
    except BaseException as e:
        session.finish_run('failed', error_type=type(e).__name__)
        raise
    finally:
        session.close()
        event_mod.deactivate_log(previous_log)
        if cache_store is not None:
            cache_store.log_stats()
            storage_cache.deactivate_cache(previous_cache)
        if task_ctx is not None:
            task_ctx.close()
        if cache_db is not None:
            cache_db.close()

if __name__ == "__main__":
    entry()
