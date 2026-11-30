> 更新时间：2026-11-29
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准；旧 docs 仅作待核验参考

# Session：run 注册表与消息通道

`app/services/session/` 是在线流、推理、可视化、录制和健康监控共享的 run 状态层。控制面由 [RunControlService](SERVICE_RUN_CONTROL.md) 编排启停。运行键是 int `task_id`，`source_ip` 用于诊断与兼容旧查询。

## 注册表与 run 身份

- `SessionService.open(SessionInfo(run, source_ip, stage, started_at))` 创建并注册 session，同一 task 已注册时抛 `SessionConflictError`。`SessionInfo` 冻结，`run` 是 `RunIdentity(task_id, step_id, run_id)`，`started_at` 为 epoch 秒。
- `get`、`has`、`snapshot`、`find_by_source_ip` 免锁读取 COW 不可变快照。注册和摘表由内部锁串行，跨组件事务锁归 RunControlService。
- 查表用于入口选定 run。decoder、推理写回、actor 和渲染在热路径使用已捕获的 `Session`，访问数据时按 topic 取 channel。换代创建新对象。`close(sess)` 只在槽位仍是该对象时摘表，始终关闭传入的 session。

## 写门与通道

`Session.channel(topic)` 首次访问时惰性创建实例。topic 以声明对象身份区分，工厂在锁外调用。共享帧 topic 在 `session/topics.py` 声明，只由单个模块使用的 topic 在消费所属域声明。

每 run 的辅助状态随 session 关闭释放。告警账本由推理域按 Session 弱引用分配。业务参数由 topic 声明方传给工厂，流名到展示指标的映射由 router 装配层处理。

- **ACTIVE → DRAINING → CLOSED**：`seal()` 后拒绝 `push` / `set`，保留读取、清空和取走数据，供结算与录制。写门和 payload 操作共用 session 锁，封闸返回后迟到写被拒。
- `close()` 在锁内摘掉并释放各 channel 的数据。已捕获的 channel 回到空或默认值，后续访问新建临时的空 channel。
- `Latest` 保存最新快照；`Fifo` 提供 `pop`、足量才取的 `take(n)` 和可带 ts 栅栏的 `drain(until_ts)`；`TimeWindow` 按非递减 ts 追加并淘汰，`snapshot()` 返回浅拷贝，窗口仅能放宽。

| topic | 类型 | 生产者 → 消费者 |
| --- | --- | --- |
| `RAW` / `LATEST_RAW` | FIFO 满挤旧 / Latest | decoder → raw 录像 / viz 底图和健康监控 |
| `READY` | FIFO 满拒新 | decoder 抽帧 → dispatcher |
| `DETECTION_WINDOW` / `LATEST_DETECTION` | TimeWindow / Latest | L1 写回 → 时序 actor、任务信号 / viz |
| `DETECTIONS` | FIFO 满挤旧 | L1 成功检测 → 录制的检测结果队列 |
| `LATEST_TEMPORAL` / `VIZ_LAST_TS` | Latest | actor 叠字 → viz / viz 去重时间戳 |
| `PROCESSED` / `RENDERED` | FIFO 满挤旧 / Latest | viz → processed 录像 / 视频 WebSocket |
| `RECONNECT_STATE` | Latest | 健康监控持有的重连状态，随 session 关闭释放 |

检测时窗底线 10 s，按算子最大感受野放宽。任务接口从快照在锁外计算固定 10 s 的 `signals_10s`。实时与结算告警使用推理域的每 run 账本，见 [SERVICE_ALARM.md](SERVICE_ALARM.md)。

## 容量与抽帧

`session/config.py::ClientConfig` 读取 `config/client_config.yaml` 的帧尺寸与状态配置，队列数量由 Settings 的秒数换算。默认 `RAW` / `PROCESSED` / `DETECTIONS` 上限 600（20 s × 30 fps），HLS 段长 300（10 s × 30 fps），`READY` 上限 30（2 s × 15 fps）。配置检查记录段长与队列余量警告。decoder 每 N 帧保留一帧供推理，重连时新 decoder 从头计数。raw 录像保留全帧率。

`Fifo` 管理压力上报，日志组件 `client_queues` 与 `ca_*` 资源名沿用既有口径，参见 [DESIGN_OBSERVABILITY.md](DESIGN_OBSERVABILITY.md)。

## 代码来源

- `app/services/session/{service,instance,topics,config}.py`、`app/services/session/core/{session,channels}.py`
- `app/services/run_control/service.py`、`app/services/inference/online/topics.py`、`app/daemons/health_monitor/topics.py`
- `app/services/stream/decoder.py`、`app/routers/task.py`、`config/client_config.yaml`
- `tests/test_session_core.py`、`tests/test_session_state_machine.py`、`tests/test_session_service.py`、`tests/test_decoder_session_writes.py`
