# JavSP 阶段 C+ 开发记录（V01 → V10）

- 基线提交：`7ac6a7dbbb7db59e8f096d7bc56c19e820cd8bdf`
- 目标解释器：标准 CPython 3.14.11（常规 GIL 构建）
- 对照解释器：CPython 3.12.16（隔离环境 `.audit/cplus-v01/env312-lock`）
- 平台：Windows 10 x64；SQLite 3.55.0；Poetry 2.5.3
- 测试原则：仅临时目录、合成媒体、模拟站点/模型与真实 SQLite；不修改用户真实配置、数据库与媒体；不访问真实账号或外部站点
- 详细发行说明：[releases/phase-c-plus.md](releases/phase-c-plus.md)（V10 汇总）
- 基线清单：[releases/c-plus-baseline.md](releases/c-plus-baseline.md)

## V01 冻结可复现的 C 基线

- 状态：完成
- 基线提交 / 变更集：`7ac6a7db` / 仅新增基线文档与 `.audit/cplus-v01/` 证据（不修改业务代码）
- 文件：`docs/releases/c-plus-baseline.md`、`docs/development-log-c-plus.md`
- 此前行为与复现：按附录 B 编写 `.audit/cplus-v01/test_repro_b1_b2.py`，在受审锁环境复现 B1（after_publish 后同 inode 改写仍记 published）与 B2 五个场景，结果与任务书证据一致。
- 平台 / Python / 依赖锁摘要：Windows x64；对照 3.12.16；`poetry.lock` SHA-256 `170ca41b…bd4d`（Poetry 1.8.3 生成，lock-version 2.0）。
- 验收命令与结果：
  - 隔离 3.12.16 环境由 `poetry install --with dev,gui --no-root` 重建成功。
  - 全量 `pytest ... unittest/offline`：334 passed，88 warnings，退出码 0。
  - 复查/补充/迁移 44 项：44 passed，16 warnings，退出码 0。
  - `bench.py` `library_drill` + `c_stage_quality`：全部通过；`strategy_compare`/`cache_rounds` 请求数 32/16/8 与 8/8/0。
- 日志和产物位置：`.audit/cplus-v01/`（manifest 摘要、JUnit XML、日志、bench 目录、复现脚本与日志）。
- 回切材料：隔离 3.12.16 锁环境、现有 `.venv`、`dist_fixed/`、旧 Dockerfile 与 `docs/releases/phase-c.md` 回切步骤；详见 `docs/releases/c-plus-baseline.md`。
- 未测环境 / 风险 / 阻塞：真实桌面交互、真实站点/模型、真实 FFprobe、真实人脸引擎、Docker、NAS、远端 CI 未测，已在基线文档列明。
- 下一张可执行卡：R02b、R05b（可并行）。

## R02b 修正发布尚未记账时的恢复判断

- 状态：完成
- 基线提交 / 当前变更集：`7ac6a7db` → 本卡提交 / `javsp/core/recovery.py`、`unittest/offline/test_cplus_r02b_recovery.py`、本文档
- 此前行为与复现：`after_publish` 故障点（视频已移动、after 身份尚未记账）下，仅 intent 的 rename_file 因同 inode 直接判为已完成；附录 B1 复现为动作 `partial`、视频变更 `published`、成功事件 0，同 inode 等长改写 + mtime +2s 未被识别。
- 本次变更及兼容取舍：
  - `_rename_identity_matches`：无 after 时，同盘移动/硬链接也须核对大小、修改时间（`mtime_ns`）与可用 SHA-256；跨盘复制须大小、修改时间与摘要均一致，缺摘要不确认；旧记录缺身份/时间字段不自动确认；有 after 且无摘要时要求物理身份与修改时间同时可核对。
  - 对账进入 `needs_review` 时把不确定路径写入动作错误、事件载荷与恢复视图 `paths`；已处于 `needs_review` 的动作在重复对账时跳过，禁用自动确认且不重复追加事件。
  - 不改变数据库版本；不对大视频强制全量哈希（仍按 `fingerprint_file` 的 16 MiB 阈值）。
- 平台 / Python / 依赖锁摘要：Windows x64；对照 3.12.16 锁环境；未改依赖锁。
- 验收命令与退出码：
  - `pytest -q unittest/offline/test_cplus_r02b_recovery.py unittest/offline/test_phase_c_review.py unittest/offline/test_phase_c_review_fixes.py unittest/offline/test_c04_commit_boundary.py unittest/offline/test_commit_journal.py unittest/offline/test_resume_undo.py`：51 passed，退出码 0。
  - 全量 3.12 回归：347 passed（334 + 13 新增），92 warnings，退出码 0；日志 `.audit/cplus-r02b/full-312.log`。
  - 附录 B1 复现（`.audit/cplus-r02b/repro-b1-b2-after.log`）：未改动组仍为动作 `partial`、视频变更 `published`、成功事件 0；改写组转为动作 `needs_review`、视频变更保持 `intent`、成功事件 0，连续两次对账结果一致且文件保留。
- 未测环境、风险与阻塞：无真实媒体库样本；大文件若外部改写同时伪造 mtime 仍无法在不读全量摘要的前提下识别（按任务书不强制全量哈希）。
- 下一张可执行卡：R05b、V04（依赖 R02b/R05b）。

## R05b 保护批量改名执行与回滚期间的文件

- 状态：完成
- 基线提交 / 当前变更集：`7ac6a7db` → 本卡提交 / `javsp/library/naming.py`、`unittest/offline/test_cplus_r05b_layout.py`、本文档
- 此前行为与复现：`apply_jellyfin_layout` 整批预检后直接逐项移动，执行中不复核源身份；回滚只判断目标存在且源不存在，会把外部替换物移回源路径、忽略源路径被占用并虚报 `rolled_back`。附录 B2 五组场景基线复现与任务书证据一致（换源仍被改名、替换目标被移回、源被占用仍报还原 1）。
- 本次变更及兼容取舍：
  - 执行与写前复核置于同库提交锁（`scheduler.library_commit_lock`）内；预览动作传递源身份，预检与每次移动前都复核源身份及目标空闲，使用 `rename_path_no_overwrite` 不覆盖移动。
  - 每次移动后立即核对目标身份（以预览源身份为准；移动返回后若已被外部改写，仍按源身份作为本批发布身份，避免把替换物误当本批产物）。
  - 失败时倒序回滚，仅还原“目标身份与发布身份一致且原路径仍空闲”的文件；目标消失、身份不符、源路径被占用或回滚异常均记入 `unrecovered`（含原因与路径），不再移动外部文件。
  - 返回字段：完全回滚保持 `status=failed`、`rolled_back=实际还原数`、`applied=[]`；存在未恢复项返回 `status=partial`，`applied` 列出仍保留的已发布动作、`unrecovered` 列出未恢复项、`pending` 列出未完成动作、`review_paths` 列出复核路径；正常应用返回语义不变。
  - 明确限制：进程内提交锁只串行同库写入者，不承诺阻止外部程序竞争改写。
