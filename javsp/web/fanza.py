"""从fanza抓取数据"""
import os
import re
import json
import logging
from typing import Dict, List
from urllib.parse import parse_qs, quote, urlsplit


from requests.exceptions import ConnectionError as RequestConnectionError, Timeout

from javsp.web.base import Request, resp2html
from javsp.web.exceptions import *
from javsp.config import Cfg
from javsp.datatype import MovieInfo


logger = logging.getLogger(__name__)
base_url = 'https://www.dmm.co.jp'
# 初始化Request实例（要求携带已通过R18认证的cookies，否则会被重定向到认证页面）
request = Request()
request.cookies = {'age_check_done': '1'}
request.headers['Accept-Language'] = 'ja,en-US;q=0.9'


_PRODUCT_PRIORITY = {'digital': 10, 'mono': 5, 'monthly': 2, 'rental': 1}
_TYPE_PRIORITY = {'videoa': 10, 'anime': 8, 'nikkatsu': 6, 'doujin': 4, 'dvd': 3, 'ppr': 2, 'paradisetv': 1}
def sort_search_result(result: List[Dict]):
    """排序搜索结果"""
    scores = {i['url']:(_PRODUCT_PRIORITY.get(i['product'], 0), _TYPE_PRIORITY.get(i['type'], 0)) for i in result}
    sorted_result = sorted(result, key=lambda x:scores[x['url']], reverse=True)
    return sorted_result


def _search_rows(html):
    """只解码搜索页公开的 JSON 数据，不执行页面脚本。"""
    chunks = []
    decoder = json.JSONDecoder()
    for script in html.xpath('//script[contains(., "__next_f.push")]/text()'):
        for match in re.finditer(r'__next_f\.push\(\s*', script):
            try:
                packet, _ = decoder.raw_decode(script, match.end())
            except ValueError:
                continue
            if isinstance(packet, list) and len(packet) == 2 and packet[0] == 1 and isinstance(packet[1], str):
                chunks.append(packet[1])
    payload = ''.join(chunks)
    for match in re.finditer(r'"backendResponse"\s*:\s*', payload):
        try:
            response, _ = decoder.raw_decode(payload, match.end())
            rows = response['contents']['data']
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(rows, list):
            yield from (row for row in rows if isinstance(row, dict))


def _search_link(url, cid):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.netloc not in ('www.dmm.co.jp', 'video.dmm.co.jp'):
        return None
    if parts.hostname == 'video.dmm.co.jp' and parts.path in ('/av/content/', '/cinema/content/'):
        if parse_qs(parts.query).get('id') != [cid]:
            return None
        kind = 'videoa' if parts.path.startswith('/av/') else 'nikkatsu'
        return dict(product='digital', type=kind, url=parts._replace(query='id='+quote(cid), fragment='').geturl())
    match = re.fullmatch(r'/(\w+)/(\w+)/-/detail/=/cid=([^/]+)/?', parts.path)
    if match and match[3].lower() == cid.lower():
        return dict(product=match[1], type=match[2], url=parts._replace(query='', fragment='').geturl())


def get_urls_of_cid(cid: str) -> List[Dict]:
    """按完整 CID 匹配新版搜索页面及旧式列表，不合并相似番号。"""
    cid = cid.strip()
    r = request.get(f'{base_url}/search/?redirect=1&enc=UTF-8&category=&searchstr={quote(cid)}&commit.x=0&commit.y=0',
                    delay_raise=True)
    if r.status_code == 404:
        raise MovieNotFoundError(__name__, cid)
    r.raise_for_status()
    html = resp2html_wrapper(r)
    found = {}
    for row in _search_rows(html):
        if str(row.get('content_id')).lower() != cid.lower():
            continue
        link = _search_link(row.get('detail_url') or '', row['content_id'])
        if link:
            found[link['url']] = dict(link, metadata=row)
    for url in html.xpath('//a[contains(@href, "/detail/=/cid=")]/@href'):
        link = _search_link(url, cid)
        if link:
            found.setdefault(link['url'], link)
    if not found:
        if not html.xpath('//ul[@id="list"]') and '一致する商品は見つかりませんでした' not in html.text_content() and not html.xpath('//script[contains(., "backendResponse")]'):
            raise WebsiteError('FANZA 搜索页缺少结果列表')
        raise MovieNotFoundError(__name__, cid)
    return sort_search_result(list(found.values()))


