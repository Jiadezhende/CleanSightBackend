# HLS 导出域（阶段 1）：整轨 / 区间导出与 VOD 格式入域

> **变更状态**：生效中（2026-12-09）
> **知识库**：已沉淀 → [DESIGN_HLS_TIMELINE](../kb/DESIGN_HLS_TIMELINE.md)、[DESIGN_SEGMENT_CONCAT](../kb/DESIGN_SEGMENT_CONCAT.md)、[SERVICE_LAB](../kb/SERVICE_LAB.md)（2026-12-12）

## 概述

在 `app/storage/hls` 新增 `export` / `export_in_range` 两个完整导出动作与 `VodEntry` / `render_vod` 格式能力，补齐六个领域异常；临时清单改为独立临时目录 + 素材绝对路径。**现有 Lab 与 traceback 生产调用一律未变**，是[提案](20261208_LAB_MEDIA_LAYER_PROPOSAL.md)三阶段交付的阶段 1。

## 变更背景

- **现状 / 痛点**：Lab 的区间裁剪与整轨导出各自维护源资源检查、临时清单、FFmpeg 执行与失败清理（[clip_builder.py](../../app/services/lab/clip_builder.py)、[step_exporter.py](../../app/services/lab/step_exporter.py)），两份实现互不共享；临时清单写在素材目录（`.clip_*.m3u8` / `.export_*.m3u8`），素材目录只读或并发导出时会互相干扰。VOD 清单格式在 `app/services/utils/vod_playlist.py`，HLS 域对它零认知，而导出和回放都要用。
- **触发来源**：[20261208_LAB_MEDIA_LAYER_PROPOSAL.md](20261208_LAB_MEDIA_LAYER_PROPOSAL.md)「分阶段交付」阶段 1。本次只补能力：新能力独立验证通过后，才允许迁移调用方。
- **承接**：上一批 [20261208_HLS_NAMING_SURFACE.md](20261208_HLS_NAMING_SURFACE.md) 收窄了命名与解析的对外面；[20261208_MEDIA_TOKEN_IDENTITY.md](20261208_MEDIA_TOKEN_IDENTITY.md) 把媒体 token 载荷换成领域身份。

## 方案详情

### 全景

```text
调用方（Lab / 未来的下载入口）
  ├─ export(run, track, *, output_path)                   整轨：清单快照 → -c copy → mp4
  └─ export_in_range(run, track, window, *, start, end)   区间：校验 → -ss/-to + libx264 → mp4
        │
        ▼ 域内（调用方不参与任何中间步骤）
  ① 源检查（无段 → 缺 init → 缺段，都在 ffmpeg 之前）
  ② 认领输出位置（已存在即拒绝，不覆盖也不删）
  ③ 独立临时目录里写 VOD 清单（条目 = 素材绝对路径 + 正斜杠）
  ④ 执行 ffmpeg（HLS demuxer，不用 -f concat）
  ⑤ 产物检查（在盘且非空）
  ⑥ 失败回收本次产物与临时目录；成功产物归调用方
```

| 部件 | 落在哪 | 详见 |
|---|---|---|
| VOD 清单文本（唯一实现） | `app/storage/hls/_vod.py` | §1 |
| 整轨 / 区间导出与领域异常 | `app/storage/hls/_export.py` | §2 |
| 断流判定（阈值 + 三道判定） | `app/storage/hls/_timeline.py` | §3 |
| facade 公开面与包说明 | `app/storage/hls/__init__.py`、`_m3u8.py` | §4 |
| 导入门禁与测试 | `tests/test_import_hygiene.py`、`tests/test_hls_export.py`、`tests/test_hls_vod.py`、`integration_tests/test_hls_export.py` | §5 |

### 决策

| 方案 | 代价 / 影响面 | 结论 |
|---|---|---|
| 临时清单留在素材目录（现状） | 素材目录只读即导出失败；同一素材并发导出争用同一个 `.clip_*` 目录；残留需要 TTL 清扫 | 否 |
| 临时清单放独立临时目录 + **条目写素材绝对路径**（采用） | 清单不再依赖"与段同目录"的相对 URI；但要保证 URI 形态 ffmpeg 能解析 | 采用。实测：绝对路径必须用**正斜杠**，Windows 反斜杠形态 HLS demuxer 首段即加载失败；`file:///E:/…` 在非 UTF-8 终端 locale 下同样失败 |
| 导出前不查段文件、交给 ffmpeg 报错（现状） | 一次失败只有一条晦涩的退出码；「缺段」无法与「执行失败」区分 | 否 |
| 先查源素材再启动 ffmpeg（采用） | 多一次 `is_file()`；换来可翻译的领域异常与"不启动执行"的确定性 | 采用 |
| 单目标已存在时覆盖（`-y` 原行为） | 会改掉调用方先前的产物 | 否。认领时拒绝，失败只回收本次新建的产物 |

