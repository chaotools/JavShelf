# JavSP 阶段 C+ 发布说明与最终验收报告（V01 → V10）

- 基线提交：`7ac6a7dbbb7db59e8f096d7bc56c19e820cd8bdf`
- 目标解释器：**CPython 3.14.11** 常规 GIL 64 位构建
- 对照解释器：CPython 3.12.16（隔离环境 `.audit/cplus-v01/env312-lock`）
- 依赖锁：Poetry 2.5.3 / lock-version 2.1 / content-hash `40d4d314f817c459fbbbdd8160ff6cd4968ddb64b16e6071bdb1804391abc4de`
- `poetry.lock` SHA-256：`f62424e29d3b2390f4dd95370788a870c621cbc8940092f85664871ea28b15b6`
- 详细开发记录：[development-log-c-plus.md](../development-log-c-plus.md)
- 基线清单：[c-plus-baseline.md](c-plus-baseline.md)　依赖差异：[c-plus-dependency-diff.md](c-plus-dependency-diff.md)

## 1. 结论（候选验收 / 实际发布 / D01 开工分别记录）

| 判定 | 结论 | 依据 |
| --- | --- | --- |
| **候选验收** | **源码与 Windows 冻结候选在已实测范围内通过；完整候选验收带阻塞项** | 12 张卡源码/文档/测试落地；3.14.11 正式环境离线套件 374 项通过（原 334 + 新增 40）；冻结 EXE 专项 9 项通过；基准/迁移/回切/真实 FFprobe 证据齐全；但 Docker、真实桌面完整交互、真实站点/翻译/人脸引擎、远端 CI 未实测 |
| **实际发布** | **暂缓（不具备发布条件）** | 发布范围内仍有阻塞项（见第 7 节）；本次未打标签、未上传产物、未推送镜像、未切换部署 |
| **D01 正式写入接管** | **暂缓开工（等待阻塞项清零/人工验收确认）** | D01 前置为 C11 与 V10；C11 已满足，V10 已产出交接记录，但真实桌面交互与容器等阻塞项未清零，按任务书不标记发布通过 |

结论说明：本次完成了 C+ 全部 12 张卡的源码、测试、构建与文档交付；在 Windows x64 本机可测范围内，3.14.11 解释器、依赖锁、最小/桌面安装、CLI/GUI 冻结产物、五轮业务、故障注入、历史库升级、挂载失联恢复与跨版本回切均通过。未测环境没有被转化为测试成功：Docker 与真实桌面等缺口保留为明确阻塞项，因此不宣称“可正式发布”。

## 2. 版本、提交与产物

### 逐卡提交

| 卡片 | 提交 | 摘要 |
| --- | --- | --- |
| V01 | `52ce61d` | 冻结 C 基线、3.12.16 隔离环境、334 项基线与 B1/B2 复现 |
| R02b | `7c33d98` | 仅 intent 大视频同 inode 改写转入复核并禁用自动确认 |
| R05b | `b801a65` | 批量改名执行/回滚逐项复核、partial 与真实回滚统计 |
| V04 | `788cb49` | 人脸裁剪与默认安装解耦、五分支可见提示、可选 face 组 |
| V02+V03 | `aea4cb0` | 统一 CPython 3.14.11、精确约束、重建 Poetry 锁与最小/完整安装验证 |
| V05 | `c6ea604` | 等价替换字符前缀、分片矩阵、中文路径与默认/UTF-8 双模式对照 |
| V06 | `2cc83df` | 冻结打包加固（动态模块/资源/运行库）、中文空格路径与本地任务冒烟 |
| V07 | `003b4b6` | 打包业务专项（五轮/故障/缺模块反例/GUI 离屏清理）与策略门槛 |
| V08 | `5f90018` + `0c4fe41` | 工作流与 Docker 对齐 3.14.11、缓存隔离、macos-15-intel、V07 发布门槛、联网不跳过 |
| V09 | `d8d94ae` | 历史数据/平台/恢复边界复核、真实 FFprobe、跨版本回切演练 |
| V10 | 本文件所在提交 | 发布审查、恢复与回切指引、产物索引与 D01 交接 |

### 候选产物与校验值

