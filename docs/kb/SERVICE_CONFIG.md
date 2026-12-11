> 更新时间：2026-12-12
> 依据来源：Settings、各服务配置加载器、清理调度与回归测试
> 可信级别：以当前仓库代码、配置、测试为准

# Configuration Service

部署配置、服务编排和 Lab 页面设置有各自的生效入口。判断改哪处时，先看参数的使用范围与生效时机。

## 配置作用域与覆盖顺序

- **部署与跨模块共用项**由 [Settings](../../app/settings.py) 提供。进程中的 `CLEANSIGHT_*` 优先于 `config/settings.yaml`，其后使用字段默认值。文件固定从项目根读取，部署凭据、端口、网关配额、设备、存储和模型根等都走这个入口。改动后需要重启。字段、空值限制与迁移说明见 [Settings 运行配置](SERVICE_SETTINGS.md)。
- **单服务的编排和局部参数**由对应 YAML 提供，默认读取 Settings 解析出的 `config_dir`。服务各自加载、校验与处理异常，调整后应核对实际生效值。配置路径和值的来源见下文。
- **Lab 送标页面设置**持久化到存储根下的 `lab_runtime_config.json`。可用文件优先，缺失或读取失败时回到 Settings 所提供的 URL 和默认项目。页面还能选择任务列表数据源，保存即时生效。Label Studio token 始终来自 Settings。[运行时配置](../../app/services/lab/runtime_config.py) · [Lab 服务](SERVICE_LAB.md)
- **试纸比色**配置随独立算法包维护，读取包内 `params.yaml`。档位覆盖基础参数，改动后需要重启。[算法配置](../../app/services/algorithm/colorstrip/params.yaml) · [算法服务](SERVICE_ALGORITHM.md)

依赖和工具由显式 [/install](../../.claude/skills/install/SKILL.md) 准备。部署配置、物料核对和启动验证由显式 [/run](../../.claude/skills/run/SKILL.md) 处理。

## 帧率和时间要按消费方的时钟换算

- Settings 的 `raw_fps` 控制解码输出，`inference_decimation` 控制抽帧，有效检测率由两者相除。缓冲和 HLS 切段以秒配置，raw／processed 缓冲及切段按解码帧率换算，待推理缓冲按检测帧率换算。[会话缓冲配置](../../app/services/session/config.py) · [会话通道](../../app/services/session/topics.py)
- `model_input_fps` 等入模参数随训练物料确定。在线降采样的目标帧率须与训练一致且不超过检测率。改抽帧倍率时一起核对模型输入要求和按帧计的业务阈值。[在线模型基类](../../app/services/inference/online/temporal/operator.py) · [检测标准](BUSINESS_DETECTION_STANDARDS.md)
- HLS 编码帧率与模型重采样以真实帧时间戳为依据，断流缺口也影响媒体时间与墙钟时间的映射。[编码实现](../../app/storage/hls/_fmp4.py) · [重采样](../../app/services/inference/resample.py) · [HLS 时间轴](DESIGN_HLS_TIMELINE.md)

## 容量与超时需要联动

- 启动内存预算同时考虑规划路数、帧尺寸、缓冲长度、录制队列字节上限和进程基线。渲染槽位也随规划路数计算。调录制队列、会话缓存或尺寸时一起复核预算，规划路数不限制实际接入数量。[预算检查](../../app/main.py) · [架构概览](ARCHITECTURE_OVERVIEW.md)
- `rtsp_read_timeout_s` 影响 decoder 判死时机，健康检查的 `cleanup_timeout` 从最后一帧开始计时。以约两倍读取超时估算判死耗时，用清理上限减去这段时间才是重连预算。预算不足时健康检查会告警。[流服务](SERVICE_STREAM.md) · [健康检查](SERVICE_HEALTH_MONITOR.md)
- 在线 GPU 检测和离线作业继承 Settings 的 CUDA 可见设备配置。共用 GPU 时同时考虑推理和离线特征提取的负载。[推理服务](SERVICE_INFERENCE.md) · [推理配置](../../config/inference_config.yaml)

## 服务 YAML 入口

- [推理](../../config/inference_config.yaml)按 step 选择 detector、在线规则、离线分割与合规规则。切换离线策略时一起替换 `class` 和 `params`，核对硬件、权重和规则所需的概率类别。物料从配置的模型根解析，清单由[离线 CLI](../../app/services/inference/offline/cli.py)查询。
- [拉流](../../config/stream_config.yaml)定义解码尺寸等参数。[会话](../../config/client_config.yaml)沿用文件名 `client_config.yaml`，由 [session loader](../../app/services/session/config.py) 读取，用于会话帧尺寸配置。
- [录制](../../config/recording_config.yaml)配置队列与巡扫周期，段长由 Settings 派生。[持久化](../../config/persistence_config.yaml)分开配置告警队列和过期清理。[健康检查](../../config/health_monitor_config.yaml)配置重连与清理。
- [Gateway](SERVICE_GATEWAY_MEDIAMTX.md) 的部署开关、白名单和配额来自 Settings。HTTP 与 RTSP 分别计数，HTTP 路由分档在[网关源码](../../app/gateway.py)。

## 录制与导出清理分开配置

[`CleanupConfig`](../../app/daemons/cleanup/config.py) 读取 `config/persistence_config.yaml` 的 `storage` 段，首次加载后缓存，修改需重启。告警配置在同文件的 `alarm` 段，互不混用。

| 清理对象 | 开关 | 保留期与扫描周期 | 时间依据 |
| --- | --- | --- | --- |
| 已落盘的 step | `enable_cleanup` | `cleanup_days`、`cleanup_interval_seconds` | step 目录 mtime，不检查平台任务状态；活跃 run 不免疫。 |
| 通用导出任务 | `enable_export_cleanup` | `export_ttl_seconds`、`export_cleanup_interval_seconds` | 任务 `.lease` 时间戳与使用锁；持锁任务跳过，关闭任务刷新时间。 |

两组开关独立：关闭录像清理不会关闭导出清理，任一开启就由 [lifespan](../../app/daemons/cleanup/__init__.py) 启动同一个 worker，各按自己的周期调度。导出清理默认启用，默认值以 [配置类](../../app/daemons/cleanup/config.py) 为准，部署文件以 [persistence_config.yaml](../../config/persistence_config.yaml) 为准；关闭导出回收会记录产物累积警告。

导出扫描根与分配根都经 [`storage.exports.root_path`](../../app/storage/exports.py) 读取 Settings 的 `export_temp_dir`，空值使用存储根下的 `.exports`。该字段不属于 persistence YAML；清理开关也不属于 Settings。根目录、使用权及回收区边界见 [存储架构](ARCHITECTURE_STORAGE_AND_SCHEMA.md#导出任务独立目录使用锁与独立-ttl)，独立调度与持锁保护见 [回收测试](../../tests/test_export_cleanup.py)。

## 日志配置

[日志配置](../../config/logging.json)由 [应用入口](../../app/main.py) 传给 Uvicorn，应用 lifespan 用 Settings 的 `log_level` 覆盖 root 级别。
