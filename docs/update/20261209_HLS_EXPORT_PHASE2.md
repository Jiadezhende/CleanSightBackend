# HLS 导出域（阶段 2）：Lab 两条导出路径与 traceback 改接 HLS

> **变更状态**：生效中（2026-12-09）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)、[SERVICE_LAB](../kb/SERVICE_LAB.md)（2026-12-12）

## 概述

Lab 的区间裁剪与整轨导出不再持有媒体执行：`ClipBuilder` 只选窗口 / 算墙钟 / 定输出位置后调 `hls.export_in_range`，`StepExporter` 只定输出位置 / 收孤儿后调 `hls.export`；traceback 改用 `hls.render_vod` 与 `hls.gaps`。状态码、`error_code` 与响应形状不变，旧模块保留未删。

## 变更背景

- **现状 / 痛点**（阶段 1 已补能力，但生产路径还没改接）：
  - `ClipBuilder._run_ffmpeg` 与 `StepExporter.export` 各写一份"临时清单 → ffmpeg → 产物检查 → 失败清理"，两处都要记住 `-ss` 在 `-i` 之后、不能 `-f concat`、清单必须落素材目录；
  - Lab 构造 `ClipBuilder` / `StepExporter` 时要传 `ffmpeg_bin` 与 `preset`——媒体执行配置散在业务层；
  - `traceback` 从 `app/services/utils/vod_playlist.py` 取 VOD 格式、从 `media_timeline.py` 取断流判据，与区间导出的跨断流拒绝是两份同值实现。
- **触发来源**：[提案](20261208_LAB_MEDIA_LAYER_PROPOSAL.md)「分阶段交付」阶段 2。阶段 1（[20261209_HLS_EXPORT_PHASE1.md](20261209_HLS_EXPORT_PHASE1.md)）的新能力已独立验收通过，本批才允许切换生产路径。
- **承接**：阶段 1 的 `export` / `export_in_range` / `render_vod` / `gaps`；本批不删除旧实现（阶段 3 收口）。

## 方案详情

### 全景

```text
POST /lab/submit
  routers/lab.py → service.submit_clips（LS 配置 / 校验 / 段存在性 / 作业生命周期）
                 → ClipBuilder.build_one      选窗口 + 墙钟元数据 + 输出位置 + 异常翻译
                 → hls.export_in_range        临时清单 / ffmpeg / 产物检查 / 失败回收
                 → LabelStudioClient.import_clip

GET /lab/download
  routers/lab.py → service.export_step → StepExporter.export   输出位置 + 孤儿回收 + 异常翻译
                                       → hls.export            整轨 -c copy
                                       → FileResponse + BackgroundTask 删产物

GET /traceback/task/{id}/playlist.m3u8
  routers/traceback.py（token 化 URI） → hls.render_vod
GET /traceback/task/{id}/timeline
  routers/traceback.py → hls.gaps / hls.total_gap_ms
```

| 改动点 | 落在哪 | 详见 |
|---|---|---|
| 区间裁剪改接 HLS、异常翻译 | `app/services/lab/clip_builder.py` | §1 |
| 整轨导出改接 HLS、异常翻译 | `app/services/lab/step_exporter.py` | §2 |
| 构造参数去掉执行配置 | `app/services/lab/service.py` | §3 |
| 回放格式与断流判据改指 HLS | `app/routers/traceback.py` | §4 |
| 测试重写 + 结构门禁 | `tests/test_lab_*.py` | §5 |
| API 文档错误文案 | `docs/api/lab.md` | §6 |

### 决策

| 方案 | 代价 / 影响面 | 结论 |
|---|---|---|
| Lab 直接抛 HLS 领域异常，路由按它翻译 | 路由层要认识 storage 的异常族；`routers/lab.py` 的 404/503/500 三档得重写 | 否 |
| **Lab 保留自己的异常族，向 HLS 边界的每个子类做一次翻译**（采用） | 多一层 `except`；但业务码到异常的映射集中在一处，路由与 API 契约零改动 | 采用 |
| `ExportNoSegments` → 送标 `ffmpeg_failed` | 语义变成"可重试的后端错误"，与"所选区间没有可用段"对不上 | 否 |
| `ExportNoSegments` → 送标 `range_out_of_bounds`（采用） | 与空窗口同义（区间与任何已登记段都不相交）；下载仍走 404 | 采用 |
| `ClipBuilder` / `StepExporter` 保留 `ffmpeg_bin` / `preset` 参数 | 业务层继续持有执行配置，提案明确要收归域内 | 否。构造参数只留 `temp_root` / `max_duration_ms`（Lab 自有策略） |
| 一并删掉 `app/services/utils/vod_playlist.py` / `media_timeline.py` | 阶段 2 只要求迁移，删除属阶段 3 的"清理收口"；提前删会让回归与回滚失去对照 | 否。旧模块原样保留、已无生产调用 |

