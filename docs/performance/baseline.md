# JavSP 性能与回归基线（A01）

- 冻结日期：2026-12-26
- 被测代码基线：`274a51eec57ea36bc8ae33ca132509f9b76f4dbf`（`v1.8-82-g274a51e`）
- 分支：`feat/a01-baseline`
- 基准工具：`tools/bench.py`（bench v1）
- 说明：基准在与上述提交相同的功能代码上运行，工作区包含 A01 新增的基准脚本、离线测试、基线文档与工作流改动，因此记录中的 `versions.git.dirty` 为 `true`。

## 1. 环境与版本

| 项目 | 本地基线实测值 |
| --- | --- |
| 操作系统 | Windows 10（10.0.19045） |
| Python | 3.12.16（仓库 `.venv`） |
| JavSP | 1.8.74（`importlib.metadata`） |
| Git | `274a51ee` / `v1.8-82-g274a51e` |
| pytest | 9.2.0 |
| Pillow | 10.2.0 |
| lxml | 5.4.0 |
| requests | 2.31.0 |
| confz | 2.1.0 |
| pydantic / pydantic-core | 2.14.4 / 2.50.5 |
| tqdm | 4.59.0 |
| PySide6-Essentials | 6.12.1 |

CI 工作流固定使用 Python 3.10（`pyproject.toml` 要求 `>=3.10,<3.13`），本地实测环境为 Python 3.12。两者依赖版本可能略有差异，跨环境对比时需重新记录。

## 2. 既有测试基线

运行命令（仓库根目录，PowerShell 示例）：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.venv\Scripts\python.exe -m pytest -q `
  unittest/test_avid.py unittest/test_file.py unittest/test_func.py unittest/test_lib.py `
  unittest/test_rescrape.py unittest/test_javsp_review.py unittest/test_javsp_followup.py `
  unittest/test_javsp_commit_safety.py unittest/test_javsp_round4.py unittest/test_javsp_round5.py -ra
```

逐文件结果（均为离线用例，未跳过任何用例）：

| 测试文件 | 通过 | 失败 | 跳过 | 用时 | 警告 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `test_avid.py` | 8 | 0 | 0 | 0.16s | 0 |
| `test_file.py` | 19 | 0 | 0 | 0.21s | 0 |
| `test_func.py` | 1 | 0 | 0 | 0.25s | 0 |
| `test_lib.py` | 1 | 0 | 0 | 0.01s | 0 |
| `test_rescrape.py` | 13 | 0 | 0 | 0.51s | 0 |
| `test_javsp_review.py` | 21 | 0 | 0 | 0.59s | 7 |
| `test_javsp_followup.py` | 8 | 0 | 0 | 0.62s | 6 |
| `test_javsp_commit_safety.py` | 11 | 0 | 0 | 0.61s | 12 |
| `test_javsp_round4.py` | 19 | 0 | 0 | 1.32s | 5 |
| `test_javsp_round5.py` | 21 | 0 | 0 | 0.49s | 1 |
| **合计** | **122** | **0** | **0** | — | **31** |

- 连续运行三次：`122 passed in 2.05s`、`122 passed in 2.14s`、`122 passed in 2.77s`。
- **已有失败**：无。
- **已有跳过**：无。
- 警告均为 `tqdm 4.59.0` 的 `DeprecationWarning: datetime.datetime.utcfromtimestamp()`，共 31 条（来自 `test_javsp_review` 7、`test_javsp_followup` 6、`test_javsp_commit_safety` 12、`test_javsp_round4` 5、`test_javsp_round5` 1）。
- 新增离线基准测试 `unittest/offline/test_bench_baseline.py`：`7 passed in 4.86s`。
- 加入离线目录后的整组命令（… `unittest/offline`）：`129 passed, 31 warnings in 6.84s` / `6.95s`，连续两次一致。
- 不在本基线命令内的用例：`test_crawlers.py`（真实站点/样本）、`test_exe.py`（打包产物）、`test_proxyfree.py`（网络）。后续比较不得新增未解释的失败或跳过。

## 3. 基准方法

```powershell
.venv\Scripts\python.exe tools\bench.py --repeat 3 --warmup 1 --out <输出目录>
```

- 每个配置先预热 1 次（不计入结果），再记录 3 次；单次运行均在全新的临时目录中完成，临时目录结束即删除。
- 只使用合成视频文件、模拟站点 `javbus`（`javbus.web` 解析器被内存中的模拟实现替换）和本地生成的固定 JPEG；不读取用户媒体目录、不读取用户配置中的账号/密钥、不发起任何网络请求。
- 网络与模型延迟固定为零（同步模拟调用，`time.sleep` 置空），因此耗时只反映程序本地开销，不代表真实站点耗时。
- 翻译引擎关闭；`extra_fanarts` 关闭；`move_files=true`；`minimum_size=0`；站点重试次数 `small_batch` 为 3、`fault_injection` 为 2。
- 采集内容：版本、配置摘要、总耗时、请求计数（站点/下载/翻译）、站点结果统计与失败类型、产物字段、规范化文件清单（相对路径、大小、sha256、硬链接组）。
- 记录文件：`records.jsonl`（一行一条纪录）、`summary.md`（汇总表）、`manifests/*.json`（文件清单）。
- 分段耗时 `stages_ms` 在 A01 采集时留空；自 A02 起由结构化事件汇总填充：`scan`/`crawl`/`summary`/`translate`/`download`/`process`/`commit` 为各任务同阶段耗时之和，`finish` 为批次总耗时。

## 4. 基线结果

主机：Windows 10，Python 3.12.16，冷启动 Python 进程后直接运行；每格为 3 次记录的中位数（括号内为最小–最大）。下表为一次正式采集的结果；重复采集时耗时会有数十毫秒级的正常波动，但清单摘要与字段摘要保持不变。

