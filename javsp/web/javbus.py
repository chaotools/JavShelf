"""从JavBus抓取数据"""
import logging


from javsp.web.base import *
from javsp.web.exceptions import *
from javsp.func import *
from javsp.config import Cfg, CrawlerID
from javsp.datatype import MovieInfo, GenreMap


logger = logging.getLogger(__name__)
genre_map = GenreMap('data/genre_javbus.csv')
permanent_url = 'https://www.javbus.com'
if Cfg().network.proxy_server is not None:
    base_url = permanent_url
else:
    base_url = str(Cfg().network.proxy_free.get(CrawlerID.javbus, permanent_url)).rstrip('/')


def parse_data(movie: MovieInfo):
    """从网页抓取并解析指定番号的数据
    Args:
        movie (MovieInfo): 要解析的影片信息，解析后的信息直接更新到此变量内
    """
    url = f'{base_url}/{movie.dvdid}'
    resp = request_get(url, delay_raise=True)
    # 站点未收到合适的 Accept-Language 等请求头时会302跳转到年龄验证/人机验证页
    if 'driver-verify' in resp.url or 'Age Verification' in resp.text[:3000]:
        raise SiteBlocked('JavBus: 触发了站点的年龄验证/人机验证，请稍后重试或更换网络')
    if resp.status_code == 404:
        raise MovieNotFoundError(__name__, movie.dvdid)
    if resp.status_code >= 400:
        resp.raise_for_status()
    html = resp2html(resp)
    # 引入登录验证后状态码不再准确，因此还要额外通过检测标题来确认是否发生了404
    page_title = html.xpath('/html/head/title/text()')
    if page_title and page_title[0].startswith('404 Page Not Found!'):
        raise MovieNotFoundError(__name__, movie.dvdid)

    containers = html.xpath("//div[@class='container']")
    if not containers:
        raise WebsiteError(f'JavBus: 页面结构异常（可能触发了验证或站点改版）: {url}')
    container = containers[0]
    title_tags = container.xpath("h3/text()")
    cover_tags = container.xpath("//a[@class='bigImage']/img/@src")
    info_tags = container.xpath("//div[@class='col-md-3 info']")
    if not title_tags or not cover_tags or not info_tags:
        raise WebsiteError(f'JavBus: 页面内容不完整（可能触发了验证或站点改版）: {url}')
    title = title_tags[0]
    cover = cover_tags[0]
    preview_pics = container.xpath("//div[@id='sample-waterfall']/a/@href")
    info = info_tags[0]
    dvdid_tags = info.xpath("p/span[text()='識別碼:']")
    if not dvdid_tags:
        raise WebsiteError(f'JavBus: 页面缺少番号信息（可能触发了验证或站点改版）: {url}')
    dvdid = dvdid_tags[0].getnext().text.strip()
    publish_tags = info.xpath("p/span[text()='發行日期:']")
    publish_date = publish_tags[0].tail.strip() if publish_tags and publish_tags[0].tail else ''
    duration_tags = info.xpath("p/span[text()='長度:']")
    duration = duration_tags[0].tail.replace('分鐘', '').strip() if duration_tags and duration_tags[0].tail else ''
    director_tag = info.xpath("p/span[text()='導演:']")
    if director_tag:    # xpath没有匹配时将得到空列表
        movie.director = director_tag[0].getnext().text.strip()
    producer_tag = info.xpath("p/span[text()='製作商:']")
    if producer_tag:
        text = producer_tag[0].getnext().text
        if text:
            movie.producer = text.strip()
    publisher_tag = info.xpath("p/span[text()='發行商:']")
    if publisher_tag:
        movie.publisher = publisher_tag[0].getnext().text.strip()
    serial_tag = info.xpath("p/span[text()='系列:']")
    if serial_tag:
        movie.serial = serial_tag[0].getnext().text
    # genre, genre_id
    genre_tags = info.xpath("//span[@class='genre']/label/a")
    genre, genre_id = [], []
    for tag in genre_tags:
        tag_url = tag.get('href')
        pre_id = tag_url.split('/')[-1]
        genre.append(tag.text)
        if 'uncensored' in tag_url:
            movie.uncensored = True
            genre_id.append('uncensored-' + pre_id)
        else:
            if movie.uncensored is None:
                movie.uncensored = False
            genre_id.append(pre_id)
    # JavBus的磁力链接是依赖js脚本加载的，无法通过静态网页来解析
    # actress, actress_pics
    actress, actress_pics = [], {}
    actress_tags = html.xpath("//a[@class='avatar-box']/div/img")
    for tag in actress_tags:
        name = tag.get('title')
        pic_url = tag.get('src')
        if not name:
            continue
        actress.append(name)
        if pic_url and not pic_url.endswith('nowprinting.gif'):     # 略过默认的头像
            actress_pics[name] = pic_url
    # 整理数据并更新movie的相应属性
    movie.url = f'{permanent_url}/{movie.dvdid}'
    movie.dvdid = dvdid
    movie.title = title.replace(dvdid, '').strip()
    movie.cover = cover
    movie.preview_pics = preview_pics
    if publish_date != '0000-00-00':    # 丢弃无效的发布日期
        movie.publish_date = publish_date
    movie.duration = duration if duration.isdigit() and int(duration) else None
    movie.genre = genre
    movie.genre_id = genre_id
    movie.actress = actress
    movie.actress_pics = actress_pics


def parse_clean_data(movie: MovieInfo):
    """解析指定番号的影片数据并进行清洗"""
    parse_data(movie)
    movie.genre_norm = genre_map.map(movie.genre_id)
    movie.genre_id = None   # 没有别的地方需要再用到，清空genre id（暗示已经完成转换）


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)
    logger.root.handlers[1].level = logging.DEBUG

    movie = MovieInfo('NANP-030')
    try:
        parse_clean_data(movie)
        print(movie)
    except CrawlerError as e:
        logger.error(e, exc_info=1)
