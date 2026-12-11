# Lab 导出适配内联到 service

> **变更状态**：生效中（2026-12-12）
> **知识库**：已沉淀 → [SERVICE_LAB](../kb/SERVICE_LAB.md)、[ARCHITECTURE_PACKAGE_LAYERS](../kb/ARCHITECTURE_PACKAGE_LAYERS.md)（2026-12-12）

## 改动与边界

HLS 媒体执行收口后，`clip_builder.py` 与 `step_exporter.py` 只剩业务校验与异常翻译，且只有 service 调用。删除两个模块，将逻辑内联到已有调用点，不新增合并模块或转发函数。

- `_process_one` 直接校验单段区间和时长，并调用 `hls.export_clip`。HLS 异常直接映射到 `ClipOutcome.error_code`，删除 `ClipBuildError`、`ClipRangeOutOfBoundsError`、`ClipRangeGapError` 中间异常层。
- `export_step` 直接调用 `hls.export_track`，同处完成三档异常翻译、任务分配和失败释放使用权。`StepExportError` 及两个子类移入 service，下载路由同步导入。
- 保留 raw 轨约束、墙钟结果、上传命名、时长限制、HTTP 状态码和送标错误码；下载成功后仍把使用权交给响应，任何导出异常均释放锁。
- `storage.hls` 继续执行媒体导出，`storage.exports` 管理通用任务目录与锁。没有把媒体实现移回 Lab。
- 同步包说明、KB 源码链接与测试。测试替身下移到 HLS 入口，验证 service 的真实映射及编排。裁剪、整轨测试按场景保留原文件名。

## 验证

Python 命令先激活项目 `.venv`；仅运行隔离测试，不访问真实数据库、告警端点或 Label Studio。

- 裁剪、整轨导出、Lab 服务与路由、下载响应：79 passed。
- `python -m pytest tests/ -q`：1347 passed（37.84s），包含导入门禁；`git diff --check` 通过。
- 删除了两个失去对象的结构测试（包装函数调用签名、中间裁剪异常继承关系）；两个模块的媒体边界检查合为 service 检查。业务错误映射、时长拒绝、结果元数据、锁生命周期测试保留。

## 兼容性

仓库内调用方已迁移。外部脚本如直接导入旧模块或裁剪异常，需要改用 service 业务入口，或在不需要 Lab 策略时直接调用 `storage.hls`。本批不改媒体处理与盘上布局。