| 产物 | 位置 | SHA-256 / 说明 |
| --- | --- | --- |
| 冻结 CLI | `C:\JavSP-cplus\dist314-cplus\JavSP.exe`（工作区联接 `.audit/cplus-v06/dist`） | `db8a948e9a5f0aa7cc59029194212aa2c2f2d0885ea23361496af60c084a6c27` |
| 冻结 GUI | 同上 `JavSP-GUI.exe` | `200d038599a770f2309943a324d0bed566a1ea5645a7f595e30a917d83215a18` |
| 冻结产物清单 | `.audit/cplus-v06/manifest.json` | 304.9 MiB；29 项必需文件全部存在；含 config/data/image、javsp 模块、Qt6Core/Gui/Widgets、platforms/qwindows.dll/qoffscreen.dll、sqlite3.dll、python314.dll、vcruntime140.dll、pywin32 DLL |
| 正式依赖锁 | `poetry.lock` | `f62424e29d3b2390f4dd95370788a870c621cbc8940092f85664871ea28b15b6` |
| 容器镜像 | **未构建（阻塞）** | 本机无 Docker/Podman，Registry 返回 502；无镜像摘要，不得宣称可用 |
| 旧版回切参考 | `dist_fixed/`（旧 3.12 构建） | `JavSP.exe` `1605ebf5…1c71d`；仅参考，不作候选放行依据 |

候选验收与发布状态分离：以上产物仅为本机候选验证，未上传 GitHub Releases/制品库，未打 git tag，未推送容器镜像，未切换任何实际部署。

## 3. 逐卡完成状态与证据

| 卡片 | 状态 | 关键验收与证据 |
| --- | --- | --- |
| V01 冻结 C 基线 | 完成 | 3.12.16 隔离锁环境 334 passed；44 项复查/迁移 passed；B1/B2 复现记录；`.audit/cplus-v01/`、`c-plus-baseline.md` |
| R02b 恢复判断 | 完成 | 新增 6 项测试；17 MiB after_publish 同 inode 改写转 `needs_review`、视频变更保持 `intent`、成功事件 0；未改动样本 `partial/published`；重复对账幂等；`.audit/cplus-r02b/` |
| R05b 批量改名 | 完成 | 新增 7 项测试；B2 五组场景 + 目标消失 + 提交锁验证；换源不误改名、替换目标不误移回、源占用记录未恢复、partial/rolled_back 准确；`.audit/cplus-r05b/` |
| V04 人脸裁剪解耦 | 完成 | `slimeface` 移入可选 `face` 组；五分支（模块缺失/DLL 失败/模型异常/无脸/成功）与裁剪位置断言；旧配置不丢失；同任务提示去重；真实引擎 3.14.11 **不可用/未测**；9 passed |
| V02 解释器统一 | 完成 | 约束 `>=3.14.11,<3.14.12`、`.python-version`、`tools/check_runtime.py`；3.12/3.15/自由线程/非 CPython/32 位反例 11 passed；`.audit/cplus-v02/` |
| V03 Poetry 锁 | 完成 | `poetry lock --regenerate`；仅 main / main+dev+gui / 空缓存 main 三套干净安装；`pip check` 无损坏；367→（含后续测试）正式环境 374 passed；锁安装前后不变；`c-plus-dependency-diff.md`、`.audit/cplus-v03/` |
| V05 分片与编码 | 完成 | 字符级 `_common_char_prefix` 等价替换；分片矩阵；3.12/3.14 × 默认 cp936/UTF-8 四组探针除模式外完全一致；连续两次整理不重复移动；4 + 19 passed；`.audit/cplus-v05/` |
| V06 冻结打包 | 完成（离屏范围） | 双入口/资源/动态模块/运行库清单；中文空格安装目录、不同 cwd、显式配置本地任务成功；缺失告警归因为可选模块/系统 DLL；`.audit/cplus-v06/` |
| V07 打包业务测试 | 完成 | `test_exe.py` 9 passed：显式构建目录与发布缺产物失败策略；五轮标题 First/First/First/Second/Second；缺图非零；补图/演员维护幂等；高版本库拒绝且源保留；缺模块反例（-h 通过但业务失败）；冻结 GUI 离屏存活无遗留；源码 GUI 离屏本地任务通过；`.audit/cplus-v07/` |
| V08 CI/Docker | 源码完成；Docker **阻塞** | 四工作流 YAML 通过、无活动旧版本引用、`macos-15-intel` 核验为 Intel x64、缓存键含 OS/arch/解释器/锁摘要、联网测试禁止 skip 计通过；Docker 两阶段 `python:3.14.11-slim` + main 最小镜像 + verify 前置 job；本机无 Docker/Registry 502，未实测；`.audit/cplus-v08/` |
| V09 数据/平台/恢复复核 | 完成复核并记录阻塞 | v3→v4 中文/锁定/未决动作保留与备份校验；挂载失联恢复不重复；基准三组规范化差异 0；真实 FFprobe 8.1.1 探测/缓存/只读/超时/降级；跨版本回切（3.12 读 v4、B 读 v3 快照、B 拒 v4 不改副本）；`.audit/cplus-v09/` |
| V10 发布审查与交接 | 完成 | 本文件、`docs/recovery.md` 第 8 节、README C+ 说明、CHANGELOG、C+ 进度清单 |

