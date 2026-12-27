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
