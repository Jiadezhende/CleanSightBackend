# 视频领域模型：轨道快照、严格清单与时间轴

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [DESIGN_HLS_TIMELINE](../kb/DESIGN_HLS_TIMELINE.md)、[SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)（2026-12-12）

## 概述

按 [视频领域模型提案](20261211_VIDEO_DOMAIN_MODEL_PROPOSAL.md) 落地第一批：新增 `SegmentMeta` / `TrackMeta` / `MediaRange` / `MediaTimeline`，读侧统一为「一次严格读清单 → 轨道快照」，删除 `SegmentRef` / `Segment` / `HlsSpan` 三套旧容器，应用层不再使用 `query_span` / `query_has_segments` / `query_timeline`。

同时删除 `/traceback/task/{task_id}/timeline` 响应中的逐缺口 `gaps` 数组：控制台和线上业务均不依赖该字段，按评审确认收口到 `gap_total_ms` / `has_gap`。

## 变更背景

- `SegmentRef` 只是 `(track, ts_ms)` 的捆绑，供 `_layout` 生成/解析文件名；没有独立持久化、生命周期或跨模块流转。保留它会形成第二套段身份，与 `SegmentMeta + 外层 track 上下文` 冲突。
- 清单读取原先容错跳过坏行/异轨条目，损坏清单会伪装成空轨或按 0 累计 `tfdt`；提案要求空清单与损坏清单分开。
- 回放时间轴、任务摘要、Lab 存储模式各自读清单，`HlsSpan` 成为应用层未组装的跨轨汇总。

## 主要改动

| 部件 | 改动 |
|---|---|
| `app/storage/hls/types.py` | 新增 `Track`、`SegmentMeta`、`TrackMeta`、`MediaRange`、`UriEncoder`；删除 `SegmentRef`、`Segment`、`HlsSpan` |
| `app/storage/hls/_layout.py` | 段身份改为 `track + start_ms`：`segment_name` / `segment_path` / `sidecar_path` / `stage_dir` 改签名；`parse_segment_start(name, track)` 只返回 `int | None`；`ts_to_ms` 委托 `app.types.media.wall_ms` |
| `app/types/media.py` | 新增唯一的采集墙钟秒 → epoch 毫秒向下取整实现；recording 的队列标签改用它 |
| `app/storage/hls/_m3u8.py` | 读侧严格化：坏 EXTINF、悬空条目、无前置 EXTINF 的 URI → `PlaylistCorrupt`；`total_duration` 改为严格求和 |
| `app/storage/hls/_read.py` | 新增内部 `_SegmentRow` / `_TrackSnapshot` / `_read_snapshot` / `_select_rows`、公开 `query_track`；空清单返回空轨，损坏抛 `PlaylistCorrupt`；保留播放顺序，不重排 |
| `app/storage/hls/_timeline.py` | 新增 `MediaTimeline` / `build_timeline` / `EmptyTimelineError`；`PlacedSegment`、断流迭代内部化；空轨换算明确失败 |
| `app/storage/hls/_write.py` | `insert_segment` 返回 `SegmentMeta`；重复段抛 `SegmentExists`，不再覆盖；清单损坏时不发布 |
| `app/storage/hls/_decode.py` | 内部签名从 `SegmentRef` 改为 `track + start_ms`；`iter_frames` 从快照行做段级选择 |
| `app/routers/utils/runs.py` | 新增 `WallSpan` / `wall_span` / `query_wall_span`；`resolve_timeline` 改为 `query_track + build_timeline` |
| `app/routers/traceback.py` | timeline 用双轨 `TrackMeta` + 应用层 `WallSpan`；删除 `gaps` 响应字段；空轨事件偏移给 0 |
| `app/routers/task.py` / `app/routers/lab.py` / `app/storage/runs.py` | 改用 `query_track` / `query_wall_span`；可见性看 `TrackMeta.segments` |
| `app/static/console/pages/run.js`、`api/adapters.js` | 控制台不再消费逐缺口：断流总数读取 `gap_total_ms`，逐缺口标记/拆分自然消失 |

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| 段身份 | `SegmentRef(track, ts_ms)` | 外部 `run + track + start_ms`；域内直接收 `track + start_ms` |
| 清单读取 | 容错跳过坏行 / 异轨条目；损坏可能伪装成空 | 文件不存在 → 空轨；损坏 / 异轨 / 重复 → `PlaylistCorrupt` |
| 时间轴 | `query_timeline` 读盘并看 `PlacedSegment` | `query_track` 快照 + `build_timeline` 纯计算；空轨换算抛错 |
| 跨轨汇总 | `HlsSpan` / `query_span` | 应用层 `WallSpan` |
| 逐缺口 | `/timeline.gaps` | 删除；只保留 `gap_total_ms` / `has_gap` |
| 重复写入 | 覆盖同名段文件 | `SegmentExists`，不覆盖 |

## 验证

| 命令 | 结果 |
|---|---|
| `python -m pytest tests/ -q` | **1354 passed** |
| `python integration_tests/test_hls_export.py`（`PYTHONIOENCODING=utf-8`） | **15/15 passed** |
| `python integration_tests/test_hls_frame_roundtrip.py`（含 DB 占位 env） | **9/9 passed** |

新增/更新的覆盖：空清单 / 仅头 / 坏 EXTINF / 悬空条目 / 异轨条目 / 重复 `start_ms` / 非升序保留顺序；`query_track` 汇总与段列表一致；空轨换算抛错；重复写入拒绝；清单损坏不发布；`segment_name` ↔ `parse_segment_start` 往返；`/timeline` 无 `gaps`。

## 残余风险 / 后续

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 严格清单改变旧容错行为 | 手写/异轨条目、坏 EXTINF 以前被跳过，现在报错 | 属提案目标；若要兼容外部手写清单，需另行设计白名单，不在本批扩展 |
| 非升序清单只 warning 不报错 | 保留播放顺序，但墙钟→媒体换算在异常清单上可能非单值 | 写入串行不变式负责；若出现真实异常清单，再评估是否升级为 `PlaylistCorrupt` |
| `/timeline.gaps` 删除 | 任何仍读取该字段的外部消费者会缺失该键 | 按评审确认线上业务不消费；如需兼容，应加版本化字段而非恢复逐缺口 |
| `query_track` 每次全量解析清单 | 段数量大或高频调用时开销线性增长 | 当前量级可接受；后续出现明确批量需求再加批量入口 |
| 知识库仍写 `list_segments` / `query_span` / `query_has_segments` / 逐缺口 | 入口名已过时 | 由人发起沉淀时更新 `DESIGN_HLS_TIMELINE.md`、`SERVICE_TRACEBACK_MEDIA.md`、`DESIGN_STORAGE_LAYER.md` |