## 4. 测试与构建结果汇总

- **基线（3.12.16，受审锁）**：全量 334 passed（88 warnings，均来自 tqdm/pydantic 上游）；复查/补充/迁移 44 passed；`library_drill` 8 步、`c_stage_quality` 5 项通过。
- **候选（3.14.11，正式锁）**：离线套件 **374 passed**（原 334 + C+ 新增 40；其中 `test_file.py` 19 项在独立运行中 19 passed，其余 355 项在合并运行中 355 passed，0 failed/skipped/warnings；合并运行时 `test_file.py` 的临时大文件清理被本机沙箱安全策略拦截，非项目失败，已拆分取证）。
- **正式环境专项**：44 项复查/迁移 44 passed；`test_cplus_r02b_recovery.py` 6、`test_cplus_r05b_layout.py` 7、`test_cplus_v04_crop_engine.py` 9、`test_cplus_v02_runtime.py` 11、`test_cplus_v05_slice_encoding.py` 4、`test_cplus_v07_gui.py` 1、`test_cplus_v09_review.py` 2。
- **冻结产物专项**：`JAVSP_EXE_DIR=dist JAVSP_REQUIRE_EXE=1 pytest -v unittest/test_exe.py` → **9 passed**（`.audit/cplus-v07/exe-run-v.log`）。
- **基准对照（3.12 vs 3.14，同合成样本）**：`library_drill`/`c_stage_quality`、`strategy_compare`/`cache_rounds`、`small_batch`/`fault_injection` 三组记录规范化差异均为 **0**；并发 1/3/8 工作者均 24/24，硬链接清单稳定，故障注入 4/8 完成与失败分类一致，缓存请求 8/8/0 与字段/清单摘要一致（`.audit/cplus-v09/comparison.txt`）。
- **构建**：`poetry run python setup.py build_exe -b .audit/cplus-v06/dist` 在 3.14.11 环境退出码 0，产物 304.9 MiB；29 项必需文件齐全；缺失告警均为上游可选模块/系统或可选 Qt DLL，无业务必需依赖缺失。

## 5. 人脸裁剪真实状态、配置迁移与已知限制

- **真实人脸裁剪引擎状态：不可用/未测（3.14.11）**。PyPI `slimeface 2024.9.27` 仅提供 cp36–cp313 轮子与 sdist，无 cp314 轮子；本机 3.14.11 未安装该扩展。替身测试只验证分支/回落/提示与裁剪位置，**不计作真实人脸检测成功，不宣称与真实引擎等价**。若交付环境依赖真实人脸效果，需在兼容环境单独验收并作为 3.14 升级阻塞项；当前不自动下载模型/DLL/切换新引擎。
- **配置迁移**：旧 `config.yml` 与旧 `engine: null` / `engine.name: slimeface` 解析保持，不静默改写旧配置；`slimeface` 移入可选 `face` 组；`naming_profile`、`max_site_concurrency`、`only_missing`、`maintenance` 等新键均有默认值；旧 YAML 无需修改。数据库 `library.db` 从 v3 自动升级 v4，升级前生成并校验 `backups/library-v3-*.db`，不原地降 schema。
- **已知限制**：
  - 进程内提交锁仅串行同进程写入者，不阻止外部程序或跨进程并发改写；批量改名与恢复依赖身份/时间/摘要核对，大文件不强制全量哈希。
  - Docker 镜像、真实桌面鼠标键盘交互、真实 NAS 设备与架构、远端 GitHub Actions 运行、真实站点抓取、外部翻译模型/专用硬件未实测（见阻塞清单）。
  - `test_file.py` 在合并运行中受本机沙箱临时文件清理策略影响，已单独取证；CI 在标准 runner 上应完整运行。

## 6. 恢复与回切顺序（解释器回切 vs B 版 v3 库恢复）

标准顺序（详细命令与核对见 [docs/recovery.md](../recovery.md) 第 8 节）：