def _from_search(candidate, row):
    """动态详情页没有可读内容时，保留搜索结果实际提供的字段。"""
    title = (row.get('title') or '').strip()
    cover = row.get('thumbnail_image_url') or ''
    if not title or not cover.startswith('https://') or row['content_id'].lower() != candidate.cid.lower():
        raise WebsiteError('FANZA 搜索结果缺少标题、图片或 CID 不一致')
    candidate.title = title
    candidate.cover = cover
    candidate.actress = row.get('casts') or None
    candidate.genre = row.get('keywords') or None
    candidate.serial = row.get('series') or None
    candidate.producer = next(iter(row.get('makers') or []), None)
    candidate.uncensored = False
    date = re.search(r'(\d{4})/(\d{1,2})/(\d{1,2})', row.get('release_announcement') or '')
    if date:
        candidate.publish_date = f'{date[1]}-{date[2]:0>2}-{date[3]:0>2}'
    rate = row.get('rate')
    if isinstance(rate, (int, float)) and 0 < rate <= 5:
        candidate.score = f'{rate * 2:.2f}'


def resp2html_wrapper(resp):
    html = resp2html(resp)
    if 'not available in your region' in html.text_content():
        raise SiteBlocked('FANZA不允许从当前IP所在地区访问，请检查你的网络和代理服务器设置')
    elif '/login/' in resp.url:
        raise SiteBlocked('FANZA要求当前IP登录账号才可访问，请尝试更换为日本IP')
    return html


def _copy_info(src: MovieInfo, dst: MovieInfo):
    """把校验通过的候选结果写回目标对象"""
    keep_dvdid = dst.dvdid
    for key, value in vars(src).items():
        setattr(dst, key, value)
    if keep_dvdid is not None and dst.dvdid is None:
        dst.dvdid = keep_dvdid


def parse_data(movie: MovieInfo):
    """解析指定番号的影片数据（候选结果先放入独立对象，校验编号匹配后才写回）"""
    requested_cid = movie.cid
    default_url = f'{base_url}/digital/videoa/-/detail/=/cid={requested_cid}/'
    try:
        r0 = request.get(default_url, delay_raise=True)
    except (RequestConnectionError, Timeout):
        # 新版详情页在独立子域上。仍使用正常的证书校验访问主站搜索页。
        logger.debug('FANZA 详情页连接失败，尝试主站精确搜索', exc_info=True)
        r0 = None
    if r0 is not None and r0.status_code != 404:
        if r0.status_code >= 400:
            r0.raise_for_status()
        html = resp2html_wrapper(r0)
        candidate = MovieInfo(cid=requested_cid)
        try:
            parse_videoa_page(candidate, html)
        except _DynamicPage:
            pass  # 空的动态页面没有影片数据，继续在搜索结果中匹配。
        else:
            _accept(candidate, movie, default_url)
            return

    last_error = None
    for item in get_urls_of_cid(requested_cid):
        parser = globals().get(f"parse_{item['type']}_page")
        row = item.get('metadata')
        candidate = MovieInfo(cid=requested_cid)
        try:
            if row and (item['product'] == 'digital' or parser is None):
                _from_search(candidate, row)
            elif parser:
                parser(candidate, resp2html_wrapper(request.get(item['url'])))
            else:
                continue
            _accept(candidate, movie, item['url'])
            return
        except Exception as exc:
            last_error = exc
            logger.debug("FANZA 候选解析失败: %s", item['url'], exc_info=True)
    if last_error:
        raise last_error
    raise MovieNotFoundError(__name__, requested_cid)


