# HLS 增加 `query_init`：init 的存在性判定收回域内

> **变更状态**：生效中（2026-12-09）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)、[DESIGN_STORAGE_LAYER](../kb/DESIGN_STORAGE_LAYER.md)（2026-12-12）

## 概述

新增 `hls.query_init`：返回**已确认存在**的 init 路径，缺文件抛 `InitMissing`。删除 `hls.init_path`、`hls.query_has_init` 与 `_export._require_init`；回放、媒体交付、导出、解码统一走这一个入口。状态码、响应体与 playlist 文本不变。

## 变更背景

- **现状 / 痛点**：`d7329dc` 已把回放 503 文案里的文件名去掉，但“init 在不在”仍由回放路由自己问：`hls.query_has_init` 用 `exists()`，导出侧 `_require_init` 又用 `is_file()`。同一盘上状态有两个判据、两份文案；`init_path` 还留在公开面，调用方拿到的是“可能存在也可能不存在”的路径，必须自己再查一次。`ExportInitMissing` 把“缺 init”这个共用源事实命名成了导出专有异常。
- **触发来源**：回放资源检查收口的评审讨论。领域边界判据见 [DESIGN_STORAGE_LAYER.md](../kb/DESIGN_STORAGE_LAYER.md) §0 / §4 R3 / §9.1.6 与 [app/storage/__init__.py](../../app/storage/__init__.py)：**init 文件存在是格式事实**（fMP4 没有 codec init 就解不了码），可以内置；**段列表非空是端点策略**（playlist 404 vs timeline 200/全 0），不能内置。
- **承接**：[20261209_INIT_MISSING_MESSAGE.md](20261209_INIT_MISSING_MESSAGE.md) 已统一文案并去掉文件名；本批只搬判定入口与路径来源。该记录遗留项里的“`require_playable` / 统一资源检查”按领域边界评审收窄为只做 init。

## 方案详情

### 全景

```text
_layout.init_path（包内定位，不出包）
        │
        └─ _read.query_init(run, track)      缺文件 → InitMissing
              ├─ routers/traceback.py        InitMissing → 503
              ├─ routers/media.py            InitMissing → 404（与其他媒体文件一致）
              ├─ _export.export / export_in_range
              │      └─ 返回的路径一路传给 _write_manifest 的 EXT-X-MAP
              └─ _decode（离线读侧）          缺 init 先失败，不再交给 ffmpeg 报晦涩错误
```

**检查次序不变**：回放仍是“先段后 init”；导出仍是“无段 → 窗口 → 断流 → init → 缺段”。本批只替换 init 的实现位置，不调整任何错误优先级。

| 步骤 / 部件 | 落在哪 | 详见 |
|---|---|---|
| `InitMissing` + `query_init`，删 `query_has_init` | `app/storage/hls/_read.py` | §1 |
| 导出改走 `query_init`，校验过的路径传入清单 | `app/storage/hls/_export.py` | §2 |
| 回放路由只做 503 映射 | `app/routers/traceback.py` | §3 |
| 媒体路由只做 404 映射 | `app/routers/media.py` | §3 |
| Lab 异常映射 | `app/services/lab/` | §4 |
| facade 公开面与测试 | `app/storage/hls/__init__.py`、`tests/` | §5 |

### 方案选型

| 方案 | 代价 / 影响面 | 结论 |
|---|---|---|
| 新增 `require_playable` / `query_media_source`，把“无段”也判成域异常 | 把“空 = 错误”这一端点策略塞进存储层；timeline 的同一事实是 200/全 0 | 否。无段是业务策略，留在路由 |
| 让 `list_segments` 内置非空或段文件存在校验 | 破坏 timeline / span / 可见性对空集的使用；过滤缺文件会让导出静默截短 | 否 |
| `init_path` 继续公开，调用方自查 | 返回可能不存在的路径，每个消费方都要重复判据 | 否 |
| **`query_init` 返回已校验路径，缺则抛 `InitMissing`**（采用） | 一处 `is_file()`，回放/媒体/导出/解码共用；不含 HTTP | 采用 |
| 保留 `_require_init` | 与 `query_init` 两份判据、两份文案 | 否，删除 |

### 1. `_read.py` — init 的唯一读入口

```python
class InitMissing(Exception):
    """缺该轨 init 段：fMP4 fragment 没有 codec init，无法解码 / 导出。"""

def query_init(run, track) -> Path:
    path = _layout.init_path(run, track)
    if not path.is_file():
        raise InitMissing(
            f"The {track} track's init segment is missing for task {run.task_id} "
            f"step {run.step_id}. The first segment is still transcoding; "
            "it is not available yet."
        )
    return path
```

- 判据统一为 `is_file()`：同名目录、悬空链接都不算 init。
- 文案只带 task / step / track，不含文件名；回放与导出的 503 同句同源。
- `query_has_init` 删除；`init_path` 仍留在 `_layout`，供写侧、`query_init` 与测试造数使用。

### 2. `_export.py` — 检查与使用同一个路径

- `export` / `export_in_range` 在原来的 init 检查点调用 `_read.query_init`。
- 删除 `ExportInitMissing` 与 `_require_init`。
- `query_init` 的返回值经 `_execute(..., init_path=...)` 传给 `_write_manifest`；清单的 `EXT-X-MAP` 不再按 `run/track` 重建路径。
- `_require_sources` 保留：它只服务导出（缺一个段就让 ffmpeg 失败，防静默截短），按规范 §9.1.2 留在原处。

