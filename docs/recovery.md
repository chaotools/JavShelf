# 样本库迁移、备份、恢复与回切说明（阶段 B）

## JavShelf 首次启动和回切

先退出 JavSP，备份配置和整个状态目录。将原 `config.yml` 复制到新程序旁，检查其中的路径。程序不会自动覆盖配置。旧的日志、事件文件和失败列表留在原处。

默认目录下首次访问存储时，如果尚无 `JavShelf` 目录，程序会检查同级的 `JavSP`。导入包括 `library.db`、`cache.db` 及相应 SQLite 日志、`backups/`、`staging/`、`images/`。程序校验临时副本并更新撤销记录中的内部路径，最后整体改名。导入期间请勿运行旧程序。旧库损坏、版本过新、目录含链接或复制期间数据库发生变化时，程序会停止导入。保留原件，排查原因后再试。

- **自定义目录**。指定 `storage.state_dir` 或挂载容器 `/state` 时直接使用原路径，不自动复制。若要隔离两个版本，请使用独立目录，并保留引用旧备份的原路径。
- **已有目标目录**。即使为空也不合并。需要重新导入时先停掉两版程序，把现有 JavShelf 状态目录完整备份并移到旁边，确认没有新任务需要保留后再启动。
- **核验和回切**。先运行 `JavShelf.exe --action history --json`，核对任务，再预览撤销。回切前完成下方的停写和未决动作检查。默认导入是单次快照，新版产生的历史不会回写 JavSP，回切不会自动还原媒体文件。


本说明对应阶段 B（B01–B08）：媒体索引、只读体检、预览计划、提交意图、增量修复、断点续作与安全撤销。所有演练均在临时目录/脱敏副本内进行，不读取真实媒体目录、不访问网络。

## 1. 数据与目录约定

| 路径 | 内容 | 是否可重建 |
| --- | --- | --- |
| `<状态目录>/library.db` | 媒体索引（works/items/parts）、预览计划、字段保护状态、任务历史、动作、事件、文件变更 | 索引可由媒体目录重建；历史与撤销所需的变更记录**不可**从媒体目录恢复 |
| `<状态目录>/cache.db` | 站点结果、译文、图片缓存 | 可删除重建 |
| `<状态目录>/backups/plans/<plan_id>/<action_id>/` | 覆盖/删除前的前置副本（仅修改已有文件或删除时生成） | 过期前用于撤销；不能单独重建 |
| `<状态目录>/staging/<plan_id>/<action_id>/` | 发布前暂存并校验的文件 | 可清理；未决事务期间保留 |
| `docs/releases/phase-b.md` | B 阶段发布与演练报告 | 文档 |

状态目录由 `storage.state_dir` 指定；留空时使用平台默认目录（Windows 为 `%LOCALAPPDATA%/JavShelf`，Linux 为 `$XDG_DATA_HOME/JavShelf` 或 `~/.local/share/JavShelf`，容器为 `/state`）。多个客户端/机器不要直接共享可写 SQLite。

## 2. 备份与保留期限

- 每次修改或删除已有文件前，先复制到 `backups/plans/<plan_id>/<action_id>/`，记录备份路径、SHA-256、创建时间与到期时间；备份完成并记录提交意图后才触碰正式目标。
- 保留期限由 `maintenance.backup_retention_days` 控制，默认 14 天。到期后撤销预览会返回 `backup_expired` 并明确拒绝撤销（`0` 表示立即到期，仅供演练/测试）。
- 新建文件（如补剧照）不需要前置备份；撤销时仅当目标内容与身份仍与发布记录一致才删除，不覆盖外部替换后的文件。
- 低磁盘保护：`maintenance.min_free_mib`（默认 256 MiB）为写入前要求保留的最小可用空间；空间不足时在写意图/写媒体之前停止，媒体目录不变。
- 恢复前不要在未核对的情况下删除 `backups/` 或 `staging/`；核对完成并通过撤销/恢复后，可按保留期限人工清理过期计划目录。

## 3. 标准迁移步骤（先复制样本库）

1. 停止旧版 JavSP / GUI 任务，备份 `config.yml` 与状态目录；准备一份脱敏媒体库副本。
2. 运行只读体检（不联网、即使媒体目录只读也可运行）：
   ```powershell
   python -m javsp -c config.yml --action health --json
   ```
   检查问题编码（缺件、损坏、编号不一致、未翻译、分片、头像、孤立文件、空目录、命名偏差）。
