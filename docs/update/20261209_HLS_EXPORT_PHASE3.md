# HLS 导出域（阶段 3）：清理收口，导出 / VOD / 断流判定各只剩一处实现

> **变更状态**：生效中（2026-12-09）
> **知识库**：已沉淀 → [DESIGN_HLS_TIMELINE](../kb/DESIGN_HLS_TIMELINE.md)、[DESIGN_STORAGE_LAYER](../kb/DESIGN_STORAGE_LAYER.md)、[SERVICE_LAB](../kb/SERVICE_LAB.md)（2026-12-12）

## 概述

删除 `app/services/utils/vod_playlist.py` 与 `media_timeline.py` 及其测试；`segment_name` / `init_name` 退出 HLS facade，命名与解析收回包内；导入门禁删掉两条已消失模块的预算。至此导出执行、VOD 格式、断流判定各只有一处实现，Lab 侧只剩业务编排。

## 变更背景

- **现状 / 痛点**（阶段 2 验收后的遗留）：
  - `app/services/utils/vod_playlist.py`、`media_timeline.py` 已无生产调用（阶段 2 把 traceback / Lab 全部改指 HLS），但代码还在：两份同值实现，读者无法判断哪份是准的；
  - HLS facade 的 `segment_name` / `init_name` 已无域外消费者——回放清单的 URI 是签名 HTTP URL，域内导出清单的 URI 是素材绝对路径，两个消费者都不需要"文件名"；
  - 导入预算里还登记着两个已无主的模块。
- **触发来源**：[提案](20261208_LAB_MEDIA_LAYER_PROPOSAL.md)「分阶段交付」阶段 3；进入条件是阶段 1（[记录](20261209_HLS_EXPORT_PHASE1.md)）与阶段 2（[记录](20261209_HLS_EXPORT_PHASE2.md)）均已验收通过、全部目标调用方已迁移。
- **承接**：本批不改变任何对外行为，只删旧实现、收窄公开面、收紧门禁。

## 方案详情

### 全景

```text
app/storage/hls/
  _export.py     唯一导出执行（整轨 remux / 区间裁剪）
  _vod.py        唯一 VOD 清单格式（导出与回放共用）
  _timeline.py   唯一断流判定（阈值 + gaps / first_gap / total_gap_ms）
  _layout.py     唯一的命名与解析（包内；facade 只出定位与时间码）
app/services/lab/     只做选窗口 / 业务上限 / 墙钟 / 输出位置 / 异常翻译（结构门禁守住）
app/routers/traceback.py  只做 token、HTTP URL、响应装配
app/routers/lab.py        协议层前置 404 保留（不是媒体执行）
```

| 改动点 | 落在哪 | 详见 |
|---|---|---|
| 删旧 VOD / 断流模块与旧测试 | `app/services/utils/`、`tests/` | §1 |
| 命名函数退出 facade | `app/storage/hls/__init__.py`、`_layout.py` | §2 |
| 包说明 / 格式模块说明同步 | `app/services/utils/__init__.py`、`hls/*` | §3 |
| 导入门禁收紧 | `tests/test_import_hygiene.py` | §4 |
| 测试迁移与新增门禁 | `tests/test_hls_gaps.py`、`tests/test_storage_hls.py` | §5 |
| 真实素材终验 | `integration_tests/test_hls_export.py` | §6 |

### 决策

| 方案 | 代价 / 影响面 | 结论 |
|---|---|---|
| 保留 `services/utils/media_timeline.py` 作为转发壳 | 少一个删除动作，但仓库里继续存在一个"没有实现、只转发"的入口；提案要求最终唯一实现 | 否。判据整体入 `hls/_timeline.py`，traceback 直接取 `hls.gaps` |
| `segment_name` / `init_name` 继续留在 facade | 与"命名规则内聚"冲突；外部会继续以为可以拿名字拼清单 | 否。移出 `__all__` 与 import，测试改走 `_layout` |
| `playlist_path` / `sidecar_path` 一并退出 facade | 它们不是"命名"而是定位；提案明确"媒体文件交付所需的身份定位接口继续保留" | 否，保留 |
| `routers/lab.py` 的 `query_has_segments` 前置检查改为进服务层 | 404 语义会挪进"每段失败码"，改变对外行为 | 否。它是协议层在昂贵执行前回答"这个 step 有没有可送标的段" |
| 把 `test_media_timeline.py` 并入 `test_storage_hls.py` | 单文件逼近 1500 行；断流判定与媒体轴是两件事 | 否。改名 `test_hls_gaps.py`，只换被测入口 |

### 1. 删除旧实现

