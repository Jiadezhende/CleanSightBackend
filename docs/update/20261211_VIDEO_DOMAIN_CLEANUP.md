# 视频领域模型：公开面清理与文档收口

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [ARCHITECTURE_PACKAGE_LAYERS](../kb/ARCHITECTURE_PACKAGE_LAYERS.md)、[DESIGN_STORAGE_LAYER](../kb/DESIGN_STORAGE_LAYER.md)、[ARCHITECTURE_API_SURFACE](../kb/ARCHITECTURE_API_SURFACE.md)（2026-12-12）

## 概述

按 [视频领域模型提案](20261211_VIDEO_DOMAIN_MODEL_PROPOSAL.md) 完成最后一批：`app.storage.hls` facade 收缩到目标公开面；`segment_path` / `sidecar_path` / `playlist_path` / `ts_to_ms` 不再出包；API 文档、提案状态与批次记录同步。

## 公开面

保留：

```text
Track / SegmentMeta / TrackMeta / MediaRange / UriEncoder
MediaTimeline / build_timeline / query_track
build_playlist / query_segment / query_init
insert_segment / iter_frames
export_track / export_clip / ExportResult / ClipExportResult
ExportError 族 / InitMissing / NoSegments / SegmentMissing /
PlaylistCorrupt / SegmentExists / EmptyTimelineError / SidecarMissing
TRACKS
```

移除：`SegmentRef`、`Segment`、`HlsSpan`、`PlacedSegment`、`list_segments`、`list_segments_in_range`、`query_timeline`、`query_span`、`query_has_segments`、`GAP_THRESHOLD_MS`、`gaps`、`first_gap`、`total_gap_ms`、`VodEntry`、`render_vod`、`segment_path`、`sidecar_path`、`playlist_path`、`ts_to_ms`、`read_segment`。

## 主要改动

| 部件 | 改动 |
|---|---|
| `app/storage/hls/types.py` | 只保留对外模型与导出结果；`SegmentRef` / `Segment` / `HlsSpan` 已删除 |
| `app/storage/hls/__init__.py` | facade 成员与 docstring 收缩；路径 / 时间戳转换不再导出 |
| `app/types/media.py` | 新增共享 `wall_ms`；`_layout.ts_to_ms` 委托，recording 队列标签使用 |
| `app/types/__init__.py` | 补充 `media` concern |
| `app/storage/__init__.py` / `tasks.py` / `runs.py` | 示例与说明改为 `query_track` / `query_segment` |
| `docs/api/traceback.md` | 删除 `gaps` 示例/字段/坐标说明；补 playlist 损坏 500；保留 `gap_total_ms` / `has_gap` |
| `docs/api/media.md` | 404 说明包含「未登记 / 文件缺失」 |
| `docs/update/20261211_VIDEO_DOMAIN_MODEL_PROPOSAL.md` | 状态改为「已实施（分 5 批）」并列批次记录 |
| 测试 / 集成脚本 | 定位调用改用包内 `_layout`；`ts_to_ms` 改用 `_layout.ts_to_ms` 或 `app.types.media.wall_ms` |

## 验证

| 命令 | 结果 |
|---|---|
| `python -m pytest tests/ -q` | **1354 passed** |
| `python integration_tests/test_hls_export.py`（`PYTHONIOENCODING=utf-8`） | **15/15 passed** |
| `python integration_tests/test_hls_frame_roundtrip.py`（含 DB 占位 env） | **9/9 passed** |

`tests/test_storage_hls.py::TestFacadeSurface` 断言目标成员存在、旧成员既不在 `__all__` 也不在模块上。

## 残余风险 / 后续

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 知识库仍引用旧入口 / 旧行为 | 入口名、缺 sidecar 行为、逐缺口字段已过时 | 由人发起沉淀时更新 `DESIGN_HLS_TIMELINE.md`、`SERVICE_TRACEBACK_MEDIA.md`、`ARCHITECTURE_API_SURFACE.md`、`DESIGN_STORAGE_LAYER.md` |
| `/timeline.gaps` 已删除 | 任何未识别的外部消费者会缺失该键 | 按评审确认线上业务不消费；如需兼容，应加版本化字段 |
| 段数量增长后 `query_track` 全量解析 | 高频 / 大轨查询开销线性增长 | 出现明确性能需求时增加批量入口或缓存，不恢复第二份真源 |
| 导出逐缺口仍用内部判据 | 外部只能看到累计断流 | 符合提案；若需要逐缺口 JSON，应作为应用层独立投影，而不是回到轨道快照 |
