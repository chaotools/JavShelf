import os
import sys
import sysconfig
from glob import glob
from typing import List, Tuple
from cx_Freeze import setup, Executable
from javshelf import __version__

# C+：仅允许使用 CPython 3.14.11 常规 GIL 构建执行冻结打包
if sys.version_info[:3] != (3, 14, 11) or sysconfig.get_config_var('Py_GIL_DISABLED'):
    raise SystemExit(
        f'冻结打包需要 CPython 3.14.11 常规 GIL 构建，当前为 {sys.version.split()[0]} '
        f'(Py_GIL_DISABLED={sysconfig.get_config_var("Py_GIL_DISABLED")!r})')

# https://github.com/marcelotduarte/cx_Freeze/issues/1288
base = None

proj_root = os.path.abspath(os.path.dirname(__file__))

include_files: List[Tuple[str, str]] = [
    (os.path.join(proj_root, 'config.yml'), 'config.yml'),
    (os.path.join(proj_root, 'data'), 'data'),
    *((os.path.join(proj_root, 'image', name), 'image/' + name)
      for name in ('JavShelf.ico', 'sub_mark.png', 'unc_mark.png')),
]

# 配置/数据/图标资源缺失时立即失败，避免构建出启动即缺资源的产物
for _source, _target in include_files:
    if not os.path.exists(_source):
        raise SystemExit(f'冻结打包缺少必需资源: {_source} -> {_target}')

# pywin32 的 win32crypt.pyd 依赖 pywin32_system32 下的 DLL，cx_Freeze 不会自动带上
_pywin32_dir = os.path.join(sysconfig.get_paths().get('purelib', ''), 'pywin32_system32')
if os.path.isdir(_pywin32_dir):
    for dll in glob(os.path.join(_pywin32_dir, 'pywintypes*.dll')) + glob(os.path.join(_pywin32_dir, 'pythoncom*.dll')):
        name = os.path.basename(dll)
        include_files.append((dll, os.path.join('lib', name)))
        include_files.append((dll, name))

# 显式覆盖动态导入模块与关键包：
# - 抓取器通过 __import__('javsp.web.' + name) 动态加载
# - 维护/执行器/计划/恢复等通过函数内 import 加载
# - 裁剪适配器延迟导入可选 slimeface（不打包 slimeface 本体，禁用引擎不影响启动）
includes = []
for _pkg in ('javsp.web', 'javsp.crawler', 'javsp.core', 'javsp.cropper',
             'javsp.library', 'javsp.services', 'javsp.storage', 'javsp.storage.migrations'):
    _dir = os.path.join(proj_root, *_pkg.split('.'))
    if not os.path.isdir(_dir):
        raise SystemExit(f'冻结打包缺少包目录: {_dir}')
    for _file in sorted(os.listdir(_dir)):
        _name, _ext = os.path.splitext(_file)
        if _ext == '.py' and _name != '__init__':
            includes.append(f'{_pkg}.{_name}')

# 关键入口/适配模块显式保留，防止分析遗漏
for _required in (
    'javsp.crawler.strategy',
    'javsp.core.pipeline',
    'javsp.core.scheduler',
    'javsp.core.recovery',
    'javsp.core.transaction',
    'javsp.library.maintenance',
    'javsp.library.executor',
    'javsp.cropper.slimeface_crop',
):
    if _required not in includes:
        includes.append(_required)

packages = [
    'pendulum',  # pydantic_extra_types depends on pendulum
    'javsp',
    'javsp.crawler',
    'javsp.cropper',
    'javsp.core',
    'javsp.library',
    'javsp.services',
    'javsp.storage',
    'javsp.storage.migrations',
    'javsp.web',
]

build_exe = {
    'include_files': include_files,
    'includes': includes,
    'excludes': ['unittest', 'pytest', '_pytest', 'slimeface'],
    'packages': packages,
    # 随产物携带 MSVC 运行库，便于在未安装 VC 运行时的干净机器运行
    'include_msvcr': True,
}

javsp = Executable(
    './javsp/__main__.py',
    target_name='JavShelf',
    base=base,
    icon='./image/JavShelf.ico',
)

javsp_gui = Executable(
    './javsp/gui.py',
    target_name='JavShelf-GUI',
    base='gui',
    icon='./image/JavShelf.ico',
)

# 将 setuptools 临时元数据留在 build 内，避免覆盖 Poetry 安装的动态版本。
os.makedirs('build', exist_ok=True)
setup(
    name='JavShelf',
    version=__version__,
    description='JavShelf 影片整理与媒体库维护',
    author='chaotools',
    options={'build_exe': build_exe, 'egg_info': {'egg_base': 'build'}},
    executables=[javsp, javsp_gui],
)
