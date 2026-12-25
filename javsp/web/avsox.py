"""从AVSOX抓取数据（站点已改为前后端分离，使用其 JSON 接口）"""
import re
import json
import logging
import threading
import requests

from javsp.web.base import read_proxy, headers as base_headers
from javsp.web.exceptions import *
from javsp.config import Cfg, CrawlerID
from javsp.datatype import MovieInfo


logger = logging.getLogger(__name__)
base_url = str(Cfg().network.proxy_free[CrawlerID.avsox]).rstrip('/')

# 每个线程使用独立的会话与CSRF凭据，避免并发请求时互相干扰
_local = threading.local()


def _normalize_id(avid: str) -> str:
    """统一番号格式，例如把 FC2-PPV-718323 转换为 FC2-718323"""
    norm = avid.strip().upper()
    return re.sub(r'^FC2(?:[-_ ]*PPV)?[-_ ]*', 'FC2-', norm)


def _init_session():
    """创建会话并从首页获取 CSRF 凭据"""
    session = requests.Session()
    session.headers.update(base_headers)
    session.proxies = read_proxy()
    resp = session.get(f'{base_url}/tw', timeout=Cfg().network.timeout.total_seconds())
    resp.raise_for_status()
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', resp.text)
    if not match:
        raise WebsiteError('AVSOX: 无法从页面获取 CSRF Token')
    _local.session = session
    _local.csrf_token = match.group(1)


def _api_call(method: str, *args):
    """调用站点 JSON 接口，args 按前端约定作为 JSON 数组发送"""
    timeout = Cfg().network.timeout.total_seconds()
    last_err = None
    for _ in range(2):
        try:
            if getattr(_local, 'session', None) is None:
                _init_session()
            req_headers = {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRF-Token': _local.csrf_token,
                'Content-Type': 'application/json',
                'Accept': 'application/json, text/plain, */*',
                'Origin': base_url,
                'Referer': f'{base_url}/tw',
            }
            resp = _local.session.post(f'{base_url}/javu/data/api/{method}', headers=req_headers,
                                       data=json.dumps(list(args)), timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            if data.get('code') != 200:
                raise WebsiteError(f"AVSOX: {method} 接口返回错误: {data.get('code')} {data.get('message')}")
            return data.get('data')
        except (requests.exceptions.RequestException, ValueError, WebsiteError) as e:
            last_err = e
            _local.session = None
            _local.csrf_token = None
    raise last_err


def _localized(obj: dict, key: str):
    """按中文、日文、繁体、英文的顺序取多语言字段"""
    for lang in ('cn', 'ja', 'tw', 'en'):
        value = obj.get(f'{key}_{lang}')
        if value:
            return value
    return obj.get(key)


def parse_data(movie: MovieInfo):
    """解析指定番号的影片数据"""
    target_id = _normalize_id(movie.dvdid)
    results = _api_call('search', {'search': target_id, 'lang': 'cn'}, 60, 1) or []
    match = None
    for item in results:
        if _normalize_id(item.get('movieFanHao') or '') == target_id:
            match = item
            break
    if match is None:
        raise MovieNotFoundError(__name__, movie.dvdid, [i.get('movieFanHao') for i in results])

    detail = _api_call('getMovie', match['movieId'], 'cn') or {}
    dvdid = _normalize_id(detail.get('movieFanHao') or target_id)
    is_fc2 = dvdid.startswith('FC2-')

    studio = detail.get('studio') or {}
    studio_ja = studio.get('studioName_ja') or ''
    studio_en = studio.get('studioName_en') or ''
    if studio_ja and studio_en and studio_ja != studio_en:
        producer = f'{studio_ja}( {studio_en} )'
    else:
        producer = _localized(studio, 'studioName')
    series_obj = detail.get('series') or {}
    series_name = _localized(series_obj, 'seriesName')

    genre = [_localized(g, 'genreName') for g in (detail.get('genre') or [])]
    genre = [i for i in genre if i]
    actress = [_localized(s, 'starName') for s in (detail.get('star') or [])]
    actress = [i for i in actress if i]
    preview_pics = detail.get('sampleLarge') or detail.get('sampleSmall') or None

    movie.dvdid = dvdid
    movie.url = f'{base_url}/tw/movies/{detail.get("movieId") or match["movieId"]}'
    movie.title = (detail.get('title_ja') or detail.get('title') or match.get('title_ja') or '').strip()
    movie.plot = detail.get('description_cn') or detail.get('description_tw') or detail.get('description_ja')
    movie.cover = detail.get('posterLarge') or detail.get('posterSmall')
    movie.publish_date = detail.get('releaseDate') or None
    movie.duration = str(detail['length']) if detail.get('length') is not None else None
    movie.genre = genre
    movie.actress = actress or []
    movie.preview_pics = preview_pics
    if is_fc2:
        # FC2作品没有制作商，站点将卖家放在系列中，与其它站点保持一致归入producer
        movie.producer = series_name
    else:
        movie.producer = producer
        movie.serial = series_name


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)
    logger.root.handlers[1].level = logging.DEBUG

    movie = MovieInfo('082713-417')
    try:
        parse_data(movie)
        print(movie)
    except CrawlerError as e:
        logger.error(e, exc_info=1)
