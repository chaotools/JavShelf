![JavSP](./image/JavSP.svg)

# JavShelf

JavShelf 基于 [JavSP](https://github.com/Yuukiy/JavSP) 开发，仅为 Windows x64 提供打包版本。可执行文件沿用 JavSP.exe 和 JavSP-GUI.exe。下文其他平台说明仅供查阅上游历史。

**汇总多站点数据的AV元数据刮削器**

提取影片文件名中的番号信息，自动抓取并汇总多个站点数据的 AV 元数据，按照指定的规则分类整理影片文件，并创建供 Emby、Jellyfin、Kodi 等软件使用的元数据文件

**WebUI**: UI界面不是[此项目的目标](https://github.com/Yuukiy/JavSP/issues/148)。

**i18n**: This project currently supports only Chinese. However, if you're willing, you can [vote here](https://github.com/Yuukiy/JavSP/discussions/157) for the language you'd like to see added

![License](https://img.shields.io/github/license/Yuukiy/JavSP)
[![LICENSE](https://img.shields.io/badge/license-Anti%20996-blue.svg)](https://github.com/996icu/996.ICU/blob/master/LICENSE)
![Python 3.14.11](https://img.shields.io/badge/python-3.14.11-green.svg)
[![Crawlers test](https://img.shields.io/github/actions/workflow/status/Yuukiy/JavSP/test-web-funcs.yml?label=crawlers%20test)](https://github.com/Yuukiy/JavSP/actions/workflows/test-web-funcs.yml)
[![Latest release](https://img.shields.io/github/v/release/Yuukiy/JavSP)](https://github.com/Yuukiy/JavSP/releases/latest)
[![996.icu](https://img.shields.io/badge/link-996.icu-red.svg)](https://996.icu)
## 功能特点

下面这些是一些已实现或待实现的功能，在逐渐实现和完善，如果想到新的功能点也会加进来。

- [x] 自动识别影片番号
- [x] 支持处理影片分片
- [x] 汇总多个站点的数据生成NFO数据文件
- [x] 每天自动对站点抓取器进行测试
- [x] 多线程并行抓取
- [x] 下载高清封面
- [x] 基于AI人体分析裁剪素人等非常规封面的海报
- [x] 自动检查和更新新版本
- [x] 翻译标题和剧情简介
- [ ] 匹配本地字幕
- [ ] 使用小缩略图创建文件夹封面
- [ ] 保持不同站点间 genre 分类的统一
- [ ] 不同的运行模式（抓取数据+整理，仅抓取数据）
- [ ] 可选：所有站点均抓取失败时由人工介入

## 迁移

功能修改日志：[ChangeLog](./CHANGELOG.md)

如果你之前使用的是config.ini，请重新配置JavSP，或者通过[这个脚本](./tools/config_migration.py)来将其迁移到最新的config.yml。

## [安装并运行JavSP](https://github.com/Yuukiy/JavSP/wiki/%E5%AE%89%E8%A3%85%E5%B9%B6%E8%BF%90%E8%A1%8CJavSP)

## 开发环境（CPython 3.14.11）

- 解释器固定为 **CPython 3.14.11 常规 GIL 64 位构建**（见 `pyproject.toml` 与 `.python-version`）；旧 Python 仅用于隔离对照与回切。
- 工具版本：Poetry 2.5.3、poetry-dynamic-versioning 1.10.2；依赖锁见 `poetry.lock`，差异见 [docs/releases/c-plus-dependency-diff.md](docs/releases/c-plus-dependency-diff.md)。
- 最小运行环境与桌面开发环境分别安装：

```bash
poetry install --only main
poetry run python -m javsp -h
poetry install --with dev,gui
poetry run python tools/check_runtime.py
```

- 离线回归（`QT_QPA_PLATFORM=offscreen`）：

```bash
poetry run pytest -q unittest/test_avid.py unittest/test_file.py unittest/test_func.py unittest/test_lib.py unittest/test_rescrape.py unittest/test_javsp_review.py unittest/test_javsp_followup.py unittest/test_javsp_commit_safety.py unittest/test_javsp_round4.py unittest/test_javsp_round5.py unittest/offline -ra
```

- Windows 冻结打包（使用 3.14.11 环境，输出到新的空目录）：

```bash
poetry run python setup.py build_exe -b dist
JAVSP_EXE_DIR=dist JAVSP_REQUIRE_EXE=1 poetry run pytest -q unittest/test_exe.py -ra
```

- 人脸裁剪扩展 `slimeface` 为可选 `face` 组（`poetry install --with face`），不进入最小/开发/GUI 安装集；当前 3.14.11 无兼容轮子，启用时输出提示并回退默认裁剪（见 `docs/development-log-c-plus.md` V04）。
- 容器镜像两阶段均基于 `python:3.14.11-slim`，仅安装 main 依赖，入口 `/app/.venv/bin/javsp`，媒体目录为 `/video`；状态目录通过挂载（如 `-v javsp-state:/root/.local/share/JavSP`）持久化。

## 使用

软件开箱即用。如果想让软件更符合你的使用需求，也许你需要更改配置文件:

> 以任意文本编辑器打开 ```config.yml```，根据各个配置项的说明选择你需要的配置即可。

此外软件也支持从命令行指定运行参数（命令行参数的优先级高于配置文件）。运行 ```JavSP -h``` 查看支持的参数列表

更详细的使用说明请前往 [JavSP Wiki](https://github.com/Yuukiy/JavSP/wiki) 查看

## 加速与缓存（阶段 A）

默认行为保持兼容：`crawler.strategy: full`（精细模式），`storage.cache_enabled: false`（缓存关闭）。可按需在 `config.yml` 或 GUI 中开启：

- `crawler.strategy`：`full` 精细（全部可用站点）/ `balanced` 均衡（少量主站点，按缺少的简介、演员、封面、评分补抓）/ `fast` 极速（只取必要字段，可能缺少评分等可选字段）；非普通编号默认精细。
- `storage.cache_enabled`：启用本地 SQLite 缓存（站点结果、图片、译文）。`state_dir` 留空使用系统用户数据目录（Windows 为 `%LOCALAPPDATA%/JavSP`），`cache_max_mib` 为容量上限，`cache_refresh: true` 强制刷新缓存；GUI 提供“抓取策略”“启用本地缓存”“强制刷新缓存”控件。
- `translation_runtime`：`max_inflight`（本地模型并发上限）、`idle_minutes`（空闲释放分钟）、`glossary_revision`（词典版本）、`model_version`（模型权重大版本）。
- 站点汇总（耗时、字段贡献、补抓、缓存命中）会写入运行日志；`python tools/bench.py --scenario strategy_compare --scenario cache_rounds` 可离线复现对照，详见 [阶段 A 发布说明](./docs/releases/phase-a.md)。

回切：将 `crawler.strategy` 改回 `full` 并设 `storage.cache_enabled: false`；缓存库损坏或要清理时可直接删除状态目录下的 `cache.db`，不会影响媒体文件和现有 `movie.json`/`movie.nfo`。

## 按需维护与中断恢复（阶段 B）

阶段 B 提供只读体检、预览计划、按需增量修复、任务历史、断点续作与有限撤销；不传 `--action` 时旧 CLI/GUI 整理流程保持不变。详细说明见 [恢复与迁移说明](./docs/recovery.md) 与 [阶段 B 发布说明](./docs/releases/phase-b.md)。

- 只读体检（不联网，媒体目录只读也可用）：`python -m javsp -c config.yml --action health --json`
- 预览计划（不写媒体目录）：`python -m javsp -c config.yml --action plan --only fanart,thumbs,rename --json`（`--only` 还支持 `fields:title,plot`、`retranslate:title`、`poster`、`nfo`、`rename` 等）
- 应用计划（执行前重新校验，手改 NFO/替换源视频会拒绝旧计划）：`python -m javsp -c config.yml --action apply --plan-id <ID> --json`
- 查看历史：`python -m javsp -c config.yml --action history --json`
- 断点续作：`python -m javsp -c config.yml --action resume --plan-id <ID> --json`
- 撤销预览/安全撤销：`python -m javsp -c config.yml --action undo-plan --plan-id <ID> --dry-run --json`，确认后去掉 `--dry-run`
- GUI 新增“体检/预览维护/应用计划/取消预览/历史/恢复/撤销预览/确认撤销”按钮；原“仅补缺失剧照”“仅更新演员头像链接”已映射到同一维护动作。
- 配置新增 `maintenance.backup_retention_days`（备份保留天数，默认 14，过期后明确不可撤销）与 `maintenance.min_free_mib`（写入前最小可用空间，默认 256 MiB）。

如果使用的时候遇到问题也欢迎给我反馈😊

## 问题反馈

如果使用中遇到了 Bug，请[前往 Issue 区反馈](https://github.com/Yuukiy/JavSP/issues)（提问前请先搜索是否已有类似问题）


## 参与贡献

此项目不需要捐赠。如果你想要帮助改进这个项目，欢迎通过以下方式参与进来（并不仅局限于代码）：

- 帮助撰写和改进Wiki

- 帮助完善单元测试数据（不必非要写代码，例如如果你发现有某系列的番号识别不准确，总结一下提issue也是很好的）

- 帮助翻译 genre

- Bugfix / 新功能？欢迎发 Pull Request

- 要不考虑点个 Star ?（我会很开心的）


## 许可

此项目的所有权利与许可受 GPL-3.0 License 与 [Anti 996 License](https://github.com/996icu/996.ICU/blob/master/LICENSE_CN) 共同限制。此外，如果你使用此项目，表明你还额外接受以下条款：

- 本软件仅供学习 Python 和技术交流使用

- 请勿在微博、微信等墙内的公共社交平台上宣传此项目

- 用户在使用本软件时，请遵守当地法律法规

- 禁止将本软件用于商业用途


---

![Star History Chart](https://api.star-history.com/svg?repos=Yuukiy/JavSP&type=Date)

## 阶段 C：质量与执行引擎（C01–C11）

- 默认整理流程、旧 YAML 配置、CLI 与 GUI 保持兼容；可选能力：`translation_runtime.max_inflight` 并发限流、`other.max_site_concurrency` 每站请求配额、`summarizer.path.naming_profile: default|jellyfin` 命名预览确认。
- 缓存连接有界释放、缓存目录归属保护、按字节容量核算；临时失败缓存不覆盖有效结果、超时旧线程不回写。
- 普通整理与维护共用提交记录；发布前写意图、逐文件记账、中断后重启只确认一次。字段决策证据、演员中心（显示名/目录改名分别确认并可撤销）、FFprobe 只读探测与只读重复检测已提供。
- 详细说明、验收证据、性能对照与回切步骤见 [docs/releases/phase-c.md](docs/releases/phase-c.md) 与 [docs/development-log-c.md](docs/development-log-c.md)；新增离线基准场景 `--scenario c_stage_quality`。

## 阶段 C+：CPython 3.14.11 与交付加固（V01–V10）

- 解释器统一为 CPython 3.14.11 常规 GIL 构建，Poetry 2.5.3 / poetry-dynamic-versioning 1.10.2，正式锁见 `poetry.lock`。
- 恢复与批量改名保护：发布后未记账的大视频改写转入复核；批量改名执行/回滚逐项身份复核并返回 `partial`/`unrecovered`；`slimeface` 移入可选 `face` 组并明确提示/回落默认裁剪。
- 冻结打包、EXE 业务专项、GitHub Actions 与 Docker 两阶段已对齐 3.14.11；详细验收结果、未测阻塞与回切步骤见 [docs/releases/phase-c-plus.md](docs/releases/phase-c-plus.md) 与 [docs/development-log-c-plus.md](docs/development-log-c-plus.md)。
