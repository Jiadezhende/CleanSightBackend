# 段键时间转换归 HLS 写入侧

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [DESIGN_HLS_TIMELINE](../kb/DESIGN_HLS_TIMELINE.md)、[SERVICE_RECORDING](../kb/SERVICE_RECORDING.md)、[ARCHITECTURE_PACKAGE_LAYERS](../kb/ARCHITECTURE_PACKAGE_LAYERS.md)（2026-12-12）

## 背景与改动

`app.types.media.wall_ms` 的生产调用只有 HLS 写入和录制队列标签。其精确向下取整规则用于保证段键不晚于首帧时间戳，是 HLS 定位约束，并非跨层数据类型或通用秒转毫秒规则。

- 转换实现移为 `_write._segment_start_ms`，保留 `floor(Fraction(timestamp) * 1000)` 的精度与边界行为，不从 facade 导出。
- recording 不再提前计算 HLS 段键，队列标签改为 `seg:{task}/{step}/{run}/{track}@ts_s={原始时间戳}`，使用 repr 保留 float 信息。HLS 成功写入日志继续记录带精确段键的文件名。
- 删除 `app/types/media.py`，同步类型包说明和测试。时间取整测试归入段键测试组；集成测试的 processed 拒绝用例使用任意段键，避免依赖写侧私有转换。

段键、落盘文件名、HTTP 接口和解帧行为不变。队列日志标签格式有变化；外部若解析旧标签，应适配显式的 `ts_s` 秒字段，不能继续将该部分当作毫秒段键。

## 验证

- 项目 `.venv` 中存储、录制、导入门禁：241 passed。
- 隔离临时存储的真实 FFmpeg 往返：9/9 passed，1800 帧时间戳位级一致且像素帧号匹配；未访问 DB 或告警服务。
- Windows `.venv` 全量 `python -m pytest tests/ -q --tb=short`：1360 passed。