### 1. `app/storage/hls/_vod.py` —— VOD 清单文本

从 `app/services/utils/vod_playlist.py` 平移 `VodEntry` / `render_vod`，**行为逐字节不变**（`TARGETDURATION` 取 `ceil` 下限 1、`map_uri` 必填、空条目 `ValueError`、`wall_ms` 写 `PROGRAM-DATE-TIME`）。差异只在职责说明：

- 域外消费者有两类，各自保持自己的 URI 语义：域内导出给**素材绝对路径**，回放给**签名 HTTP URL**。
- 本模块对 `MediaToken`、HTTP 与文件系统零认知——URI 由调用方定好了再交进来。

> 阶段 1 起域内已有这份实现，但 `app/services/utils/vod_playlist.py` **刻意不动**：Lab / traceback 仍从那里取格式，旧入口在阶段 3 才清理。

### 2. `app/storage/hls/_export.py` —— 导出动作

对外两个签名（与提案契约一致）：

```python
def export(run, track, *, output_path) -> int: ...

def export_in_range(run, track, window, *, start_media_ms, end_media_ms,
                    output_path) -> int: ...
```

领域异常（业务层按子类翻译，域里没有 HTTP 状态与 Lab 错误码）：

| 异常 | 触发 | 迁移前的 Lab 对应物 |
|---|---|---|
| `ExportNoSegments` | 清单无段（全是在途段同档） | `StepExportNoSegments` / 空窗口 → `range_out_of_bounds` |
| `ExportInitMissing` | 缺 `{track}_init.mp4` | `StepExportInitMissing` / `ClipBuildError` |
| `ExportSegmentMissing` | 清单有条目但段文件不在盘上 | 无（此前由 ffmpeg 失败兜底） |
| `ExportRangeError` | 区间非法；窗口不属于该轨 / 顺序错 / 媒体轴不连续 / 与当前清单落点不一致 / 起点不在窗口内 | `ClipBuildError("Invalid range")` |
| `ExportRangeGapError` | 窗口内相邻段墙钟空隙超阈值 | `ClipRangeGapError` |
| `ExportExecutionError` | 目标已存在、清单写失败、ffmpeg 非零退出 / 超时 / 缺二进制、产物缺失或为空 | `ClipBuildError` / `StepExportError` |

三条实现要点：

1. **检查顺序写死在 docstring 与代码里**：区间 → 无段 → 窗口 → 断流 → init → 缺段 → 目标 → 执行。前置检查失败不计一次 ffmpeg 调用，错误优先级与迁移前 Lab 逐条一致（断流先于缺 init）。
2. **区间用媒体毫秒**，与 `list_segments_in_range` 的墙钟秒参数明确区分（参数名带 `_media_ms`）。`-ss`/`-to` 在 `-i` 之后做输出侧 seek；`-to` 用**请求区间**，越过轨尾由素材自然截断。
3. **窗口一致性校验**：窗口必须是该轨当前媒体轴的连续切片（同轨、墙钟升序、`media_start == prev.media_end`、落点与当前清单一致），起点落在窗口内。这是"墙钟元数据与导出素材是同一批段"的唯一保证。

> `subprocess.run` 显式传 `encoding="utf-8", errors="replace"`。原实现按平台 locale 解码 ffmpeg 的 stderr，遇到非本地编码字节会抛 `UnicodeDecodeError`，把一次可翻译的失败变成未预期异常（实施时在实验脚本上真实复现）。

### 3. `app/storage/hls/_timeline.py` —— 断流判定入域

新增 `GAP_THRESHOLD_MS = 500` 与 `gaps` / `first_gap` / `total_gap_ms`（内容与 `app/services/utils/media_timeline.py` 同源）。理由：区间导出必须拒绝跨真实断流，而 HLS 不能反向依赖 services 层；断流判定的输入本来就只有媒体轴。

> 阶段 1 生产路径仍走 `app/services/utils/media_timeline.py`（本批不动），故两个模块暂时各有一份同值实现——这是**已知的临时重复**，在阶段 2 / 3 收口，见「遗留风险」。

### 4. `app/storage/hls/__init__.py` —— facade 与包说明