3. 生成预览计划（不写媒体目录）：
   ```powershell
   python -m javsp -c config.yml --action plan --only fanart,thumbs,rename --json
   ```
   - `--only` 可用动作/字段：`fanart`、`thumbs`、`fields:title,plot`、`retranslate:title`、`score`、`genre`、`nfo`、`rename`、`poster`、`recrop`、`cover`。
   - `--item-id <item_id>` 或库内番号可限定条目；`--allow-protected` 可覆盖首次接管时受保护的非空值（人工锁定值仍保留）。
   - 预览会显示路径变化、字段差异、风险、预计请求数和耗时范围；确认后记录 `plan_id`。
4. 应用计划（执行前重新校验配置与文件快照；NFO 被手改或源视频被替换会标记 `stale` 并拒绝套用）：
   ```powershell
   python -m javsp -c config.yml --action apply --plan-id <plan_id> --json
   ```
5. 查看历史与恢复状态：
   ```powershell
   python -m javsp -c config.yml --action history --json
   ```
6. 中断/失败后续作（只补未完成动作；已完成的翻译通过动作检查点复用，不重新调用模型）：
   ```powershell
   python -m javsp -c config.yml --action resume --plan-id <plan_id> --json
   ```
7. 撤销预览与安全撤销：
   ```powershell
   python -m javsp -c config.yml --action undo-plan --plan-id <plan_id> --dry-run --json
   python -m javsp -c config.yml --action undo-plan --plan-id <plan_id> --json
   ```
   目标被外部替换、原位置被占用或备份过期时返回 `blocked` 且不改动任何文件；撤销本身生成新的 `undo` 计划、运行、动作与文件变更记录。

## 4. 故障与中断处理矩阵

| 场景 | 程序行为 | 用户处理 |
| --- | --- | --- |
| 挂载/磁盘暂时离线 | 索引同步/体检返回 `library_unavailable`，**不清空**已有 works/items/parts 记录 | 恢复挂载后重新体检或生成计划 |
| 写意图前崩溃 | 仅可能有状态目录暂存/备份，媒体目录未变；重启列为未执行/可续作 | 运行 `--action resume` |
| 每次文件发布后、数据库确认前崩溃 | 根据期望内容摘要与文件身份核对；目标一致则补记完成，不重复写入；部分完成只补剩余项 | 运行 `--action resume`；不一致项会进入人工核对 |
| 目标被外部替换 | 计划执行前校验为 `stale` 拒绝；中断后核对不一致标为 `needs_review`；撤销预览冲突 `target_replaced` | 保留现场，人工核对后重新生成计划 |
| 备份过期/丢失 | 撤销预览冲突 `backup_expired`/`backup_missing`，明确不可撤销 | 不做自动恢复；人工从其他备份恢复 |
| 日志/数据库写失败 | 写意图日志失败时在触碰正式目标前安全停止 | 修复状态目录权限/空间后重试 |
| 手动改名 | 索引按物理身份沿用原 `item_id`，新路径更新；体检报 `naming_deviation` | 用 `rename` 动作按模板预览后统一改名 |
| 低磁盘空间 | 写入前返回 `InsufficientSpaceError`，媒体不变 | 清理空间后重新应用计划或续作 |
| 同号多版本（重复编号） | 每个版本独立 `item_id`；计划/恢复只针对选定版本；旧失败列表同号多版本不唯一时标为 `ambiguous` 不误重试 | 用 `--item-id` 指定版本 |

## 5. 回切步骤

1. 关闭新维护入口（不再执行 `--action apply/resume/undo-plan`），保留 `library.db`、`backups/` 与 `staging/`，不要删除未决事务。
2. 运行 `--action history --json` 核对 `needs_review` 与未决提交；对已确认没有悬挂操作的目录才交回旧版 JavSP 处理。
3. 旧版 CLI/GUI 仍按原 `config.yml` 运行；若需完全回滚代码，可切回阶段 A 提交。阶段 B 未改变 `movie.json` 核心字段与 NFO 输出格式（增量修改会保留未知 XML 节点）。
4. 媒体目录可使用应用前备份或 `--action undo-plan` 恢复；SQLite 快照不能单独撤销已完成的磁盘移动。

## 6. 本轮样本库演练记录

- 演练命令：`python tools/bench.py --scenario library_drill --repeat 1 --warmup 0 --out <out>`
- 报告：`<out>/library_drill_report.json`、`<out>/summary.md` 的“样本库迁移与故障演练”表。
- 覆盖：中文路径、同号双版本、手动改名、只读体检、预览不写盘、临时断盘不清空索引、低磁盘空间阻止写入、发布后/确认前意外强退与恢复不重写已发布文件、撤销恢复、未选文件/视频内容/其他版本不变、历史记录留存。
- 最近一次演练记录见 [阶段 B 发布说明](./releases/phase-b.md)。

## 7. 阶段 C 补充（C01–C11）

