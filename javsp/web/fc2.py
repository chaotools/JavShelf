"""从FC2官网抓取数据"""
import logging
import re
from urllib.parse import parse_qs, urlsplit
from requests.exceptions import RequestException


from javsp.web.base import get_html, request_get, resp2html
from javsp.web.exceptions import *
from javsp.config import Cfg
from javsp.lib import strftime_to_minutes
from javsp.datatype import MovieInfo


logger = logging.getLogger(__name__)
base_url = 'https://adult.contents.fc2.com'


def get_movie_score(fc2_id):
    """通过评论数据来计算FC2的影片评分（10分制），无法获得评分时返回None"""
    html = get_html(f'{base_url}/article/{fc2_id}/review')
    review_tags = html.xpath("//ul[@class='items_comment_headerReviewInArea']/li")
    reviews = {}
    for tag in review_tags:
        score = tag.xpath("normalize-space(div/span)")
        vote = tag.xpath("normalize-space(span)").replace(',', '')
        if score.isdigit() and vote.isdigit():
            reviews[int(score)] = int(vote)
    total_votes = sum(reviews.values())
    if (total_votes >= 2):   # 至少也该有两个人评价才有参考意义一点吧
        summary = sum([k*v for k, v in reviews.items()])
        final_score = summary / total_votes * 2   # 乘以2转换为10分制
        return final_score


def parse_data(movie: MovieInfo):
    """解析指定番号的影片数据"""
    # 去除番号中的'FC2'字样
    id_uc = movie.dvdid.upper()
    if not id_uc.startswith('FC2-'):
        raise ValueError('Invalid FC2 number: ' + movie.dvdid)
    fc2_id = id_uc.replace('FC2-', '')
    # 抓取网页
    url = f'{base_url}/article/{fc2_id}/'
    resp = request_get(url)
    if '/id.fc2.com/' in resp.url:
        raise SiteBlocked('FC2要求当前IP登录账号才可访问，请尝试更换为日本IP')
    if '/login' in resp.url:
        raise CredentialError('FC2: 官网要求登录账号才能查看影片，请改用其他抓取器（如javdb/avsox）')
    html = resp2html(resp)
    container = html.xpath("//div[@class='items_article_left']")
    if len(container) > 0:
        container = container[0]
    else:
        raise MovieNotFoundError(__name__, movie.dvdid)
    # FC2 标题增加反爬乱码，使用数组合并标题
    title_arr = container.xpath("//div[@class='items_article_headerInfo']/h3/text()")
    title = ''.join(title_arr).strip()
    thumb_pic = container.xpath("string(.//div[@class='items_article_MainitemThumb']//img/@src)")
    duration_str = container.xpath("normalize-space(.//p[@class='items_article_info'])")
    producer = container.xpath("normalize-space(.//li[normalize-space(text())='by']/a)") or None
    genre = container.xpath(".//a[@class='tag tagTag']/text()")
    date_str = container.xpath("string(.//div[contains(@class,'items_article_Releasedate')])")
    if not date_str.strip():
        date_str = html.xpath("string(//meta[@itemprop='datePublished']/@content)")
    date = re.search(r'(\d{4})[/-](\d{1,2})[/-](\d{1,2})', date_str)
    publish_date = f'{date[1]}-{date[2]:0>2}-{date[3]:0>2}' if date else None
    preview_pics = container.xpath(".//ul[@data-feed='sample-images']/li/a/@href")
    if not title or not (preview_pics or thumb_pic):
        raise WebsiteError('FC2 缺少标题或封面')
    if Cfg().crawler.hardworking:
        try:
            score = get_movie_score(fc2_id)
            if score:
                movie.score = f'{score:.2f}'
        except (RequestException, CrawlerError, ValueError):
            logger.debug('FC2 评分暂不可用', exc_info=True)
        frame = container.xpath("string(.//section[@class='items_article_Contents']/iframe/@src)")
        key = parse_qs(urlsplit(frame).query).get('ac', [None])[0]
        if key:
            try:
                result = request_get(f'{base_url}/api/v2/videos/{fc2_id}/sample?key={key}').json()
                if isinstance(result, dict):
                    movie.preview_video = result.get('path')
            except (RequestException, CrawlerError, ValueError):
                logger.debug('FC2 预览暂不可用', exc_info=True)
    else:
        classes = container.xpath("string(.//a[@class='items_article_Stars']/p/span/@class)")
        match = re.search(r'items_article_Star([0-5])\b', classes)
        if match:
            movie.score = f'{int(match[1])*2:.2f}'

    movie.dvdid = id_uc
    movie.url = url
    movie.title = title
    movie.genre = genre
    movie.producer = producer
    if re.fullmatch(r'\d+:\d{2}(?::\d{2})?', duration_str):
        movie.duration = str(strftime_to_minutes(duration_str))
    movie.publish_date = publish_date
    movie.preview_pics = preview_pics
    # FC2的封面是220x220的，和正常封面尺寸、比例都差太多。如果有预览图片，则使用第一张预览图作为封面
    if movie.preview_pics:
        movie.cover = preview_pics[0]
    else:
        movie.cover = thumb_pic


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
