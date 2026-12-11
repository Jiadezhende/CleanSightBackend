# Lab 导出退化为模块函数

> **变更状态**：生效中（2026-12-09）
> **知识库**：已沉淀 → [SERVICE_LAB](../kb/SERVICE_LAB.md)、[ARCHITECTURE_PACKAGE_LAYERS](../kb/ARCHITECTURE_PACKAGE_LAYERS.md)（2026-12-12）

## 概述

`clip_builder` 与 `step_exporter` 里的两个类各自只剩一个方法、不持有跨请求状态，构造参数又都能由调用方或 `exports.allocate()` 给出，故退化为模块函数：`build_clip(...)` 与 `export_track(...)`。删除 `ClipBuilder` / `StepExporter` / `ClipSpec` / `ClipResult`；输出根、任务目录与使用权统一收归 `service`。对外 `error_code`、HTTP 状态码与上传文件名不变。

## 变更背景

- **现状 / 痛点**：`ClipBuilder` 只持 `max_duration_ms`，值就是 service 里的 `_EXPORT_MAX_CLIP_MS`；`StepExporter` 只持 `temp_root`，而 `exports.allocate()` 的默认根与它逐字相同。两个类都没有跨请求状态，唯一生产调用方是 [service.py](../../app/services/lab/service.py)。类边界只剩 import 与跨文件跳读，`ClipSpec` / `ClipResult` 也与 `hls.ClipExportResult` 字段重复。
- **触发来源**：HLS 导出域收口（[20261209_HLS_EXPORT_TTL.md](20261209_HLS_EXPORT_TTL.md)）之后的评审。媒体执行已全在 `app.storage.hls`，Lab 侧只剩「业务上限 + 异常翻译 + 结果装配」，符合[包分层](../kb/ARCHITECTURE_PACKAGE_LAYERS.md) §3「无活体的服务走具体模块入口」。
- **承接**：本批不动 HLS 域，只改 Lab 侧两个模块的形态。`20261209_HLS_EXPORT_TTL.md` 以 `ClipBuilder` 描述该批形态，本记录是其后的形态变更；历史记录不回改。

## 方案详情

### 1. `clip_builder.py` — 类与两个边界数据类退化为函数

```python
def build_clip(run, clip: ClipRange, output_path, *, max_duration_ms) -> hls.ClipExportResult
```

- 区间改用 `types.ClipRange`；绝对墙钟直接取 `ClipExportResult.start_wall_ms` / `end_wall_ms`，不再由模块自己装配 `ClipResult`。
- 单段上限变为必填参数，由 service 传 `_EXPORT_MAX_CLIP_MS`：策略不落户模块，避免出现第二份默认值。
- 两个前置拒绝（区间倒置、超时长上限）与三档异常映射顺序保持不变。

### 2. `step_exporter.py` — 只留翻译层

```python
def export_track(run, track, *, output_path) -> hls.ExportResult
```

- 只做 `hls.export_track` 与三档异常翻译；输出位置由调用方给，模块不再分配目录、不再碰 settings。
- 任务目录、`StepDownload` 与失败释放锁移到 `service.export_step`（`exports.allocate()` → 调用 → 异常时 `job.close()`），与 `submit_clips` 的 `with exports.allocate()` 同处一个归属点。

### 3. `service.py` 与 `routers/lab.py`

- `_process_one` 直接调 `build_clip`，不再构造 `ClipSpec` / `ClipBuilder`。
- `service.export_step` 承接任务分配与 `StepDownload`；默认导出根仍由 `exports.allocate()` 解析（`lab_export_temp_dir` 非空用它，否则 `{storage_base_dir}/.lab_exports`），故删掉原先 service 里的 settings 读取。
- router 只把 `StepDownload` 的来源改成 `lab_service.StepDownload`，下载端点与 404 / 503 / 500 映射不变。

### 方案选型

| 方案 | 代价 / 影响面 | 结论 |
|---|---|---|
| 两个模块并进 `service.py` | 文件消失，KB 链接与按文件名的结构门禁都要重指 | 否。函数化后文件边界已无状态，留着不影响调用方 |
| 保留类、只删构造参数 | 仍是单方法无状态包装，问题仍在 | 否 |
| **保留文件，类→函数，任务归属归 service**（采用） | 测试替身从构造注入改为 patch 函数；`StepDownload` 迁到 service | 采用 |

## 不变的行为

- 送标：`ClipOutcome` 字段、`error_code` 三档（`range_out_of_bounds` / `range_gap` / `ffmpeg_failed`）、上传文件名 `<clip_i>_<start_ms>_<end_ms>.mp4`、`job_dir` 保留规则。
- 下载：`404 / 503 / 500` 映射与响应持锁到发送结束（含断开、取消）。
- 导出根：`lab_export_temp_dir` 非空用它，否则 `{storage_base_dir}/.lab_exports`。

## 验证

全部命令先激活项目 `.venv`，未连接真实数据库、告警端点或 Label Studio。

| 验证 | 结果 |
|---|---|
| `python -m pytest tests/test_lab_clip_builder.py tests/test_lab_step_exporter.py tests/test_lab_service.py tests/test_lab_router_submit.py tests/test_export_response.py -q` | 82 passed |
| `python -m pytest tests/ -q` | **1397 passed，31.51s** |
| `git diff --check` | 通过 |

测试按新边界重排（净用例数不变）：`TestRouterConstructionStaysInSync` 改为 `TestServiceCallStaysInSync`（AST 断言 service 调 `build_clip` 的 kwarg 在签名里）；`TestLabHoldsNoMediaExecution` 原样保留；step 的任务目录 / 使用权用例从 `test_lab_step_exporter.py` 移到 `test_lab_service.py`。

## 残余风险

- 类名不再存在。仓库内已无引用（`git grep` 只剩历史 `docs/update` 快照）；若资产外有脚本 import `ClipBuilder` / `StepExporter`，会直接 `ImportError`。
- `build_clip` 的 `max_duration_ms` 无默认值：以后新增调用方必须显式给策略，这是有意约束，不是遗漏。
- 知识库正文未改（由人发起沉淀）；[SERVICE_LAB.md](../kb/SERVICE_LAB.md) 的分工描述与链接仍有效。