### 3. 回放与媒体路由 — 只做 HTTP 映射

```python
# traceback：空段仍由路由判（业务策略），init 由域判
segments = hls.list_segments(run, track)
if not segments:
    raise _no_segments(...)
try:
    hls.query_init(run, track)
except hls.InitMissing as e:
    raise HTTPException(503, {"error": "HLS init segment missing", "detail": str(e)})

# media/init：缺文件与其它媒体文件一样 404
try:
    path = hls.query_init(resolve_media_run(payload), payload.track)
except hls.InitMissing:
    raise HTTPException(404, "Media file not found")
```

回放不需要 init 路径本身（token 装的是领域身份），调用 `query_init` 只为把“缺 init”变成域异常；媒体交付需要路径，故直接使用返回值。

### 4. Lab — 沿用既有异常族

- `StepExporter`：`except hls.InitMissing` → `StepExportInitMissing`（503 档不变）。
- `ClipBuilder`：`InitMissing` → `ClipBuildError`（`ffmpeg_failed`，与迁移前一致）。
- `ExportNoSegments` / `ExportSegmentMissing` 等导出专有异常未改名。

### 5. facade 与门禁

- `__all__`：删 `init_path` / `query_has_init` / `ExportInitMissing`，加 `query_init` / `InitMissing`（35 → 34）。
- `tests/test_storage_hls.py`：`TestQueryHasInit` → `TestQueryInit`（返回路径、缺失抛、同名目录抛、轨独立、非法 track）；facade 面钉住 `init_path` / `query_has_init` 不再公开。
- `tests/test_traceback_router.py` 新增 AST 门禁：回放路由不得出现 `init_path` / `query_has_init` / `init_name` / `query_has_segments`，且必须使用 `query_init`。
- `tests/test_lab_clip_builder.py` 的 Lab 禁止清单加 `query_init`：Lab 不自己做存在性检查。
- 测试造数改走包内 `_layout.init_path`（`tests/factories.py`、storage/runs、集成测试）。

### 6. 保留项（本批不改动）

- **无段判定仍分两处**：回放路由 404、导出 `ExportNoSegments`。前者是端点策略，后者是导出操作前置；同一事实、不同契约，刻意不合并。
- `list_segments` 仍只做枚举事实（空是合法结果）。
- `_layout.init_path` 保留给写侧、`query_init` 与测试；只是不出包。
- `_decode` 仍用 `_layout.init_path`（域内）；它没有对外调用方，未纳入本批。

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| init 判定入口 | `query_has_init`（bool）+ `_export._require_init` | `query_init` 一处 |
| init 判据 | 回放 `exists()` / 导出 `is_file()` | 统一 `is_file()` |
| 回放 503 文案来源 | 路由内联 | `InitMissing`（域内），回放/导出/媒体同源 |
| 导出清单的 init 路径 | 检查一次、写清单时再重建 | 检查与写清单是同一个返回值 |
| facade | `init_path` / `query_has_init` / `ExportInitMissing` | `query_init` / `InitMissing` |
| 对外行为 | — | **不变**：状态码、body 形态、503 文案、playlist 文本 |

**自测结果**

| 项 | 结果 |
|---|---|
| `python -m pytest tests/test_storage_hls.py tests/test_hls_export.py tests/test_traceback_router.py tests/test_lab_step_exporter.py tests/test_lab_clip_builder.py tests/test_storage_runs.py -q` | 330 passed |
| `python -m pytest tests/test_import_hygiene.py tests/test_lab_service.py -q` | 144 passed |
| `python -m pytest tests/ -q` | **1378 passed**，0 failed |
| `python integration_tests/test_hls_export.py` | **15/15 passed**（真实 ffmpeg，含缺 init / 损坏 init / 并发） |
| `python integration_tests/test_hls_frame_roundtrip.py` | **9/9 passed**（需 `CLEANSIGHT_DB_*` 占位 env 与 `PYTHONIOENCODING=utf-8`；否则在 Settings / GBK 控制台阶段失败，与本改动无关） |
| 平台 | Windows 11 + 仓内 `.venv`（Python 3.11.9） |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 无段判定仍分两处（回放 404 / 导出 `ExportNoSegments`） | 文案要同步改两处；但两者策略不同，不能合成一个域检查 | 保持；若要让路由零检查，应在 `app/services/` 加回放应用服务，而不是把策略塞进 storage |
| `query_init` 只判存在，不判内容 / 零字节 | 损坏或 0 字节 init 仍会以 ffmpeg 执行失败收场 | 属既有“空壳 / 静默截短检测”增强，未在本批扩大 |
| 知识库仍写“媒体路由通过存储层重建路径”、`query_has_init` | 结论仍成立，但入口名已过时 | 由人发起沉淀时更新 [SERVICE_TRACEBACK_MEDIA.md](../kb/SERVICE_TRACEBACK_MEDIA.md) 与 [ARCHITECTURE_API_SURFACE.md](../kb/ARCHITECTURE_API_SURFACE.md) |
| `_decode` 仍用 `_layout.init_path` | 域内使用，不影响公开面 | 如需统一错误，再改 `query_init` |
| 集成帧反查测试对控制台编码敏感 | Windows GBK 控制台会因 ✅ 字符失败 | 已在自测命令中固定 `PYTHONIOENCODING=utf-8`；后续可写进脚本说明 |
