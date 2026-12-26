# JavSP 阶段 C 发布说明：质量与执行引擎（C01–C11）

- 基线：`02b1d8b`（阶段 A/B 已完成）
- 发布范围：C01 复验与外部补测、C02 缓存连接上限/目录保护/字节容量、C03 缓存代际隔离与失败刷新、C04 统一任务上下文与正式提交记录、C05 有界流水线与并发配额、C06 翻译限流与可追溯复核、C07 字段择优/编号冲突拦截/补抓、C08 演员中心与显示名独立确认、C09 只读媒体探测与重复检测、C10 Jellyfin 可选命名模板、C11 发布与质量样本
- 兼容性：保留现有 Python 核心、SQLite（v1–v3 原迁移不动，新增 v4）、PySide6、CLI 与旧 YAML 配置；未修改任何外部 Jellyfin 代码或数据库
- 基础文档：[恢复与迁移说明](../recovery.md)　[开发记录](../development-log-c.md)

## 1. 交付内容

| 任务 | 主要入口 | 说明 / 验收标识 |
| --- | --- | --- |
| C01 | `unittest/offline/test_phase_a_review.py`、`docs/development-log-c.md` | 固定 A/B 基线；区分原有失败、外部补测失败、缺口测试；留存八步演练与冷/热/禁用三组原始记录（`baseline_cg`） |
| C02 | `javsp/storage/db.py`、`javsp/storage/cache.py`、`javsp/__main__.py` | 线程结束释放连接且连接数有界；跨线程/进程初始化文件锁；图片缓存归属标记与布局识别，非缓存文件原样保留；UTF-8 字节容量核算与淘汰（`bounded_cache`） |
| C03 | `javsp/storage/cache.py`、`javsp/crawler/strategy.py`、`javsp/__main__.py` | 临时失败独立命名空间，不覆盖最后成功结果；错误缓存命中不累加熔断计数；尝试流水号拒绝超时旧线程回写；fc2fan 镜像路径进入作用域；最终合并按配置优先级（`cache_generation`） |
| C04 | `javsp/core/transaction.py`、`javsp/config.py`、`javsp/core/events.py`、`javsp/storage/cache.py`、`javsp/__main__.py` | `TaskContext`（不可变库根/配置/运行 ID/缓存/取消令牌）、上下文绑定与线程传播；普通整理写入统一 actions/jobs/file_changes/events 提交记录；中断后恢复只补记一次；失败/仅预览无提交确认；每库提交锁（`commit_boundary`） |
| C05 | `javsp/core/pipeline.py`、`javsp/core/scheduler.py`、`javsp/core/events.py` | 有界分阶段流水线、暂停/恢复/取消/超时/队列满载事件、每任务唯一终态；`SiteLimiter` 每站并发配额、`commit_slot` 每库串行；普通整理提交区使用每库提交锁（`pipeline_limits`） |
| C06 | `javsp/services/translation.py`、`javsp/web/translate.py`、`javsp/library/executor.py` | 并发限制作用于实际发出请求的引擎调用；同键单飞只派发一次；术语占位符丢失/重复/漏段标记 `needs_review`；复核原因写入 `movie.json` 侧车、结构化事件与动作检查点；异常重译不覆盖现有文件，锁定字段拒绝覆盖（`translation_dispatch`） |
| C07 | `javsp/core/matcher.py`、`javsp/__main__.py`、`javsp/storage/migrations/library.py` | 调度排名与最终字段优先级分离；字段候选、来源、理由与规则版本持久化到 `field_decisions`；必填字段/禁用封面/下载失败封面在剩余站点内补抓；明确错号结果拦截且不移动文件（`matcher_fallback`） |
| C08 | `javsp/library/actors.py`、`javsp/storage/migrations/library.py` | `actors`/`actor_aliases`/`credits`；同名不同人不自动合并，别名允许歧义；显式合并/拆分与受影响作品预览；显示名修改只更新选中关系与 NFO，目录改名独立确认；计划支持撤销并保留锁定值（`actor_registry`） |
| C09 | `javsp/services/probe.py`、`javsp/library/duplicates.py`、`javsp/library/fileid.py` | FFprobe 只读探测与按文件身份缓存到 `media_streams`；缺 FFprobe 明确降级，超时/取消可终止子进程；重复检测先物理身份（硬链接不重复计空间）再大小/抽样/完整摘要，区分字幕版、剪辑版、分片，全程只读（`media_probe`） |
| C10 | `javsp/library/naming.py`、`javsp/config.py`、`config.yml` | 保留默认规则；可选 `jellyfin` 命名模板按父目录名精确构造多版本/分片文件名；预览关联字幕、图片、NFO 与路径长度；共享 NFO 元数据冲突先反馈；无确认不批量改名（`naming_profiles`） |
| C11 | `tools/bench.py`、`docs/releases/phase-c.md`、`.github/workflows/test-basic-funcs.yml` | 旧基线、A 补测与 C 新增测试全部进入离线/CI；`c_stage_quality` 样本检查重复/硬链接、命名、探测降级、演员与流水线；按策略/缓存/并发/重复统计并区分热缓存无网络样本与网络失败（`phase_c_release`） |

