import os
import subprocess

import pytest


def test_javsp_exe_help():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [os.path.join(root, name, 'JavSP.exe') for name in ('dist_fixed', 'dist')]
    exe = next((path for path in candidates if os.path.exists(path)), None)
    if not exe:
        pytest.skip('dist_fixed/dist 下 JavSP.exe 尚未构建')
    r = subprocess.run([exe, '-h'], cwd=os.path.dirname(exe), capture_output=True, timeout=60)
    assert r.returncode == 0