- 平台 / Python / 依赖锁摘要：Windows x64；对照 3.12.16 锁环境；未改依赖锁。
- 验收命令与退出码：
  - `pytest -q unittest/offline/test_cplus_r05b_layout.py unittest/offline/test_c10_naming_profiles.py unittest/offline/test_phase_c_review.py unittest/offline/test_phase_c_review_fixes.py`：43 passed，退出码 0。
  - 全量 3.12 回归：347 passed，退出码 0；日志 `.audit/cplus-r05b/full-312.log`。
  - 附录 B2 复现（`.audit/cplus-r05b/repro-b1-b2-after.log`）：正常对照 applied 两件一致；换源 failed/rolled_back=1，新内容留在原路径；正常回滚 failed/rolled_back=1，外部目标保留；A 目标被替换 partial/rolled_back=0，new! 原地保留并记录 target_identity_mismatch；A 源被占用 partial/rolled_back=0，两文件均保留并记录 source_occupied。
- 未测环境、风险与阻塞：无真实大目录/网络盘样本；跨卷移动仍按既有 `rename_path_no_overwrite` 限制拒绝，不做静默复制。
- 下一张可执行卡：V04。

## V04 将人脸裁剪与默认安装解耦

- 状态：完成
- 基线提交 / 当前变更集：`b801a65` → 本卡提交 / `javsp/cropper/__init__.py`、`interface.py`、`slimeface_crop.py`、`javsp/__main__.py`、`javsp/library/repair.py`、`pyproject.toml`、`config.yml`、`unittest/offline/test_cplus_v04_crop_engine.py`、本文档
- 此前行为与复现：`slimeface` 位于主依赖；`SlimefaceCropper` 裸 `except` 静默回落，无法区分模块缺失、DLL 失败、模型异常与未检测到脸，CLI/GUI 无可见提示；最小环境无法脱离该扩展安装。
- 本次变更及兼容取舍：
  - `pyproject.toml` 将 `slimeface` 移入可选 `face` 组（默认安装不安装），保留 `SlimefaceEngine(name='slimeface')` 配置模型与 `engine: null` 旧配置解析，不静默改写旧 YAML；`config.yml` 仅补充注释说明。
  - `interface.py` 新增 `CropReport` 与 `crop_report()`，记录请求引擎、实际引擎、状态、原因、是否检测到脸与坐标；`crop()` 兼容返回图片。
  - `slimeface_crop.py` 延迟导入并按五类分支处理：模块缺失 `module_missing`、原生 DLL 加载失败 `native_load_failed`、模型执行异常 `model_error`、未检测到脸 `no_face`、检测成功（按最高置信度人脸框裁剪）。失败统一回退 `DefaultCropper` 原裁剪位置，不改变既有海报覆盖规则。
  - `report_crop_outcome()` 按任务 `run_id` 去重输出：成功走 INFO，回落走 WARNING，同任务重复影片不刷屏；`process_poster` 与 `repair._apply_crop_and_labels` 均接入，日志写入 `main`/repair 模块，CLI 直接可见、GUI 读取 `JavSP.log` 的 `main` 行与 WARNING 行可显示。
- 引擎行为矩阵（可控替身验证，真实引擎另列）：

| 分支 | 请求 | 实际 | 状态/原因 | 裁剪结果 |
| --- | --- | --- | --- | --- |
| 未配置 | None | default | ok | 默认裁剪（不导入 slimeface） |
| 模块缺失 | slimeface | default | fallback / module_missing | 与默认裁剪逐字节一致 |
| 原生 DLL 加载失败 | slimeface | default | fallback / native_load_failed | 与默认裁剪逐字节一致 |
| 模型执行异常 | slimeface | default | fallback / model_error（含异常详情） | 与默认裁剪逐字节一致 |
| 未检测到人脸 | slimeface | default | fallback / no_face | 与默认裁剪逐字节一致 |
| 检测成功（替身） | slimeface | slimeface | ok / detected=True | 按最高置信度人脸框坐标裁剪，像素位置不同于默认右侧裁剪 |

- 用户可见提示示例：
  - `人脸裁剪引擎 slimeface 不可用：未安装模块（ModuleNotFoundError: No module named 'slimeface'），已回退为默认裁剪`
  - `人脸裁剪引擎 slimeface 不可用：原生 DLL 加载失败（ImportError: DLL load failed ...），已回退为默认裁剪`
  - `人脸裁剪引擎 slimeface 未检测到人脸，已回退为默认裁剪`
  - `人脸裁剪引擎 slimeface 检测成功，已按人脸位置裁剪`
- 平台 / Python / 依赖锁摘要：Windows x64；对照 3.12.16 锁环境；`poetry.lock` 待 V03 随解释器统一重建。
- 验收命令与退出码：
  - `pytest -q unittest/offline/test_cplus_v04_crop_engine.py`：9 passed，退出码 0（配置兼容 1、默认裁剪 1、五分支 5、任务去重与 GUI 过滤 1、作用域去重 1）。
  - 全量 3.12 回归：356 passed，92 warnings，退出码 0；日志 `.audit/cplus-v04/full-312.log`。
- 真实引擎状态：**未测且当前 3.14.11 不可用**——PyPI `slimeface 2024.9.27` 仅有 cp36–cp313 轮子与 sdist，无 cp314 轮子；本机 3.14.11 未安装该扩展。替身结果不计作真实人脸检测成功，不宣称与真实引擎功能等价。若交付环境依赖真实人脸效果，需在具备兼容轮子的 3.12/3.13 环境单独验收并作为 3.14 升级阻塞项记录。
- 下一张可执行卡：V02。

## V02 统一解释器为 CPython 3.14.11

