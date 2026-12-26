# JavSP 阶段 B 发布说明：按需维护与中断恢复（B01–B08）

- 发布范围：B01 媒体/分片/版本索引、B02 只读体检、B03 预览计划与字段保护、B04 任务历史与提交意图、B05 统一增量修复执行器、B06 断点续作/失败重试/安全撤销、B07 CLI 与原 GUI 维护入口、B08 样本库迁移与故障演练
- 默认行为保持兼容：未传 `--action` 时旧 CLI/GUI 整理流程、旧 YAML 配置、环境变量与返回码不变；新增配置项均有默认值
- 基础文档：[恢复与迁移说明](../recovery.md)

## 1. 交付内容

| 任务 | 主要入口 | 说明 |
| --- | --- | --- |
| B01 | `javsp/library/index.py`、`javsp/library/fileid.py`、`javsp/storage/migrations/library.py` | `library.db` v1–v3 迁移；只读索引 works/items/parts；同号多版本独立、分片顺序保留、硬链接共用物理身份、改名沿用 item_id、挂载失联不清空既有记录 |
| B02 | `javsp/library/health.py`、`javsp/nfo.py`、`javsp/image.py` | 只读快速/深度体检；不可读/缺失/损坏区分；坏 JSON/NFO 按条目隔离；覆盖缺件、编号不一致、未翻译、分片、头像、孤立文件、空目录、命名偏差 |
| B03 | `javsp/core/plan.py`、`javsp/library/repair.py`、`javsp/library/naming.py` | 字段/路径差异、动作依赖与冲突列表；首次接管保护非空未知值、人工锁定值不覆盖；计划生成后手改 NFO/替换视频执行前判定过期并拒绝 |
| B04 | `javsp/core/transaction.py`、`javsp/storage/jobs.py`、`javsp/storage/migrations/library.py` | 任务/动作/尝试/检查点/变更前后身份/恢复路径；先写意图后发布；每文件发布记账；写前/发布后/确认前中断可核对；日志写失败安全停止 |
| B05 | `javsp/library/executor.py`、`javsp/library/repair.py`、`javsp/nfo.py`、`javsp/library/naming.py` | 补剧照、更新头像、字段补全、评分/分类、重译、重裁海报、重下载封面、重建 NFO、仅改名；只执行选定动作；保留未选字段/未知 XML 节点/锁定值；重复计划幂等 |
| B06 | `javsp/core/recovery.py`、`javsp/storage/jobs.py`、`javsp/gui.py` | 重启核对完成/未执行/需人工核对；断点续作复用翻译检查点；同号版本隔离与旧失败列表兼容；撤销预览/执行记录历史；外部替换与过期备份明确拒绝 |
| B07 | `javsp/config.py`、`javsp/__main__.py`、`javsp/gui.py`、`javsp/library/maintenance.py` | CLI `--action health/plan/apply/history/resume/undo-plan`；GUI 体检/预览/应用/取消/历史/恢复/撤销预览/确认撤销；原复选框映射到统一动作；显示路径、字段、风险、请求数与耗时范围 |
| B08 | `tools/bench.py`、`unittest/offline/`、`docs/recovery.md` | `library_drill` 脱敏样本库演练：中文路径、重复编号、断盘、低磁盘、手动改名、强退、恢复、撤销与未选文件核对；留存报告 |

### 新增配置（向后兼容）

```yaml
maintenance:
  # 覆盖/删除前备份保留天数（过期后明确不可撤销；0 仅供演练/测试）
  backup_retention_days: 14
  # 写入媒体目录前要求保留的最小可用磁盘空间（MiB）
  min_free_mib: 256
```

## 2. 使用入口

### CLI（保留原有默认行为）

```powershell
python -m javsp -c config.yml --action health --json
python -m javsp -c config.yml --action plan --only fanart,thumbs,rename --json
python -m javsp -c config.yml --action apply --plan-id <plan_id> --json
python -m javsp -c config.yml --action history --json
python -m javsp -c config.yml --action resume --plan-id <plan_id> --json
python -m javsp -c config.yml --action undo-plan --plan-id <plan_id> --dry-run --json
python -m javsp -c config.yml --action undo-plan --plan-id <plan_id> --json
```

- `--only` 支持动作/字段：`fanart`、`thumbs`、`fields:title,plot`、`retranslate:title`、`score`、`genre`、`nfo`、`rename`、`poster`、`recrop`、`cover`。
- `--item-id` 仅接收库内目标 ID（`item_id`/`work_id`/番号）；`--mode deep`/`--deep` 深度体检；`--allow-protected` 仅覆盖首次接管受保护值，人工锁定仍保留。
- 旧命令（不带 `--action`）继续按原逻辑整理；`-h` 帮助已列出新参数。

### GUI

- 新增“维护入口”按钮：体检、预览维护、应用计划、取消预览、历史、恢复、撤销预览、确认撤销。
- “仅补缺失剧照”映射到 `fill_fanarts` 动作，“仅更新演员头像链接”映射到 `update_actor_thumbs` 动作，与 CLI 共用同一计划/执行/历史引擎。
- 预览日志显示计划路径、字段差异、风险、预计请求数与耗时范围；取消预览不修改媒体目录。

