# JavSP 阶段 A 发布说明：加速基础版（A01–A08）

- 发布范围：A01 基准、A02 任务标识与事件、A03 SQLite 与迁移、A04 站点/图片缓存、A05 译文缓存与并发合并、A06 极速/均衡/精细抓取、A07 翻译质量与本地服务生命周期、A08 加速版本发布
- 默认行为保持兼容：`crawler.strategy: full`、`storage.cache_enabled: false`、`translator` 与原配置一致
- 提交：A01 `2e50a94`、A02 `aae75fe`、A03 `f1d7a3b`、A04 `7d4ece9`、A05 `7f4360a`、A06 `b595ff3`、A07 `29567c5`；A08 见当前分支 `feat/a08-release` 提交

## 1. 交付内容

| 任务 | 主要入口 | 说明 |
| --- | --- | --- |
| A01 | `tools/bench.py`、`docs/performance/baseline.md` | 离线基准工具、固定输入与清单摘要；精细模式基准哈希固定 |
| A02 | `javsp/core/events.py`、`javsp/__main__.py` | `run_id`/`job_id`/`item_id`/`work_id`/`part_id` 标识，UTF-8 JSONL 事件，旧日志保留，事件写失败不影响整理 |
| A03 | `javsp/storage/db.py`、`javsp/storage/migrations/` | 状态目录解析、`cache.db`/`library.db` 分库、`PRAGMA user_version`、备份校验、迁移失败恢复、并发访问 |
| A04 | `javsp/storage/cache.py`、`javsp/__main__.py` | 站点结果按解析器版本/语言/作用域缓存（基础 90 天、简介 180 天、评分 7 天；查无 24 小时；临时失败 120 秒冷却），图片按来源与内容摘要校验，容量 LRU 淘汰、清理、刷新、命中统计 |
| A05 | `javsp/services/translation.py`、`javsp/web/translate.py` | 译文按字段/原文/模型/提示词/词典版本/上下文区分，同键并发只调用一次引擎，等待超时与失败可退出，失败/空/回退原文不缓存 |
| A06 | `javsp/crawler/strategy.py`、`javsp/__main__.py` | `full` 精细、`balanced` 均衡、`fast` 极速；非普通编号默认精细；按缺失字段补抓，共享整片截止时间，按配置固定优先级合并，本地近期指标样本不足时沿用静态顺序 |
| A07 | `javsp/services/translation.py`、`javsp/gui.py`、`config.yml` | 纯中文跳过与强制翻译、术语锁定（`actress_zh_extra.json`）、译文质量待复核标记（空输出/漏段/异常重复）、本地模型预热/健康检查/空闲释放/并发上限，只停止本次启动且无任务的服务 |
| A08 | `javsp/gui.py`、`tools/bench.py`、`README.md`、本文件 | GUI 策略/缓存/强制刷新控件、按站点汇总耗时/命中/补抓/字段贡献、固定基准对比和回切说明 |

## 2. 测试与验收

运行命令（仓库根目录，`QT_QPA_PLATFORM=offscreen`）：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.venv\Scripts\python.exe -m pytest -q `
  unittest/test_avid.py unittest/test_file.py unittest/test_func.py unittest/test_lib.py `
  unittest/test_rescrape.py unittest/test_javsp_review.py unittest/test_javsp_followup.py `
  unittest/test_javsp_commit_safety.py unittest/test_javsp_round4.py unittest/test_javsp_round5.py `
  unittest/offline -ra
