> 更新时间：2026-12-12
> 依据来源：当前 Lab 服务与路由、HLS 导出、导出任务回收及测试
> 可信级别：以当前仓库代码、配置和测试为准。未实测的影响单独标注

# Lab 服务

Lab 负责录像片段送往 Label Studio、整轨录像下载，以及离线分割概率的回放投影。路由负责请求校验、run 解析、HTTP 映射和响应，`service.py` 负责业务校验、调用 HLS、上传及任务使用权交接；阻塞的导出与上传由路由放入线程池执行。
[Lab API](../api/lab.md) · [路由](../../app/routers/lab.py) · [服务入口](../../app/services/lab/service.py)

## 同一个 run 串起列表、回放与分析

- 任务列表只展示各步骤最新可见 run 中已有 raw 段的条目。只创建 run 或只落盘检测结果不足以开始回放和送标。平台库模式先取磁盘候选，再由 DB 过滤和补字段；库不可用时本次退回磁盘模式。
- 列表给出的 `run_id` 锁定后续回放、送标和下载。逐帧概率来自同一次 run 的离线产物，按所选轨媒体轴投影；没有概率产物时曲线为空。合规侧用法见 [推理服务](SERVICE_INFERENCE.md)。
- 当前任务列表在异步处理函数内同步查库、扫盘，可能占用事件循环，影响程度未实测。

[列表和概率路由](../../app/routers/lab.py) · [控制台回放工作台](ARCHITECTURE_CONSOLE.md)

## 送标按 raw 媒体轴切片，上传文件名保留墙钟溯源

操作员在 raw 轨媒体轴上选择区间。`validate_clips` 统一校验数量、时长、排序和重叠；HTTP 层在昂贵执行前检查该 run 是否有 raw 段。`submit_clips` 消费已校验区间，逐段调用 HLS 并上传。

`_process_one` 直接调用 `hls.export_clip`，不再经过独立的裁剪包装模块。HLS 从一次轨道快照选段、判断跨断流、检查源文件、重编码并返回墙钟端点。越过轨尾的区间按实际媒体时长截断；Lab 不重复选段或另算墙钟。
[业务编排](../../app/services/lab/service.py) · [HLS 导出](../../app/storage/hls/_export.py) · [时间轴约束](DESIGN_HLS_TIMELINE.md)

HLS 无可用区间映射为 `range_out_of_bounds`，跨真实停顿映射为 `range_gap`，其余已识别导出失败映射为 `ffmpeg_failed`。每段独立产生 `ClipOutcome`，失败不会阻止后续片段；非预期异常仍向上传播。具体响应约定见 [Lab API](../api/lab.md)。

本地片段按序号分配不同文件名。上传名再加上同次裁剪结果的墙钟起止，供 Label Studio 侧溯源；不依赖其会忽略的 multipart 非文件字段。上传失败保留已得到的墙钟与素材信息。
[上传客户端](../../app/services/lab/label_studio_client.py) · [工作台送标](../../app/static/console/pages/run-label.js)

## 整轨下载直接换容器

`service.export_step` 分配任务后直接调用 `hls.export_track`，把当前已登记的所选轨片段转封装为一个 MP4，不重复编码。它将 HLS 的无段、缺 init 与其他导出失败翻译为路由可映射的三类异常；成功返回 `StepDownload`，同时携带路径和任务使用权。
[下载服务](../../app/services/lab/service.py) · [下载路由](../../app/routers/lab.py)

HLS 负责源素材检查、临时清单、FFmpeg、产物非空检查及无覆盖发布。内部临时资源由 HLS 清理，成功产物的保留期由导出任务回收决定。导出只锁产物目录，不对源录像加租约；源文件检查到读取之间仍可能被回收。
[导出所有权](../../app/storage/hls/_export.py) · [分段拼接与验收](DESIGN_SEGMENT_CONCAT.md#5-产物验收与失败模式)

## 使用权覆盖编码、上传与完整响应

`storage.exports.allocate()` 创建独立 UUID 任务目录并锁定 `.lease`。送标在整个批次的编码与上传期间持锁；整轨下载把锁交给 `ExportFileResponse`，在发送结束、发送失败、断开或取消后的 `finally` 中释放。响应禁用提前把路径交给服务器的 `pathsend` 优化，避免 HTTP 传输尚未结束就释放使用权。
[任务目录与锁](../../app/storage/exports.py) · [响应实现](../../app/routers/lab.py) · [响应生命周期测试](../../tests/test_export_response.py)

关闭任务只刷新 lease 时间并释放锁，不删除文件，也不允许再次使用该任务。后台 cleanup 独立扫描到期且未持锁的任务；成功、失败和中断残留都走同一回收入口。`keep_artifacts_on_failure` 仅控制失败时是否回显排查目录，不承诺永久保留。目录、保留期和清理开关见 [存储架构](ARCHITECTURE_STORAGE_AND_SCHEMA.md) 与 [部署配置](SERVICE_SETTINGS.md)。
[回收实现](../../app/daemons/cleanup/worker.py) · [回收测试](../../tests/test_export_cleanup.py)

## 配置与验收入口

Lab 页面配置可覆盖 Label Studio 地址、项目和任务来源等选项；凭证来自部署 Settings。提交上限由 service 定义，工作台读取同一组上限。导出根属于通用 `export_temp_dir` 配置，不属于 Label Studio 连接配置。
[Lab 运行配置](../../app/services/lab/runtime_config.py) · [部署配置](SERVICE_SETTINGS.md) · [限制定义](../../app/services/lab/service.py)

改送标时验证 run 固定、跨断流拒绝、轨尾截断、失败码和逐段继续。改下载时验证只取已发布片段、保留选轨，以及编码和响应所有退出路径都释放使用权。非空检查不能发现所有损坏容器或静默截短，完整媒体验收要求见 [分段拼接](DESIGN_SEGMENT_CONCAT.md)。
[送标路由测试](../../tests/test_lab_router_submit.py) · [服务测试](../../tests/test_lab_service.py) · [裁剪测试](../../tests/test_lab_clip_builder.py) · [整轨测试](../../tests/test_lab_step_exporter.py)
