<img src="./image/JavShelf.svg" width="80" alt="JavShelf">

# JavShelf

JavShelf 是基于 [JavSP](https://github.com/Yuukiy/JavSP) 开发的影片整理和媒体库维护工具。它可以识别番号和分片，汇总多个站点的元数据，生成 NFO、封面和海报，并为 Emby、Jellyfin 和 Kodi 整理本地文件。

[发布版本](https://github.com/chaotools/JavShelf/releases) · [Windows x64 构建](https://github.com/chaotools/JavShelf/actions/workflows/cx_freeze.yml) · [问题反馈](https://github.com/chaotools/JavShelf/issues) · [恢复指南](./docs/recovery.md)

## Windows x64 快速开始

1. 解压完整构建包到新文件夹，保留 `lib`、`data`、`image` 与 `config.yml`。
2. 启动 `JavShelf-GUI.exe`。首次使用建议在样本库上运行“体检”和“预览维护”，确认范围后再处理媒体文件。没有本地模型时，请取消“启用中文翻译”。
3. 命令行可运行 `JavShelf.exe -h`，或通过 `JavShelf.exe -c "D:\配置\config.yml" --action history --json` 查询指定配置下的任务历史。日志写到启动目录的 `JavShelf.log` 和 `JavShelf.events.jsonl`。

## 从 JavSP 迁移

- 先关闭旧程序，备份原来的配置和状态目录。请勿让两个版本同时整理同一个媒体库。
- 旧 `config.yml` 可以直接使用。GUI 读取程序旁的同名文件，命令行也可以用 `-c` 指定。更早的 INI 配置可参考[迁移工具](./tools/config_migration.py)。本地翻译的 `local_ai` 放在程序目录或其上一级。
- 当 `storage.state_dir` 留空且默认的 `%LOCALAPPDATA%\JavShelf` 不存在时，首次访问存储会从同级 `JavSP` 复制任务库、缓存、备份、暂存文件及缓存图片。原目录保留，后续不再同步。已有目标目录不会被覆盖或合并。显式配置的目录继续直接使用。
- 命令行入口为 `javshelf` 或 `python -m javshelf`，可用 `--version` 查看版本，保留 `javsp` 和 `python -m javsp`。旧的 `JAVSP_*` 运行时变量继续有效，新前缀 `JAVSHELF_*` 优先。旧脚本如直接调用 EXE，请改用新文件名。
- 更多细节见[迁移与回切说明](./docs/recovery.md)。早期版本说明和开发记录保留原有名称。

## 开发环境（CPython 3.14.11）

- 解释器固定为 **CPython 3.14.11 常规 GIL 64 位构建**（见 `pyproject.toml` 与 `.python-version`）；旧 Python 仅用于隔离对照与回切。
- 工具版本：Poetry 2.5.3、poetry-dynamic-versioning 1.10.2；依赖锁见 `poetry.lock`，差异见 [docs/releases/c-plus-dependency-diff.md](docs/releases/c-plus-dependency-diff.md)。
- 最小运行环境与桌面开发环境分别安装：

```bash
poetry install --only main
poetry run javshelf -h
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
- 容器镜像两阶段均基于 `python:3.14.11-slim`，仅安装 main 依赖，入口 `/app/.venv/bin/javshelf`，媒体目录为 `/video`；状态目录通过挂载（如 `-v javshelf-state:/state`）持久化。

## 加速与缓存（阶段 A）

默认行为保持兼容：`crawler.strategy: full`（精细模式），`storage.cache_enabled: false`（缓存关闭）。可按需在 `config.yml` 或 GUI 中开启：

- `crawler.strategy`：`full` 精细（全部可用站点）/ `balanced` 均衡（少量主站点，按缺少的简介、演员、封面、评分补抓）/ `fast` 极速（只取必要字段，可能缺少评分等可选字段）；非普通编号默认精细。
- `storage.cache_enabled`：启用本地 SQLite 缓存（站点结果、图片、译文）。`state_dir` 留空使用系统用户数据目录（Windows 为 `%LOCALAPPDATA%/JavShelf`），`cache_max_mib` 为容量上限，`cache_refresh: true` 强制刷新缓存；GUI 提供“抓取策略”“启用本地缓存”“强制刷新缓存”控件。
- `translation_runtime`：`max_inflight`（本地模型并发上限）、`idle_minutes`（空闲释放分钟）、`glossary_revision`（词典版本）、`model_version`（模型权重大版本）。
- 站点汇总（耗时、字段贡献、补抓、缓存命中）会写入运行日志；`python tools/bench.py --scenario strategy_compare --scenario cache_rounds` 可离线复现对照，详见 [阶段 A 发布说明](./docs/releases/phase-a.md)。

回切：将 `crawler.strategy` 改回 `full` 并设 `storage.cache_enabled: false`；缓存库损坏或要清理时可直接删除状态目录下的 `cache.db`，不会影响媒体文件和现有 `movie.json`/`movie.nfo`。

## 按需维护与中断恢复（阶段 B）

阶段 B 提供只读体检、预览计划、按需增量修复、任务历史、断点续作与有限撤销；不传 `--action` 时旧 CLI/GUI 整理流程保持不变。详细说明见 [恢复与迁移说明](./docs/recovery.md) 与 [阶段 B 发布说明](./docs/releases/phase-b.md)。

- 只读体检（不联网，媒体目录只读也可用）：`python -m javshelf -c config.yml --action health --json`
- 预览计划（不写媒体目录）：`python -m javshelf -c config.yml --action plan --only fanart,thumbs,rename --json`（`--only` 还支持 `fields:title,plot`、`retranslate:title`、`poster`、`nfo`、`rename` 等）
- 应用计划（执行前重新校验，手改 NFO/替换源视频会拒绝旧计划）：`python -m javshelf -c config.yml --action apply --plan-id <ID> --json`
- 查看历史：`python -m javshelf -c config.yml --action history --json`
- 断点续作：`python -m javshelf -c config.yml --action resume --plan-id <ID> --json`
- 撤销预览/安全撤销：`python -m javshelf -c config.yml --action undo-plan --plan-id <ID> --dry-run --json`，确认后去掉 `--dry-run`
- GUI 新增“体检/预览维护/应用计划/取消预览/历史/恢复/撤销预览/确认撤销”按钮；原“仅补缺失剧照”“仅更新演员头像链接”已映射到同一维护动作。
- 配置新增 `maintenance.backup_retention_days`（备份保留天数，默认 14，过期后明确不可撤销）与 `maintenance.min_free_mib`（写入前最小可用空间，默认 256 MiB）。

## 反馈与贡献

请在 [JavShelf Issues](https://github.com/chaotools/JavShelf/issues) 反馈问题。提交日志前请删除密钥、个人路径等敏感信息。代码贡献请向 `main` 提交 Pull Request。

## 许可

此项目的所有权利与许可受 GPL-3.0 License 与 [Anti 996 License](https://github.com/996icu/996.ICU/blob/master/LICENSE_CN) 共同限制。此外，如果你使用此项目，表明你还额外接受以下条款：

- 本软件仅供学习 Python 和技术交流使用

- 请勿在微博、微信等墙内的公共社交平台上宣传此项目

- 用户在使用本软件时，请遵守当地法律法规

- 禁止将本软件用于商业用途


## 阶段 C：质量与执行引擎（C01–C11）

- 默认整理流程、旧 YAML 配置、CLI 与 GUI 保持兼容；可选能力：`translation_runtime.max_inflight` 并发限流、`other.max_site_concurrency` 每站请求配额、`summarizer.path.naming_profile: default|jellyfin` 命名预览确认。
- 缓存连接有界释放、缓存目录归属保护、按字节容量核算；临时失败缓存不覆盖有效结果、超时旧线程不回写。
- 普通整理与维护共用提交记录；发布前写意图、逐文件记账、中断后重启只确认一次。字段决策证据、演员中心（显示名/目录改名分别确认并可撤销）、FFprobe 只读探测与只读重复检测已提供。
- 详细说明、验收证据、性能对照与回切步骤见 [docs/releases/phase-c.md](docs/releases/phase-c.md) 与 [docs/development-log-c.md](docs/development-log-c.md)；新增离线基准场景 `--scenario c_stage_quality`。

## 阶段 C+：CPython 3.14.11 与交付加固（V01–V10）

- 解释器统一为 CPython 3.14.11 常规 GIL 构建，Poetry 2.5.3 / poetry-dynamic-versioning 1.10.2，正式锁见 `poetry.lock`。
- 恢复与批量改名保护：发布后未记账的大视频改写转入复核；批量改名执行/回滚逐项身份复核并返回 `partial`/`unrecovered`；`slimeface` 移入可选 `face` 组并明确提示/回落默认裁剪。
- 冻结打包、EXE 业务专项、GitHub Actions 与 Docker 两阶段已对齐 3.14.11；详细验收结果、未测阻塞与回切步骤见 [docs/releases/phase-c-plus.md](docs/releases/phase-c-plus.md) 与 [docs/development-log-c-plus.md](docs/development-log-c-plus.md)。