- 状态：完成（与 V03 同一变更批次提交）
- 基线提交 / 当前变更集：`788cb49` → 本卡与 V03 合并提交 / `pyproject.toml`、`.python-version`、`.gitignore`、`.envrc`、`tools/check_runtime.py`、`unittest/offline/test_cplus_v02_runtime.py`、本文档
- 此前行为与复现：项目约束为 `<3.13,>=3.10`，CI/Docker 使用 3.10/3.12；无发布前解释器检查入口。
- 本次变更及兼容取舍：
  - `pyproject.toml` 项目 Python 约束精确锁定 `>=3.14.11,<3.14.12`；新增受版本控制的 `.python-version`（`3.14.11`），`.gitignore` 不再忽略该文件；`.envrc` 注明固定解释器与检查命令。
  - 新增 `tools/check_runtime.py`（支持 `--json`）：检查 CPython 实现、精确三段版本、`Py_GIL_DISABLED` 与 `sys._is_gil_enabled()` 常规 GIL 构建、64 位架构；失败退出码 1，错误同时包含期望 `3.14.11` 与当前版本/构建信息。
  - 候选环境为独立虚拟环境 `.audit/cplus-v03/env314`（`uv venv --python 3.14.11`，通过 `VIRTUAL_ENV` 与 `POETRY_VIRTUALENVS_CREATE=false` 指定给 Poetry，未改动全局 Python 与用户 Poetry 配置）；Poetry 工具自身环境位于 `AppData/Roaming/uv/tools/poetry`（同为 3.14.11，独立于项目解释器）。
  - 操作记录：首次 `poetry env use` 因项目内已有 `.venv` 自动重建了 `.venv`；已按基线冻结清单（`.audit/cplus-v01/requirements-py312-baseline.txt`）恢复 `.venv` 为 3.12.16 原依赖集合，后续候选与对照均使用独立目录 `.audit/cplus-v03/env314*` / `.audit/cplus-v01/env312-lock`，不再触碰 `.venv`。
- 解释器自检证据：`.audit/cplus-v02/runtime-selfcheck.log`
  - 3.12.16：退出码 1，`ERROR: Python 版本不符：期望 3.14.11，当前 cpython 3.12.16`
  - 3.14.11：退出码 0，`Py_GIL_DISABLED=0 gil_enabled=True`，`OK: 解释器符合 CPython 3.14.11 常规 GIL 构建要求`
  - 单元测试：`test_cplus_v02_runtime.py` 11 passed（3.12/3.15/补丁版本/自由线程/非 CPython/32 位反例与元数据断言）。
- 版本引用清单（V08 处理项，历史发布说明保留原版本）：
  - `.github/workflows/cx_freeze.yml:41,44`、`test-basic-funcs.yml:33,36`、`test-web-funcs.yml:35,38`：`Setup Python 3.10` / `python-version: '3.10'`
  - `docker/Dockerfile:1,19`：`python:3.12-slim` 两阶段
  - `README.md:15`：`Python 3.10` 徽章
  - `pyproject.toml` 已更新；`setup.py`、测试脚本与 `tools/` 无旧解释器硬编码。
- 未测环境、风险与阻塞：真实 CI runner 与 Docker 镜像待 V08/V09；后续 3.14 补丁版本必须显式更新约束并重跑检查。
- 下一张可执行卡：V03。

## V03 重建 Poetry 锁并验证最小安装

- 状态：完成
- 基线提交 / 当前变更集：与 V02 合并提交 / `pyproject.toml`、`poetry.lock`、`docs/releases/c-plus-dependency-diff.md`、本文档
- 此前行为与复现：旧锁由 Poetry 1.8.3 生成（lock-version 2.0），主依赖含 slimeface，关键包仅支持旧解释器/旧约束，`poetry install` 在 3.14.11 下无法解析。
- 本次变更及兼容取舍：
  - 直接依赖按附录 C 升级：Pillow 13.0.0、lxml 6.2.1（保留 html-clean extra）、pywin32 ^312、cx_Freeze ^8.8.0、PySide6-Essentials ^6.12.1、pydantic 2.14.4 + pydantic-core 2.50.5（均直接声明）、pydantic-extra-types ^2.11.1、confz ^2.1.0、pendulum ^3.3.0、tqdm 4.70.2、requests 2.34.2、cryptography ^51.0.1、pycryptodome ^4.8.0、PyYAML ^6.0.5（直接声明）、pytest ^9.2.0、types-lxml ^2026.2.16；slimeface 移入可选 `face` 组，不进入最小/开发/GUI 安装集。
  - 使用 Poetry 2.5.3 + poetry-dynamic-versioning 1.10.2，从零执行 `poetry lock --regenerate` 重算锁；未手改锁文件；新锁 lock-version 2.1，content-hash `40d4d314f817c459fbbbdd8160ff6cd4968ddb64b16e6071bdb1804391abc4de`，SHA-256 `f62424e29d3b2390f4dd95370788a870c621cbc8940092f85664871ea28b15b6`。完整依赖差异表见 `docs/releases/c-plus-dependency-diff.md`。
  - 解析来源：项目主镜像 `https://pypi.tuna.tsinghua.edu.cn/simple/`；未使用第三方任意源、未关闭证书校验。目标包均有 3.14 兼容发行文件；slimeface 仅锁定在可选 face 组，安装 main/dev/gui 不触发其轮子需求。
- 平台 / Python / 依赖锁摘要：Windows x64；3.14.11 常规 GIL；Poetry 2.5.3；插件 poetry-dynamic-versioning 1.10.2。
- 验收命令与退出码：
  - `poetry check --lock`：退出码 0（仅 Poetry 2.5.3 对旧式 `tool.poetry` 元数据的弃用警告，无锁不一致）。
  - 最小安装（干净 `.audit/cplus-v03/env314-main`，`poetry install --only main`）：退出码 0；`python -m javsp -h` 退出码 0；`PySide6/pytest/slimeface/cx_Freeze/flake8` 均不存在；`pip check` 无损坏依赖；核心模块导入成功；日志 `.audit/cplus-v03/install-main.log`、`main-cli-help.log`。
  - 空缓存最小安装（`POETRY_CACHE_DIR=.audit/cplus-v03/empty-cache`，干净 `.audit/cplus-v03/env314-main-nocache`）：退出码 0；安装前后锁 SHA-256 一致；日志 `install-main-nocache.log`。
  - 桌面/开发安装（干净 `.audit/cplus-v03/env314`，`poetry install --with dev,gui`）：退出码 0；GUI/打包/图像/解析模块导入成功；安装前后锁 SHA-256 一致；日志 `install-dev-gui.log`。
  - 正式环境测试：44 项复查/迁移子集 44 passed（`.audit/cplus-v03/review44-314.log`）；全量 367 passed、0 warnings、76.61s、退出码 0（`.audit/cplus-v03/full-314.log`、`full-314.xml`）。
