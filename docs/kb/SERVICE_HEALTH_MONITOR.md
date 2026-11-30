> 更新时间：2026-11-29
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准；旧 docs 仅作待核验参考

# Health Monitor（daemon）

按固定间隔检查断流、任务超时和孤儿状态，生命周期写操作委托 RunControlService。全程按 int `task_id` 键。

## 位置与依赖

`app/daemons/health_monitor/` 的单例在 `instance.py`，构造期可以注入协作者，默认依赖与配置在 `start()` 时解析。其 lifespan 在 MediaMTX 内、业务服务外。健康路由读取自身与 MediaMTX daemon 状态。

## 每 tick 先看 run，再清理孤儿 decoder

监控线程每 `check_interval` 对 session 注册表和 decoder 注册表做快照。每个 session 先处理 `RECONNECT_STATE`，再检查任务时限（`sess.info.started_at`）。未处于重连时，有已退出 decoder 则进入重连，活着却超过 `cleanup_timeout` 无帧则拆除，缺 decoder 且超过 `orphan_timeout` 则按孤儿 run 拆除。最后一帧取 `LATEST_RAW`，尚无帧时以 session 启动时刻为准。若存在有 decoder 又无 session 的 task，经 `stop_orphan_decoder` 锁内复查后停止。

## 断流判据是 decoder 进程死活，不是帧 staleness

实测 RTSP 断流时 ffmpeg 收 EOF 即退出，网络分区下的挂死也被 `-timeout` 转成退出，所以进程死活能干净区分：进程已退出（断流 / 崩溃 / 首启失败）→ 重连；进程活着但暂无帧（等首个关键帧 / 瞬时停）→ 只等、不杀，杀掉会让启动延迟翻倍（等首帧 → 重连 → 再等一个 GOP）。

- **重连**：进程仍死时每 `reconnect_interval` 经 RunControlService 调一次 `restart_stream(..., expected=sess)`，不设次数上限；进程活着就只等。
- **成功的判据是真来了新帧**：`LATEST_RAW` 的 ts 大于断流前最后一帧且 `frame_age < heartbeat_timeout`。respawn 后的新进程等关键帧时也活着但无帧，此刻判成功或重杀都错。
- **放弃的判据是纯时间**：重连中无帧 ≥ `cleanup_timeout`，不数重连次数。
- `ReconnectState` 随 session 保存在 `RECONNECT_STATE`，含流地址、上次重试时刻和断流前最后一帧 ts。换代后新 session 从头判定。

## 判死延迟吃掉重连预算：两处配置是串联的

静默断流（对端不发 FIN）下 decoder 要等 ffmpeg 读超时才退出，判死延迟 = `2 × settings.rtsp_read_timeout_s`（2× 的由来见 [SERVICE_STREAM.md](SERVICE_STREAM.md)）。`cleanup_timeout` 从最后一帧算起，这段时间全记在它账上：

```text
最后一帧 ──── 2×rtsp_read_timeout_s ────> decoder 退出 ──── 剩余预算 ────> cleanup 拆除
             （监控只看到"进程活着且无帧"）               respawn + 建连 + 等首个关键帧
             └──────────────────── cleanup_timeout（默认 20s）──────────────────┘
```

默认 `rtsp_read_timeout_s=2.5` ⇒ 判死约 5.4 s，留给重连约 15 s。`start()` 末尾的 `_check_reconnect_budget()` 只告警、不纠正：

- `2T ≥ cleanup_timeout` → ERROR「配置冲突」：进程还没退就被拆除，重连永不触发。
- 剩余预算 < `cleanup_timeout / 2` → WARNING：判死占掉过半预算。

## 进入重连与恢复出帧时直接 flush

进入重连并成功写入 `RECONNECT_STATE` 后，直接调用 `recording_service.flush_residual(sess, until_ts=断流前最后一帧 ts)`。已封闸时由拆除流程收尾。恢复出帧时用同一栅栏再 flush，一并收走延迟入队的旧 processed 帧，再退出重连。取帧和入队的顺序由 [RecordingService](SERVICE_RECORDING.md) 串行保证。

## 重启和拆除在任务锁内核对 session

`cleanup_client` 委托 `run_control.stop_run`；重连发起时委托 `run_control.restart_stream`。两者传入决策时捕获的 session 作为 `expected`，避免后台决策误操作同键新 run。见 [SERVICE_RUN_CONTROL.md](SERVICE_RUN_CONTROL.md)。

## 配置

`config/health_monitor_config.yaml` 的 `monitor:` 段 → `HealthMonitorConfig`：

| 项 | 类默认 | 现网 yaml | 作用 |
|----|--------|-----------|------|
| `check_interval` | 1.0 s | 1.0 | 感知粒度：进程死后下一 tick 即进重连 |
| `heartbeat_timeout` | 5.0 s | 5.0 | 只作重连成功的新帧新鲜度阈值 |
| `reconnect_interval` | 5.0 s | 5.0 | 两次 respawn 之间的节流 |
| `cleanup_timeout` | 20.0 s | 20.0 | 无帧放弃时限（重连中与「活着无帧」两处共用） |
| `orphan_timeout` | 30.0 s | 30.0 | 有 session 无 decoder 的清理时限 |
| `task_max_duration` | 7200 s | 1800 | 任务最长运行时长，0 = 不限 |

## 代码来源

- `app/daemons/health_monitor/{__init__,instance,worker,config,types,topics}.py`、`config/health_monitor_config.yaml`
- `app/services/run_control/service.py`（`stop_run`）、`app/services/recording/service.py`（`flush_residual`）
- `app/services/stream/service.py`（`is_decoder_alive` / `restart_stream`）
- `app/settings.py`（`rtsp_read_timeout_s`）、`app/routers/health.py`
- `tests/test_rtsp_read_timeout.py`（预算护栏三档边界）、`tests/test_reconnect_on_initial_failure.py`、`tests/test_teardown_identity_fence.py`