### 新增配置（均有默认值，旧 YAML 无需修改）

```yaml
summarizer:
  path:
    # default 保持原有规则；jellyfin 为可选 Jellyfin 命名模板（C10）
    naming_profile: default
other:
  # 每站点并发请求上限（0 表示不额外限制；C05 调度配额）
  max_site_concurrency: 0
```

### 兼容的新表与迁移

`library.db` 在 v3 之后追加 v4（v1–v3 脚本未改动）：`field_decisions`、`actors`、`actor_aliases`、`credits`、`media_streams`；升级前仍自动生成并校验 `backups/` 快照。

## 2. 测试与验收结果

运行环境：Windows Python 3.12.16（venv），pytest 9.2.0，`QT_QPA_PLATFORM=offscreen`；仅使用临时目录、合成文件与模拟站点，不读取真实媒体库、不访问外部网络。

### 最终全量命令

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.venv\Scripts\python.exe -m pytest -q `
  unittest/test_avid.py unittest/test_file.py unittest/test_func.py unittest/test_lib.py `
  unittest/test_rescrape.py unittest/test_javsp_review.py unittest/test_javsp_followup.py `
  unittest/test_javsp_commit_safety.py unittest/test_javsp_round4.py unittest/test_javsp_round5.py `
  unittest/offline -ra