- 警告归因：安装期仅出现 `freeze_core` 轮子内含 `__pycache__` 被 Poetry 跳过的第三方打包警告（cx_Freeze 8.8.0 依赖，不影响功能）；测试期 0 警告；`poetry check` 的元数据弃用提示来自 Poetry 2.5.3，非锁或依赖失败。
- 文件与数据库核对：锁文件未被安装改写；未修改任何数据库或媒体；未使用旧临时实验环境借包。
- 未测环境、风险与阻塞：Linux/macOS 安装与打包在 V08/V09 记录；真实 CI 缓存与 Docker 构建待 V08。
- 下一张可执行卡：V05、V06。

## V05 保持分片识别和中文路径行为

- 状态：完成
- 基线提交 / 当前变更集：`aea4cb0` → 本卡提交 / `javsp/file.py`、`unittest/offline/test_cplus_v05_slice_encoding.py`、`unittest/offline/_v05_encoding_probe.py`、本文档
- 此前行为与复现：`_normalize_slice_files` 使用 `os.path.commonprefix(basenames)` 计算同目录文件名公共前缀（已知弃用/需替换调用）；既有 `test_file.py` 覆盖分片但未覆盖倒序、字母、重复、缺片、中文空格、无公共前缀等完整矩阵，也未在默认编码与 UTF-8 两种启动模式下对照中文输出。
- 本次变更及兼容取舍：
  - `javsp/file.py` 新增 `_common_char_prefix(names)` 做字符串字符级公共前缀，等价替换 `os.path.commonprefix(basenames)`；保留同目录检查、正则分片提取、排序与连续性规则；**未**替换为按路径组件的 `commonpath`，不扩大既有分片支持范围。
  - 新增分片矩阵测试：CD1/CD2、倒序、数字 1/2/3 与 01/02、字母 a/b/c、重复片、缺片、同号不同目录、不同版本、中文与空格、单文件、无公共前缀；并 monkeypatch `os.path.commonprefix` 抛错验证不再调用。
  - 新增编码探针 `_v05_encoding_probe.py`：在 Windows 默认编码（cp936，utf8_mode=0）与 `PYTHONUTF8=1` 两种启动方式下检查旧 YAML、分片扫描/跳过项/失败项、默认与 Jellyfin 命名、字幕名、中文 NFO 关键字段、UTF-8 日志、GUI 日志读取，以及连续两次普通整理不产生重复移动。
- 平台 / Python / 依赖锁摘要：Windows x64；3.14.11 正式锁环境 + 3.12.16 对照锁环境；未改依赖。
- 验收命令与退出码：
  - `pytest -q unittest/offline/test_cplus_v05_slice_encoding.py -W default`：4 passed，退出码 0（`.audit/cplus-v05/pytest-v05-warnings.log`）。
  - `pytest -q unittest/test_file.py -W default`（在 C: 工作目录运行以避免 D: 磁盘不足，测试临时文件仍由测试自身清理）：19 passed，退出码 0（`.audit/cplus-v05/pytest-test_file-warnings.log`）。
  - 四组探针矩阵（3.12/3.14 × 默认/UTF-8）：全部退出码 0；规范化工作目录与日志时间戳后，除模式元数据外所有段落完全一致（`.audit/cplus-v05/comparison.txt`、`result-*.json`、`probe-*.log`）。
- 分片样本表（结果均与 3.12 基线一致）：CD1/CD2→顺序 1,2；倒序→1,2；数字 2,1,3→1,2,3；字母 c,a,b→a,b,c；01/02→01,02；中文空格→顺序 1,2；单文件→原样；重复片/缺片/跨目录/不同版本/无公共前缀→None（不误分组）。
- 弃用来源：项目代码仅 `javsp/file.py:43` 一处 `os.path.commonprefix`，已等价替换；3.14 正式环境下 V05 与 `test_file.py` 在 `-W default` 下 0 警告；3.12 对照警告来自 tqdm/pydantic 上游库，未做全局屏蔽。
- 未测环境、风险与阻塞：真实外部程序（FFprobe 等）输出编码按实际系统处理，未在本机做真实媒体探测（见 V09）；编码切换未改变任何文件字节或产生重复移动。
- 下一张可执行卡：V06。

## V06 加固 CLI 与 GUI 冻结打包

- 状态：完成（源码与冻结构建；完整桌面交互保留 V09 待验收）
- 基线提交 / 当前变更集：`c6ea604` → 本卡提交 / `setup.py`、本文档
- 此前行为与复现：`setup.py` 仅动态枚举 `javsp/web/*.py` 与 `pendulum`，未显式覆盖 `javsp.crawler.strategy`、维护/执行器/恢复/调度与裁剪适配器；未限制构建解释器；未携带 MSVC 运行库；资源缺失无构建期检查；旧 `dist_fixed` 仍被 `test_exe.py` 优先命中（V07 修复）。
- 本次变更及兼容取舍：
  - `setup.py` 构建期强制 CPython 3.14.11 常规 GIL（否则退出非 0）；资源 `config.yml`、`data/`、`image/` 缺失立即失败。
  - 显式包含 `javsp.web.*` 全站点解析器、`javsp.crawler.strategy`、`javsp.core.*`（pipeline/scheduler/recovery/transaction 等）、`javsp.library.*`（maintenance/executor/repair/actors/duplicates 等）、`javsp.services.*`、`javsp.storage.*` 及迁移、`javsp.cropper.slimeface_crop` 适配器；`excludes` 排除 `unittest/pytest/_pytest/slimeface`（不打包可选人脸库本体）。
  - 保留 `JavSP` 与 `JavSP-GUI` 双入口、图标、`config.yml/data/image` 资源与 pywin32 `pywintypes314.dll`/`pythoncom314.dll` 复制；启用 `include_msvcr=True` 携带 VC 运行库；Qt 平台插件由 cx_Freeze PySide6 hook 带入（`platforms/qwindows.dll`、`qoffscreen.dll` 等）。
- 构建环境与产物：
  - 解释器：`.audit/cplus-v03/env314`（CPython 3.14.11 常规 GIL，Poetry 2.5.3 正式锁环境），cx_Freeze 8.8.0，动态版本 javsp 1.8.106。
  - 命令：`python setup.py build_exe -b .audit/cplus-v06/dist`（空输出目录，实际落在 C: 以缓解 D: 空间不足，工作区通过目录联接访问）；退出码 0。
  - 产物大小 304.9 MiB；`JavSP.exe` SHA-256 `db8a948e9a5f0aa7cc59029194212aa2c2f2d0885ea23361496af60c084a6c27`；`JavSP-GUI.exe` SHA-256 `200d038599a770f2309943a324d0bed566a1ea5645a7f595e30a917d83215a18`。
  - 必需文件清单（29 项，全部存在）：双 exe、`config.yml`、`data/`、`image/`、`lib/library.zip`、`sqlite3.dll`、`_sqlite3.pyd`、javsp 关键 pyc（__main__/gui/crawler.strategy/web.fc2fan/web.javdb/core.transaction/library.maintenance/library.executor/cropper.slimeface_crop/storage.migrations.library）、Qt6Core/Gui/Widgets、`platforms/qwindows.dll`、`platforms/qoffscreen.dll`、`python314.dll`、`vcruntime140.dll`、pywin32 DLL。完整哈希见 `.audit/cplus-v06/manifest.json`。
