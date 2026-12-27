"""从av-wiki抓取数据"""
import logging
from urllib.parse import urljoin


from javsp.web.base import *
from javsp.web.exceptions import *
from javsp.datatype import MovieInfo

logger = logging.getLogger(__name__)
base_url = 'https://av-wiki.net'


def parse_data(movie: MovieInfo):
    """从网页抓取并解析指定番号的数据
    Args:
        movie (MovieInfo): 要解析的影片信息，解析后的信息直接更新到此变量内
    """
    url = f'{base_url}/{movie.dvdid}'
    resp = request_get(url, delay_raise=True)
    if resp.status_code == 404:
        raise MovieNotFoundError(__name__, movie.dvdid)
    resp.raise_for_status()
    html = resp2html(resp)
    sections = html.xpath("//section[contains(concat(' ',normalize-space(@class),' '),' article-body ')]")
    if not sections:
        if html.xpath("//title[contains(.,'请稍候') or contains(.,'Just a moment')]") or '正在验证您的请求' in html.text_content():
            raise SiteBlocked('AV-Wiki 返回验证页')
        raise WebsiteError('AV-Wiki 缺少正文')
    body = sections[0]
    title = body.xpath("normalize-space((./div/p)[1])").removeprefix(f"【{movie.dvdid}】").strip()
    info = body.xpath(".//dl[contains(@class,'dltable')]")
    if not title or not info:
        raise WebsiteError('AV-Wiki 缺少标题或信息表')
    data = {}
    for dt in info[0].xpath('dt'):
        key = dt.text_content().strip()
        dd = dt.getnext()
        if dd is None or dd.tag != 'dd':
            continue
        values = [a.text_content().strip() for a in dd.xpath('.//a') if a.text_content().strip()]
        if not values and dd.text_content().strip():
            values = [dd.text_content().strip()]
        if values:
            data[key] = values if key == 'AV女優名' else values[0]
    dvdid = data.get('メーカー品番', movie.dvdid)
    if dvdid.upper() != movie.dvdid.upper():
        raise WebsiteError('AV-Wiki 品番不匹配')

    covers = html.xpath("//header//a[contains(@class,'image-link-border')]//img")
    if covers:
        img = covers[0]
        sizes = {}
        for spec in (img.get('data-srcset') or img.get('srcset') or '').split(','):
            fields = spec.split()
            if len(fields) == 2 and fields[1].endswith('w') and fields[1][:-1].isdigit():
                sizes[int(fields[1][:-1])] = fields[0]
        cover = sizes[max(sizes)] if sizes else img.get('data-src') or img.get('src')
    else:
        cover = html.xpath("string(//meta[@property='og:image']/@content)")
    movie.cover = urljoin(resp.url, cover) if cover else None
    movie.url = url
    movie.dvdid = dvdid
    movie.producer = data.get('メーカー')
    movie.actress = data.get('AV女優名')
    movie.serial = data.get('シリーズ')
    movie.publish_date = data.get('配信開始日')
    movie.title = title
    movie.uncensored = False    # 服务器在日本且面向日本国内公开发售，不会包含无码片


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)

    movie = MovieInfo('259LUXU-593')
    try:
        parse_data(movie)
        print(movie)
    except CrawlerError as e:
        logger.error(e, exc_info=1)
