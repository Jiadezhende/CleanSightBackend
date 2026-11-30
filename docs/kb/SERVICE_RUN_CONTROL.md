> 更新时间：2026-11-29
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准；旧 docs 仅作待核验参考

# Run Control（运行编排）

`RunControlService` 是一次 run 的跨服务编排入口，拥有每 `task_id` 一把可重入锁。API 经 `asyncio.to_thread` 调用，健康监控也使用这把锁。注册表在 SessionService，解码器在 StreamService，actor 在 InferenceService，残帧与检测结果由 RecordingService 写盘。

## 起流先校验，再锁定任务与注册 session

1. 锁外将平台步骤转成 int `step_id` 并由 `inference_service.resolve_stage` 校验，失败返回 400，旧 run 继续运行。
2. 锁内比较现有 run 的 step 与改写后的内部 RTSP URL。均相同则幂等返回，变化时先重入 `stop_run` 拆旧 run。
3. `runs.allocate(task_id, step_id)` 分配目录与 `RunIdentity`，随后 `session_service.open(SessionInfo(...))` 注册 session。
4. `inference_service.start_workflow(sess)` 起该 run 的算子与 actor，随后 `stream_service.start_stream` 同步建 decoder。编排步骤抛错时用 `stop_run(expected=sess)` 回滚并重抛；已分配的目录随 step TTL 回收。

## 结束先封闸，交出残余后关闭 session

```text
锁内核对 expected（调用方传入时） → seal（DRAINING） → 同步停 decoder
  → 结算 actor，送出 settlement 告警 → 清空 LATEST_TEMPORAL 和 RENDERED
  → flush_residual(sess) 交出 HLS 残段、剩余检测记录 → session_service.close(sess)
```

- 身份核对失败时整段跳过。对已无 decoder 的孤儿 run 可传 `skip_decoder=True`。
- 停 decoder、结算、清前端槽、flush、关 session 分别捕获异常并记录到 `errors`，结算或清槽失败仍会尝试 flush。flush 早于 close，因为关闭会清空通道。

## 后台重连与停机共用生命周期锁

- 健康监控用决策时捕获的 `Session` 调用 `restart_stream(..., expected=sess)` 或 `stop_run(..., expected=sess)`，两者锁内核对身份。 `stop_orphan_decoder` 锁内复查没有新 session 才停 decoder。
- `run_control.lifespan` 位于 inference 内层，停机时先按注册表逐个调 `stop_run(reason="shutdown")`。此时 actor、录制和告警队列都还在，内层交出后外层负责排空。见 [ARCHITECTURE_OVERVIEW.md](ARCHITECTURE_OVERVIEW.md)。

改动停机交接或录制排空时，用 [停机单测](../../tests/test_run_control_shutdown.py) 检查调用顺序。需要验证残段实际落盘时，在已授权的开发环境用真实 RTSP 正常停机，再检查该 run 的 HLS 最后一段和 `detections.jsonl` 尾部。

## 代码来源

- `app/services/run_control/{__init__,instance,service}.py`、`app/main.py`
- `app/services/session/service.py`、`app/services/stream/service.py`、`app/services/recording/service.py`
- `tests/test_start_rollback.py`、`tests/test_teardown_identity_fence.py`、`tests/test_run_control_session.py`、`tests/test_run_control_shutdown.py`