- 普通整理（`RunNormalMode` / CLI 入口）在显式任务上下文与状态目录可用时，与维护动作共享同一 `library.db` 提交记录（runs/jobs/actions/file_changes/events）；发布前写意图、逐文件发布记账、全部核对后再确认。发布后/确认前中断，重启核对只补记一次已确认变更；失败与仅预览不产生确认事件。详见 [阶段 C 发布说明](./releases/phase-c.md)。
- `library.db` 追加 v4 迁移（`field_decisions`、`actors`、`actor_aliases`、`credits`、`media_streams`）；v1–v3 脚本保持不变，升级前仍生成并校验 `backups/` 快照。B 版程序会因 `user_version=4` 抛出 `SchemaTooNewError` 拒绝打开；回切必须停写保全 v4 库与备份，把 v3 快照复制到独立空状态目录验证后由 B 版打开，且快照只能恢复迁移时点数据、不能自动撤销此后的媒体变更（详见 `docs/releases/phase-c.md` 第 5 节）。
- 缓存库连接在工作线程结束时释放，避免连接数随影片数增长；并发首次初始化由进程内/跨进程锁串行。图片缓存带归属标记且只清理可证实属于缓存的布局文件，`images/` 下人工文件不会自动删除。容量统计按 UTF-8 字节计算。
- 演员显示名修改会写 `backups/actors/<plan_id>/` 的 NFO 前置备份并记录到 `plans(kind='actor_rename')`，可用 `undo_actor_display_rename` 恢复显示名、关系与锁定值；目录改名独立确认，不随显示名修改自动发生。
- FFprobe 只读探测结果按分片/文件身份与探测版本缓存在 `media_streams`；缺 FFprobe 时明确降级，超时/取消会终止子进程。重复检测全程只读，硬链接合并且不重复计算空间。
- Jellyfin 命名模板为可选预览/确认改名能力（`naming_profile: jellyfin`），共享 NFO 冲突与路径过长会阻止应用；默认仍为 `default`。

## 8. 阶段 C+ 恢复与回切顺序（CPython 3.14.11）

C+ 在保留阶段 B/C 全部数据保护语义的基础上，明确以下停写、核对、备份、隔离还原、媒体比对与单写者恢复顺序。详细验收与阻塞见 [阶段 C+ 发布说明](./releases/phase-c-plus.md)。

1. **停写**：停止所有 JavShelf 和 JavSP CLI/GUI、维护计划、自动化任务与外部整理脚本，不再执行 `--action apply/resume/undo-plan` 或普通整理。
2. **核对未决动作**：运行 `python -m javsp -c config.yml --action history --json`，检查 `needs_review`、`recovery_required`、`intent`/`published` 文件变更与复核路径；保留 `backups/`、`staging/` 与当前文件现场，不删除、不覆盖外部替换物。
3. **备份**：保存当前 `library.db`（连同 `-wal/-shm`）、`cache.db`、`backups/`、`staging/`、`config.yml` 的一致副本，记录当前提交、锁文件摘要与候选产物校验值。
4. **隔离还原（区分两种回切）**：
   - **解释器回切（3.14.11 → 3.12.16 同业务代码）**：使用保留的 3.12 隔离环境在独立目录打开备份副本核对（v4 库可直接读取，`user_version=4`、`integrity_check=ok`、外键检查为空、中文/锁定字段/动作记录保留），确认后再切回 3.12 写者；不修改唯一副本。
   - **回切到 B 版（v3）**：禁止原地降 schema 或用 B 版直接打开 v4 库（会抛出 `SchemaTooNewError`，副本保持不变）。必须使用升级时生成并校验的 `backups/library-v3-*.db` 快照，复制到**独立空状态目录**作为 `library.db`，由 B 版仅打开/核对 `user_version=3` 与 `integrity_check=ok` 后再运行；快照只包含迁移时点数据，不能自动撤销升级后的媒体变化。
5. **核对媒体差异**：按 `actions/file_changes`、动作历史与目录清单比对相对路径、文件摘要、分片归属与事件；对已移动/改名/替换文件人工核对或使用受控撤销，不以数据库快照覆盖媒体。
6. **恢复单一写者**：确认无未决冲突后只启动一个写入者；恢复对账幂等，已确认动作不会重复产生 `action_committed`/`action_recovered_committed`。现有提交锁为进程内按库根 `RLock`，不阻止外部程序或其他进程写入，跨进程/服务化前需另设单写者约束。

C+ 额外保护：`after_publish` 与逐文件记账之间仅 `intent` 的大视频同 inode 改写会转入 `needs_review` 并保留文件；批量改名执行/回滚逐项复核身份，目标被替换、源被占用或目标消失均记入 `unrecovered` 并返回 `partial`/`review_paths`；旧记录缺身份字段、跨卷缺摘要不自动确认。
