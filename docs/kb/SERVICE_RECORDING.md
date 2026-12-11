> 更新时间：2026-12-12
> 依据来源：录制服务、HLS 写入与录制回归测试
> 可信级别：以当前仓库代码、配置、测试为准；旧 docs 仅作待核验参考

# Recording Service（录制落盘）

`app/services/recording/` 是在线落盘的唯一生产写侧，产出两类东西：HLS 段、帧检测结果 `detections.jsonl`，分别写进 `sess.info.run` 指向的 `{task_id}/{step_id}/{run_id}/hls/` 与 `inference/`。本服务只管**何时拉、按什么顺序写**：

```text
app/services/recording/   编排：何时拉、顺序、失败怎么办
app/storage/hls/          格式：段键、JSONL 段索引、fMP4 字节、逐帧时间戳、编解码
app/storage/inference/    格式：detections.jsonl 的 record 形状与追加
```

HLS 与检测写入不在数据层持锁，「同一 `(run, track)` 的段写串行」「同一 run 的 detections 追加串行」都由本服务的队列保证（数据层见 [DESIGN_STORAGE_LAYER.md](DESIGN_STORAGE_LAYER.md)、[DESIGN_HLS_TIMELINE.md](DESIGN_HLS_TIMELINE.md)）。换代隔离不归本服务：一次 run 一个目录，由 `run_control` 在锁内经 `runs.allocate` 分配。

## 调用点与 run 归属

sweeper 调 `collect_from(sess)` 拉整段和检测缓冲。RunControlService 拆除时调用 `flush_residual(sess)` 排空，健康监控断流时调用 `flush_residual(sess, until_ts=fence)` 切出栅栏前的录像帧。两种 flush 都排空 detections，拆除时必须在 session 关闭前完成。段任务与检测任务只保存 `sess.info.run` 及帧，入队后由队列线程写盘。

段任务显式携带 `hls.Track` 与原始帧，录制层不提前推导文件名或毫秒段键。队列标签中的 `@ts_s=` 是首帧原始浮点秒的 repr；真正段键由 [HLS 写侧](../../app/storage/hls/_write.py) 精确向下取整，写入成功日志再记录文件名。标签里的秒值不能按毫秒段键解析。见 [录制实现](../../app/services/recording/service.py) 与 [标签回归](../../tests/test_recording_service.py)。

## 生命周期：recording 在 inference 外层，停机残段也能落盘

lifespan 嵌在 inference 外层、与 alarm 同档。停机时最内层的 `run_control` 先逐个 `stop_run`，`flush_residual` 把各 run 的残段与剩余检测结果交给仍活着的队列；等 inference 停完，recording 的 `finally` 再停（完整停机顺序见 [ARCHITECTURE_OVERVIEW.md](ARCHITECTURE_OVERVIEW.md)）。

- `start()` 建两条 `SerialTaskQueue` 并起 `SegmentSweeper`。队列在 `start()` 里建而不在 `__init__`：`SerialTaskQueue` 是一次性的，`stop()` 后不能再 `start()`。
- `stop()` **先停 sweeper，再停两条队列排空**。反过来会在队列停机后继续拉，提交被拒而帧已从 session FIFO 取走，是真丢。两条队列之间没有先后要求。队列排空超时（10 s）只记 warning，剩余任务随进程退出丢弃。

## 取帧与入队串行，落盘按队列顺序

```text
同一 run 内的顺序    SerialTaskQueue 提交序 = 执行序（两条队列各一个消费线程）
跨 run 的隔离        盘上一 run 一目录（旧一代迟到写进自己的目录，新一代读不到）
```

两条不变式，破了都不报错、只是数据静默损坏：

1. **两条队列都不能加 worker**：同一 run 内相邻段的 tfdt 按执行顺序累计，并发会碰撞。`config/recording_config.yaml` 因此没有 `workers` 项。
2. **`_collect_lock` 覆盖取帧到入队**：sweeper、断流 flush、拆除 flush 都持这把锁。先取出的段先入队，保持同轨时间顺序与 tfdt 累加顺序。

run 目录已被 TTL 回收时，写口抛 `FileNotFoundError`（写者不建 run 目录），这批丢弃。

**段队列按在途字节限额，超了丢段**：`submit_segment` 入队前按帧 `nbytes` 之和记账（`_hls_inflight_lock` 护一个计数），超 `queue_max_mb` 即拒收、计 `frame_drop_total{reason="recording_budget"}`（按帧计）并 warning；`_write` 无论成败在 `finally` 里归还，入队失败当场归还。段数上限 `queue_size` 保留作双保险。只按段数限长时内存上限是 100 段 × 每段约 285MB，编码一停滞 OOM 会先于丢段发生；`queue_max_mb` 是启动内存自检的输入之一（[ARCHITECTURE_OVERVIEW.md](ARCHITECTURE_OVERVIEW.md)）。detections 队列只按条数限长。

