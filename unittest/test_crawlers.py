import os
import json
import sys
import logging
import pytest
import requests
from urllib.parse import urlsplit


file_dir = os.path.dirname(__file__)
data_dir = os.path.join(file_dir, 'data')
sys.path.insert(0, os.path.abspath(os.path.join(file_dir, '..')))

from javsp.datatype import MovieInfo
from javsp.web.exceptions import MovieNotFoundError, SiteBlocked


logger = logging.getLogger(__name__)


def test_crawler(crawler_params):
    """包装函数，便于通过参数判断测试用例生成，以及负责将参数解包后进行实际调用"""
    # crawler_params: ('ABC-123', 'javlib', 'path_to_local_json')
    site, params = crawler_params[1], crawler_params[:2]
    try:
        compare(*crawler_params)
    except requests.exceptions.ReadTimeout:
        logger.warning(f"{site} 连接超时: {params}")
        if os.getenv('GITHUB_ACTIONS'):
            pytest.skip(f"{site} 连接超时: {params}")
        raise
    except requests.exceptions.RequestException as e:
        if os.getenv('GITHUB_ACTIONS'):
            pytest.skip(f"{site} 网络不可用: {params}: {e}")
        raise
    except SiteBlocked as e:
        if os.getenv('GITHUB_ACTIONS'):
            pytest.skip(f"{site} 站点阻断: {e}")
        raise

def _dmm_cover(url):
    """仅归一同一 DMM 图片的 WebP 分发地址，仍严格比较目录和文件名。"""
    if not url:
        return url
    parts = urlsplit(url)
    if (parts.scheme == 'https' and parts.netloc == 'awsimgsrc.dmm.co.jp'
            and parts.path.startswith('/pics_dig/digital/video/') and parts.query == 'f=webp'):
        return 'https://pics.dmm.co.jp' + parts.path.removeprefix('/pics_dig')
    return url


def compare(avid, scraper, file):
    """从本地的数据文件生成Movie实例，并与在线抓取到的数据进行比较"""
    local = MovieInfo(from_file=file)
    with open(file, encoding='utf-8') as source:
        first_match = json.load(source).get('expect_first_match', False)
    if scraper != 'fanza':
        online = MovieInfo(avid)
    else:
        online = MovieInfo(cid=avid)
    # 导入抓取器模块
    scraper_mod = 'javsp.web.' + scraper
    __import__(scraper_mod)
    mod = sys.modules[scraper_mod]
    if hasattr(mod, 'parse_clean_data'):
        parse_data = getattr(mod, 'parse_clean_data')
    else:
        parse_data = getattr(mod, 'parse_data')

    try:
        parse_data(online)
    except MovieNotFoundError:
        # 只有明确的空样本允许“未找到”。解析异常和请求失败必须保留原始原因。
        if any(v for k, v in vars(local).items() if k not in ('dvdid', 'cid')):
            raise
        return

    if first_match:
        # 此类样本只验证重号选择，原本是刻意留空的负例。
        assert online.dvdid == local.dvdid == avid.upper()
        assert online.url == local.url and online.url
        assert online.title and online.cover
        return

    try:
        # 解包数据再进行比较，以便测试不通过时快速定位不相等的键值
        local_vars = vars(local)
        online_vars = vars(online)
        for k, v in online_vars.items():
            # 部分字段可能随时间变化，因此只要这些字段不是一方有值一方无值就行
            if k in ['score', 'magnet']:
                assert bool(v) == bool(local_vars.get(k, None))
            elif k == 'preview_video' and scraper in ['airav', 'javdb']:
                assert bool(v) == bool(local_vars.get(k, None))
            elif k == 'cover' and scraper == 'avwiki':
                assert _dmm_cover(v) == _dmm_cover(local_vars.get(k))
            # JavBus采用免代理域名时图片地址也会是免代理域名，因此只比较path部分即可
            elif k == 'cover' and scraper == 'javbus':
                assert urlsplit(v).path == urlsplit(local_vars.get(k, None)).path
            elif k == 'actress_pics' and scraper == 'javbus':
                local_tmp = online_tmp = {}
                local_pics = local_vars.get(k)
                if local_pics:
                    local_tmp = {name: urlsplit(url).path for name, url in local_pics.items()}
                if v:
                    online_tmp = {name: urlsplit(url).path for name, url in v.items()}
                assert local_tmp == online_tmp
            elif k == 'preview_pics' and scraper == 'javbus':
                local_tmp, online_tmp = [], []
                local_pics = local_vars.get(k)
                if local_pics:
                    local_tmp = [urlsplit(i).path for i in local_pics]
                if v:
                    online_tmp = [urlsplit(i).path for i in v]
                assert local_tmp == online_tmp
            # 对顺序没有要求的list型字段，比较时也应该忽略顺序信息
            elif k in ['genre', 'genre_id', 'genre_norm', 'actress']:
                if isinstance(v, list):
                    loc_v = local_vars.get(k)
                    if loc_v is None:
                        loc_v = []
                    assert sorted(v) == sorted(loc_v)
                else:
                    assert v == local_vars.get(k, None)
            else:
                assert v == local_vars.get(k, None)
    except AssertionError:
        # 仅在抓取成功且显式指定环境变量时更新测试数据，避免失败时把样本覆盖成空数据
        if os.getenv('JAVSP_UPDATE_FIXTURES') == '1':
            online.dump(file)
            logger.warning(f"已更新测试数据: {file}")
        raise
    except Exception as e:
        logger.error(e)
        raise