def _accept(candidate, movie, url):
    if (candidate.cid or '').strip().lower() != movie.cid.strip().lower():
        raise WebsiteError(f'FANZA详情页cid与请求不一致: {candidate.cid} != {movie.cid}')
    _copy_info(candidate, movie)
    movie.url = url


def _required(html, xpath, name):
    matches = html.xpath(xpath)
    if not matches:
        raise WebsiteError(f'FANZA 详情页缺少{name}')
    return matches[0]


def _score_from_rating_img(score_img: str):
    """从评分图片文件名解析十分制评分，例如 /ratings/45.gif -> 9.00"""
    match = re.search(r'(\d+)', os.path.basename(score_img))
    if not match:
        return None
    return f'{int(match.group(1)) / 5:.2f}'


class _DynamicPage(WebsiteError):
    """新版详情页只提供前端应用外壳。"""


def parse_videoa_page(movie: MovieInfo, html):
    """解析AV影片的页面布局"""
    requested_cid = movie.cid
    if html.xpath('//script[contains(., "__next_f.push")]') and not html.xpath('//div[@class="hreview"]/h1'):
        raise _DynamicPage('FANZA 仅返回动态页面')
    title = _required(html, "//div[@class='hreview']/h1/text()", '标题')
    # 注意: 浏览器在渲染时会自动加上了'tbody'字段，但是原始html网页中并没有，因此xpath解析时还是要按原始网页的来
    container = _required(html, "//table[@class='mg-b12']/tr/td", '详情表格')
    cover = _required(container, "//div[@id='sample-video']/a/@href", '封面')
    # 采用'配信開始日'作为发布日期: https://www.zhihu.com/question/57513172/answer/153219083
    date_tag = container.xpath("//td[text()='配信開始日：']/following-sibling::td/text()")
    if date_tag:
        movie.publish_date = date_tag[0].strip().replace('/', '-')
    duration_str = container.xpath("string(//td[text()='収録時間：']/following-sibling::td)").strip()
    match = re.search(r'\d+', duration_str)
    if match:
        movie.duration = match.group(0)
    # 女优、导演、系列：字段不存在时，匹配将得到空列表。暂未发现有名字不显示在a标签中的情况
    actress = container.xpath("//span[@id='performer']/a/text()")
    director_tag = container.xpath("//td[text()='監督：']/following-sibling::td/a/text()")
    if director_tag:
        movie.director = director_tag[0].strip()
    serial_tag = container.xpath("//td[text()='シリーズ：']/following-sibling::td/a/text()")
    if serial_tag:
        movie.serial = serial_tag[0].strip()
    producer_tag = container.xpath("//td[text()='メーカー：']/following-sibling::td/a/text()")
    if producer_tag:
        movie.producer = producer_tag[0].strip()
    # label: 大意是某个系列策划用同样的番号，例如ABS打头的番号label是'ABSOLUTELY PERFECT'，暂时用不到
    # label_tag = container.xpath("//td[text()='レーベル：']/following-sibling::td/a/text()")
    # if label_tag:
    #     label = label_tag[0].strip()
    # fanza会把促销信息也写进genre……因此要根据tag指向的链接类型进行筛选
    genre_tags = container.xpath("//td[text()='ジャンル：']/following-sibling::td/a[contains(@href,'?keyword=') or contains(@href,'article=keyword')]")
    genre, genre_id = [], []
    for tag in genre_tags:
        genre.append(tag.text.strip())
        genre_id.append(tag.get('href').split('=')[-1].strip('/'))
    cid = _required(container, "//td[text()='品番：']/following-sibling::td/text()", '品番').strip()
    plot = container.xpath("string(//div[contains(@class, 'mg-b20 lh4')])").strip() or None
    preview_pics = container.xpath("//a[@name='sample-image']/img/@src")
    score_tag = container.xpath("//p[@class='d-review__average']/strong/text()")
    if score_tag:
        match = re.search(r'\d+(?:\.\d+)?', score_tag[0])
        if match:
            score = float(match.group()) * 2
            movie.score = f'{score:.2f}'
    else:
        score_img = container.xpath("//td[text()='平均評価：']/following-sibling::td/img/@src")
        if score_img:
            score = _score_from_rating_img(score_img[0])
            if score is not None:
                movie.score = score
    
    if Cfg().crawler.hardworking:
        # 预览视频是动态加载的，不在静态网页中，属于可选字段；失败不影响已解析的字段
        video_url = f'{base_url}/service/digitalapi/-/html5_player/=/cid={requested_cid or cid}'
        try:
            html2 = request.get_html(video_url)
            # 目前用到js脚本的地方不多，所以不使用专门的js求值模块，先用正则提取文本然后用json解析数据
            scripts = html2.xpath("//script[contains(text(),'getElementById(\"dmmplayer\")')]/text()")
            if not scripts:
                logger.debug('预览页未找到 dmmplayer 脚本，跳过预览视频解析')
            else:
                script = scripts[0].strip()
                match = re.search(r'\{.*\}', script)
                data = json.loads(match.group())
                video_url = data.get('src')
                if video_url and video_url.startswith('//'):
                    video_url = 'https:' + video_url
                movie.preview_video = video_url
        except Exception as e:
            logger.warning(f'解析预览视频失败（已忽略）: {e}')

    movie.cid = cid
    movie.title = title
    movie.cover = cover
    movie.actress = actress
    movie.genre = genre
    movie.genre_id = genre_id
    movie.plot = plot
    movie.preview_pics = preview_pics
    movie.uncensored = False    # 服务器在日本且面向日本国内公开发售，不会包含无码片


