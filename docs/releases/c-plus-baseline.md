# JavSP C+ 基线清单（V01）

- 受审提交：`7ac6a7dbbb7db59e8f096d7bc56c19e820cd8bdf`（与任务书基线一致）
- 工作区状态：除本任务新增的 `.audit/`、`.workbuddy/` 外无未提交改动；`config.yml`、`poetry.lock`、`pyproject.toml`、`setup.py` 未被修改
- 平台：Windows 10.0.19045 x64（AMD64）
- 对照解释器：CPython 3.12.16（常规 GIL 构建，`Py_GIL_DISABLED=None`），SQLite 3.55.0
- 候选解释器：CPython 3.14.11（常规 GIL 构建，`Py_GIL_DISABLED=0`），SQLite 3.55.0
- 依赖源：`https://pypi.tuna.tsinghua.edu.cn/simple/`（`pyproject.toml` 中 `mirrors` source）
- Poetry 工具：2.5.3（`uv tool install` 安装于用户工具目录，未改动全局 Python）

## 文件摘要

| 文件 | SHA-256 |
| --- | --- |
| `poetry.lock` | `170ca41bc54cdd84dd71356c225a36c9d2566cc01c4b068ae7b0edf6ff01bd4d` |
| `pyproject.toml` | `327a34bb6277ce1600053cccbe3e84b619eadfabb78f1d50bfc8be2ece83b61a` |
| `setup.py` | `52b6473e9d7f660b3675fe862b31a2e94d3785cbcdd5cfec541ed79e09130cd0` |
| `config.yml` | `84c9fc6f29845563f74177df318e6deb026ef580c14c48197f7e606690728137` |

旧锁关键版本：pillow 10.2.0、lxml 5.3.0、pywin32 306、cx-freeze 7.2.2、PySide6-Essentials 6.12.1、pydantic 2.9.2、pydantic-core 2.23.4、pydantic-extra-types 2.9.0、confz 2.0.1、pendulum 3.0.0、tqdm 4.59.0、requests 2.31.0、cryptography 42.0.8、pycryptodome 3.20.0、PyYAML 6.0.2、pytest 8.3.3、slimeface 2024.9.27。

## 隔离对照环境（实际安装方式）

1. `uv venv --python 3.12.16 .audit/cplus-v01/env312-lock --seed`
2. 设置 `VIRTUAL_ENV`、`PATH`、`POETRY_VIRTUALENVS_CREATE=false` 后执行：
   `poetry install --with dev,gui --no-root`
3. 验证解释器：`Python 3.12.16 ... AMD64`，SQLite 3.55.0，`Py_GIL_DISABLED=None`。
4. 该环境完全来自受审 `poetry.lock`，未借用 `.venv` 或其他实验环境包。

另保留现有 `.venv`（3.12.16，含部分较新间接依赖）作为第二对照；冻结清单见 `.audit/cplus-v01/requirements-py312-baseline.txt`。

## 基线测试结果

| 命令 | 结果 | 证据 |
| --- | --- | --- |
| 全量离线与回归（10 个既有文件 + `unittest/offline`） | **334 passed**, 88 warnings, 66.08s | `.audit/cplus-v01/py312-lock-baseline.log`、`.audit/cplus-v01/py312-lock-baseline.xml` |
| 24 项独立复查 + 9 项补充 + 11 项迁移 = 44 项 | **44 passed**, 16 warnings, 7.57s | `.audit/cplus-v01/py312-review44.log`、`.audit/cplus-v01/py312-review44.xml` |
| `library_drill` + `c_stage_quality` | 8 步 + 5 项全部通过 | `.audit/cplus-v01/bench-drill/` |
| `strategy_compare` + `cache_rounds`（repeat 3） | 通过；请求数符合 32/16/8 与 8/8/0 | `.audit/cplus-v01/bench-baseline/` |

警告归因：基线 88 条警告均为第三方库或既有配置提示（tqdm `datetime.utcfromtimestamp` 弃用、pydantic `model_version` 受保护命名空间提示等），无未解释失败、无跳过。未修改任何既有断言或测试数量。

