# 录像时间范围统一以 raw 为基准

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)、[BUSINESS_TRACEBACK_AND_LAB](../kb/BUSINESS_TRACEBACK_AND_LAB.md)、[ARCHITECTURE_API_SURFACE](../kb/ARCHITECTURE_API_SURFACE.md)（2026-12-12）

## 概述

历史任务摘要和回放 timeline 的录像时间范围只取 raw。可用轨道仍如实列出，播放坐标与断流统计仍按请求轨道计算。删除 `WallSpan`、`wall_span`、`query_wall_span`，直接使用现有 `TrackMeta`。

## 变更背景

此前 raw 与 processed 的墙钟范围取并集，processed 的切段差异会扩张任务展示范围。业务审查确定 raw 是录像范围的基准，processed 继续作为独立可播轨道，不参与范围汇总。

## 方案详情

```text
解析 run → raw TrackMeta → 录像范围 / 历史收录条件
         → 所选轨 TrackMeta → 媒体时长 / 告警偏移 / 断流统计
```

| 部件 | 实现与结果 |
| --- | --- |
| 历史任务 | `app/routers/task.py`：最新可见 run 有 raw 段才列入 steps；start_ms、last_segment_ms 及任务 latest_ms 取 raw；tracks 独立列出有段的轨道 |
| 时间轴 | `app/routers/traceback.py`：start_ms、end_ms、duration_ms 取 raw；请求 raw 时复用同一快照，请求 processed 时读取该轨形成媒体轴 |
| 运行工具 | `app/routers/utils/runs.py`：删除双轨范围模型及聚合函数，保留 run 解析与单轨媒体轴入口 |
| 契约 | `docs/api/task.md`、`docs/api/traceback.md`：同步字段含义、缺轨行为及播放坐标说明 |

缺 raw 时不回退到 processed：历史列表不收录该 step；若最新可见 run 只有 processed，也不选择更早的 raw run。timeline 的三个 raw 范围字段为 0，但 processed 的媒体时长、告警偏移和断流仍可正常返回。仅有 raw 而请求 processed 时，raw 范围保留，媒体时长为 0。

run 可见性及选择规则不变。告警继续按 run 存续期筛选，不按 raw 录像范围过滤；超出所选轨范围的媒体落点仍按原规则贴边。单轨 playlist、导出、编码与存储格式不变。

## 变更效果与验证

| 验证 | 结果 |
| --- | --- |
| `.venv`：`python -m pytest tests/test_router_utils_runs.py tests/test_task_live_history_api.py tests/test_traceback_router.py -q --tb=short` | 74 passed |
| `.venv`：`python -m pytest tests/ -q --tb=short` | 1363 passed |

回归覆盖 processed 向两侧延伸、raw 索引逆序、仅 processed 的任务/步骤不收录、最新 processed run 不回退到旧 raw、缺任一轨的 timeline 响应，以及 raw 范围之外的 processed 告警偏移和断流统计。测试使用临时存储和 DB 替身，无真实写库或告警。

## 遗留风险 / 后续任务

接口字段名不变，时间范围含义由双轨并集改为 raw。只有 processed 的旧录像不再出现在历史任务清单中，但仍可通过指定身份请求其 playlist。调用方应使用所选轨的 media_duration_ms 驱动进度条。KB 现状说明留待人工发起沉淀。