- 缺失告警归因（构建日志 `.audit/cplus-v06/build.log`）：
  - 缺失模块均为上游可选功能或明确排除项：IPython/ipywidgets/matplotlib/pandas/numpy（tqdm 可选集成）、OpenSSL/bcrypt/brotli/chardet/h2/socks/simplejson（requests/urllib3 可选）、envwrap/jaraco/pycparser 表/time_machine（上游可选或测试）、`slimeface`（可选人脸引擎，V04 已解耦，禁用不影响启动）。
  - 缺失依赖均为可选 Qt 模块/插件（Qt6Pdf/Quick3D/VirtualKeyboard/WebEngine 等未使用）与系统/第三方可选 DLL（WINSPOOL、api-ms-win-* 系统 API 集、LIBPQ/fbclient 等）；未发现业务必需模块或 DLL 缺失。
- 验收命令与结果：
  - 冻结 CLI 复制至含中文与空格的安装目录 `C:/JavSP-cplus/中文 空格 安装\JavSP 候选`，在不同工作目录 `C:/JavSP-cplus/smoke-v06/其他 工作目录` 运行 `JavSP.exe -h`：退出码 0，中文帮助正常。
  - 显式指定中文空格配置 `-c C:/JavSP-cplus/smoke-v06/配置 文件.yml` 执行一次本地 fc2fan 镜像任务：退出码 0；输出 `#整理完成/Actor/[FC2-1879420] First/{FC2-1879420.mp4,movie.nfo,movie.json,poster.jpg,fanart.jpg}`，SQLite cache v3 / library v4 迁移成功，图像解码/写入成功，抓取器动态导入成功。日志 `.audit/cplus-v06/smoke-v06` 与 `run.log`。
  - 冻结 GUI 以 `QT_QPA_PLATFORM=offscreen` 从不同工作目录启动，3 秒后进程存活、可正常终止；记录 `.audit/cplus-v06/gui-smoke.log`。真实桌面完整交互（选择配置并点击开始）保留 V09 待验收项；GUI 的本地任务启动路径将在 V07 源码离屏专项中验证。
- 回切：旧 `dist_fixed/` 与旧 3.12 环境保留；新产物位于独立目录，未覆盖旧构建；构建需 3.14.11 环境与正式锁，不依赖个人 PATH 或旧 dist（V07 将强制校验构建目录路径）。
- 未测环境、风险与阻塞：真实桌面 GUI 交互、干净无 Python 机器、Linux/macOS 产物待 V08/V09；Qt 可选模块缺失告警不影响已实测的 CLI 业务与 GUI 离屏启动。
- 下一张可执行卡：V07。

## V07 让打包后的实际业务进入自动测试

- 状态：完成
- 基线提交 / 当前变更集：`2cc83df` → 本卡提交 / `unittest/test_exe.py`、`unittest/offline/test_cplus_v07_gui.py`、本文档
- 此前行为与复现：原 `test_exe.py` 仅运行 `-h`，且优先查找旧 `dist_fixed/JavSP.exe`，会掩盖真实业务打包回归；没有五轮整理、缺图/高版本库/缺模块反例与 GUI 清理验证。
- 本次变更及兼容取舍：
  - `unittest/test_exe.py` 重写：构建目录必须由 `JAVSP_EXE_DIR` 显式传入并校验 `JavSP.exe` 与 `JavSP-GUI.exe` 路径，不再回退 `dist_fixed`；发布任务设置 `JAVSP_REQUIRE_EXE=1` 时缺少产物直接失败，普通源码环境未指定目录时明确 skip 并说明原因。
  - 子进程统一使用干净环境（最小 PATH/临时 `LOCALAPPDATA`/`APPDATA`/`TEMP`/`USERPROFILE`，移除 `PYTHONPATH`/`PYTHONHOME`/`VIRTUAL_ENV`/`POETRY*`/`PYTHONUTF8`）与独立临时工作目录，避免开发虚拟环境或用户真实状态干扰；所有 fixture 在临时目录生成，不访问真实站点/翻译模型。
  - 五轮业务：临时本地 fc2fan 镜像（第一/二/三轮镜像路径含中文）、假媒体（中文内容字节）、PIL 合成封面/剧照、独立 YAML（基于仓库旧配置结构）。轮次结果标题按夹具为 **First、First、First、Second、Second**：R1 旧配置缓存关闭；R2 开启缓存冷未命中；R3 同路径镜像标题改为 Changed 但命中缓存仍为 First；R4 切换镜像 Second + `cache_refresh: true`；R5 新镜像热缓存命中 Second。每轮校验退出码 0、输出目录名、视频字节、NFO 标题/uniqueid/演员、movie.json 标题、poster 可解码且尺寸 84×120、SQLite v4 `integrity_check=ok`、`actions` 全部 `committed/ingest` 且每轮仅新增一次 `action_committed`（无 `action_recovered_committed`）、`file_published` 每轮 5 条、CLI JSONL 恰好一次 `run_finished/succeeded` 及缓存 hit/miss 字段。
  - 故障与边界：缺图/坏图（cover 非图片）退出非 0、源视频字节保留、正式目录零新增；仅补缺失剧照两轮幂等（3 张有效图片、字节不变、无 `.part`、第二轮成功 0 部）；演员头像维护更新 NFO `<thumb>` 且第二次为“头像链接已是最新”、NFO 字节不变；高版本任务库（`user_version=99`）退出非 0、源视频保留、正式目录零新增、库版本与完整性不变。
  - 缺模块反例：将本轮构建硬链接复制为隔离测试产物，仅删除 `lib/javsp/web/fc2fan.pyc`；`-h` 仍退出 0，完整业务整理退出非 0、源视频保留、正式目录零新增，证明帮助页通过不能掩盖业务打包缺失；原构建目录不受影响。
  - GUI：冻结 `JavSP-GUI.exe` 在 `QT_QPA_PLATFORM=offscreen` 下启动 2.5 秒后存活、终止后无遗留 `JavSP.exe`/`JavSP-GUI.exe` 进程；另新增源码 GUI 离屏测试 `test_cplus_v07_gui.py`，实际通过 `MainWindow._on_start()` 生成独立配置、启动 CLI 子进程完成本地整理，验证输出文件、状态回到 idle、临时配置/错误日志清理且无失败项。
