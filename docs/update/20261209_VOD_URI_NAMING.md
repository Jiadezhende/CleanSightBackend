# 清单 URI 命名对齐：`map_uri` → `init_uri`、`_uri` → `_to_abs_posix_uri`

> **变更状态**：生效中（2026-12-09）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)、[DESIGN_SEGMENT_CONCAT](../kb/DESIGN_SEGMENT_CONCAT.md)（2026-12-12）

## 概述

`hls.render_vod` 的必填关键字参数 `map_uri` 改名为 `init_uri`；导出侧私有辅助 `_export._uri` 改名为 `_to_abs_posix_uri`。两个生产调用点与 `tests/test_hls_vod.py` 同步。清单文本逐字节不变，只改名。

## 变更背景

- **现状 / 痛点**：两处命名都没传达自己的契约。`map_uri` 沿用了 RFC 标签 `EXT-X-MAP` 里的 `map`，而本域对该资源一律叫 init（`query_init`、`init_path`、`InitMissing`、`_m3u8.header(init_name)`），离开标签语境就得回查 RFC 才知道它指 init 段；`_export._uri` 是文件里唯一一个名词式、不说明动作的私有函数（同文件其余是 `_write_manifest` / `_run_remux` / `_require_range`），且 `Path.as_uri()` 返回 `file:///` 形态，`_uri` 容易被读成标准库那个语义——但它实际做的是“绝对化 + 转正斜杠”两步。
- **触发来源**：与调用点讨论 `render_vod` 签名及导出侧 URI 构造时的命名反馈。
- **承接**：本次建立在 [清单骨架收口到 `hls.render_vod`](20261209_HLS_EXPORT_PHASE2.md) 之上；签名形状（必填、keyword-only）与渲染输出都不动，只改名。

## 方案详情

| 方案 | 代价 / 影响面 | 结论 |
|---|---|---|
| 保持 `map_uri` / `_uri` | 形参与实参词汇不一致；函数名不说明动作，还要和 `Path.as_uri()` 区分 | 否 |
| **`init_uri` + `_to_abs_posix_uri`（采用）** | 3 个调用点 + 1 个测试文件同步；历史记录里的旧名不回改 | 采用 |
| 让 `_to_abs_posix_uri` 改收 `str` 或返回 `Path` | 调用方本来就持有 `Path`，返回 `str` 正是清单要的形态 | 否 |

两点约定写进了 docstring，改名后不靠名字承载全部语义：

- `render_vod`：`init_uri` 就是 `EXT-X-MAP:URI` 的取值。
- `_to_abs_posix_uri`：绝对化与正斜杠两步都不能省——HLS demuxer 按清单自身目录解析相对 URI，且 ffmpeg 读不到 Windows 反斜杠形态。

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| `render_vod` 形参名 | `map_uri` | `init_uri` |
| 导出侧 URI 辅助 | `_uri(path)` | `_to_abs_posix_uri(path)` |
| 漏传 init URI 的异常 | `TypeError` | 不变 |
| 清单文本 | — | 逐字节不变（`test_absolute_path_form` 全文用例守着） |

**自测结果**

| 项 | 结果 |
|---|---|
| `python -m pytest tests/test_hls_vod.py tests/test_hls_export.py tests/test_traceback_router.py tests/test_lab_clip_builder.py -q` | 114 passed |
| 全量 `pytest tests/` | 1397 passed |
| `grep -rn 'map_uri\|_uri(' app/ tests/` | 无残留 |
| 平台 | Windows 11 + 仓内 `.venv`（Python 3.11.9） |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| [20260912_HLS_READ_CAPABILITY](20260912_HLS_READ_CAPABILITY.md)、[20261209_HLS_EXPORT_PHASE1](20261209_HLS_EXPORT_PHASE1.md) 等历史记录仍写 `map_uri` | 只是历史记录里的旧签名，`docs/update` 历史不回改 | 无；读签名以代码为准 |
