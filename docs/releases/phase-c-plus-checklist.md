# JavSP C+ 执行清单（完成状态）

对应任务书 V01–V10；每项已完成源码/测试/证据，阻塞项单独注明，不混作通过。

## 01　基线与数据保护

- [x] **V01 冻结可复现的 C 基线**　证据：`docs/releases/c-plus-baseline.md`、`.audit/cplus-v01/`、提交 `52ce61d`
- [x] **R02b 修正发布尚未记账时的恢复判断**　证据：`javsp/core/recovery.py`、`unittest/offline/test_cplus_r02b_recovery.py`、`.audit/cplus-r02b/`、提交 `7c33d98`
- [x] **R05b 保护批量改名执行与回滚期间的文件**　证据：`javsp/library/naming.py`、`unittest/offline/test_cplus_r05b_layout.py`、`.audit/cplus-r05b/`、提交 `b801a65`

## 02　运行环境与依赖

- [x] **V04 将人脸裁剪与默认安装解耦**　证据：`javsp/cropper/`、`unittest/offline/test_cplus_v04_crop_engine.py`、提交 `788cb49`；真实引擎 3.14.11 不可用/未测
- [x] **V02 统一解释器为 CPython 3.14.11**　证据：`pyproject.toml`、`.python-version`、`tools/check_runtime.py`、`.audit/cplus-v02/`
- [x] **V03 重建 Poetry 锁并验证最小安装**　证据：`poetry.lock`、`docs/releases/c-plus-dependency-diff.md`、`.audit/cplus-v03/`、提交 `aea4cb0`

## 03　打包与自动化

- [x] **V05 保持分片识别和中文路径行为**　证据：`javsp/file.py`、`unittest/offline/test_cplus_v05_slice_encoding.py`、`.audit/cplus-v05/`、提交 `c6ea604`
- [x] **V06 加固 CLI 与 GUI 冻结打包**　证据：`setup.py`、`.audit/cplus-v06/`、提交 `2cc83df`；真实桌面交互待人工验收
- [x] **V07 让打包后的实际业务进入自动测试**　证据：`unittest/test_exe.py`、`unittest/offline/test_cplus_v07_gui.py`、`.audit/cplus-v07/`、提交 `003b4b6`
- [x] **V08 对齐 GitHub Actions 与 Docker 构建**　源码/工作流完成：提交 `5f90018`、`0c4fe41`；**Docker 容器构建/运行阻塞未实测**（本机无 Docker，Registry 502），见 `docs/releases/phase-c-plus.md` 第 7 节

## 04　验收与交接

- [x] **V09 复核历史数据、平台与恢复边界**　证据：`unittest/offline/test_cplus_v09_review.py`、`.audit/cplus-v09/`、提交 `d8d94ae`；阻塞/未测清单见发布说明
- [x] **V10 完成发布审查并交接 D01**　证据：`docs/releases/phase-c-plus.md`、`docs/recovery.md` 第 8 节、README/CHANGELOG；结论：**暂缓正式发布**，D01 正式写入接管暂缓至阻塞项清零

D01 的前置为 C11 与 V10；候选验收、实际发布与 D01 开工分别记录，未经授权未执行外部发布/推送/上传/部署。
