import os
import sysconfig
from glob import glob
from typing import List, Tuple
from cx_Freeze import setup, Executable

# https://github.com/marcelotduarte/cx_Freeze/issues/1288
base = None

proj_root = os.path.abspath(os.path.dirname(__file__))


include_files: List[Tuple[str, str]] = [
    (f'{proj_root}/config.yml', 'config.yml'),
    (f'{proj_root}/data', 'data'),
    (f'{proj_root}/image', 'image')
]

# pywin32 的 win32crypt.pyd 依赖 pywin32_system32 下的 DLL，cx_Freeze 不会自动带上
_pywin32_dir = os.path.join(sysconfig.get_paths().get('purelib', ''), 'pywin32_system32')
if os.path.isdir(_pywin32_dir):
    for dll in glob(os.path.join(_pywin32_dir, 'pywintypes*.dll')) + glob(os.path.join(_pywin32_dir, 'pythoncom*.dll')):
        name = os.path.basename(dll)
        include_files.append((dll, os.path.join('lib', name)))
        include_files.append((dll, name))

includes = []

for file in os.listdir('javsp/web'):
    name, ext = os.path.splitext(file)
    if ext == '.py':
        includes.append('javsp.web.' + name)

packages = [ 
    'pendulum' # pydantic_extra_types depends on pendulum
]

build_exe = {
    'include_files': include_files,
    'includes': includes,
    'excludes': ['unittest'],
    'packages': packages,
}

javsp = Executable(
    './javsp/__main__.py', 
    target_name='JavSP', 
    base=base,
    icon='./image/JavSP.ico',
)

javsp_gui = Executable(
    './javsp/gui.py',
    target_name='JavSP-GUI',
    base='gui',
    icon='./image/JavSP.ico',
)

setup(
    name='JavSP',
    options = {'build_exe': build_exe}, 
    executables=[javsp, javsp_gui]
)

