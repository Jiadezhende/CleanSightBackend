# HLS 清单渲染器按两步构造

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)、[DESIGN_SEGMENT_CONCAT](../kb/DESIGN_SEGMENT_CONCAT.md)（2026-12-12）

## 背景与改动

原 `_m3u8.render` 同时接收 run、track、段集合和两种 URI 编码器。导出侧的 init 路径已确定，却仍需提供忽略 run、track 的回调，格式层也因此携带资源定位上下文。

改为包内 `PlaylistRenderer(init_uri=..., uri_encoder=...)`：构造时绑定并校验 init URI，段 URI 编码器只接收 `start_ms`；随后 `render(segments, include_program_date_time=...)` 直接消费 `SegmentMeta` 集合。实例不保存段集合或渲染进度，每次渲染独立生成文本。

`build_playlist` 与导出侧分别捕获自己的 run、track 来生成签名 URL 或本地路径。渲染模块不再依赖 `RunIdentity`、`Track`，不引入另一套段模型。原包内 render 函数删除；facade、HTTP 契约及输出清单格式不变。

## 验证

- 相关单元与回放回归：208 passed。
- 真实 FFmpeg 导出：15/15 passed，合成素材与临时存储根，不访问 DB 或告警服务。
- 渲染测试覆盖同一实例连续渲染不同段集合与 PDT 模式，保留完整清单文本、时长和非法 URI 检查。
- Windows 项目 `.venv` 全量 `python -m pytest tests/ -q --tb=short`：1361 passed。

## 剩余风险

本批仅调整包内渲染接口，不改变索引、时间换算、文件发布和回收行为；这些部分的既有约束继续适用。
