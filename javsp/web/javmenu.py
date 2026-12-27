"""从JavMenu抓取数据"""
import logging


from javsp.web.base import Request, resp2html
from javsp.web.exceptions import *
from javsp.datatype import MovieInfo


request = Request()

logger = logging.getLogger(__name__)
base_url = 'https://javmenu.com'


def _text_after_label(info, labels):
    """在信息卡片中查找以指定文本开头的标签，并返回其后的值"""
    for label in labels:
        tags = info.xpath(f".//span[contains(text(), '{label}')]")
        if tags:
            nxt = tags[0].getnext()
            if nxt is not None:
                text = nxt.text_content().strip()
                if text:
                    return text
    return None


def parse_data(movie: MovieInfo):
    """从网页抓取并解析指定番号的数据
    Args:
        movie (MovieInfo): 要解析的影片信息，解析后的信息直接更新到此变量内
    """
    url = f'{base_url}/{movie.dvdid}'
    # 默认入口随地域切换简繁，显式请求简体，持久化仍使用无语言前缀的地址。
    r = request.get(f'{base_url}/zh/{movie.dvdid}')
    # 找不到影片时会被重定向到主页，能正常打开时地址中会保留番号（可能附带语言前缀）
    if movie.dvdid.lower() not in r.url.lower():
        raise MovieNotFoundError(__name__, movie.dvdid)

    html = resp2html(r)
    title_tags = html.xpath("//h1/strong/text()") or html.xpath("//h1/text()")
    if not title_tags:
        raise MovieNotFoundError(__name__, movie.dvdid)
    title = title_tags[0]
    # 站点会在标题里插入广告词
    for suffix in (' 免費AV在線看', ' 免费AV在线看', ' 免費在線看', ' 免费在线看', '  | JAV目錄大全 | 每日更新'):
        title = title.replace(suffix, '')
    title = title.replace(movie.dvdid, '').strip()

    cover_candidates = (
        html.xpath("//div[@class='single-video']//video/@poster")
        or html.xpath("//meta[@property='og:image']/@content")
        or html.xpath("//div[@class='single-video']//img/@src")
        or html.xpath("//div[@class='single-video']//video/@data-poster")
    )
    # 过滤掉无封面时使用的占位图
    cover_candidates = [u.strip() for u in cover_candidates
                        if u and u.strip() and 'no_preview' not in u and 'loading' not in u]
    movie.cover = cover_candidates[0] if cover_candidates else None

    info = html.xpath("//div[@class='card-body']")
    info = info[0] if info else html

    publish_date = _text_after_label(info, ['發佈於', '发佈于', '發行日期', '发行日期', '日期'])
    duration = _text_after_label(info, ['時長', '时长'])
    if duration:
        duration = duration.replace('分鐘', '').replace('分钟', '').strip()
    producer = info.xpath(".//div[contains(@class,'maker')]//a//text()") \
        or info.xpath(".//span[contains(text(), '製作') or contains(text(), '制作')]/following-sibling::a//text()")
    publisher = info.xpath(".//div[contains(@class,'publisher')]//a//text()") \
        or info.xpath(".//span[contains(text(), '出版') or contains(text(), '發行')]/following-sibling::a//text()")
    director = info.xpath(".//div[contains(@class,'director')]//a//text()") \
        or info.xpath(".//span[contains(text(), '導演') or contains(text(), '导演')]/following-sibling::a//text()")
    serial = info.xpath(".//div[contains(@class,'series')]//a//text()") \
        or info.xpath(".//span[contains(text(), '系列')]/following-sibling::a//text()")

    producer = [t.strip() for t in producer if t.strip()]
    publisher = [t.strip() for t in publisher if t.strip()]
    director = [t.strip() for t in director if t.strip()]
    serial = [t.strip() for t in serial if t.strip()]

    genre_tags = html.xpath("//a[@class='genre']")
    genre, genre_id = [], []
    for tag in genre_tags:
        items = (tag.get('href') or '').split('/')
        pre_id = items[-3] + '/' + items[-1] if len(items) >= 3 else tag.get('href')
        genre.append(tag.text.strip())
        genre_id.append(pre_id)
    actress = [i.strip() for i in html.xpath("//div[@class='card-body']//a[contains(@class,'actress')]/text()") if i.strip()] or None

    magnet_table = html.xpath("//table[contains(@class, 'magnet-table')]/tbody")
    if magnet_table:
        magnet_links = magnet_table[0].xpath("//a[starts-with(@href,'magnet:')]/@href")
        # 它的FC2数据是从JavDB抓的，JavDB更换图片服务器后它也跟上了，似乎数据更新频率还可以
        movie.magnet = [i.replace('[javdb.com]','') for i in magnet_links]
    preview_pics = html.xpath("//a[@data-fancybox='gallery']/@href")

    if (not movie.cover) and preview_pics:
        movie.cover = preview_pics[0]
    movie.url = url
    movie.title = title
    movie.preview_pics = preview_pics
    movie.publish_date = publish_date
    movie.duration = duration
    movie.genre = genre
    movie.genre_id = genre_id
    movie.actress = actress
    if producer:
        movie.producer = producer[0]
    if publisher:
        movie.publisher = publisher[0]
    if director:
        movie.director = director[0]
    if serial:
        movie.serial = serial[0]


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)
    logger.root.handlers[1].level = logging.DEBUG

    movie = MovieInfo('FC2-718323')
    try:
        parse_data(movie)
        print(movie)
    except CrawlerError as e:
        logger.error(e, exc_info=1)