- `app/services/utils/vod_playlist.py`（101 行）：`VodEntry` / `render_vod` 已在阶段 1 平移为 `hls/_vod.py`，行为逐字节一致（阶段 1 的 `tests/test_hls_vod.py` 与旧的 `tests/test_utils_vod_playlist.py` 同时绿过一轮）。
- `app/services/utils/media_timeline.py`（59 行）：`GAP_THRESHOLD_MS` / `gaps` / `first_gap` / `total_gap_ms` 已在阶段 1 落进 `hls/_timeline.py`，判据实现为同一份代码。
- 对应测试：`tests/test_utils_vod_playlist.py` 删除（内容由 `test_hls_vod.py` 覆盖）；`tests/test_media_timeline.py` 改名为 `tests/test_hls_gaps.py`（10 个用例一条不少，只把 import 从 `app.services.utils.media_timeline` 换成 `hls`）。

### 2. facade 收紧

`hls.__all__` 37 → **35** 项：去掉 `segment_name`、`init_name`（`parse_segment_name` 上一批已退出）。`_layout.py` 里两个函数的 docstring 改为"包内公开、不出包"，并说明域外为什么不需要名字：

- 回放清单（`_vod.render_vod` 的消费者之一）给的是**签名 HTTP URL**；
- 域内导出清单给的是**素材绝对路径**（清单外置到临时目录，`EXT-X-MAP` 也是绝对路径）。

定位函数 `segment_path` / `init_path` / `sidecar_path` / `playlist_path` 与 `ts_to_ms` 保留：媒体路由靠前者按领域身份重建路径。

### 3. 包说明与格式模块说明

- `app/services/utils/__init__.py`：成员表删掉两项，并写明"媒体产物相关的格式与断流判据不在本包，归 `app/storage/hls`"——这是包的准入判据（只服务一个域的领域知识留在那个域）。
- `app/storage/hls/__init__.py`：对外成员表去掉命名函数，边界段改为"对外只留定位"；域内分工表已是 `_export` / `_vod` 的最终形态。
- `app/storage/hls/_timeline.py`：删掉"服务层仍有一份同值副本"的过渡说明——副本已不存在。

### 4. 导入门禁

`tests/test_import_hygiene.py` 的 `BUDGET` 删掉 `app.services.utils.vod_playlist` 与 `app.services.utils.media_timeline` 两行；`app.services.utils` 包根的"成员逐模块登记"由 `test_layer_package_modules_are_all_budgeted` 强制，删文件后少了两个待登记项，门禁自然收敛。条目数 110 → 108。

### 5. 测试迁移与新增门禁

- `tests/test_hls_gaps.py`：断流判据的 10 个用例（阈值边界、精确空洞、累计、窗口内判定、系统 fps 漂移不误报、零断流不误报）。
- `tests/test_storage_hls.py` 新增 `TestFacadeSurface`（5 例）：命名函数不在 `__all__` 且 `hasattr` 为假；媒体交付所需定位接口仍在；导出与 VOD 格式在公开面。`TestInitNameBoundToPath` 改走 `_layout.init_name`。
- 阶段 2 的 `TestLabHoldsNoMediaExecution` 继续守 Lab 侧：`clip_builder.py` / `step_exporter.py` 不 import `subprocess` / `tempfile` / 已删工具模块，也不调用 `hls.segment_name|init_name|segment_path|init_path|list_segments|query_has_*|render_vod|VodEntry`。

### 6. 真实素材终验（`integration_tests/test_hls_export.py`）

由 13 项扩到 **15 项**，并补上提案点名的两个场景：

- 素材放在 `素材 目录 @2026`（空格 / 中文 / `@`）下，T1–T5 全部在该路径上跑，验证"清单条目是素材绝对路径"在特殊字符路径上成立；
- T7 同一素材**并发导出**：两条线程同时导同一 run，各自出片且时长正确；
- T8 执行失败回收：把 init 写坏（文件在、内容坏）→ 明确 `ExportExecutionError`、无产物、系统临时区无残留 `cleansight-hls-export-*`。

### 7. 保留项（本批不改动）