```

结果：**301 passed**（原 10 个既有测试文件 122 项 + 离线测试 179 项；无失败、无跳过、未降低断言）。离线测试包含原有 A/B 离线用例 115 项、A 补测 19 项与 C 阶段新增 45 项。

### 验收矩阵

| 标识 | 证据 |
| --- | --- |
| `baseline_cg` | C01 基线：原有离线测试 237 项中 1 项并发初始化竞态失败（已复现并指派 C02 修复），A 补测 19 项中 15 项失败（分别指派 C02/C03/C06/C07）；`library_drill` 八步通过；冷/热/禁用原始记录留存 `.audit/c01-bench` |
| `bounded_cache` | `test_c02_bounded_cache.py` 5 项：多轮抓取后连接数有界、非缓存文件（含中文/二进制）保留、缓存分片孤儿清理、UTF-8 字节容量淘汰、归属标记 |
| `cache_generation` | `test_c03_cache_generation.py` 4 项：镜像作用域区分、错误缓存命中不熔断、失败刷新保留有效结果、慢旧响应不回写、配置顺序优先于指标排名 |
| `commit_boundary` | `test_c04_commit_boundary.py` 3 项：发布后/确认前中断重启只补记一次并产生一次提交事件；失败与仅预览无提交通知；两个库根交替执行不串路径/配置/历史 |
| `pipeline_limits` | `test_c05_pipeline_limits.py` 7 项：1/3/8 工作者结果与串行一致、每任务单一终态、慢站/满队列取消、超时、暂停恢复、每站并发上限、每库提交串行 |
| `translation_dispatch` | `test_c06_translation_dispatch.py` 5 项：并发峰值受 `max_inflight` 约束、同文本只派发一次、术语丢失标记复核并进入侧车/事件、异常重译保留原文件、锁定字段拒绝覆盖 |
| `matcher_fallback` | `test_c07_matcher_fallback.py` 9 项：三档策略必填导演补抓、禁用 javdb 封面不终止极速搜索、404/坏封面回退备用站、明确错号拦截且不移动、字段决策候选/理由/规则版本持久化 |
| `actor_registry` | `test_c08_actor_registry.py` 3 项：同名不同人不自动合并、别名/词典导入与显式合并拆分、显示名修改只影响选中关系与 NFO、目录改名独立确认、撤销恢复关系与锁定值 |
| `media_probe` | `test_c09_media_probe.py` 3 项：缺 FFprobe 降级、按身份缓存命中与文件变化重探、超时/取消终止进程、硬链接不重复计空间、同大小异内容/字幕版/剪辑版/分片不判完全重复、检测全程只读 |
| `naming_profiles` | `test_c10_naming_profiles.py` 3 项：默认规则不变；单片/双版本/跨语言字幕/CD 分片/同号异目录/版本叠加分片；共享 NFO 冲突与路径过长阻止；无确认不批量改名 |
| `phase_c_release` | `test_c11_phase_c_release.py` 与全量回归；`c_stage_quality` 场景全部通过（重复/硬链接、命名、探测降级、演员、流水线） |

### 外部补测对照（C01）

外部 `test_phase_a_review.py` 19 项在最终代码上全部通过（已纳入仓库 `unittest/offline/test_phase_a_review.py` 随离线/CI 执行）。

## 3. 性能对照（模拟站点零延迟，离线开销）

命令：`python tools/bench.py --scenario strategy_compare --scenario cache_rounds --repeat 3 --warmup 1 --out <out>`（8 部合成影片，同一环境）。

| 配置 | 基线中位 ms | C 阶段中位 ms | 请求/字段变化 |
| --- | ---: | ---: | --- |
| strategy_compare / `full` | 459.2 | 524.0 | 站点请求 32、下载 8；字段/清单摘要一致（`78e55cfcbb86` / 对应清单） |
| strategy_compare / `balanced` | 462.9 | 591.6 | 站点请求 16、下载 8；比精细请求少 50%，字段摘要一致（`08fdc7ae0397`） |
| strategy_compare / `fast` | 446.8 | 591.7 | 站点请求 8、下载 8；字段摘要一致（`b92e618fb7c8`，缺可选评分） |
| cache_rounds / `disabled` | 449.5 | 512.2 | 请求 16；字段/清单摘要一致 |
| cache_rounds / `cold` | 548.4 | 605.6 | 站点 8 + 下载 8；未命中/写入 8/8，摘要一致 |
| cache_rounds / `hot` | 521.0 | 604.9 | 无网络请求（站点/下载 0）；热缓存摘要一致 |

结论与说明：

- 请求数、字段摘要与规范化文件清单摘要均与基线/ A 阶段一致，没有引入错误编号自动提交或字段丢失；均衡模式相对精细模式仍减少 50% 站点请求。
- 本机离线耗时相比基线上升约 15%–27%（尤其提交/热缓存阶段）。主要来自 C02 每波次工作线程结束即释放 SQLite 连接（避免连接随影片数累积）、C04 任务上下文传播、每库提交锁与字段决策采集；在零网络延迟基准中这些本地开销被放大，不代表真实网络吞吐下降。性能未达到“流水线吞吐提高 20%”目标，因此**串行阶段与现有默认入口保持默认**，C05 有界流水线只作为可选 API 提供，不改变默认调度；后续若需启用，应先在真实网络/真实磁盘样本上对照。
- `hot` 组为热缓存无网络样本（站点/下载请求均为 0）；网络失败样本见 `fault_injection`（C 阶段未改变其失败分类）。
- C 阶段质量样本 `c_stage_quality`：`duplicate_hardlink`、`naming_jellyfin`、`probe_degrade`、`actors_no_auto_merge`、`pipeline_terminal_once` 全部通过。

## 4. 升级与使用步骤

1. 保持原 `config.yml` 即可升级；建议确认 `maintenance` 节点，并按需了解新增可选键 `summarizer.path.naming_profile`（默认 `default`）与 `other.max_site_concurrency`（默认 0）。
2. 首次运行会按需把 `library.db` 从 v3 迁移到 v4（自动生成并校验 `backups/` 快照）；`cache.db` 结构未变。
3. 普通整理默认按原流程运行；在显式 `TaskContext` 或 CLI 入口下会把入库提交记录写入 `library.db` 的 runs/jobs/actions/file_changes/events。
4. 需要启用 C 阶段能力时：
   - 翻译并发上限：`translation_runtime.max_inflight`；
   - 每站请求并发：`other.max_site_concurrency`；
   - Jellyfin 命名预览：使用 `javsp.library.naming.preview_jellyfin_layout(...)` 生成预览，检查冲突后以 `apply_jellyfin_layout(preview, confirm=True)` 应用（默认不批量改名）；
   - 演员导入/合并/拆分/更名与撤销：`javsp.library.actors` 对应函数，显示名修改与目录改名分别确认；
   - FFprobe 探测与重复检测：`javsp.services.probe.probe_part`、`javsp.library.duplicates.find_duplicates`，缺 FFprobe 自动降级，重复检测只读。
5. 发布前验证：全量离线回归、`library_drill` 与 `c_stage_quality` 通过；CI `.github/workflows/test-basic-funcs.yml` 已加入 C 阶段质量测试步骤。

## 5. 回切说明

- 关闭可选能力：将 `crawler.strategy` 保持/切回 `full`，`storage.cache_enabled: false`，`summarizer.path.naming_profile: default`，`other.max_site_concurrency: 0`；翻译引擎可置空或保留原配置。
- 关闭 C 阶段写入：停止执行维护/普通整理入口，保留当前 v4 `library.db`、`backups/`、`staging/` 与未决事务；先用当前版本 `--action history --json` 与恢复核对确认未决动作及 `needs_review`，记录升级后发生的媒体变更与动作历史后再考虑回切。
- **任务库回切到 B 版（`02b1d8b`）需要恢复 v3 快照，旧版不能直接打开 v4 库**：B 版 `Database.prepare()` 遇到高于其最新版本（v3）的 `user_version` 会抛出 `SchemaTooNewError`。升级时生成的 v3 快照位于状态目录 `backups/`（文件名为 `library-v3-<UTC时间>.db` 等，含迁移前校验）。正确步骤：
  1. 停写并保全当前 v4 `library.db`（连同 `-wal/-shm`）及整个 `backups/`、`staging/`，不要原地覆盖唯一副本；
  2. 在**独立空状态目录**的 `backups/` 中放置 v3 快照，另复制为 `library.db`，用 B 版仅执行打开/核对（或 `PRAGMA integrity_check`）确认 `user_version=3` 且可读，再在其上运行 B 版 CLI/GUI；
  3. 单独比对升级后的媒体文件变化与 `actions/file_changes` 历史：快照只包含迁移时点的数据，**不能自动撤销升级后已发生的媒体变更**，这些变更需按动作历史/备份人工核对或重新执行；
  4. 将“v3 快照在独立状态目录可被 B 版打开并核对历史”纳入每次升级/回切演练，不直接用 B 版打开仍在写的 v4 唯一副本。
- 已确认的提交可用现有 `--action undo-plan` 或人工备份恢复；媒体文件未因本次升级被强制移动/改名；旧版不识别 `naming_profile` 等新 YAML 键但不影响既有解析。
- 演员显示名更名可用 `undo_actor_display_rename` 撤销；目录改名始终需要单独确认，回切前先核对目录状态。

## 7. 独立验收修复（R01–R12，基于 7f9918c 评审）

- 已处理评审 15 项失败场景与文档回切问题：R01 演员撤销整批 fail-closed 与摘要持久化；R02 大视频恢复身份核验（同盘/硬链接/跨盘复制区分，不确定不确认）；R03 视频记账失败纳入恢复边界、按身份回滚并保留现场；R04 任务库不可用时 CLI/普通整理停止写入（缓存仍可降级）；R05 Jellyfin 布局预览绑定文件身份、写前整批复核/冲突零改动、强制不绕过身份；R06 更正 B 版无法打开 v4 库的回切说明并完成 v3 快照独立恢复演练；R07 原地重刮走暂存/备份/意图/确认；R08 最终索引条目沿用整理动作与字段证据 ID；R09 重复检测比较字幕语言/类型/内容摘要；R10 探测子进程边运行边排空输出；R11 站点并发上限动态生效；R12 抓取间隔等待前释放每库提交锁。
- 修复后全量测试 **334 passed**（原 301 + 评审补测 24 + 补充边界 9），无失败/跳过；`test_phase_c_review.py` 原样纳入离线测试。`test_db_migrations.py` 的入口缓存降级用例已随 R04 契约改为“缓存路径不可用但任务库可用”，保留原缓存降级断言并新增 `library.db` 存在断言。
- 基准/演练：`library_drill` 8 项、`c_stage_quality` 5 项通过；`small_batch`/`fault_injection` 清单一致；策略与缓存请求数符合预期。EXE 在 Python 3.12 环境构建并完成正常/高版本任务库冒烟；B→C 迁移生成 v3 快照在独立状态目录由 B 版打开验证 `version=3` 且 `integrity_check=ok`，B 版直接打开 v4 抛 `SchemaTooNewError`。
- 已知限制：未接真实站点/翻译模型/Jellyfin/真实 NAS，本机无 FFprobe 仅验证降级与子进程管道；详见 `docs/development-log-c.md` 的逐项记录与回切方式。

## 6. 已知限制与后续

- C05 有界流水线作为独立 API 与并发原语提供，默认普通整理仍保持现有任务并发模型以控制风险；未宣称真实网络吞吐提升 20%。
- 演员中心目前未接入 GUI 新页面，显示名修改仅更新选中关系与 NFO，不改目录名；同名不同人需要人工显式合并/拆分。
- FFprobe 探测依赖外部可执行文件；未安装时只返回降级结果，不阻断整理与体检；完整媒体流详情需安装 FFprobe 后重跑。
- 重复检测默认比较视频文件物理内容与同名字幕侧车；不同容器/转码版本不会自动判为重复，也不会自动删除任何文件。
- Jellyfin 命名模板仅提供预览/确认改名的本地文件动作，真实 Jellyfin 媒体识别与多版本分组留待 E 阶段实测。
- 阶段 D/E/F/G 功能未在本阶段提前实现。