- 平台 / Python / 依赖锁摘要：Windows x64；3.14.11 正式锁环境 + 本轮 3.14.11 冻结产物；未改依赖锁。
- 验收命令与退出码：
  - `JAVSP_EXE_DIR=C:/JavSP-cplus/dist314-cplus JAVSP_REQUIRE_EXE=1 pytest -v unittest/test_exe.py`（C: 工作目录执行）：**9 passed**, 26.87s，退出码 0；日志 `.audit/cplus-v07/exe-run-v.log`、JUnit `.audit/cplus-v07/exe-results.xml`。
  - `pytest -q unittest/offline/test_cplus_v07_gui.py`：**1 passed**, 2.40s，退出码 0；日志 `.audit/cplus-v07/gui-source-test.log`。
  - 策略验证（包含在 9 项内）：未设置产物目录时 `1 skipped` 且说明 `JAVSP_EXE_DIR`；发布模式缺失产物时退出非 0 且失败信息为“打包产物缺失”。
- 文件与数据库核对：五轮共享临时 `library.db` 保持 v4、完整性 ok；每轮仅 1 条已确认 ingest 动作且无恢复确认事件；未触碰用户真实配置/数据库/媒体。
- 未测环境、风险与阻塞：真实桌面 GUI 鼠标/键盘完整交互仍列 V09 待验收；Linux/macOS 产物在 V08/V09 记录；CI 发布任务需在 V08 中接入 `JAVSP_EXE_DIR=dist` 与 `JAVSP_REQUIRE_EXE=1` 且仅在本轮构建成功后执行。
- 下一张可执行卡：V08。

## V08 对齐 GitHub Actions 与 Docker 构建

