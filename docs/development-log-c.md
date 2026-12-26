# JavSP 阶段 C 开发记录（C01–C11）

- 基线：`02b1d8b`（合并远程阶段 A 发布记录；阶段 A、B 已完成）
- 实施环境：Windows 10/11，`.venv` Python 3.12.16，pytest 9.2.0；`QT_QPA_PLATFORM=offscreen`
- 测试原则：仅临时目录、合成媒体、模拟站点/模型与真实 SQLite；未使用真实媒体库、未访问外部站点、未安装/修改 Jellyfin
- 原始对照：`.audit/c01-drill/`、`.audit/c01-bench/`（C01 基线）；`.audit/c11-drill/`、`.audit/c11-bench-alone/`、`.audit/c11-cquality/`（C 阶段完成后）
- 详细发布说明：[releases/phase-c.md](releases/phase-c.md)

## C01 复验 A、B 与外部补测（baseline_cg）

- 先运行仓库基线：10 个既有测试文件 + `unittest/offline`，结果 `1 failed, 236 passed`。
  - 原有失败：`unittest/offline/test_db_migrations.py::test_concurrent_instances_prepare_shared_file`，复现为多实例并发首次建库/切 WAL 竞态 `attempt to write a readonly database`；指派 C02 修复。
- 再在隔离目录运行外部 `test_phase_a_review.py`：`15 failed, 4 passed`。
  - 指派 C02：连接累积、缓存目录误删、UTF-8 容量核算、共享库并发初始化；
  - 指派 C03：镜像作用域、错误缓存命中触发熔断、失败刷新覆盖有效结果、超时旧线程回写；
  - 指派 C06：本地模型并发上限未接入实际翻译入口、术语丢失不可见、译文复核仅在日志；
  - 指派 C07：必填导演补抓、禁用封面提前结束极速搜索、坏封面未回退备用站。
- `tools/bench.py --scenario library_drill --repeat 1 --warmup 0 --out .audit/c01-drill`：八步全部通过（715.4 ms）。
- `tools/bench.py --scenario strategy_compare --scenario cache_rounds --repeat 3 --warmup 1 --out .audit/c01-bench`：18 条记录；策略请求数 32/16/8，下载 8；缓存 disabled/cold/hot 请求 16/16/0，摘要一致。
- 补测文件纳入仓库：`unittest/offline/test_phase_a_review.py`（19 项全部通过）。
- 回切：仅保留原始对照记录，不改变生产逻辑。

## C02 限制连接增长，保护缓存目录（bounded_cache）

- 改动：
  - `javsp/storage/db.py`：增加按库路径的线程锁 + 跨进程初始化文件锁（Windows 字节锁/POSIX flock），修复并发首次建库竞态；新增 `release_thread_connection()`、`connection_count`。
  - `javsp/storage/cache.py`：工作线程结束释放连接；图片缓存写入归属标记 `.javsp_cache_owner`，清理只处理可证实属于缓存的图片布局/根级旧图片，保留 `images/personal` 等非缓存文件；容量统计与 LRU 淘汰改按 UTF-8 字节（`LENGTH(CAST(... AS BLOB))`）。
  - `javsp/__main__.py`：抓取工作线程 finally 释放缓存连接。
- 验证：`test_c02_bounded_cache.py` 5 项通过；原 `test_db_migrations.py` 11 项通过；原 `test_cache_policy.py` 全部通过。
- 偏差说明：为兼容原有测试对 `images/orphan.jpg` 的清理预期，根级旧图片视为可识别的旧缓存遗留；任意子目录/非图片文件一律保留。连接释放使每波次线程结束即关闭 SQLite 连接，避免随影片数线性增长。
- 回切：设置 `storage.cache_enabled: false` 并保留旧缓存目录即可绕过缓存写入；数据库初始化锁不影响旧库读取。

## C03 隔离迟到结果和失败刷新（cache_generation）

- 改动：
  - `cache.py`：临时失败记录存入独立 `error:<key>` 行，成功/查无结果写入主键并清除错误行；`site_get` 优先有效成功结果，失败刷新不再覆盖；`begin_site_attempt`/`is_current_site_attempt` 与 `site_put(attempt=...)` 拒绝超时旧线程回写；`site_result_scope('fc2fan')` 纳入镜像绝对路径摘要（不存原路径）。
  - `__main__.py`：缓存错误命中只记录结果不累加连续失败；缓存写带尝试流水号；fast/balanced 最终 `all_info` 合并改用配置站点顺序而非指标排名顺序。
- 验证：`test_c03_cache_generation.py` 4 项通过；原 `test_crawl_strategy.py`、`test_cache_policy.py` 全部通过。
- 回切：切回 `crawler.strategy: full` 并禁用缓存即可；新尝试流水号仅在缓存启用时生效。

## C04 统一任务上下文与正式提交记录（commit_boundary）

