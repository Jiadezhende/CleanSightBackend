> 更新时间：2026-12-12
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准；旧 docs 仅作待核验参考

# 数据流从 RTSP 到实时画面与离线回看

每次 run 的内存状态由 Session 隔离，关联 `RunIdentity(task_id, step_id, run_id)`。`RunControlService.start_run` 在注册 session 前分配目录，写盘任务带走该 run 的身份。

## 在线通道交接

```text
RTSP → FFmpegDecoder → RAW / LATEST_RAW；准入并抽帧 → READY
READY → dispatcher 捕获 session → 共享内存环 → L1 spawn 子进程
      → collector 组装 FrameDetection → 写回捕获的 session
      → DETECTION_WINDOW（actor）/ LATEST_DETECTION（viz）
      → DETECTIONS（各检测源成功时）
actor → LATEST_TEMPORAL（叠字）/ 告警账本及外部告警队列
viz 读取 LATEST_RAW / LATEST_DETECTION / LATEST_TEMPORAL
      → 渲染进程池 → PROCESSED（录制）/ RENDERED（WS /ai/video）
```

dispatcher 捕获的 session 留在父进程，写回时从帧上取出并清空。换代后迟到的结果命中旧 session 写门。viz 拷贝 raw 底图，并把渲染结果写回提交时捕获的 session。详见 [Session](SERVICE_CLIENT_STATE.md) 与 [推理服务](SERVICE_INFERENCE.md)。

## 录制按 run 写到两条队列

sweeper 每秒遍历注册表，拉 `RAW` 与 `PROCESSED` 的整段及当前 `DETECTIONS`。HLS 和 `detections.jsonl` 各有一个消费线程。断流进入重连与恢复出帧时按同一墙钟栅栏 flush，拆除时全排空。录制的取帧锁覆盖取走到入队，队列维持各自的写入顺序。HLS 发布 fMP4 与 init，raw 另存逐帧时间戳，最后追加 JSONL 段索引；浏览器和导出所需的 VOD 清单由已发布段按需生成。详见 [录制服务](SERVICE_RECORDING.md) 与 [HLS 写入](../../app/storage/hls/_write.py)。

## 离线分析通过同一个 run 的产物衔接

```text
控制台提交 → OfflineJobService 串行调度 → 每作业 spawn 一个 Worker
                                     人工 CLI run → 共用 execute
detections.jsonl + 策略所需 raw 帧 / 缓存
    → OfflineSegmenter.infer → label_probs.npz + temporal.jsonl
    → 同 run 规则核对 → alarms.jsonl
```

在线结束后人工提交分析。分割用捕获时间戳作为检测与 raw 帧的匹配键，规则层重读概率与检测结果评估证据。离线告警落盘供控制台回看。动作段、概率与带时间位置的告警转换到同一 run 对应轨的媒体坐标。详见 [推理服务](SERVICE_INFERENCE.md)、[存储与数据模型](ARCHITECTURE_STORAGE_AND_SCHEMA.md) 和 [控制台](ARCHITECTURE_CONSOLE.md)。

## 代码来源

- `app/services/stream/decoder.py`、`app/services/session/topics.py`、`app/services/inference/online/topics.py`
- `app/services/inference/online/detection/{dispatcher,infer_proxy,service}.py`、`app/services/inference/online/visualization/visualization_worker.py`
- `app/services/recording/service.py`、`app/daemons/health_monitor/worker.py`
- `app/services/inference/offline/{service,analysis_child,worker}.py`、`app/services/inference/offline/compliance/checker.py`
