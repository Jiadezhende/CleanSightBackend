> 更新时间：2026-12-12
> 依据来源：仓库专题、源码、配置和测试
> 可信级别：当前行为以代码、配置和测试为准

# CleanSight 代码知识库索引

本页按开发任务和主题导航。涉及对外请求、响应和错误码时，直接查 [API 契约](../api/README.md)。

## 推荐阅读路径

| 要做的事 | 从这里开始 |
| --- | --- |
| 初次了解项目 | [业务总览](BUSINESS_OVERVIEW.md) → [系统架构](ARCHITECTURE_OVERVIEW.md) → [数据流](ARCHITECTURE_DATA_FLOW.md) |
| 改任务起停、重连或换代 | [任务生命周期](BUSINESS_TASK_LIFECYCLE.md) · [运行编排](SERVICE_RUN_CONTROL.md) · [健康监控](SERVICE_HEALTH_MONITOR.md) |
| 改包结构、依赖或导入 | [包分层与导入纪律](ARCHITECTURE_PACKAGE_LAYERS.md) |
| 新增检测器、离线分割器或合规规则 | [检测标准](BUSINESS_DETECTION_STANDARDS.md) · [扩展点](DESIGN_EXTENSION_POINTS.md) · [推理服务](SERVICE_INFERENCE.md) |
| 改队列、落盘或清理 | [并发与队列](DESIGN_CONCURRENCY_AND_QUEUES.md) · [存储层设计](DESIGN_STORAGE_LAYER.md) · [产物布局与导出回收](ARCHITECTURE_STORAGE_AND_SCHEMA.md) · [迟到写入](DESIGN_STALE_WRITES.md) |
| 改回放、裁剪或送标 | [回放与送标业务](BUSINESS_TRACEBACK_AND_LAB.md) · [回放与媒体入口](SERVICE_TRACEBACK_MEDIA.md) · [HLS 时间轴](DESIGN_HLS_TIMELINE.md) · [分段拼接](DESIGN_SEGMENT_CONCAT.md) |
| 查配置或排查运行故障 | [配置入口](SERVICE_CONFIG.md) · [运行配置字段](SERVICE_SETTINGS.md) · [可观测性](DESIGN_OBSERVABILITY.md) |

## 维护规则

[知识库维护规范](KB_MAINTENANCE.md)说明内容归属、证据要求、引用方向和更新时间。

## 业务场景

- [业务总览](BUSINESS_OVERVIEW.md)解释任务、步骤、run、点位与告警的关系。
- [检测标准](BUSINESS_DETECTION_STANDARDS.md)说明各清洗阶段如何判定、阈值在哪里调整。
- [任务生命周期](BUSINESS_TASK_LIFECYCLE.md)说明何时启动、复用、换代或结束一次运行。
- [回放与送标业务](BUSINESS_TRACEBACK_AND_LAB.md)说明如何定位证据，以及裁剪与送标的业务约束。

## 整体架构

- [系统架构](ARCHITECTURE_OVERVIEW.md)说明主进程、子进程、外部依赖和生命周期的关系。
- [数据流](ARCHITECTURE_DATA_FLOW.md)追踪从 RTSP 到检测、渲染、录制及离线分析的交接。
- [控制台架构](ARCHITECTURE_CONSOLE.md)说明页面职责、双轨回放和离线结果来源。
- [API 路由接线](ARCHITECTURE_API_SURFACE.md)说明路由归属、中间件和下层依赖。
- [存储与数据模型](ARCHITECTURE_STORAGE_AND_SCHEMA.md)说明平台库、段索引与逐帧时间戳的边界，以及导出任务使用权和保留期。
- [包分层与导入纪律](ARCHITECTURE_PACKAGE_LAYERS.md)说明依赖方向、资源归属和自动门禁。

## 逐服务说明

- [视频流](SERVICE_STREAM.md)说明解码、抽帧、背压和断流处理的入口。
- [Session 状态](SERVICE_CLIENT_STATE.md)说明每次运行的身份、通道和写入约束。
- [运行编排](SERVICE_RUN_CONTROL.md)说明起停顺序、失败回滚和换代保护。
- [推理服务](SERVICE_INFERENCE.md)说明在线写回、离线作业和结果提交。
- [录制服务](SERVICE_RECORDING.md)说明视频和检测结果何时进入落盘队列。
- [告警服务](SERVICE_ALARM.md)说明告警归属、去重、上报和重试。
- [健康监控](SERVICE_HEALTH_MONITOR.md)说明断流重连、放弃判据和拆除委托。
- [回放与媒体](SERVICE_TRACEBACK_MEDIA.md)说明轨道快照、raw 录像范围、媒体坐标、签名清单与受控文件交付。
- [Lab 送标](SERVICE_LAB.md)说明裁剪与整轨导出的业务编排、外部上传，以及导出使用权的交接。
- [网关与 MediaMTX](SERVICE_GATEWAY_MEDIAMTX.md)说明 HTTP 网关、RTSP 代理和流媒体进程的职责。
- [服务配置](SERVICE_CONFIG.md)说明配置入口、作用域及跨模块参数联动。
- [运行配置字段](SERVICE_SETTINGS.md)说明配置字段、覆盖顺序、端口和迁移要求。
- [试纸比色](SERVICE_ALGORITHM.md)说明输入条件、判定语义、校准和验收。

## 设计原则与最佳实践

- [并发与队列](DESIGN_CONCURRENCY_AND_QUEUES.md)说明锁序、队列边界、进程隔离和关停规则。
- [迟到写入](DESIGN_STALE_WRITES.md)说明如何识别和防止换代、回收与迟到写入交错。
- [存储层设计](DESIGN_STORAGE_LAYER.md)说明如何划分资源域、写入责任和发布顺序。
- [容错设计](DESIGN_FAULT_TOLERANCE.md)说明失败如何隔离，以及何时重试或降级。
- [可观测性](DESIGN_OBSERVABILITY.md)说明如何用日志和指标定位积压、掉帧和吞吐问题。
- [检测工作流](DESIGN_DETECTION_WORKFLOW.md)说明何时使用检测、时序规则或离线分析。
- [项目扩展点](DESIGN_EXTENSION_POINTS.md)说明新增检测器、离线分割器或合规规则的接入方式。
- [HLS 时间轴](DESIGN_HLS_TIMELINE.md)说明整数毫秒、轨道快照、索引发布和逐帧反查的约束。
- [分段拼接](DESIGN_SEGMENT_CONCAT.md)说明如何选拼接方式、识别空壳和静默截短。