1. **停写**：停止所有 JavSP/GUI/维护任务与自动化，不再执行 `apply/resume/undo-plan` 或普通整理。
2. **核对未决动作**：运行 `python -m javsp -c config.yml --action history --json`，检查 `needs_review`、`recovery_required`、intent/published 文件变更与待复核路径；保留 `backups/`、`staging/`。
3. **备份**：保存当前 `library.db`（连同 `-wal/-shm`）、`cache.db`、`backups/`、`staging/`、`config.yml` 的一致副本；记录当前提交与锁摘要。
4. **隔离还原**：在独立空目录验证旧环境读取副本；**解释器回切**（3.14.11 → 3.12.16 同业务代码）可直接使用当前代码的 3.12 隔离环境读取 v4 副本（已演练：version=4、integrity ok、FK 空、中文/锁定/动作保留）；**回切到 B 版**必须使用迁移生成的 v3 快照复制到独立状态目录，由 B 版打开（已演练：version=3、integrity ok），禁止 B 版直接打开/降级 v4 库（会抛 `SchemaTooNewError`，已演练副本未被修改）。
5. **核对媒体差异**：按 `actions/file_changes` 与目录清单比对升级/回切期间的文件变化、分片归属与事件；SQLite 快照只恢复迁移时点数据，不能撤销已发生的媒体移动，需按动作历史/备份人工核对。
6. **恢复单一写者**：确认无未决冲突后仅启动一个写入者；回切后任务不重复确认（恢复对账幂等，已确认动作不会再次产生 `action_committed`/`action_recovered_committed`）。

回切负责人：发布操作者/项目维护者（需人工确认并执行）；触发条件：候选产物业务冒烟失败、数据库不一致、迁移/恢复出现未解释冲突、真实平台验收未通过或需要临时回到 3.12/B 版。任何回切均先在独立副本验证，保留现场与证据。

## 7. 发布阻塞与未测清单

| 项 | 状态 | 影响 / 复跑入口 |
| --- | --- | --- |
| Docker 镜像构建、容器内运行、无网络挂载任务、镜像 tag/摘要核验 | **阻塞** | 本机无 Docker/Podman，Registry 502；需在具备 Docker 且可访问镜像仓库的环境执行 `docker buildx build --platform linux/amd64 -f docker/Dockerfile -t javsp-ci:verify --load .` 并复跑 `.github/workflows/docker-build.yml` 的 `verify-image` 步骤；核实 `python:3.14.11-slim` 标签与摘要 |
| Windows 真实桌面 GUI 完整交互（鼠标/键盘/真实显示器） | **阻塞/待人工** | 本机仅能离屏验证（源码 GUI 离屏本地任务通过、冻结 GUI 离屏存活/退出清理通过）；需在真实桌面会话人工完成选择目录/配置/开始/停止验收 |
| 真实站点联网测试与远端 GitHub Actions 运行 | 未测（未授权触发） | 保留 `.github/workflows/test-web-funcs.yml`（禁止 skip 计通过）；需授权后运行并记录真实结果 |
| 真实 NAS 设备/主要架构与实机挂载失联 | 未测 | 已做临时目录挂载失联/恢复演练；真实 NAS 与 Docker 多架构待实机 |
| 真实人脸引擎（slimeface） | **不可用/未测** | 3.14.11 无 cp314 轮子；需兼容环境单独验收，不计作替身通过 |
| 真实翻译模型/专用硬件/真实账号 | 未测（按授权与部署范围） | 未访问真实账号/站点，未调用 `local_ai`；需单独授权验收 |

非交付平台或可选功能缺口（Linux/macOS 冻结产物、macOS x64 runner 实际运行、ARM NAS、真实站点/翻译/人脸）已列为限制/待验，不混作通过。

## 8. D01 交接记录

- **前置继承**：D01 前置为 **C11 与 V10**；两者均已完成交付物，但上述发布阻塞项未清零前，D01 正式写入接管暂缓。保留原 D～G 编号与范围，不提前实现 D～G 功能。
- **任务入口**：
  - 普通整理：`python -m javsp -c config.yml`（CLI）或 `javsp.gui.MainWindow`（GUI）；任务上下文 `javsp.core.transaction.create_task_context` / `task_scope` / `TaskContext`；提交日志 `CommitJournal`；恢复对账 `javsp.core.recovery.reconcile_library` / `resume_plan`；维护入口 `python -m javsp -c config.yml --action health|plan|apply|history|resume|undo-plan`。
  - 库根规则：所有路径解析基于 `TaskContext.root` 或 `cfg.scanner.input_directory`；普通整理/维护/恢复共享同一 `library.db` 提交记录；状态目录由 `storage.state_dir` 或平台默认目录决定（Windows `%LOCALAPPDATA%/JavSP`，Linux `$XDG_DATA_HOME/JavSP` 或 `~/.local/share/JavSP`，容器 `/state`）；索引按物理身份沿用 `item_id`，同号多版本独立条目。