- 改动：
  - `javsp/core/transaction.py`：新增 `TaskContext`（库根/配置/运行 ID/状态目录/缓存/事件/取消令牌/数据库/失败注入点/提交钩子）及 `create_task_context`、`task_scope`、`CancelToken`、`TaskCancelled`。
  - `javsp/config.py`：`Cfg()` 支持任务级上下文绑定（旧路径仍使用全局单例）；`events.py`/`cache.py` 增加 contextvar 绑定，避免任务间串配置/事件/缓存。
  - `javsp/__main__.py`：`RunNormalMode(..., context=None)`；生成路径/原地迁移/目录冲突/清理均按任务根解析；普通整理在发布前通过 `CommitJournal.record_intent` 记录意图与每个文件期望，发布后逐文件记录，全部核对后 `record_action_committed`；库驱动 runs/jobs/actions/file_changes/events 统一记录；支持 `before_intent`/`after_publish`/`before_confirm` 失败注入并保留已发布现场供恢复；每库提交锁保证提交区串行；入口创建/关闭任务上下文，任务库不可用时降级继续。
  - `datatype.py`：跨盘符 cwd 不再因 `relpath` 抛错导致无法用任务根。
  - `jobs.create_run` 支持指定运行 ID，便于与事件日志 run_id 对齐。
- 验证：`test_c04_commit_boundary.py` 3 项通过：`before_confirm` 中断后文件已落盘、动作保持 intent，两次 `reconcile_library` 后仅一次已确认提交事件；失败/仅预览无提交事件；两个库根/配置/状态交替执行不串路径与提交记录。
- 偏差说明：`RunNormalMode` 未显式传 `context` 且未配置 `storage.state_dir` 时不强制写入默认用户目录，保持旧单机/测试行为；入口与显式上下文会写入统一提交记录。
- 回切：停用维护/普通整理新入口并保留 `library.db` 与未决事务，按 `reconcile_library`/`resume_plan` 核对后再回旧流程。

## C05 拆分串行步骤并加入有界流水线（pipeline_limits）

- 新增：`javsp/core/pipeline.py`（`PipelineTask`/`Stage`/`Pipeline`/`PauseGate`/`PipelineContext`）与 `javsp/core/scheduler.py`（`SiteLimiter`、`commit_slot`、`library_commit_lock`）。
- 功能：阶段 worker 数、每阶段有界队列、默认串行保持顺序；暂停/恢复/取消/单阶段超时；`queue_full`/`queue_depth`/`task_finished` 事件；任务唯一终态；`ctx.sleep` 可取消。
- 集成：`parallel_crawler` 实际抓取调用使用每站并发配额（配置 `other.max_site_concurrency`，默认 0 不额外限制）；普通整理提交区持每库提交锁；`events.EVENT_STAGES` 加入 `pipeline`。
- 验证：`test_c05_pipeline_limits.py` 7 项通过：1/3/8 工作者结果与串行相同且每任务终态事件唯一；慢站/满队列取消在 2 秒内结束；超时任务标记 `TimeoutError`；暂停期间进度停止、恢复后完成；站点并发峰值受限；同库提交峰值 1。
- 偏差说明：为使 C 阶段可独立验收且不影响旧行为，流水线以 `Pipeline`/`scheduler` 显式 API 落地，默认普通整理仍沿用原有串行阶段/批次线程；站点配额与每库提交锁已接入实际入口。本地基准未显示吞吐提升 20%，故未切换默认调度。
- 回切：不使用 `Pipeline` 即回到现有串行/批次线程模型；`max_site_concurrency: 0` 关闭额外每站配额。

## C06 落实模型限流与可追溯的翻译复核（translation_dispatch）

- 改动：
  - `services/translation.py`：按 `translation_runtime.max_inflight` 在 `translate_cached` 实际 `dispatch` 处获取并发闸门；`evaluate_translation_quality` 增加术语丢失/占位符残留检查；复核结果继续随缓存保留。
  - `web/translate.py`：将 `needs_review`、问题列表、原文/译文写入 `movie.json` 的 `translation_review`，并写结构化事件 `translation_quality_review`。
  - `library/executor.py`：重译结果为 `needs_review` 时保留原 NFO/JSON 不静默覆盖，写事件并在动作检查点/事件中保留复核原因；锁定字段仍由计划阶段拒绝覆盖。
- 验证：`test_c06_translation_dispatch.py` 5 项通过（并发阈值 1/3、同文本单飞只派发一次、术语丢失标记并可追溯、异常重译保留原文件、锁定字段拒绝覆盖）；原翻译缓存/服务测试全部通过。
- 回切：置空 `translator.engine` 或禁用可选翻译，保留原文与复核记录。

## C07 按字段择优，拦截编号冲突并补抓（matcher_fallback）