| 场景 | workers | hard_link | 中位耗时 ms（范围） | 站点请求 | 下载请求 | 翻译请求 | 完成/期望 | 失败 | 清单 sha256（前 12 位） |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `small_batch` | 1 | 否 | 525.338（520.589–537.415） | 24 | 24 | 0 | 24/24 | 0 | `c27900f24834` |
| `small_batch` | 3 | 否 | 239.165（229.608–242.347） | 24 | 24 | 0 | 24/24 | 0 | `c27900f24834` |
| `small_batch` | 8 | 否 | 125.556（123.619–131.424） | 24 | 24 | 0 | 24/24 | 0 | `c27900f24834` |
| `small_batch` | 3 | 是 | 159.760（152.435–167.158） | 24 | 24 | 0 | 24/24 | 0 | `619622fb0f4b` |
| `fault_injection` | 1 | 否 | 87.551（85.515–89.218） | 10 | 5 | 0 | 4/8 | 4 | `943ea1eb5b4d` |

### 完整摘要

- `small_batch`（24 部影片、32 个视频文件，3 次记录 × 4 种配置）
  - 清单 sha256：`c27900f2483414186c8e3562810b137c0120c6ebfa19ae8ccd6075082cfd17af`（workers 1/3/8 完全一致）
  - 字段摘要 sha256：`d2d7b8a31cf7888091f4d5d6ce4765275a91f1d9e5bab17d7f2de955893bb0f1`
  - 清单计数：`video` 32、`nfo` 24、`json` 24、`fanart` 24、`poster` 24；逻辑大小 `total_bytes=110080`
  - 每次运行站点调用 24（全部成功）、封面下载 24、翻译 0；`failures=[]`
- `small_batch` 硬链接组（workers 3、hard_link 是）
  - 清单 sha256：`619622fb0f4b17c6d905af9489a120dd0228a9cf367baa06d593ceccafd5020b`
  - 清单计数：`source_video` 32、`video` 32、`nfo` 24、`json` 24、`fanart` 24、`poster` 24
  - 硬链接组 32 组（每个源视频与目标视频为同一物理文件）；`total_bytes=117248`，去重后的 `physical_bytes=110080`
- `fault_injection`（8 部影片，单站点模拟故障注入）
  - 清单 sha256：`943ea1eb5b4d8dba2d6f5bb61ef9c45a733886a22fc52c8922d2ca2034da7bfc`
  - 字段摘要 sha256：`6047fe275ed4e07577ec84ebefedb6ec7b0c8e758246f01a06ea9399419b9096`
  - 站点结果统计：`success=6`、`not_found=1`、`network_error=1`；站点调用 10 次（含 1 次失败重试、1 次持续超时重试），下载 5 次（含 1 次坏图）
  - 完成 4/8，失败类型：`crawler_no_result=2`、`cover_download_failed=1`、`summary_failed=1`
    - `ABC-104`：站点未找到（不重试）
    - `ABC-105`：首次连接异常，重试后成功（2 次站点调用）
    - `ABC-106`：持续超时，重试耗尽（2 次站点调用）
    - `ABC-107`：封面下载得到无效图片
    - `ABC-108`：缺少必填字段 `title`，汇总失败
  - 完成影片字段：`ABC-101`、`ABC-102`、`ABC-103`、`ABC-105`

### 记录与清单结构

`records.jsonl` 每行包含：`run_id`、`scenario`、`repeat`、`versions`、`config`、`duration_ms`、`stages_ms`（A01 时为 `null`，A02 起为事件汇总的阶段耗时）、`requests`、`crawler_stats`、`failures`、`failure_types`、`artifacts`（完成/期望数、清单计数、字节数、硬链接组数、清单文件与摘要、`fields_sha256`、按影片整理的 `fields`）。

规范化清单 `manifests/<run_id>.json` 只描述文件本身，不含 `workers` 等配置元数据：`counts`、`total_bytes`、`physical_bytes`、`hardlink_groups`、`entries`（按相对路径排序，路径使用 `/` 分隔，含 `kind`、`size`、`sha256`）。

## 5. 重跑与对比规则

- 同一机器、同一环境重跑：清单文件与 `records.jsonl` 除 `duration_ms` 外应逐字段一致；`manifest_sha256` 与 `fields_sha256` 必须完全相同。`unittest/offline/test_bench_baseline.py` 中的 `test_benchmark_rerun_is_reproducible` 覆盖该检查。
- 不同 `workers`（1/3/8，普通移动模式）生成的清单与字段摘要必须一致，当前基线满足该条件。
- 后续任务比较时：功能回归以「原有 10 个测试文件 122 通过、0 失败、0 跳过」为下限，不得新增未解释的失败、跳过或字段/清单变化；耗时允许同机波动，需记录中位数与范围。
- 分段耗时已由 A02 事件填充；缓存命中、字段覆盖、恢复与压力组分别随 A04/A05、C04/C05、B04/B06、C02 落地后再补充基线。

## 6. 已知限制

- 模拟站点与模拟下载的延迟固定为零，结果只用于比较程序自身开销，不能推断真实网络下的站点选择或加速收益。
- 清单中的 JPEG/ NFO/ JSON 摘要与 Pillow/lxml 等依赖版本及平台相关；跨系统或升级依赖后需重新生成基线。
- 本地基线在 Python 3.12 上采集，CI 使用 Python 3.10；跨环境对比前应先在同一环境重新采集一份。
- 基准当前不覆盖翻译、剧照下载、`extra_fanarts`、缓存和 `move_files=false` 原地重刮路径。
