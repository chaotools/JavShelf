"""联网故障的最小重现，不依赖外部站点或账号。"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import requests
from lxml.html import fromstring

from javsp.config import Cfg
from javsp.datatype import MovieInfo
from javsp.web import arzon, avwiki, base, fanza, fc2, proxyfree
from javsp.web.exceptions import MovieNotFoundError, SiteBlocked, WebsiteError


def response(text, status=200, url='https://example.org/'):
    r = requests.Response()
    r.status_code = status
    r._content = text.encode()
    r.url = url
    return r


def search_response(rows):
    data = json.dumps({'backendResponse': {'contents': {'data': rows}}})
    return response(''.join('<script>self.__next_f.push(' + json.dumps([1, chunk]) + ')</script>'
                            for chunk in (data[:20], data[20:])))


def test_fanza_modern_search_requires_exact_id_and_uses_no_external_links(monkeypatch):
    shell = response('<html><script>self.__next_f.push([1,"empty"])</script></html>')
    record = dict(content_id='abc123', title='正确标题', thumbnail_image_url='https://pics.dmm.co.jp/cover.jpg',
                  detail_url='https://video.dmm.co.jp/av/content/?id=abc123&i3_ref=search',
                  makers=['Studio'], rate=4.5, release_announcement='配信日：2025/2/3')
    results = search_response([
        dict(record, content_id='abc1234', title='其他'),
        dict(record, detail_url='https://other.example/av/content/?id=abc123', title='外部'),
        dict(record, detail_url='https://video.dmm.co.jp/av/content/?id=abc1234', title='不匹配'),
        record])
    monkeypatch.setattr(fanza.request, 'get', lambda url, **kw: results if '/search/' in url else shell)
    info = MovieInfo(cid='abc123')
    fanza.parse_data(info)
    assert (info.title, info.producer, info.score) == ('正确标题', 'Studio', '9.00')
    assert info.url == 'https://video.dmm.co.jp/av/content/?id=abc123'
    assert info.cover == record['thumbnail_image_url']
    assert info.publish_date == '2025-02-03'
    assert info.plot is None


def test_fanza_no_match_and_invalid_page(monkeypatch):
    monkeypatch.setattr(fanza.request, 'get', lambda *a, **kw: search_response([]))
    with pytest.raises(MovieNotFoundError):
        fanza.get_urls_of_cid('none')
    with pytest.raises(WebsiteError, match='标题'):
        fanza.parse_videoa_page(MovieInfo(cid='none'), fromstring('<div/>'))


def test_avwiki_no_citation_and_lazy_cover(monkeypatch):
    page = response('''<header><a class="image-link-border"><img data-srcset="a.jpg 200w,b.jpg 800w"></a></header>
        <section class="article-body live"><div><p>【ABC-123】标题</p></div>
        <dl class="dltable"><dt>メーカー品番</dt><dd>ABC-123</dd>
        <dt>メーカー</dt><dd><a><b>ABC</b></a></dd></dl></section>''')
    monkeypatch.setattr(avwiki, 'request_get', lambda *a, **kw: page)
    info = MovieInfo('ABC-123')
    avwiki.parse_data(info)
    assert (info.title, info.cover, info.producer) == ('标题', 'https://example.org/b.jpg', 'ABC')


def test_verification_and_parked_domain_do_not_look_like_empty_results(monkeypatch):
    monkeypatch.setattr(avwiki, 'request_get', lambda *a, **kw: response('<title>请稍候…</title>'))
    with pytest.raises(SiteBlocked):
        avwiki.parse_data(MovieInfo('ABC-123'))
    with pytest.raises(WebsiteError, match='停放'):
        arzon.check_response(response('<script src="https://assets.abovedomains.com/javascript/forsale.min.js"></script>'))


@pytest.mark.parametrize('date, expected', [('', None), ('<span>2025/2/9</span>', '2025-02-09')])
def test_fc2_missing_optional_fields(monkeypatch, date, expected):
    page = response(f'''<div class="items_article_left">
        <div class="items_article_headerInfo"><h3>标题</h3></div>
        <div class="items_article_MainitemThumb"><span><img src="/img.jpg"/></span></div>
        <div class="items_article_Releasedate">{date}</div></div>''')
    monkeypatch.setitem(vars(Cfg().crawler), 'hardworking', True)
    monkeypatch.setattr(fc2, 'request_get', lambda url: page)
    monkeypatch.setattr(fc2, 'get_movie_score', lambda _: None)
    info = MovieInfo('FC2-123')
    fc2.parse_data(info)
    assert info.publish_date == expected
    assert info.title == '标题' and info.cover == 'https://example.org/img.jpg'
    assert info.duration is info.preview_video is None


def test_proxyfree_changed_github_class_and_http_errors(monkeypatch):
    doc = fromstring('<div class="p-note user-profile-bio tmp-mb-3">== e100k ==</div>')
    monkeypatch.setattr(proxyfree, 'get_html', lambda url: doc)
    assert proxyfree._get_javlib_urls() == ['https://www.e100k.com']
    monkeypatch.setattr(base.requests, 'get', lambda *a, **kw: response('blocked', 403))
    assert not base.is_connectable('https://example.org/')


def test_network_harness_never_treats_exceptions_as_valid_data(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('check_live', Path(__file__).parents[1] / 'test_crawlers.py')
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    spec.loader.exec_module(mod)
    test_data = tmp_path / 'sample.json'
    test_data.write_text('{"dvdid":"ABC-123"}', encoding='utf-8')
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    for error in (requests.ReadTimeout(), WebsiteError('bad page'), SiteBlocked('blocked')):
        def fail(info):
            raise error
        monkeypatch.setattr(avwiki, 'parse_data', fail)
        with pytest.raises(type(error)):
            mod.test_crawler(('ABC-123', 'avwiki', str(test_data)))


@pytest.mark.parametrize('snippet, expected', [
    ('<div class="items_article_ReleaseDate"><time datetime="2017-11-30"></time></div>', '2017-11-30'),
    ('<div class="items_article_left"><span>販売日：</span><b>2017年11月30日</b></div>', '2017-11-30'),
    ('<script type="application/ld+json">{"@type":"VideoObject","datePublished":"2024-02-29T12:00:00Z"}</script>', '2024-02-29'),
    ('<meta itemprop="datePublished" content="2025-02-29"/>', None),
    ('<div class="items_article_left">Review: 2018/01/01</div>', None),
])
def test_fc2_verified_publication_dates(snippet, expected):
    assert fc2._publish_date(fromstring(snippet)) == expected


def test_cover_cdn_equivalence_is_specific(monkeypatch):
    spec = importlib.util.spec_from_file_location('check_live', Path(__file__).parents[1] / 'test_crawlers.py')
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    spec.loader.exec_module(mod)
    original = 'https://pics.dmm.co.jp/digital/video/abc/abcpl.jpg'
    cdn = 'https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc/abcpl.jpg?f=webp'
    assert mod._dmm_cover(cdn) == original
    assert mod._dmm_cover(cdn.replace('abcpl', 'xyzpl')) != original
    assert mod._dmm_cover(cdn.replace('dmm.co.jp', 'example.org')) != original