- `app/routers/lab.py`：`query_has_segments` 的 404 前置检查留在协议层。
- `app/routers/media.py`：按身份重建路径的 `segment_path` / `init_path` 能力不变。
- `docs/kb/`：按项目规则由人发起沉淀，本批不动（需要改的条目见「遗留风险」）。
- `docs/update/` 历史记录中提到的旧模块路径：属历史事实，不回改。

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| VOD 格式实现 | `services/utils/vod_playlist.py` + `hls/_vod.py` 两份 | 只有 `hls/_vod.py` |
| 断流判定实现 | `services/utils/media_timeline.py` + `hls/_timeline.py` 两份 | 只有 `hls/_timeline.py` |
| 导出执行实现 | 阶段 2 后已在 HLS 一处 | 不变，且不再有旧模块可回退 |
| `hls.__all__` | 37 | **35**（-`segment_name` / `init_name`） |
| `services/utils` 成员 | 8 个 | 6 个 |
| 导入门禁条目 | 110 | 108 |
| 对外行为 | — | **不变**（本批无行为改动） |

**自测结果**

| 项 | 结果 |
|---|---|
| `python -m pytest tests/test_hls_export.py tests/test_hls_vod.py tests/test_hls_gaps.py tests/test_storage_hls.py -q` | 233 passed |
| `python -m pytest tests/test_import_hygiene.py -q` | 108 passed |
| `python -m pytest tests/ -q` | **1373 passed**，0 failed |
| `python integration_tests/test_hls_export.py` | **15/15 passed** |
| 终验实测数据 | 素材 `素材 目录 @2026`；3 段 × 2.0s；整轨 6.00s（= Σ EXTINF）；区间 `[2500,4500)` 出片 1.93s；轨尾 `[5000,8000)` 截到 1.00s；并发两路各 5511 字节且时长 6.00s；损坏 init → `ExportExecutionError` 且无残留临时目录 |
| 平台 | Windows 11 + 仓内 `.ffmpeg/bin/ffmpeg` 7.1.4；Linux 本批未执行 |

**验收清单对照**（提案「验收清单」，逐组给证据）

| 组 | 结论 | 证据 |
|---|---|---|
| 阶段约束 | 满足 | 三次提交 072440c / 868d59c / 本批，各自附记录与验收数据；阶段 1 未改生产路径 |
| 结构与边界 | 满足 | `hls.__all__` 有 `export` / `export_in_range`；`_export.py` 唯一导出实现；`_vod.py` 唯一格式；命名函数退出公开面（`TestFacadeSurface`）；Lab 无媒体执行（`TestLabHoldsNoMediaExecution`）；`app/storage` 白名单门禁保证 HLS 不依赖 services / routers / token |
| 行为与兼容 | 满足 | 阶段 1 单测钉住命令形态、EXTINF 来源、媒体毫秒与墙钟秒区分、窗口不一致、非法范围与跨断流优先级；阶段 2 单测钉住六类领域异常 → 三个 `error_code`；`test_traceback_router.py` 43 例未改且全绿 |
| 资源与跨平台 | 满足（有限制） | 素材目录无新增条目、并发互不干扰、失败/超时/缺二进制/清单写失败/空产物各有一条回收用例；已有目标与源素材不被覆盖或误删；Windows 实测特殊字符路径，Linux 与 UNC 列为未验证 |
| 回归与交付 | 满足 | 全量 1373 passed；真实 ffmpeg 覆盖整轨/区间/轨尾；`docs/api/lab.md` 错误文案已同步；本记录附残余风险 |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| `docs/kb/` 仍引用已删除模块 | KB 里出现死链与过时结论 | 按规则由人发起沉淀，需更新：[DESIGN_HLS_TIMELINE.md](../kb/DESIGN_HLS_TIMELINE.md)（断流规则与测试入口 → `hls/_timeline.py`、`tests/test_hls_gaps.py`）、[DESIGN_SEGMENT_CONCAT.md](../kb/DESIGN_SEGMENT_CONCAT.md)（VOD 生成器与测试入口）、[SERVICE_TRACEBACK_MEDIA.md](../kb/SERVICE_TRACEBACK_MEDIA.md)、[BUSINESS_TRACEBACK_AND_LAB.md](../kb/BUSINESS_TRACEBACK_AND_LAB.md) |
| 空壳 / 静默截短检测 | 实测：把段文件截断到 64 字节，ffmpeg **exit 0 产出 261 字节零流空壳**，本层只做"在盘且非空"，会当成成功 | 提案已划为独立增强（[DESIGN_SEGMENT_CONCAT.md](../kb/DESIGN_SEGMENT_CONCAT.md)）；本批不做 |
| 未验证环境 | Windows UNC、非 BMP 字符、>260 字符长路径、网络路径未实测；Linux 本批未执行 | 部署环境若涉及这些路径，先跑 `integration_tests/test_hls_export.py` 并把素材根指到目标路径 |
| 进程强制终止时的临时目录残留 | 系统临时区可能留下 `cleansight-hls-export-*` | 正常作用域清理已覆盖；长期回收另评估 |
