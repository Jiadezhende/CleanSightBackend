# HLS 导出：临时目录、无覆盖发布与清理所有权

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [DESIGN_STORAGE_LAYER](../kb/DESIGN_STORAGE_LAYER.md)、[DESIGN_SEGMENT_CONCAT](../kb/DESIGN_SEGMENT_CONCAT.md)、[SERVICE_LAB](../kb/SERVICE_LAB.md)（2026-12-12）

## 概述

按 [视频领域模型提案](20261211_VIDEO_DOMAIN_MODEL_PROPOSAL.md) 重写导出：`export_track` / `export_clip` 只接收 `output_path`，领域在目标父目录下创建本次独立临时子目录；成品先在校验后发布，绝不覆盖已有文件；成功 / 失败都清理本次临时资源；`export_clip` 改用 `MediaRange` 值对象。

## 变更背景

- 旧实现把同名 `.m3u8` 写在输出文件旁，成功与失败残留都交给调用方；导出失败会留下半成品、清单与目标文件。
- 旧发布方式是「先检查不存在，再由 ffmpeg `-n` 写目标」，并发同名目标仍可能撞车；提案要求「不覆盖已有目标」的发布必须由领域保证。
- 旧 `export_clip` 用 `start_media_ms` / `end_media_ms` 两个裸整数，单位和半开边界只靠注释。

## 主要改动

| 部件 | 改动 |
|---|---|
| `app/storage/hls/_export.py` | `export_track` / `export_clip` 重写；创建 `output_path.parent/.hls-export-*` 工作目录；清单 `manifest.m3u8`、成品 `output.mp4` 都在工作目录内 |
| 发布 | 优先 `os.link(staged, target)`（目标存在即 `FileExistsError`）；文件系统不支持硬链接时回退 `O_CREAT|O_EXCL` 独占复制，复制失败只删除本次创建的目标 |
| 清理 | `finally` 删除工作目录；清理异常只 warning，不遮蔽原始失败；成功返回前完成清理 |
| 目标校验 | `.mp4` 后缀、父目录存在、拒绝已存在目标、拒绝写回源素材目录 |
| 快照 | 一次 `_read_snapshot` 取段；区间选段、断流检查、素材缺失检查、清单和结果元数据都来自同一次快照 |
| `MediaRange` | `export_clip(run, track, media_range, *, output_path)`；`start < 0` / `end <= start` 抛 `ExportRangeError` |
| `app/services/lab/clip_builder.py` | 构造 `hls.MediaRange` 后调用新签名；`step_exporter` / `service` 结果类型不变 |
| 测试 | `tests/test_hls_export.py` 重写发布/清理断言；`integration_tests/test_hls_export.py` 更新 T8 |

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| 临时清单 | 输出文件旁同名 `.m3u8` | 目标父目录下本次独立工作目录 |
| 失败残留 | 调用方负责 | 本次临时资源由领域清理；清理失败只 warning |
| 目标冲突 | 先检查后写，存在并发窗口 | 硬链接 / 独占创建保证不覆盖；冲突抛 `ExportExecutionError` |
| 区间入参 | 两个裸毫秒整数 | `MediaRange` 值对象 |
| 结果 | `output_path` 指向最终目标 | 同左；`size_bytes` 来自已校验成品 |

## 验证

| 命令 | 结果 |
|---|---|
| `python -m pytest tests/ -q` | **1354 passed** |
| `python integration_tests/test_hls_export.py`（`PYTHONIOENCODING=utf-8`） | **15/15 passed** |

新增/更新覆盖：工作目录位置与清理、成功/失败无残留、清单不落素材目录、素材目录不被改写、已有目标拒绝、并发冲突、ffmpeg 失败/超时/缺二进制、0 字节 / 缺产物、清理异常不遮蔽原错误、硬链接不可用回退独占复制、越尾截断、跨断流拒绝、缺 init / 缺段优先级、裁剪元数据与选段同源。

## 残余风险 / 后续

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 硬链接回退复制 | 不支持硬链接的文件系统会多一次全量复制，大文件耗时增加 | 仅后备路径；后续出现高频大文件导出再评估 |
| 清理失败残留 | 工作目录可能留在任务目录内 | 应用层 TTL 继续兜底；日志带路径 |
| 成品校验只判非空 | 0 字节能拦住，但损坏容器仍要等下游发现 | 与旧行为一致；「空壳 / 静默截短」检测属独立增强 |
| 导出期间源素材被回收 | 检查后到 ffmpeg 读取仍有竞争 | 与 proposal 一致；不在本批引入资源锁 |