**单段吞吐**：段写是单消费线程，只能靠把单段做快来扛多路——`insert_segment` 让帧经 stdin 一次编码成 fMP4（[DESIGN_HLS_TIMELINE.md](DESIGN_HLS_TIMELINE.md)），640×480、300 帧单段约 0.22 s，串行吞吐约 1333 帧/s（Windows 本地实测），15 路需求 raw 450 + processed 225 = 675 帧/s。不达标时的储备方案是按 task 分片并行，须另证不破坏 run 内顺序。

**失败不重试**：`_write` / `_write_detections` 各只调一次 `hls.insert_segment` / `inference.append_detections`，异常由 `SerialTaskQueue._execute` 记 error 吞掉。HLS 最后追加 JSONL 段索引作为发布点；登记失败可能留下媒体文件，同段键再次写入会被 `SegmentExists` 拒绝，不能把残留文件当作幂等成功。检测写入是纯追加，盲重试可能重复帧。当前队列选择丢弃失败批次，不负责修复索引或判断可重试性。发布和失败边界见 [存储层设计](DESIGN_STORAGE_LAYER.md) 与 [容错设计](DESIGN_FAULT_TOLERANCE.md)。

## Sweeper 只提供节拍

`sweep_worker.SegmentSweeper` 每隔 `sweep_interval_seconds` 遍历 session 注册表快照，按句柄调用 `collect_from(sess)`。服务在 `_collect_lock` 内依次循环对 `RAW`、`PROCESSED` 调 `take(segment_len)` 拉取整段，再用 `DETECTIONS.drain()` 交出本轮检测结果。

## 检测结果走独立队列

写回线程把成功检测投到 session 的 `DETECTIONS`，每次 collect 或 flush 都将当前批次交给 `recording-detections`，由唯一写者 `RecordingService._write_detections` 追加 `detections.jsonl`。独立队列使检测写入避开 HLS 编码积压。离线 Worker 从文件读取检测序列。

## 断流残帧在两次 flush 中按时间戳切开

重连沿用同一个 session。健康监控进入重连时按断流前最后一帧 ts 直接调用 `flush_residual`，避免残批跨越断流空洞，导致按帧跨度推算出的播放速率过慢。确认恢复出帧时用同一个栅栏再 flush 一次，收走第一次 flush 后才渲染完成的断流前 processed 帧。

`RAW` 与 `PROCESSED` 只弹出队首 `timestamp <= until_ts` 的连续前缀，切成不超过段长的批次入队。栅栏后的新帧由后续 sweeper 消费。`_collect_lock` 让两条 flush 路径与 sweeper 的取帧和提交串行。

## 配置

`config/recording_config.yaml` → `RecordingConfig`（扁平 dataclass；文件不存在或解析失败用默认值、记日志；出现未知字段直接抛）：

| 项 | 默认 | 语义 |
|----|------|------|
| `queue_size` | 100 | 每条队列各自的上限；满了 `submit_*` 返回 False 并 warning。不给无界选项 |
| `queue_max_mb` | 8192 | 段队列在途字节上限；超了丢这一段并 warning。必须 ≥ 单段字节（约 285MB），否则每段都被拒 |
| `sweep_interval_seconds` | 1.0 | 扫描间隔，远小于段周期（≈10 s）与 session 缓冲容量（≈20 s） |

不在这里配的：`workers`（不变式 1）、段时长与帧率（段长由 `settings.ca_segment_seconds` 按帧数触发，段时长由写侧从帧 ts 反推）。

## 单例与引用面

单例 `recording_service` 只许被 `run_control/service.py`、`routers/*`、本包 `lifespan()` 引用，外加具名例外 `app/daemons/health_monitor/worker.py`（`_resolve_deps()` 函数体内取；门禁 `test_singleton_reference_surface`）。`__init__.py` 只有 docstring + `lifespan()`，不 re-export，免得把 `app.storage.hls` 与 numpy 链摊给每个 import 者。

## 代码来源

- `app/services/recording/{__init__,instance,service,sweep_worker,config}.py`、`config/recording_config.yaml`、`app/services/utils/task_queue.py`
- `app/storage/hls/`、`app/storage/inference/`、`app/services/session/topics.py`
- `app/services/run_control/service.py`（`flush_residual` 调用点）、`app/daemons/health_monitor/worker.py`（断流期 `flush_residual` 调用点）
- `tests/test_recording_service.py`、`tests/test_client_detections_buffer.py`、`tests/test_task_queue.py`、`tests/test_storage_hls.py`
