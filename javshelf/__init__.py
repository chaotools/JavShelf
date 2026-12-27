"""JavShelf 产品入口。现有 javsp 模块继续提供兼容的业务接口。"""
import sys
from importlib.metadata import PackageNotFoundError, version

if getattr(sys, 'frozen', False):
    from BUILD_CONSTANTS import BUILD_RELEASE_STRING as __version__
else:
    try:
        __version__ = version('javshelf')
    except PackageNotFoundError:
        __version__ = '0.0.0'