- 新增：`javsp/core/matcher.py`：编号规范化与冲突检测、字段决策构建、`field_decisions` 持久化与查询。
- 改动：
  - `__main__.py`：抓取结果返回明确不同编号时拦截（不缓存、不计入结果）；缺失必填字段时能力表不覆盖也按配置顺序尝试剩余站点；禁用 javdb 封面时 `cover` 不视为已满足；封面不可用（探测失败/解码失败）时在 fast/balanced 剩余站点内补抓，探测成功的封面文件复用于提交避免重复下载；`info_summary` 生成 `movie.field_decisions`，普通提交时写入 `field_decisions`。
  - `crawler/strategy.py`：`select_supplemental(..., fallback_all=True)` 用于必填字段兜底。
  - `storage/migrations/library.py`：新增 v4 迁移（含 `field_decisions`、演员与媒体流表）。
- 验证：`test_c07_matcher_fallback.py` 9 项通过；外部补测必填导演/坏封面/禁用封面相关项全部通过；错号站点结果被排除且仅剩错号时整理失败不移动文件。
- 偏差说明：能力表静态不完整，必填字段在无匹配候选时按配置顺序尝试剩余站点，记录候选与理由，避免“明明能补到却直接失败”。

## C08 演员中心数据与批量更名预览（actor_registry）

- 新增：`javsp/library/actors.py`；v4 迁移增加 `actors`、`actor_aliases`、`credits`。
- 功能：从库条目元数据、`data/actress_alias.json`、`data/actress_zh_extra.json` 与显式记录导入；同名不同来源/原名不自动合并，别名歧义保留；显式 `merge_actors`/`split_actor`（需 confirm）；显示名修改预览/应用只更新选中 credits 与 NFO（保留未知 XML 节点），备份到状态目录并写 `plans(kind='actor_rename')`；`undo_actor_display_rename` 恢复显示名、关系、NFO 与锁定值；目录改名只能通过 `preview_actor_directory_renames` + 单独 `apply_actor_directory_renames(confirm=True)`，不会被显示名修改触发。
- 验证：`test_c08_actor_registry.py` 3 项通过。
- 偏差说明：C08 未新增 GUI 演员管理页面，也未改动 `index.py` 既有 items/parts 主键结构；演员中心以 library.db v4 独立表与 `javsp.library.actors` API 提供，兼容现有索引与旧库。
- 回切：停止演员写入并保留旧词典；从迁移前状态快照恢复 `library.db`；显示名计划可撤销。

## C09 采集媒体参数并做只读重复检测（media_probe）

- 新增：`javsp/services/probe.py`（FFprobe 只读探测、按 `part_id`/文件身份+探测版本缓存到 `media_streams`、缺少 FFprobe 降级、超时/取消终止子进程）、`javsp/library/duplicates.py`（物理身份→大小→头中尾抽样→完整 SHA-256→字幕侧车签名；硬链接合并、同作品分片/版本不判完全重复；全程只读）；`fileid.sample_digest`。
- 验证：`test_c09_media_probe.py` 3 项通过；表 v4 含 `media_streams`。
- 回切：停用深度探测/重复报告，保留既有只读体检；缓存表可清空重探。

## C10 提供可选 Jellyfin 命名模板（naming_profiles）

- 改动：`config.py`/`config.yml` 新增 `summarizer.path.naming_profile: default|jellyfin`；`javsp/library/naming.py` 增加 `jellyfin_media_filename`、按父目录名生成视频名（版本后缀与 CD 分片后缀分离）、`preview_jellyfin_layout`/`apply_jellyfin_layout`（字幕/图片/NFO 关联、共享 NFO 元数据冲突、路径长度检查、默认不批量改名/冲突阻止）；`expected_video_names`/`layout_paths` 支持 profile，默认规则输出不变。
- 验证：`test_c10_naming_profiles.py` 3 项通过（单片、双版本、跨语言字幕、CD1/CD2、同号异目录、版本+分片叠加、共享 NFO 冲突、确认与长度阻断）。
- 偏差说明：未重写 `index.py`/`plan.py` 旧索引与计划核心语义，保持向后兼容；命名模板通过 `naming.py` 预览/布局函数与 `repair.py` 的 rename 布局/共享 NFO 冲突反馈集成。
- 回退/回切：将 `naming_profile` 设回 `default`；已改名的文件通过现有 B 阶段 `rename` 预览与核验/撤销恢复，不自动反向批量改名。

## C11 发布 C 并锁定质量样本（phase_c_release）

- 改动：`tools/bench.py` 新增 `c_stage_quality` 场景与汇总（重复/硬链接、命名、FFprobe 降级、演员不自动合并、流水线终态），并明确标注热缓存无网络样本与网络失败样本；CI workflow 增加 C 阶段质量测试步骤；新增 `docs/releases/phase-c.md` 与本记录；A 补测进入仓库离线测试。
- 验证：全量测试 **301 passed**（原 10 个既有测试文件 122 项 + 离线测试 179 项，含原有离线 115 项、A 补测 19 项与 C 阶段 45 项；无失败、无跳过）；`library_drill` 八步通过；`c_stage_quality` 全部通过；性能对照与差异原因已记录在发布说明（请求数/字段摘要不变，本地离线耗时上升，未达吞吐目标故默认仍为串行调度）。
- 回切：按发布说明关闭实验策略/流水线与新模板，保留数据样本与可用版本。