## 3. 测试与验收

离线测试文件（均只使用临时目录、合成文件、模拟下载/翻译，不访问网络）：

- `test_library_index.py`（B01）：同号多版本、分片顺序、硬链接、改名沿用 ID、挂载失联保留索引、坏 JSON 隔离。
- `test_library_health.py`（B02）：只读/断网/深度体检、不可读/缺失/损坏区分、坏 JSON 不影响其他影片、各项问题编码。
- `test_plan_diff.py`（B03）：预览不写媒体、字段/路径差异、动作依赖、首次接管保护、锁定值与手改冲突、手改 NFO/替换源视频后计划过期拒绝。
- `test_commit_journal.py`（B04）：写意图前/文件发布后/数据库确认前中断、重启核对、日志写失败安全停止、外部替换进入人工核对。
- `test_targeted_repair.py`（B05）：只补图不抓取/翻译、只改名不调用模型、未选字段/未知 XML/锁定值保留、重复计划不重复写入、本地重裁海报、评分分类与重译。
- `test_resume_undo.py`（B06）：中断翻译不重跑、失败重试不碰同号其他版本、旧失败列表歧义保护、撤销恢复与历史记录、外部替换/备份过期拒绝。
- `test_maintenance_entry.py`（B07）：旧命令兼容、CLI 全流程、CLI 与 GUI 同快照动作一致、取消预览无媒体变化、GUI 复选框映射与体检。
- `test_maintenance_release.py`（B08）：样本库迁移与故障演练、文档与报告检查。

运行命令：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.venv\Scripts\python.exe -m pytest -q `
  unittest/test_avid.py unittest/test_file.py unittest/test_func.py unittest/test_lib.py `
  unittest/test_rescrape.py unittest/test_javsp_review.py unittest/test_javsp_followup.py `
  unittest/test_javsp_commit_safety.py unittest/test_javsp_round4.py unittest/test_javsp_round5.py `
  unittest/offline -ra
```

- 测试结果：**237 passed**（原 10 个基线文件 122 项全部通过，无失败、无跳过；阶段 A 离线测试 + 阶段 B 新增 33 项离线测试全部通过）。
- 样本库演练：`python tools/bench.py --scenario library_drill --repeat 1 --warmup 0 --out <out>`，报告写入 `<out>/library_drill_report.json` 与 `<out>/summary.md`；本次演练 8 个步骤全部通过（导入旧库、只读体检、预览不写盘、断盘保留索引、低磁盘阻止写入、强退恢复不重写、撤销恢复、未选文件/视频内容/其他版本/历史核对）。

## 4. 升级步骤

1. 保持原有 `config.yml` 即可运行；建议补充 `maintenance` 节点设置备份保留期与最小可用空间。旧 YAML、环境变量（如 `JAVSP_crawler.strategy`）继续生效。
2. 首次使用维护动作会在状态目录（默认 `%LOCALAPPDATA%/JavSP`）创建/升级 `library.db`；迁移前自动生成并校验 `backups/` 快照。
3. 先对脱敏副本执行 `health` → `plan` → `apply` → `history` → `undo-plan --dry-run`，确认无误后再对真实库操作；建议先备份 `config.yml` 与状态目录。
4. 现有“仅补剧照/仅更新头像”按钮在 GUI 中已映射到统一维护动作，也可继续用 CLI 旧配置入口运行默认整理。

## 5. 回切说明

- 停止执行维护动作；保留 `library.db`、`backups/`、`staging/` 与历史，不要删除未决事务。
- 运行 `--action history --json` 核对 `needs_review` 与未执行项；只有确认没有悬挂操作的目录才交回旧版流程。
- 需要回滚代码时切回阶段 A 提交；阶段 A 仍可直接读取既有媒体目录。若需撤销已执行的阶段 B 修改，使用 `--action undo-plan --plan-id <ID>`；备份过期或被外部替换时程序会明确拒绝，此时使用应用前自行备份的媒体目录/状态目录恢复。
- 缓存库 `cache.db` 损坏可直接删除重建；`library.db` 中的历史与未决意图不可从媒体目录重建。

## 6. 已知限制与后续

- 体检不会解码视频内容（无 ffprobe），对视频主要检查缺失、不可读、空文件与身份/大小变化；图片会校验可解码性。
- 重译需要配置翻译引擎；本地模型未启动时重译动作会失败并保留原文件，可在启动服务后运行 `--action resume` 继续（已完成字段不会重复调用模型）。
- 跨卷目录/文件重命名当前明确拒绝，需人工先确认；撤销依赖前置备份，超过 `backup_retention_days` 后不可撤销。
- 首次接管旧库时非空未知来源值默认受保护，需要明确选择字段/动作或使用 `--allow-protected` 才会覆盖（人工锁定值始终保留）。
- 当前为单机单执行器维护；多端并发、Web 服务与自动监控属于阶段 C/D。
