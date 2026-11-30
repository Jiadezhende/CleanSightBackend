> 更新时间：2026-11-30
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准

# Inference Service

在线推理为当前 run 提供目标检测、时序判定、告警和叠字。离线分析由人工提交，使用同一 run 的已落盘检测序列执行动作分割与合规核对。两段共用数据契约，运行期各自独立。检测标准见 [业务判定](BUSINESS_DETECTION_STANDARDS.md)，实现扩展见 [项目扩展点](DESIGN_EXTENSION_POINTS.md)。

## Stage 路由与生命周期

- stage 主键是 `step_id` 的字符串形式。在线需要已启用的 detector，离线需要独立配置 `offline`。两条路径都按 step 精确选择。在线路由失败发生在拆旧 run 之前。
- 在线重组件在 `start()` 构建。在线服务先起后停，停机先取消后台离线作业，避免离线子进程与在线收尾争抢资源。[推理生命周期](../../app/services/inference/__init__.py)
- detector 或规则类配置错误可阻塞应用启动。Operator 状态归单次 run，构造参数错误会回滚本次启动。停止 run 时先停止时序处理、收集结算告警，再把尾部检测数据交给录制队列。
- `detectors`、`rules`、`offline` 和 `compliance` 的当前配置、启用条件与扩展约定见 [推理 YAML](../../config/inference_config.yaml)、[配置校验](../../app/services/inference/config.py)和[在线编排](../../app/services/inference/online/service.py)。

## 在线检测与写回

- Dispatcher 从各活动 run 取待推理帧，按 stage 分批。代理通过接受或拒绝提交传递背压，拒收批次留在有界队列中等待，避免一次读取在途额度后再做提交决定。[调度器](../../app/services/inference/online/detection/dispatcher.py)
- 在线 GPU 前向由独立 spawn 子进程执行，让模型提交与主进程线程的 GIL 竞争分开。子进程先固定 CUDA 可见设备，再加载模型。主进程持有 run 的 session 句柄并负责写回，在线时序模型在 CPU 执行。[在线子进程](../../app/services/inference/online/detection/stage_worker.py) · [时序模型基类](../../app/services/inference/online/temporal/operator.py)
- 写回以派发时捕获的 session 为准，进入写门前取走结果携带的临时句柄。旧 run 的迟到结果在停用后丢弃，各通道也会在自己的写门内校验状态。[写回入口](../../app/services/inference/online/detection/service.py) · [换代保护](DESIGN_STALE_WRITES.md)
- 每帧检测结果同时供时序窗口和可视化快照消费。若任一检测源失败，该帧仍可提供降级画面和在线结果，录制只收全部检测源成功的结果，避免把模型错误当成未检出。[写回入口](../../app/services/inference/online/detection/service.py) · [录制服务](SERVICE_RECORDING.md)

## 在线时序、渲染与告警

- 时序 actor 随 session 创建，按周期从检测窗口取快照并执行该 run 的规则。一条规则失败时，其余规则继续。停止时先让 actor 退出再做结算，退出超时则跳过结算以避免并发访问规则状态。[时序 actor](../../app/services/inference/online/temporal/actor.py)
- 渲染线程负责选帧和写回，像素绘制默认放到子进程。每个任务同一时刻最多有一帧在途，避免处理轨写回乱序。代理拒收时可在线程内渲染，写入 processed 轨缓冲和前端最新画面均走 session 写门。[渲染编排](../../app/services/inference/online/visualization/visualization_worker.py)
- 在线告警按 run 过闸去重再持久化与上报，结算仍走同一 run 的账本。实时信号计数还要求订阅流能映射到 `AlarmMetric`。[告警服务](SERVICE_ALARM.md) · [流与指标映射](../../app/services/inference/stage_factory.py)

### 共享内存与子进程回收