`__all__` 从 22 项增至 37 项：加 `export` / `export_in_range`、六个 `Export*` 异常、`VodEntry` / `render_vod`、`GAP_THRESHOLD_MS` / `gaps` / `first_gap` / `total_gap_ms`。包说明同步改写"VOD 不在本域"的旧结论，`_m3u8.py` 的格式模块说明同步指向 `_vod.py`。

### 5. 门禁与测试

- `tests/test_import_hygiene.py` 登记 `app.storage.hls._export`（stdlib + `.types`）与 `_vod`（stdlib only）；`app.settings` 只在 `_ffmpeg_bin()` 函数体内读，facade 导入不实例化配置。
- `tests/test_hls_export.py`（42 例）：源检查、清单形态、命令形态、窗口校验、所有权与六类失败收尾。
- `tests/test_hls_vod.py`（8 例）：格式与硬约束。
- `integration_tests/test_hls_export.py`（13 项）：真实 ffmpeg + 真实落盘素材，验时长与画面。

### 6. 保留项（本批不改动）

- `app/services/lab/clip_builder.py`、`step_exporter.py`、`service.py`、`app/routers/traceback.py`：全部生产调用照旧。
- `app/services/utils/vod_playlist.py`、`app/services/utils/media_timeline.py`：旧实现与旧入口原样保留。
- `hls.segment_name` / `init_name` 仍在公开面：Lab 还要用它们装配清单，阶段 3 才收回包内。

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| 完整导出实现 | Lab 两处各自实现（资源检查 + 清单 + ffmpeg + 清理） | HLS 一处提供 `export` / `export_in_range`，调用方不参与中间步骤 |
| 临时清单位置 | 素材目录 `hls/` 内，需 TTL 清扫 | 独立临时目录，操作结束即回收 |
| 清单 URI | 裸文件名（依赖与段同目录） | 素材绝对路径（正斜杠），素材目录只读也能导出 |
| 缺段 / 缺 init / 目标冲突 | 由 ffmpeg 失败或调用方检查兜底 | 领域异常，执行前判定 |
| VOD 格式实现 | `services/utils` 一份，域内无法复用 | HLS 域内一份，导出与回放共用（旧副本阶段 3 删除） |
| 生产调用路径 | — | **未变**（本批不动 Lab / traceback） |

**自测结果**

| 项 | 结果 |
|---|---|
| `python -m pytest tests/test_hls_export.py tests/test_hls_vod.py -q` | 50 passed |
| `python -m pytest tests/test_storage_hls.py tests/test_utils_vod_playlist.py tests/test_lab_clip_builder.py tests/test_lab_step_exporter.py tests/test_traceback_router.py -q` | 245 passed（旧路径未受影响） |
| `python -m pytest tests/test_import_hygiene.py -q` | 110 passed |
| `python -m pytest tests/ -q` | **1371 passed**，0 failed |
| `python integration_tests/test_hls_export.py` | **13/13 passed** |
| 实测命令 / 数据 | 3 段 × 2.0s（fps=15，320×240 纯色帧）；整轨 6.00s 与 Σ EXTINF 一致；区间 `[2500, 4500)` 出片 1.93s、首尾帧颜色分别命中第 2 / 3 段；`[5000, 8000)` 越过轨尾截到 1.00s；导出后 `hls/` 无新增文件 |
| 平台 | Windows 11 + 仓内 `.ffmpeg/bin/ffmpeg` 7.1.4；Linux 未在本批执行 |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 断流阈值与判定暂时两份（`hls/_timeline` 与 `services/utils/media_timeline`） | 改阈值时可能只改一处，导出与回放时间轴的 `range_gap` 判据漂移 | 阶段 2 迁移 traceback 调用后收口，阶段 3 删除旧模块 |
| VOD 渲染暂时两份 | 同上：两处格式各自演化 | 阶段 3 迁移 traceback 后删除 `vod_playlist.py` |
| 临时目录残留在进程强制终止时不会回收 | 系统临时区多出 `cleansight-hls-export-*` | 正常作用域清理已覆盖；长期回收另评估（提案已列） |
| 未验证环境 | Windows UNC 路径、非 BMP 字符、网络路径未实测；Linux 本批未执行 | 阶段 3 终验补 Linux 与特殊字符用例，未验证项在交付说明中标注 |
| 空壳 / 静默截短检测 | 本批只做"存在且非空"的产物检查 | 独立增强，见 [DESIGN_SEGMENT_CONCAT.md](../kb/DESIGN_SEGMENT_CONCAT.md) |