def parse_anime_page(movie: MovieInfo, html):
    """解析动画影片的页面布局"""
    title = _required(html, "//h1[@id='title']/text()", '标题')
    container = _required(html, "//table[@class='mg-b12']/tr/td", '详情表格')
    cover = _required(container, "//img[@name='package-image']/@src", '封面')
    date_str = _required(container, "//td[text()='発売日：']/following-sibling::td/text()", '发行日期').strip()
    publish_date = date_str.replace('/', '-')
    duration_tag = container.xpath("//td[text()='収録時間：']/following-sibling::td/text()")
    if duration_tag:
        movie.duration = duration_tag[0].strip().replace('分', '')
    serial_tag = container.xpath("//td[text()='シリーズ：']/following-sibling::td/a/text()")
    if serial_tag:
        movie.serial = serial_tag[0].strip()
    producer_tag = container.xpath("//td[text()='メーカー：']/following-sibling::td/a/text()")
    if producer_tag:
        movie.producer = producer_tag[0].strip()
    genre_tags = container.xpath("//td[text()='ジャンル：']/following-sibling::td/a[contains(@href,'article=keyword')]")
    genre, genre_id = [], []
    for tag in genre_tags:
        genre.append(tag.text.strip())
        genre_id.append(tag.get('href').split('=')[-1].strip('/'))
    cid = _required(container, "//td[text()='品番：']/following-sibling::td/text()", '品番').strip()
    plot = container.xpath("string(//div[@class='mg-b20 lh4']/p)").strip() or None
    preview_pics = container.xpath("//a[@name='sample-image']/img/@data-lazy")
    score_img = container.xpath("//td[text()='平均評価：']/following-sibling::td/img/@src")

    movie.cid = cid
    movie.title = title
    movie.cover = cover
    movie.publish_date = publish_date
    movie.genre = genre
    movie.genre_id = genre_id
    movie.plot = plot
    if score_img:
        score = _score_from_rating_img(score_img[0])
        if score is not None:
            movie.score = score
    movie.preview_pics = preview_pics
    movie.uncensored = False    # 服务器在日本且面向日本国内公开发售，不会包含无码片


# parse_dvd_page = parse_videoa_page    # 118wtktabf067
parse_ppr_page = parse_videoa_page
parse_nikkatsu_page = parse_videoa_page
parse_doujin_page = parse_anime_page


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)
    logger.root.handlers[1].level = logging.DEBUG

    movie = MovieInfo(cid='d_aisoft3356')
    try:
        parse_data(movie)
        print(movie)
    except CrawlerError as e:
        logger.error(e, exc_info=1)
