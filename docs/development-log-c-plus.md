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
