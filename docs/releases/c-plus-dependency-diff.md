# C+ 依赖差异表（旧锁 → 3.14.11 正式锁）

- 旧锁：Poetry 1.8.3 生成，lock-version 2.0，python-versions `<3.13,>=3.10`
- 新锁：Poetry 2.5.3 生成，lock-version 2.1，python-versions `>=3.14.11,<3.14.12`，content-hash `40d4d314f817c459fbbbdd8160ff6cd4968ddb64b16e6071bdb1804391abc4de`
- 包数量：旧 63 → 新 64

## 直接依赖与关键间接依赖

| 包 | 旧版本 | 新版本 | 分组 | 变更原因 |
| --- | --- | --- | --- | --- |
| annotated-types | 0.7.0 | 0.8.0 | main | 随 pydantic 刷新 |
| beautifulsoup4 | – | 4.15.0 | dev | 随 types-lxml 2026 新增开发依赖 |
| cabarchive | – | 0.2.5 | dev | cx_Freeze 8 新增间接依赖 |
| certifi | 2024.8.30 | 2026.11.20 | main | 随 requests 刷新 |
| cffi | 1.17.1 | 2.1.1 | main | 随 cryptography 51 刷新 |
| charset-normalizer | 3.3.2 | 3.5.3 | main | 随 requests 刷新 |
| cloudscraper | 1.2.71 | 1.2.71 | main | 保持 1.2.71 |
| colorama | 0.4.4 | 0.4.4 | main,dev | 保持 0.4.4 |
| confz | 2.0.1 | 2.1.0 | main | 升级 2.1.0（pydantic 2.14 配置兼容） |
| cryptography | 42.0.8 | 51.0.1 | main | 升级 51.0.1（3.14 轮子） |
| cssselect | 1.2.0 | 1.6.0 | dev | 随 lxml 类型桩刷新 |
| cx-freeze | 7.2.2 | 8.8.0 | dev | cx_Freeze 8.8.0（3.14 冻结打包支持） |
| cx-logging | 3.2.0 | – | – | 移除：cx_Freeze 8 不再依赖 |
| dmgbuild | 1.6.2 | 2.0.0 | dev | cx_Freeze 8 刷新（macOS 构建依赖） |
| ds-store | 1.3.1 | 1.3.4 | dev | 随 dmgbuild 刷新 |
| exceptiongroup | 1.2.2 | – | – | 移除：Python 3.14 内置 ExceptionGroup |
| filelock | 3.16.1 | 4.7.0 | dev | 随 cx_Freeze 8 刷新 |
| flake8 | 7.1.1 | 7.5.0 | dev | 随开发依赖刷新 |
| freeze-core | – | 0.8.2 | dev | cx_Freeze 8 新增间接依赖 |
| idna | 3.10 | 3.22 | main | 随 requests 刷新 |
| importlib-metadata | 8.5.0 | – | – | 移除：Python 3.14 标准库替代 |
| iniconfig | 2.0.0 | 2.3.1 | dev | 随 pytest 9 刷新 |
| lief | 0.15.1 | 1.0.0 | dev | 随 cx_Freeze 8 刷新 |
| lxml | 5.3.0 | 6.2.1 | main | lxml 6.2.1（保留 html-clean extra，3.14 轮子） |
| lxml-html-clean | 0.2.2 | 0.4.9 | main | 随 lxml 6.2.1 升级 |
| mac-alias | 2.2.2 | 2.2.4 | dev | 随 dmgbuild 刷新 |
| mccabe | 0.7.0 | 0.7.0 | dev | 保持 |
| packaging | 24.1 | 26.4 | dev | 随依赖刷新 |
| patchelf | 0.17.2.1 | 0.19.3.0 | dev | 随 cx_Freeze 8 刷新（Linux 构建依赖） |
| pendulum | 3.0.0 | 3.3.0 | main | 升级 3.3.0 |
| pillow | 10.2.0 | 13.0.0 | main | Pillow 13.0.0（附录 C 实验组合，3.14 轮子） |
| pluggy | 1.5.0 | 1.7.0 | dev | 随 pytest 9 刷新 |
| pretty-errors | 1.2.19 | 1.2.19 | main | 保持 1.2.19 |
| pycodestyle | 2.12.1 | 2.15.0 | dev | 随 flake8 刷新 |
| pycparser | 2.22 | 3.12 | main | 随 cffi 刷新 |
| pycryptodome | 3.20.0 | 4.8.1 | main | 升级 4.8.1（3.14 轮子） |
| pydantic | 2.9.2 | 2.14.4 | main | 直接声明并升级 2.14.4 |
| pydantic-core | 2.23.4 | 2.50.5 | main | 与 pydantic 2.14.4 上游匹配的 2.50.5，直接声明 |
| pydantic-extra-types | 2.9.0 | 2.11.1 | main | 升级 2.11.1（时长类型兼容） |
| pyflakes | 3.2.0 | 4.1.0 | dev | 随 flake8 刷新 |
| pygments | – | 2.21.1 | dev | pytest 9 新增/间接依赖 |
| pyparsing | 3.1.4 | 3.3.4 | main | 随依赖刷新 |
| pyside6-essentials | 6.12.1 | 6.12.1 | gui | 保持 6.12.1 |
| pytest | 8.3.3 | 9.2.0 | dev | 升级 9.2.0（3.14 支持） |
| python-dateutil | 2.9.0.post0 | 4.0.0 | main | 随 pendulum 3.3 刷新 |
| python-dotenv | 1.0.1 | 1.2.5 | main | 随 confz 刷新 |
| python-msilib | – | 0.7.4 | dev | cx_Freeze 8 新增间接依赖（Windows） |
| pywin32 | 306 | 312 | main | pywin32 312（3.14 支持，Windows 平台条件保留） |
| pywin32-ctypes | 0.2.3 | 0.2.3 | main | 版本保持 0.2.3 |
| pyyaml | 6.0.2 | 6.0.5 | main | 升级 6.0.5 并在主依赖直接声明（GUI/测试直接 import） |
| requests | 2.31.0 | 2.34.2 | main | 升级 2.34.2 |
| requests-toolbelt | 1.0.0 | 1.0.0 | main | 保持 1.0.0 |
| setuptools | 75.1.0 | 84.2.1 | dev | 随 cx_Freeze 8 刷新 |
| shiboken6 | 6.12.1 | 6.12.1 | gui | 随 PySide6 保持 6.12.1 |
| six | 1.16.0 | – | – | 移除：旧依赖移除 |
| slimeface | 2024.9.27 | 2024.9.27 | face | 移入可选 face 组，不进入最小/开发/GUI 安装集 |
| soupsieve | – | 4.1.6 | dev | 随 beautifulsoup4 新增 |
| striprtf | – | 0.0.35 | dev | cx_Freeze 8 新增间接依赖 |
| time-machine | 2.15.0 | – | – | 移除：pendulum 3.3 不再需要 |
| toml | 0.10.2 | 0.10.2 | main | 保持 |
| tomli | 2.0.1 | – | – | 移除：Python 3.14 内置 tomllib |
| tqdm | 4.59.0 | 4.70.2 | main | 升级 4.70.2 |
| types-beautifulsoup4 | 4.12.0.20240907 | – | – | 移除：由 types-lxml 新依赖替代 |
| types-html5lib | 1.1.11.20240806 | 1.1.11.20261226 | dev | 随 types-lxml 刷新 |
| types-lxml | 2024.9.16 | 2026.2.16 | dev | 升级 2026.2.16 匹配 lxml 6 |
| types-pillow | 10.2.0.20240822 | 10.2.0.20240822 | dev | 保持最新 10.2.0.20240822 |
| types-webencodings | – | 0.6.0.20261223 | dev | 随 types-lxml 新增 |
| typing-extensions | 4.12.2 | 4.16.0 | main,dev | 随 pydantic 刷新 |
| typing-inspection | – | 0.4.5 | main | pydantic 2.14 新增间接依赖 |
| tzdata | 2024.2 | 2026.6 | main | 随 pendulum 刷新 |
| urllib3 | 2.2.3 | 2.8.1 | main | 随 requests 2.34.2 刷新至 2.8.1 |
| zipp | 3.20.2 | – | – | 移除：随 importlib-metadata 移除 |

## 分组与平台条件

- `main`：最小运行集；`slimeface` 位于可选 `face` 组（optional=true），`poetry install --only main` 与 `--with dev,gui` 均不安装。
- `pywin32`、`pywin32-ctypes` 保留 `sys_platform == "win32"` 条件。
- `gui` 组可选，包含 PySide6-Essentials 6.12.1；`dev` 组包含 pytest 9.2.0、flake8、cx_Freeze 8.8.0 与类型桩。
- 锁文件由 `poetry lock --regenerate` 从零重算；安装前后 `poetry.lock` SHA-256 均为 `f62424e29d3b2390f4dd95370788a870c621cbc8940092f85664871ea28b15b6`。
