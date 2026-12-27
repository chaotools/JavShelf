"""V02：统一解释器为 CPython 3.14.11 常规 GIL 构建，发布前检查拒绝旧版/新版/自由线程。"""
import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _load_check_runtime():
    path = REPO / 'tools' / 'check_runtime.py'
    spec = importlib.util.spec_from_file_location('javsp_check_runtime', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_runtime = _load_check_runtime()


def test_accepts_standard_cpython_31411():
    result = check_runtime.evaluate_runtime(
        version_info=(3, 14, 11), implementation='cpython', gil_disabled=0,
        gil_enabled=True, machine='AMD64', pointer_bits=64, executable='py314')
    assert result['ok'] is True and result['errors'] == []
    assert result['expected']['version'] == '3.14.11'
    assert result['current']['version'] == '3.14.11'
    assert result['current']['freethreaded'] is False


@pytest.mark.parametrize('version', [(3, 12, 16), (3, 15, 3), (3, 14, 10), (3, 14, 12)])
def test_rejects_other_python_versions_with_expected_and_current(version):
    result = check_runtime.evaluate_runtime(
        version_info=version, implementation='cpython', gil_disabled=0,
        gil_enabled=True, machine='AMD64', pointer_bits=64)
    assert result['ok'] is False
    text = '\n'.join(result['errors'])
    current = '.'.join(str(v) for v in version)
    assert '3.14.11' in text and current in text


@pytest.mark.parametrize('gil_disabled,gil_enabled', [(1, False), (None, False), (1, True)])
def test_rejects_freethreaded_build(gil_disabled, gil_enabled):
    result = check_runtime.evaluate_runtime(
        version_info=(3, 14, 11), implementation='cpython', gil_disabled=gil_disabled,
        gil_enabled=gil_enabled, machine='AMD64', pointer_bits=64)
    assert result['ok'] is False
    text = '\n'.join(result['errors'])
    assert '3.14.11' in text and ('自由线程' in text or '常规 GIL' in text)
    assert result['current']['freethreaded'] is True


def test_rejects_non_cpython_and_non_64bit():
    result = check_runtime.evaluate_runtime(
        version_info=(3, 14, 11), implementation='pypy', gil_disabled=0,
        gil_enabled=True, machine='x86', pointer_bits=32)
    assert result['ok'] is False
    text = '\n'.join(result['errors'])
    assert '3.14.11' in text and 'pypy' in text and '64 位' in text


def test_project_metadata_pins_exact_python_31411():
    data = tomllib.loads((REPO / 'pyproject.toml').read_text(encoding='utf-8'))
    constraint = data['tool']['poetry']['dependencies']['python']
    assert constraint == '>=3.14.11,<3.14.12'
    assert (REPO / '.python-version').read_text(encoding='utf-8').strip() == '3.14.11'


def test_cli_reports_errors_and_json(monkeypatch, capsys):
    fake = check_runtime.evaluate_runtime(
        version_info=(3, 12, 16), implementation='cpython', gil_disabled=None,
        gil_enabled=True, machine='AMD64', pointer_bits=64)
    monkeypatch.setattr(check_runtime, 'evaluate_runtime', lambda: fake)
    assert check_runtime.main([]) == 1
    captured = capsys.readouterr()
    assert '3.14.11' in captured.err and '3.12.16' in captured.err
    assert check_runtime.main(['--json']) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload['ok'] is False and payload['current']['version'] == '3.12.16'
