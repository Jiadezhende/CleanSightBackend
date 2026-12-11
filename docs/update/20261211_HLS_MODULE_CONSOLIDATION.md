# HLS 模块与函数归属整理

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [DESIGN_HLS_TIMELINE](../kb/DESIGN_HLS_TIMELINE.md)、[DESIGN_STORAGE_LAYER](../kb/DESIGN_STORAGE_LAYER.md)、[ARCHITECTURE_PACKAGE_LAYERS](../kb/ARCHITECTURE_PACKAGE_LAYERS.md)（2026-12-12）

## 改动

- 删除 `_encode.py`，将 `Timing`、`timing` 与帧率边界常量并入 `_fmp4.py`，编码参数、编码执行与 tfdt 修补集中维护。Frame 类型仅在类型检查时导入，保留模块级 stdlib 预算。
- `_read.select_segments` 移为 `_decode._select_segments`，作为解帧流程的墙钟闭区间粗选；保留单调输入前提及帧级精确过滤，不与媒体半开区间选段混用。
- 删除 `_layout.ts_to_ms` 转发；段键转换最终收回 `_write._segment_start_ms`，不再放在共享类型层。
- `TRACKS` 移至 `types.py` 的 `Track` 附近，facade 导出不变。
- `_timeline._gaps` 统一基于 `SegmentMeta` 的缺口计算和阈值判断，`gap_total_ms` 与 `first_gap` 共用；后者继续返回原窗口中的 `PlacedSegment`。
- 更新测试、集成脚本和导入预算，修正 KB 中已删除编码文件的链接，移除测试替身中无调用的旧时间转换方法。

HLS Python 文件从 13 个减为 12 个。公开接口、索引格式、时间单位和错误语义不变。

## 验证

- Windows 项目 `.venv` 相关存储、断流、导出与导入门禁：258 passed。
- 真实 FFmpeg 导出：15/15 passed。
- 真实编码解帧往返：9/9 passed，1800 帧时间戳位级一致、像素帧号匹配。
- 全量 `python -m pytest tests/ -q --tb=short`：1360 passed（删除旧 `_encode` 模块对应的一项导入预算用例）。

集成验证使用合成素材与隔离临时存储根，不访问数据库或告警服务。本批不改变既有并发、发布与故障恢复约束。