### 1. `app/services/lab/clip_builder.py`

保留：`ClipSpec` / `ClipResult` / 三档业务异常 / `new_job_dir` / `build_all` / `cleanup` / 时长上限。
删掉：`_run_ffmpeg`、`subprocess` 与旧工具模块依赖、`ffmpeg_bin` / `preset` 构造参数。
新增：`_export()` 只做一件事——调 HLS 并把领域异常翻成业务异常。

```python
    try:
        return hls.export_in_range(
            spec.run, RAW_TRACK, window,
            start_media_ms=spec.start_media_ms, end_media_ms=spec.end_media_ms,
            output_path=output_path,
        )
    except hls.ExportRangeGapError as e:
        raise ClipRangeGapError(str(e)) from e
    except hls.ExportNoSegments as e:
        raise ClipRangeOutOfBoundsError(str(e)) from e
    except hls.ExportError as e:
        raise ClipBuildError(str(e)) from e
```

映射后的对外行为（`error_code` 由 `services.lab.service` 决定）：

| HLS 异常 | Lab 异常 | 对外 `error_code` |
|---|---|---|
| `ExportRangeGapError` | `ClipRangeGapError` | `range_gap` |
| `ExportNoSegments` | `ClipRangeOutOfBoundsError` | `range_out_of_bounds` |
| 其余 `ExportError`（区间非法 / 缺 init / 缺段 / 执行失败 / 目标冲突） | `ClipBuildError` | `ffmpeg_failed` |

窗口仍在 Lab 选（`hls.query_timeline(...).select(...)`）：空窗口就是 `range_out_of_bounds`，这是业务判断；非空窗口原样交给 HLS，域内再校验它仍是该轨清单的连续切片。

### 2. `app/services/lab/step_exporter.py`

保留：`StepExportError` / `StepExportNoSegments` / `StepExportInitMissing`（`routers/lab.py` 按它们映射 404 / 503 / 500）、输出位置与 `_ORPHAN_TTL_SECONDS` 孤儿回收。
删掉：`_run_ffmpeg`、`_TIMEOUT_*`、`ffmpeg_bin` 构造参数、所有源资源检查（改由 HLS 导出内部完成）。
新增：`hls.export` 调用与异常翻译（`ExportNoSegments` → 404 档，`ExportInitMissing` → 503 档，其余 → 500 档）。

### 3. `app/services/lab/service.py`

- 删 `_EXPORT_FFMPEG_PRESET`；`ClipBuilder(temp_root=..., max_duration_ms=...)`、`StepExporter(temp_root=...)` 不再接收 `ffmpeg_bin` / `preset`。
- 上限常量 `_EXPORT_MAX_CLIP_MS` / `_EXPORT_MAX_TOTAL_MS` / `_EXPORT_MAX_CLIPS_PER_SUBMIT` 留在 Lab：那是业务策略，不是媒体执行配置。

### 4. `app/routers/traceback.py`

- `from app.services.utils.vod_playlist import VodEntry, render_vod` → `hls.VodEntry` / `hls.render_vod`。
- `from app.services.utils.media_timeline import gaps, total_gap_ms` → `hls.gaps` / `hls.total_gap_ms`。
- 签名 URL 构造、`GET/HEAD`、`PROGRAM-DATE-TIME`、响应形状全部不动；HLS 只收已定好的 URI 字符串。

### 5. 测试