## 附录 B 新场景基线复现（7ac6a7db）

复现脚本：`.audit/cplus-v01/test_repro_b1_b2.py`，日志 `.audit/cplus-v01/repro-b1-b2-baseline.log`。

### B1 after_publish 与逐文件登记之间（17 MiB 合成视频）

| 组 | 写前 | 第一次对账 | 第二次对账 | 结果 |
| --- | --- | --- | --- | --- |
| 未改动对照 | 动作 `intent`，5 个文件变更 `intent`，成功事件 0 | 动作 `partial`，视频变更 `published`，成功事件 0 | 同左 | 未改动样本也未被确认整单 |
| 同 inode 原位改写首字节 + mtime +2s | 同上 | 动作 `partial`，视频变更 `published`，成功事件 0 | 同左 | **缺口**：已变化的视频被记作已发布（published）而非复核 |

目标文件存在、源路径已移走；两组均未产生 `action_committed`/`action_recovered_committed`，未观察到整部影片被错误确认，但异常组需要 R02b 转入 `needs_review` 并保留文件。

### B2 批量改名执行中外部变化与回滚

目录 `[ABC-123] Title`：`old.mp4`=`orig`、`old.zh.srt`=`subs`；预览动作顺序为视频 A、字幕 B。

| 情景 | 基线状态 | rolled_back | 最终目录快照 | 修复验收方向 |
| --- | --- | --- | --- | --- |
| 正常对照 | `applied` | – | `[ABC-123] Title.mp4=orig`, `[ABC-123] Title.zh.srt=subs` | 保持 |
| 换掉第二个源 | `applied` | – | 新内容 `new!` 被改名为 `[ABC-123] Title.zh.srt` | 保留新文件原位，停止并安全还原 A |
| 正常回滚对照（占用 B 目标） | `failed` | 1 | `old.mp4=orig`, `old.zh.srt=subs`, 外部 `[ABC-123] Title.zh.srt=late` | 保持 |
| A 目标被替换为 `new!` + 占用 B 目标 | `failed` | 1 | `old.mp4=new!`（外部替换物被移回） | 不移动外部替换物，记录 A 未复原 |
| A 源被重新占用 `other` + 占用 B 目标 | `failed` | 1 | `old.mp4=other`, `[ABC-123] Title.mp4=orig` 却报告还原 1 项 | 两文件保留，实际回滚数 0，列出阻塞/复核路径 |

## 回切材料索引

| 材料 | 位置 | 说明 |
| --- | --- | --- |
| 3.12.16 受审锁环境 | `.audit/cplus-v01/env312-lock/` | 可由 `poetry install --with dev,gui --no-root` 在空目录重建 |
| 3.12.16 现有开发环境 | `.venv/` | 未覆盖、未删除 |
| 旧版可执行产物 | `dist_fixed/`（`JavSP.exe` SHA-256 `1605ebf5…1c71d`，`JavSP-GUI.exe` SHA-256 `6b886fe3…c50c81`） | 仅作为旧构建参考，不作为候选放行依据 |
| 旧构建重建入口 | 3.12.16 环境 + `python setup.py build_exe -b <新目录>` | 后续在 V06 用 3.14.11 独立目录重建候选 |
| 旧镜像重建入口 | `docker/Dockerfile`（基线为 3.12-slim） | 本机无 Docker 时记录为未实测，V08 更新为 3.14.11 |
| 迁移/回切文档 | `docs/releases/phase-c.md` 第 5、7 节；`docs/recovery.md` | v3 快照必须在独立状态目录由 B 版打开，不原地降 schema |

## 平台可测范围与限制

- 当前可实测：Windows x64 源码/CLI/GUI（离屏）、SQLite 临时库、合成媒体与模拟站点。
- 当前未实测：真实桌面交互（V09 保留）、真实站点/翻译模型、真实 FFprobe 媒体流、人脸引擎真实检测（本环境无兼容 slimeface 3.14 轮子）、Docker 构建/运行（无 Docker 守护进程）、NAS 实机挂载、GitHub Actions 远端运行。
- 所有测试样本均位于临时目录，不含真实路径、凭据或媒体。