- **已验证的状态与复核语义**：
  - 动作状态：`intent`（写意图）→ `published`（逐文件记账）→ `committed`（全部核对后确认）；中断对账只补记一次，失败/仅预览不产生确认；`needs_review`/`recovery_required` 禁用自动确认，重复对账不追加成功事件且不覆盖文件；旧记录缺身份字段、跨卷缺摘要、目标/源冲突均保持现场并返回复核路径。
  - 批量改名：整批预检 + 每次移动前复核身份/目标空闲 + 同库提交锁；失败倒序仅还原可证明归属且原路径空闲的文件，目标消失/身份不符/源占用记入 `unrecovered`，返回 `partial` 与 `review_paths`；正常完全回滚保持 `failed` 与真实 `rolled_back`。
  - 数据兼容：`library.db` v4（v1–v3 脚本未改）；`field_decisions`、`actors`、`actor_aliases`、`credits`、`media_streams`；手工锁定字段不覆盖；备份过期/缺失 fail-closed。
- **现有锁的局限**：提交锁为进程内按库根 `threading.RLock`，SQLite 写串行与连接隔离仅在进程内/单机单写者假设下有效；不阻止外部程序、其他进程或网络共享写入。D01 若引入跨进程/服务化写入，需另行设计跨进程锁、单写者约束与冲突检测，不能依赖现有进程内锁。
- **交接产物**：候选 EXE/GUI 哈希与清单（第 2 节）、正式锁与差异表、测试报告与证据目录（`.audit/cplus-*`）、恢复与回切步骤（`docs/recovery.md`）、阻塞与复跑入口（第 7 节）。

## 9. 从干净环境复跑命令

```powershell
# 解释器与锁
poetry --version
poetry run python -VV
poetry run python tools/check_runtime.py
poetry check --lock

# 最小安装 / 桌面开发安装（各自独立空环境）
poetry install --only main
poetry run python -m javsp -h
poetry install --with dev,gui

# 离线回归
$env:QT_QPA_PLATFORM = "offscreen"
poetry run pytest -q unittest/test_avid.py unittest/test_file.py unittest/test_func.py unittest/test_lib.py unittest/test_rescrape.py unittest/test_javsp_review.py unittest/test_javsp_followup.py unittest/test_javsp_commit_safety.py unittest/test_javsp_round4.py unittest/test_javsp_round5.py unittest/offline -ra --junitxml=review-results.xml

# 冻结打包与打包专项
poetry run python setup.py build_exe -b dist
$env:JAVSP_EXE_DIR = "dist"; $env:JAVSP_REQUIRE_EXE = "1"
poetry run pytest -q unittest/test_exe.py -ra --junitxml=exe-results.xml

# 基准与恢复演练
poetry run python tools/bench.py --scenario library_drill --scenario c_stage_quality --repeat 1 --warmup 0
poetry run python tools/bench.py --scenario small_batch --scenario fault_injection --workers "1,3,8" --repeat 3 --warmup 1
poetry run python tools/bench.py --scenario strategy_compare --scenario cache_rounds --repeat 3 --warmup 1

# Docker（需 Docker 守护进程与可访问 registry 的环境）
docker buildx build --platform linux/amd64 -f docker/Dockerfile -t javsp-ci:verify --load .
docker run --rm --network none --entrypoint /app/.venv/bin/python javsp-ci:verify -c "import sys,sysconfig; assert sys.version_info[:3]==(3,14,11) and not sysconfig.get_config_var('Py_GIL_DISABLED'); print(sys.executable)"
```

## 10. 证据索引

- 基线：`.audit/cplus-v01/`、`docs/releases/c-plus-baseline.md`
- R02b/R05b：`.audit/cplus-r02b/`、`.audit/cplus-r05b/`
- V04/V02/V03：`.audit/cplus-v04/`、`.audit/cplus-v02/`、`.audit/cplus-v03/`、`docs/releases/c-plus-dependency-diff.md`
- V05：`.audit/cplus-v05/`
- V06/V07：`.audit/cplus-v06/`、`.audit/cplus-v07/`
- V08：`.audit/cplus-v08/`
- V09：`.audit/cplus-v09/`（`comparison.txt`、`ffprobe-real.log`、`rollback-drill.log`、`full-314-no-file.*`）
- 进度清单：`docs/releases/phase-c-plus-checklist.md`