- `tests/test_lab_clip_builder.py` 重写（19 例）：装配与三档业务拒绝、交给 HLS 的窗口/区间/输出位置、六类领域异常映射；命令形态与清单形态的断言移到 `tests/test_hls_export.py`（阶段 1）。
- `tests/test_lab_step_exporter.py` 重写（14 例）：输出位置与 nonce、交接入参、异常映射、孤儿回收。
- 新增结构门禁 `TestLabHoldsNoMediaExecution`：用 AST 断言 `clip_builder.py` / `step_exporter.py` 不再 import `subprocess` / `tempfile` / 旧工具模块，也不调用 `hls.segment_name|init_name|segment_path|init_path|list_segments|query_has_*|render_vod|VodEntry`。这是阶段 3 验收里"Lab 无源资源命名、定位、存在性检查、临时清单或 FFmpeg 执行"的可执行版本。
- `tests/test_lab_service.py` 两处构造断言随签名更新；`tests/test_traceback_router.py` 未改（行为契约未变）。

### 6. `docs/api/lab.md`

`/submit` 的 `ffmpeg_failed` 触发条件补上"缺 init / 缺段 / 产出为空 / 目标冲突"；`/download` 的 500 补上"缺段 / 目标冲突"。状态码、`error_code` 字面量与响应形状未变。

### 7. 保留项（本批不改动）

- `app/services/utils/vod_playlist.py`、`app/services/utils/media_timeline.py` 原样保留（已无生产调用，阶段 3 删除）。
- `app/routers/lab.py` **未改**：`hls.query_has_segments` 的 404 前置检查留在协议层（在昂贵的 ffmpeg 之前回答"这个 step 有没有可送标的段"），不属于 Lab 媒体执行职责。
- `ClipBuilder` / `StepExporter` 类名与模块路径不变，`routers/lab.py` 的 import 无需改。

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| Lab 里的媒体执行 | 两处各自实现（清单 + ffmpeg + 清理 + 超时） | 零处；`hls/` 内一处 |
| 临时清单位置 | 素材目录 `hls/` 内（`.clip_*` / `.export_*`） | 系统临时目录，操作结束即回收 |
| Lab 构造参数 | `ffmpeg_bin` + `preset` + `temp_root`（+ 上限） | `temp_root`（+ 上限） |
| VOD 格式来源 | `services/utils/vod_playlist` | `hls.render_vod`（旧模块暂留） |
| 断流判据来源 | `services/utils/media_timeline` | `hls.gaps`（旧模块暂留） |
| 对外契约 | — | **不变**：状态码、`error_code`、响应形状、playlist 文本 |

**自测结果**

| 项 | 结果 |
|---|---|
| `python -m pytest tests/test_lab_clip_builder.py tests/test_lab_step_exporter.py tests/test_lab_service.py tests/test_lab_router_submit.py tests/test_traceback_router.py -q` | 120 passed |
| `python -m pytest tests/test_import_hygiene.py -q` | 110 passed（`app.services.lab.service` 导入预算不变） |
| `python -m pytest tests/ -q` | **1378 passed**，0 failed |
| `python integration_tests/test_hls_export.py` | 13/13 passed（真实 ffmpeg 出片） |
| 迁移前后错误映射 | 单测逐条钉住六类领域异常 → 三个 `error_code` 档 |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 旧模块仍存在（`vod_playlist.py` / `media_timeline.py`） | 已无生产调用，但两份同值实现仍在仓库里，读者可能误用 | 阶段 3 删除并精简导入门禁 |
| `hls.segment_name` / `init_name` 仍在公开面 | 命名规则还没完全收回域内（Lab 已不用，测试与工厂仍在用） | 阶段 3 移出 facade `__all__`，测试改走包内函数 |
| `routers/lab.py` 仍调 `hls.query_has_segments` | 属协议层前置检查，不是媒体执行；但"Lab"一词的边界需要读者按层理解 | 阶段 3 在包说明里写明该检查的归属 |
| 缺 init 的错误文案统一为 HLS 版本 | 送标单段的 `error` 文案从"missing in step dir"变成"not found for task … step …" | 已同步 `docs/api/lab.md`；提示语义不变（首段仍在 transcode） |
| 同一 `job_dir` 内重复 build 同一 spec | 迁移前由 ffmpeg `-y` 静默覆盖，现在按"拒绝覆盖已有目标"抛 `ffmpeg_failed` | 生产不可达：`validate_clips` 拒绝重叠/重复区间，每个 spec 只 build 一次；该语义是提案的所有权契约，保留 |
| 未验证环境 | Windows UNC / 非 BMP 字符 / Linux 本批未执行 | 阶段 3 终验补齐 |
