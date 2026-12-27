import os
import sys
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from javsp.web.proxyfree import *


@pytest.mark.parametrize('site', ['javlib', 'javdb'])
def test_get_url(site):
    assert get_proxy_free_url(site), f'{site} 未发现可用地址'


def test_get_url_with_prefer():
    prefer_url = 'https://www.baidu.com'
    assert prefer_url == get_proxy_free_url('javlib', prefer_url)

if __name__ == "__main__":
    print(get_proxy_free_url('javlib'))