- 推理和渲染使用共享内存传帧，进程间队列常规只传请求描述。槽位由父进程统一分配、回收，常规归还和故障重置必须互斥。否则一个槽位可能重复分配，造成不同 run 的画面互相覆盖。推理遇到放不进槽的批次走序列化路径，避免永久拒收同一批。[共享帧环](../../app/services/utils/frame_ring.py) · [推理代理](../../app/services/inference/online/detection/infer_proxy.py)
- 子进程监督覆盖进程已退出、有请求但无响应、启动后未就绪三类故障。未就绪时提交会被拒绝，在途计数可能始终为零。渲染进程共享请求队列，故障后整组回收并重建，避免复用可能被旧进程卡住的队列。[推理代理](../../app/services/inference/online/detection/infer_proxy.py) · [渲染代理](../../app/services/inference/online/visualization/render_proxy.py)
- 停机需要有界地回收进程、解除父侧队列阻塞，并清理在途状态和共享内存。单独关闭队列可能留下阻塞的 feeder 线程，使解释器退出挂住。[进程回收实现](../../app/services/utils/process_group.py) · [回收顺序测试](../../tests/test_process_group.py)

## 离线分析由 Worker 编排，分割和核对各自独立

- Worker 选定 run 后读取 `detections.jsonl`。缺少可见 run 或检测结果时按相应状态跳过或报告已回收。受控上下文给分割器提供该 run 的 raw 帧读取和策略缓存。随仓默认 DINOv2 Concat 需要按检测帧 ts 精确匹配 raw 画面提取手部特征，缺少所需帧时分割失败。[离线 Worker](../../app/services/inference/offline/worker.py) · [默认分割器](../../app/services/inference/offline/segmentation/impl/clean_dinov2_concat/segmenter.py) · [时间轴约束](DESIGN_HLS_TIMELINE.md)
- 分割器按权重的输入契约准备帧，产出动作段及可选的原始逐帧概率。模型输入帧率、分辨率与类别组合应随物料一起核对。换策略同时换 `class` 和 `params`，并检查合规规则中的类别名。[分割入口](../../app/services/inference/offline/segmentation/segmenter.py) · [推理 YAML](../../config/inference_config.yaml)
- Worker 先尝试写 `label_probs.npz`，再整体替换该 run 的动作段并保留已有时序事件。空段会清除旧分段。概率写入失败可能留下旧概率，分段仍可能提交。合规检查重读同一 run 的盘上数据，以逐帧概率和检测构建证据。缺概率或未配置规则时跳过并保留旧告警，核对异常可随 `completed` 结果返回原因。[离线 Worker](../../app/services/inference/offline/worker.py) · [合规检查](../../app/services/inference/offline/compliance/checker.py) · [存储契约](ARCHITECTURE_STORAGE_AND_SCHEMA.md)
- 后台队列按 `RunIdentity` 串行去重并拒绝仍登记为在线的 run。会话退出后，已入队的尾部检测仍可能在写盘。后台服务的互斥限于本服务，CLI 与后台对同一 run 并发执行分段替换有读改写竞态。[作业服务](../../app/services/inference/offline/service.py) · [写代际与输入门禁](DESIGN_STALE_WRITES.md)

### 作业进程与验证

- 每个后台作业启动一个 spawn 子进程。子进程固定工作目录和 CUDA 可见性后再导入 Torch，父进程经单向 Pipe 接收结果。正常退出且有有效结果时才接受 Worker 的终态，启动或退出异常记失败，超时、取消或停机原因优先于迟到结果。人工 CLI 共用分析入口，也可独立核对和检查物料。[作业服务](../../app/services/inference/offline/service.py) · [子进程入口](../../app/services/inference/offline/analysis_child.py) · [CLI](../../app/services/inference/offline/cli.py)
- 改作业进程入口、Pipe 或运行环境传递时，在 Windows 跑 [作业服务单测](../../tests/test_offline_job_service.py) 和 [真实 spawn 验证](../../integration_tests/test_offline_job_subprocess.py)。真实验证使用临时存储和未配置的 step，覆盖子进程配置读取、结果回传和失败终态。真实 GPU 后台作业的 CUDA 可见性与退出后的显存回收仍待运行验证。
- 修改推理或渲染代理时验证背压、槽位释放、迟到写回与有界退出，主要入口是 [推理代理测试](../../tests/test_infer_proxy.py)、[渲染代理测试](../../tests/test_render_proxy.py)、[共享内存测试](../../tests/test_frame_ring.py)和 [写回门禁测试](../../tests/test_writeback_handle_fence.py)。日志与指标见 [可观测性](DESIGN_OBSERVABILITY.md)。
