"""C+ 发布前解释器检查：仅接受标准 CPython 3.14.11 常规 GIL 构建（64 位）。

用法：
    python tools/check_runtime.py [--json]

检查项：实现（CPython）、精确三段版本、Py_GIL_DISABLED/运行时 GIL 状态、64 位架构。
失败时退出码非 0，错误信息同时包含期望版本与当前版本/构建信息。
"""
from __future__ import annotations

import argparse
import json
import platform
import struct
import sys
import sysconfig

EXPECTED_VERSION = (3, 14, 11)
EXPECTED_VERSION_TEXT = '3.14.11'
EXPECTED_IMPLEMENTATION = 'cpython'
SUPPORTED_MACHINES = ('amd64', 'x86_64', 'arm64', 'aarch64')


def _version_text(version_info):
    return '.'.join(str(part) for part in tuple(version_info)[:3])


def evaluate_runtime(*, version_info=None, implementation=None, gil_disabled=None,
                     gil_enabled=None, machine=None, pointer_bits=None,
                     executable=None):
    """检查解释器并返回结构化结果；参数可注入以便对 3.12/3.15/自由线程做反例测试。"""
    if version_info is None:
        version_info = sys.version_info[:3]
    current_version = _version_text(version_info)
    impl = implementation if implementation is not None else sys.implementation.name
    config_gil = (sysconfig.get_config_var('Py_GIL_DISABLED')
                  if gil_disabled is None else gil_disabled)
    if gil_enabled is None:
        runtime_gil = getattr(sys, '_is_gil_enabled', None)
        gil_enabled = bool(runtime_gil()) if callable(runtime_gil) else True
    if machine is None:
        machine = platform.machine()
    if pointer_bits is None:
        pointer_bits = struct.calcsize('P') * 8
    if executable is None:
        executable = sys.executable
    freethreaded = bool(config_gil) or gil_enabled is False
    current_text = f'{impl} {current_version}'
    if freethreaded:
        current_text += f' (freethreaded/Py_GIL_DISABLED={config_gil!r}, gil_enabled={gil_enabled!r})'

    errors = []
    if impl != EXPECTED_IMPLEMENTATION:
        errors.append(
            f'解释器实现不符：期望 {EXPECTED_IMPLEMENTATION} {EXPECTED_VERSION_TEXT}，当前 {current_text}')
    if tuple(version_info[:3]) != EXPECTED_VERSION:
        errors.append(
            f'Python 版本不符：期望 {EXPECTED_VERSION_TEXT}，当前 {current_text}')
    if freethreaded:
        errors.append(
            f'解释器构建不符：期望 CPython {EXPECTED_VERSION_TEXT} 常规 GIL 构建，'
            f'当前 {current_text}')
    machine_text = str(machine or '')
    if int(pointer_bits) != 64 or machine_text.lower() not in SUPPORTED_MACHINES:
        errors.append(
            f'解释器架构不符：期望 64 位 (amd64/x86_64/arm64)，当前 {machine_text} {pointer_bits} 位')
    return {
        'ok': not errors,
        'expected': {
            'implementation': EXPECTED_IMPLEMENTATION,
            'version': EXPECTED_VERSION_TEXT,
            'build': 'standard GIL (not freethreaded)',
            'bits': 64,
        },
        'current': {
            'executable': executable,
            'implementation': impl,
            'version': current_version,
            'version_info': list(tuple(version_info)[:3]),
            'machine': machine_text,
            'pointer_bits': int(pointer_bits),
            'py_gil_disabled': config_gil,
            'gil_enabled': gil_enabled,
            'freethreaded': freethreaded,
        },
        'errors': errors,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='检查 JavShelf C+ 解释器是否为 CPython 3.14.11 常规 GIL 构建')
    parser.add_argument('--json', dest='json_output', action='store_true')
    args = parser.parse_args(argv)
    result = evaluate_runtime()
    if args.json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        cur = result['current']
        print(f"解释器: {cur['executable']}")
        print(f"当前: {cur['implementation']} {cur['version']} {cur['machine']} "
              f"{cur['pointer_bits']}位 Py_GIL_DISABLED={cur['py_gil_disabled']!r} "
              f"gil_enabled={cur['gil_enabled']!r}")
        print(f"期望: CPython {EXPECTED_VERSION_TEXT} 常规 GIL 构建 64位")
        for error in result['errors']:
            print('ERROR: ' + error, file=sys.stderr)
        if result['ok']:
            print('OK: 解释器符合 CPython 3.14.11 常规 GIL 构建要求')
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