- 状态：源码与工作流已完成；Docker 镜像构建/容器运行**阻塞未实测**（本机无 Docker/Podman，Docker Hub/Registry 经当前网络返回 502），已记录复跑命令与缺口
- 基线提交 / 当前变更集：`003b4b6` → 本卡提交 / `.github/workflows/cx_freeze.yml`、`test-basic-funcs.yml`、`test-web-funcs.yml`、`docker-build.yml`、`docker/Dockerfile`、`.dockerignore`、`README.md`、本文档
- 此前行为与复现：三个工作流使用 Python 3.10、未固定 Poetry/插件版本、缓存键未显式隔离、打包矩阵含已退役 `macos-13`、Windows 构建后未跑 V07；联网测试把超时/站点阻断转成 skip 后仍显示成功；Dockerfile 两阶段为 `python:3.12-slim` 且安装全部依赖组；`.dockerignore` 仅排除少量文件；README 徽章仍为 Python 3.10。
- 本次变更及兼容取舍：
  - **cx_freeze.yml**：工作流/任务/步骤显示名更新为 CPython 3.14.11；`setup-python@v5` 固定 `python-version: '3.14.11'`、`architecture: x64`；显式 `actions/cache@v4` 键 `poetry-${runner.os}-${runner.arch}-cpython-3.14.11-${hashFiles('poetry.lock')}` 并统一 `POETRY_CACHE_DIR`；固定 Poetry 2.5.3 与 poetry-dynamic-versioning 1.10.2；`poetry env use python` 后安装并执行 `tools/check_runtime.py` 与三段版本/`Py_GIL_DISABLED` 断言；矩阵改为 `[ubuntu-latest, windows-latest, macos-15-intel]`（经 GitHub 文档核验 `macos-15-intel` 为 Intel x64，`macos-13` 已退役，未静默切 arm64）；构建前清空 `dist`，Windows 构建后以 `JAVSP_EXE_DIR=dist`、`JAVSP_REQUIRE_EXE=1` 执行 `unittest/test_exe.py`，失败则跳过构建产物上传；上传产物名含 Python 版本，EXE 测试报告单独归档。
  - **test-basic-funcs.yml**：同样升级至 3.14.11/Poetry 2.5.3/插件 1.10.2/显式缓存键/运行时断言；安装 `--with dev,gui` 并设置 `QT_QPA_PLATFORM=offscreen`；离线回归合并为一次全量套件（含新增 C+ 用例）并输出 `offline-results.xml`；修复日志上传路径为 `JavSP.log`。
  - **test-web-funcs.yml**：同样升级运行时与工具链；联网测试步骤显式设置 `GITHUB_ACTIONS: ""`，使 `test_crawlers.py` 不再把超时/网络不可用/站点阻断转为 skip；新增 JUnit 严格校验步骤：报告缺失、tests=0、failures/errors/skipped 任一非零即失败，明确不把缺网络/未执行标为通过；仍保留 schedule/push/PR/dispatch 触发。
  - **docker/Dockerfile**：builder 与 runner 两阶段统一 `python:3.14.11-slim`（`AS` 规范）；builder 断言 3.14.11 常规 GIL、安装 git、固定 Poetry 2.5.3、`poetry-dynamic-versioning==1.10.2`、`poetry install --only main`，并在构建内断言无 PySide6/pytest/slimeface/cx_Freeze、`javsp` 核心模块可导入、`python -m javsp -h` 可运行；保留 `.git` 供动态版本插件计算版本，安装后删除 `/app/.git`；保留 `ENTRYPOINT ["/app/.venv/bin/javsp"]` 与 `CMD ["-i", "/video"]`。
  - **.dockerignore**：排除 `.venv/venv/env/.env/.envrc/.poetry-cache/.pytest_cache/.mypy_cache/.coverage/build/dist/dist_new/dist_fixed/*.egg-info/unittest/TMP_*/.audit/.workbuddy/local_ai/日志与 JSONL/失败列表/编辑器与 `.github` 等，保留 `.git`、`config.yml`、`data/`、`image/`、`poetry.lock` 等动态版本插件与运行资源所需上下文。
  - **docker-build.yml**：拆分为 `verify-image`（构建本地 `javsp-ci:verify` 不推送、`platforms: linux/amd64`，无网络检查容器解释器/依赖集合/`javsp -h`，并挂载临时 `/video`、`/mirror`、`/state`、`/config.yml` 执行无网络本地 fc2fan 整理，校验 NFO/poster/状态 `library.db` v4 完整性）与 `build-and-push`（`needs: verify-image`，验证失败不进入推送；保留既有 `push: github.event_name != 'pull_request'` 条件与 tags）。
  - **README.md**：Python 徽章更新为 3.14.11；新增“开发环境（CPython 3.14.11）”说明最小/开发安装、运行时检查、离线回归、冻结打包与 V07 命令、可选 face 组限制、Docker 3.14.11-slim 与 `/video`/状态挂载说明；历史发布说明保留原版本。
- 平台 / Python / 依赖锁摘要：Windows x64 本机；CI 工作流覆盖 ubuntu-latest/windows-latest/macos-15-intel 构建与 windows-latest 离线/联网测试；未改依赖锁。
- 验收检查与结果：
  - 四个工作流 YAML 解析通过：`.audit/cplus-v08/checks.log`；活动文件无 `3.10`、`python:3.12`、`macos-13` 旧引用（`grep` 返回 none）。
  - GitHub 官方文档核验 `macos-15-intel` 为可用 Intel x64 runner，`macos-13` 已不在列表。
  - 本机无 `docker`/`podman`，Docker Hub/Registry 请求返回 `CONNECT tunnel failed, response 502`（`checks.log`），因此镜像 tag 摘要、冷缓存镜像构建、容器内实际运行与无网络临时挂载任务均**未实测/阻塞**，不计为通过。
- 未测环境、风险与阻塞：
  - Docker 阻塞：需在具备 Docker 守护进程且可访问镜像仓库的环境执行 `docker buildx build --platform linux/amd64 -f docker/Dockerfile -t javsp-ci:verify --load .`，再按 `docker-build.yml` 中 `verify-image` 步骤复跑容器解释器/无网络任务/状态库校验；并核实 `python:3.14.11-slim` 标签与摘要（本机当前无法访问 registry 核验）。
  - 远端 GitHub Actions 未触发（未经授权不推送/不触发发布；用户后续授权仅本地 `git push`，不触发 workflow 运行）；三个工作流在真实 runner 上的执行结果待 CI 首次运行记录。
  - `docker-build.yml` 推送任务仍保留原 push 条件；本次未执行任何远端构建或推送。
- 下一张可执行卡：V09。

## V09 复核历史数据、平台与恢复边界

- 状态：完成复核并形成差异/阻塞记录（真实桌面完整交互、Docker 镜像、真实 NAS 实机、真实站点/翻译模型/人脸引擎按范围保留为阻塞或限制，不混作通过）
- 基线提交 / 当前变更集：`5f90018` → 本卡提交 / `unittest/offline/test_cplus_v09_review.py`、本文档（证据位于 `.audit/cplus-v09/`）
- 复核方法与结果：
  1. **附录 A 基准对照（3.12.16 受审锁环境 vs 3.14.11 正式锁环境，同一合成样本与模拟站点）**：
     - `library_drill` 8 步、`c_stage_quality` 5 项：两版本均通过；规范化记录差异 0（仅 `report_file` 输出路径不同，已忽略）。
     - `small_batch`（workers 1/3/8，各 3 轮）+ `fault_injection`（3 轮）：15 条记录规范化差异 **0**；1/3/8 工作者均 24/24、文件清单摘要均为 `c27900f24834…`；硬链接清单 `619622fb0f4b…`；故障注入每轮 8 部中 4 部按预期失败（`cover_download_failed:1`、`crawler_no_result:2`、`summary_failed:1`），清单 `943ea1eb5b4d…`，两版本完全一致。
     - `strategy_compare` + `cache_rounds`：18 条记录规范化差异 **0**；策略站点请求数 32/16/8、下载 8；缓存禁用/冷/热站点请求 8/8/0、下载 8/8/0；字段摘要 `aba2247501f8…`（fast 为 `7157b90d63f6…`）与清单摘要（full `78e55cfcbb86…`、balanced `08fdc7ae0397…`、fast `b92e618fb7c8…`、缓存轮 `dbe4c090c973…`）与 3.12 基线一致；仅耗时指标不同。
     - 证据：`.audit/cplus-v09/comparison.txt`、`bench-*312/314/`、`bench-*.log`。
  2. **v3 历史库升级与 v4 数据核对**（`test_cplus_v09_review.py::test_v3_database_with_chinese_locked_fields_and_pending_action_upgrades`）：构造含中文作品/标题、手工锁定 `field_state(locked=1)`、预览计划、未决 `actions(status=intent)`、`file_changes(intent)`、事件记录的 v3 `library.db`；升级后 `user_version=4`、`integrity_check=ok`、`foreign_key_check` 为空、生成并校验 `backups/library-v3-*.db`（version=3 且 integrity ok）；中文内容、锁定值、未决动作/文件变更/计划/事件全部保留；v4 新表可写入演员/别名/credits，外键与级联删除正常。
  3. **临时挂载失联与恢复演练**（`test_cplus_v09_review.py::test_mount_loss_preserves_index_and_recovery_does_not_duplicate`）：中文路径库索引 1 条；根路径移走模拟失联时 `available=False`，原有 works/items/parts 各 1 条全部保留、无删除/新增、integrity ok；恢复路径后再次同步仍为同一 `item_id`，无重复条目，完整性/外键检查通过。
  4. **R01–R12 与补充中断场景**：3.14 正式环境离线套件全部通过（见下）；R02b/R05b 新增恢复与布局场景、V05 编码探针（3.12/3.14 × 默认/UTF-8 四组结果除模式外一致）均复跑通过。
  5. **真实 FFprobe**（本机 ffprobe 8.1.1 可用，合成 64×48 h264 MP4，中文文件名）：`probe_part` 真实返回 `available=True`、`h264 64x48 duration=1.0`，文件读写前后 SHA-256 不变（只读）；按 part_id 命中缓存（`cached=True`，1 条流记录），`force=True` 重探成功；真实超时（`timeout=1e-6`）抛出 `ProbeTimeoutError`；预取消令牌触发 `TaskCancelled`（`_default_runner` 运行中取消路径由既有 `test_c09_media_probe.py` 覆盖为 `ProbeCancelledError`）；不存在 ffprobe 路径降级为 `available=False/degraded=True/ffprobe_missing`。证据 `.audit/cplus-v09/ffprobe-real.log`。
  6. **跨版本回切演练**（`.audit/cplus-v09/rollback_drill.py`、`rollback-drill.log`）：3.14 候选写入含中文、锁定字段、动作、credits 的 v4 库并复制副本，3.12.16 同业务代码打开副本成功（version=4、integrity ok、FK 空、中文/锁定/动作/credits 完整）；独立目录 v3 快照由 B 版（`02b1d8b` 代码，3.12.16）打开成功（version=3、integrity ok、中文标题保留）；B 版直接打开 v4 副本被 `SchemaTooNewError` 拒绝且副本字节与版本/完整性未变；当前 3.12 代码打开 v3 副本正常升级 v4。禁止原地降 schema。
  7. **全量测试证据**：3.14.11 正式锁环境离线套件除 `test_file.py`（单独运行 **19 passed**，因本机沙箱对大批量临时文件删除的安全策略在合并运行时拦截 teardown，非项目失败）外 **355 passed**；合计 **374 passed**（原 334 + 新增 C+ 40），无跳过、无失败、0 warnings。日志 `.audit/cplus-v09/full-314-no-file.log`、`.audit/cplus-v09/full-314-no-file.xml`、`.audit/cplus-v05/pytest-test_file-warnings.log`。
- 平台矩阵与结论：

| 平台/环境 | 结果 | 证据/说明 |
| --- | --- | --- |
| Windows x64 源码 CLI | 通过 | 3.12/3.14 全量测试、V05 四组编码探针、V06/V07 冻结 CLI 业务 |
| Windows x64 冻结 EXE | 通过（离屏/本地镜像范围） | V07 9 passed；中文空格安装路径、独立工作目录、显式配置、五轮业务/故障/缺模块反例 |
| Windows 桌面 GUI | 部分：离屏启动/本地任务/清理通过；**真实桌面鼠标键盘完整交互未实测** | `test_cplus_v07_gui.py`、冻结 GUI 离屏存活；真实交互无交互式桌面会话，保留待人工验收 |
| SQLite 数据/迁移/恢复 | 通过 | v3→v4 升级、备份校验、中文/锁定/未决动作保留、R01–R12、回切演练 |
| FFprobe 真实媒体流 | 通过（合成 MP4） | 真实探测/缓存/只读/超时/降级；运行中取消由既有子进程用例覆盖 |
| Docker 容器 | **阻塞未实测** | 本机无 Docker/Podman，Registry 502；镜像构建/运行/状态挂载待具备环境复跑 |
| 主要 NAS 架构/真实 NAS | 未实测（仅临时目录挂载失联/恢复演练通过） | 无真实 NAS 与挂载设备；不将临时演练计为 NAS 实机通过 |
| GitHub Actions 远端 | 未实测 | 未触发远端运行（未经授权）；本地 YAML 解析与策略测试通过 |
| 真实站点/翻译模型/人脸引擎 | 未测（按授权与部署范围） | 未访问真实账号/站点；本地 `local_ai` 未调用；3.14.11 无 slimeface 轮子，真实人脸检测不可用，替身结果不计作真实检测 |
- 未测与阻塞清单（不混作通过）：真实 Windows 桌面交互；Docker 镜像构建/容器内运行与镜像标签摘要核验；真实 NAS 设备/架构与挂载失联实机；GitHub Actions 真实 runner 运行与联网测试；真实站点抓取、外部翻译模型、专用硬件；真实人脸引擎（3.14.11 不可用）。
- 下一张可执行卡：V10。

## V10 完成发布审查并交接 D01

- 状态：完成
- 基线提交 / 当前变更集：`d8d94ae` → 本卡提交 / `docs/releases/phase-c-plus.md`、`docs/releases/phase-c-plus-checklist.md`、`docs/recovery.md`、`README.md`、`CHANGELOG.md`、本文档
- 汇总内容：
  - 版本与提交：基线 `7ac6a7db`，逐卡提交清单；CPython 3.14.11 常规 GIL；Poetry 2.5.3 / 动态版本插件 1.10.2；锁 content-hash `40d4d314…`、SHA-256 `f62424e2…`。
  - 测试/构建：3.14 正式环境离线套件 374 passed（334 + 40 新增；`test_file.py` 19 单独取证 + 其余 355）；冻结 EXE 专项 9 passed；44 项复查/迁移 passed；基准三组规范化差异 0；真实 FFprobe、v3→v4 升级、挂载失联恢复、跨版本回切演练通过；冻结产物 304.9 MiB、双 exe 校验值已记录。
  - 人脸裁剪真实状态：3.14.11 无 `slimeface` cp314 轮子，不可用/未测；替身只证明分支与回落，不计作真实检测。
  - 恢复与回切：`docs/recovery.md` 第 8 节明确停写→核对未决→备份→隔离还原（区分 3.12 解释器回切与 B 版 v3 快照恢复）→媒体差异核对→单一写者；禁止原地降 schema。
  - D01 交接：前置 C11 + V10；记录任务入口、库根规则、已验证状态/复核语义、进程内 `RLock` 提交锁局限；保留 D～G 编号与范围。
- 最终结论：**候选验收在已实测范围通过但带阻塞；正式发布暂缓；D01 正式写入接管暂缓**。发布阻塞：Docker 容器未实测（无 Docker/Registry 502）、Windows 真实桌面完整交互未人工验收、真实站点/远端 CI 未运行、真实 NAS 未实测、真实人脸引擎不可用/未测、真实翻译模型/专用硬件未测。未执行打标签、上传发布产物、推送镜像或切换部署。
- 下一张可执行卡：D01（待阻塞项清零/人工验收确认后开工；原 D～G 编号不变）。

## d8f19eb7 独立复验后的 CP01～CP05 修复

- CPython 3.14.11 修复前独立补测 4 通过、8 失败。修复后原补测 12 项全部通过，另加 6 项覆盖已发布记录、证据冲突及多线程提示。离线回归 392 项通过，重新打包的 Windows EXE 专项 9 项通过。
- CP01、CP02 在移动返回时登记，核验异常立即停批。回滚前按预览身份核对目标，回滚后核对源身份和目标路径，仅核验通过才计入恢复数。核验只反映检查时的状态，外部程序仍可在随后修改文件。
- CP03 对账时检查各份证据中的大小、修改时间和摘要。无摘要时要求物理身份、大小与修改时间可核实，证据不足或矛盾时保留现场供复核。
- CP04 手动触发只验证，v* 标签推送才可发布已验证的镜像。工作流检查输入文件、挂载目录复扫和数据库。已检查 Bash 语法并在 Windows 映射路径运行脚本及 CLI 两次，复扫无新影片，v4 数据库完整且仅一条 committed。真实容器和远端工作流尚未验证。
- CP05 提示由同一任务的工作线程共享并加锁去重，任务关闭时清空。无任务时按进程去重，可显式重置。
- V10 既有实机验收缺口仍保留，正式发布及 D01 写入接管继续暂缓。
