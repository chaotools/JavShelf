import os
import subprocess

import pytest


def test_javsp_exe_help():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dist_dir = os.path.join(root, 'dist_fixed')
    exe = os.path.join(dist_dir, 'JavSP.exe')
    if not os.path.exists(exe):
        pytest.skip('dist_fixed/JavSP.exe 尚未构建')
    r = subprocess.run([exe, '-h'], cwd=dist_dir, capture_output=True, timeout=60)
    assert r.returncode == 0