```

- 结果：**204 passed**（原 10 个基线文件 122 项全部通过，无失败、无跳过；新增离线测试覆盖 A01–A08）。
- 精细模式基准与 A01 基线一致：`small_batch`（workers=3）清单摘要 `c27900f24834`，硬链接组 `619622fb0f4b`，`fault_injection` 清单摘要 `943ea1eb5b4d`，字段摘要 `d2d7b8a31cf7` / `6047fe275ed4`。
- 新增离线测试文件：`test_bench_baseline.py`、`test_run_events.py`、`test_db_migrations.py`、`test_cache_policy.py`、`test_translation_cache.py`、`test_crawl_strategy.py`、`test_translation_service.py`、`test_acceleration_release.py`。

## 3. 固定基准对照（模拟延迟为 0）

命令：`python tools/bench.py --scenario strategy_compare --scenario cache_rounds --repeat 3 --warmup 1 --out <out>`（8 部合成影片、模拟站点与本地 JPEG，不读取用户媒体目录）。

### 抓取策略对照

| 策略 | 站点请求 | 下载请求 | 总请求 | 中位耗时 ms | 完成/期望 | 字段摘要（前 12 位） |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `full` 精细 | 32 | 8 | 40 | 167.8 | 8/8 | `aba2247501f8` |
| `balanced` 均衡 | 16 | 8 | 24 | 164.5 | 8/8 | `aba2247501f8` |
| `fast` 极速 | 8 | 8 | 16 | 164.0 | 8/8 | `7157b90d63f6` |

- 均衡模式站点请求比精细模式少 **50%**（总请求少 40%），受测必填字段（`cover`、`title`）完成率 100%，最终核心字段摘要与精细模式完全一致；因模拟站点延迟为 0，耗时优势仅约 2%。
- 极速模式总请求少 60%，但只抓主站，演示数据中缺少评分 `score`，说明其不适合作为默认模式。
- 站点汇总记录在 `records.jsonl` 的 `site_summary` 与 `summary.md` 的“站点汇总”表中（成功率、均耗时、字段贡献、补抓次数、缓存命中/未命中）。

### 缓存冷/热/禁用三轮对照（同一批 8 部影片）

| 轮次 | 站点请求 | 下载请求 | 总请求 | 中位耗时 ms | 缓存统计 | 字段摘要 |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| `disabled` 禁用缓存 | 8 | 8 | 16 | 174.9 | 无 | `aba2247501f8` |
| `cold` 冷缓存 | 8 | 8 | 16 | 240.2 | 站点未命中/写入 8/8，图片未命中/写入 8/8 | `aba2247501f8` |
| `hot` 热缓存 | 0 | 0 | 0 | 211.0 | 站点命中 8，图片命中 8 | `aba2247501f8` |

- 冷启动成本：本机小批量下写入缓存带来约 **+65 ms**（240.2 vs 174.9 ms）。
- 热缓存收益：有效条目不重复请求，站点与下载请求均为 **0**（比禁用少 16 次请求），耗时比冷启动少约 **29 ms**；由于基准把网络延迟固定为 0，热缓存本地耗时仍比禁用高约 36 ms，真实网络下的收益需另做获准的小样本对照。
- 三轮的最终字段摘要与规范化文件清单摘要完全一致（清单摘要 `dbe4c090c973`），未出现内容丢失或字段变化。

### 均衡模式推荐结论

按阶段 A 标准（普通编号均衡组比精细组少发至少 25% 站点请求、必填字段完成率不下降、其他关键字段覆盖率下降不超过 1 个百分点）：模拟基准中均衡模式减少 50% 站点请求、必填字段与核心字段摘要均与精细模式一致，**结论为在 GUI/配置中提供均衡模式并推荐使用**；但默认配置仍保持 `crawler.strategy: full`，待真实网络授权小样本对照通过后再考虑改变默认值。极速模式仅建议在明确只需要必要字段时手动选择。

## 4. 升级步骤

1. 更新代码后按原方式运行；旧 `config.yml` 无需修改即可加载，新配置节点缺省为精细模式、缓存关闭、翻译字段沿用原 `translator` 配置。
2. 需要启用加速时，在 `config.yml` 设置（或直接在 GUI 勾选）：
   - `crawler.strategy: balanced`（`full`/`balanced`/`fast`）
   - `storage.cache_enabled: true`（可选 `state_dir`、`cache_max_mib`、`cache_refresh`）
   - `translation_runtime` 可调 `max_inflight`、`idle_minutes`、`glossary_revision`、`model_version`
3. 首次启用缓存会在状态目录（Windows 默认 `%LOCALAPPDATA%/JavSP`）创建 `cache.db`；数据库结构升级前会自动生成并校验 `backups/` 快照。
4. 运行 `python tools/bench.py --scenario strategy_compare --scenario cache_rounds --repeat 3 --warmup 1` 可复现上表对照。
5. 发布前检查：原 10 个基线测试文件 122 项通过；离线测试 204 项通过；旧 YAML、环境变量（`JAVSP_crawler.strategy` 等）、CLI `python -m javsp -h` 与 GUI 离屏测试通过。

## 5. 回切说明

- 回到旧行为：将 `crawler.strategy` 设为 `full`，`storage.cache_enabled` 设为 `false`（或 GUI 取消“启用本地缓存”）；翻译入口与站点选择逻辑恢复原有顺序。
- `cache.db` 是可重建缓存：停止程序后可删除状态目录下的 `cache.db`（及 `backups/`），不影响媒体目录和 `movie.json`/`movie.nfo`。
- 若需回滚到旧代码版本，直接切回上一提交的代码即可；阶段 A 未改变媒体文件格式与现有 NFO/JSON 字段。
- 缓存或事件写失败均不影响整理结果：缓存库不可用时自动绕过缓存，事件文件写失败会停用事件输出并继续整理。

## 6. 已知限制与后续

- 基准的站点与下载延迟固定为 0，耗时结论仅反映程序本地开销，不代表真实站点/翻译模型耗时；真实网络与 GPU 模型结论需在获准的小样本上另行对照。
- 翻译缓存与质量检查未纳入当前基准（基准关闭翻译引擎），其正确性由 `test_translation_cache.py`、`test_translation_service.py` 离线验证。
- 极速模式只保证必要字段，可能缺少评分、简介等可选字段；均衡模式的补抓站点选择在样本不足时使用静态字段能力表。
- 本地模型服务仅管理本次 GUI 启动的进程；外部已启动的服务由外部管理，不会被本程序停止。
- 阶段 B 的预览计划、提交历史、断点恢复与撤销尚未实现；站点结果缓存当前按解析器文件/配置作用域失效，修改解析器源码或 `glossary_revision` 会触发重新抓取/翻译。
