# 原始帧读取：缺 sidecar 显式失败

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [DESIGN_HLS_TIMELINE](../kb/DESIGN_HLS_TIMELINE.md)、[ARCHITECTURE_STORAGE_AND_SCHEMA](../kb/ARCHITECTURE_STORAGE_AND_SCHEMA.md)（2026-12-12）

## 概述

按 [视频领域模型提案](20261211_VIDEO_DOMAIN_MODEL_PROPOSAL.md) 收口帧读取：`read_segment` 从公开面移除，只保留 `iter_frames`；缺 `.idx` 或 `.idx` 为空不再静默跳过，改为抛 `SidecarMissing`。

## 变更背景

- 旧 `read_segment` 缺 sidecar 时 warning + 返回空迭代器；`iter_frames` 会把缺索引的整段帧悄悄丢掉，离线分析结果缺帧却不报错。
- 提案要求：缺失 sidecar 默认报错，禁止静默跳过；本次不增加容错跳过模式。

## 主要改动

| 部件 | 改动 |
|---|---|
| `app/storage/hls/_decode.py` | `read_segment` 收为包内实现，签名改为 `track + start_ms`；缺失 / 空 sidecar 抛 `SidecarMissing`；删除跳过分支 |
| `app/storage/hls/_decode.py` | `iter_frames` 从 `_read_snapshot` 的 `_SegmentRow` 做段级选择；仍恒 raw、墙钟秒闭区间、无 `track` 参数 |
| `app/storage/hls/__init__.py` | 移除 `read_segment` 公开导出；新增 `SidecarMissing` |
| 集成测试 | `integration_tests/test_hls_frame_roundtrip.py` T6 改为「缺索引前帧照常、随后抛错」；T9 改走包内 `_decode.read_segment` |

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| 缺 sidecar | warning + 跳过该段 | `SidecarMissing`，迭代中断 |
| 单段解码 | 公开 `read_segment` | 包内实现；公开只用 `iter_frames` |
| 段级选择 | `list_segments_in_range` | 轨道快照行 + `_select_rows` |

## 验证

| 命令 | 结果 |
|---|---|
| `python -m pytest tests/ -q` | **1354 passed** |
| `python integration_tests/test_hls_frame_roundtrip.py`（含 DB 占位 env） | **9/9 passed** |

覆盖：全量遍历、区间起点落段中部、段首帧、跨段、越界、缺 sidecar 显式失败、返回帧可写、自定义尺寸、processed 拒绝。

## 残余风险 / 后续

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 缺索引会让整条离线迭代失败 | 一个坏段阻断后续分析 | 这是提案要求的行为；如需容忍，应由调用方显式选择跳过并记录缺帧 |
| sidecar 只判存在 / 非空 | 内容长度与帧数不匹配仍可能错配 | 解码短读会抛 `RuntimeError`；更严格的帧数校验可后续增强 |
| 知识库仍写「解帧会跳过缺索引的段」 | 与当前行为相反 | 由人发起沉淀时更新 `DESIGN_HLS_TIMELINE.md` §8 |
