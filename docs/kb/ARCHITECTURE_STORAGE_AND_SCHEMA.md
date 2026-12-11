> 更新时间：2026-12-12
> 依据来源：存储、录制、清理实现与存储回归测试
> 可信级别：以当前仓库代码、配置、测试为准

# 存储与 Schema

后端读取平台数据库，录像和推理产物按 run 存在本地。本文记录数据归属、盘上格式和读写语义。新增存储域与改动写入方式见 [存储层设计规范](DESIGN_STORAGE_LAYER.md)。

## 数据模型分三层：types / ORM / DTO

- [app/types](../../app/types/) 定义跨层内存契约。共享的运行身份 `RunIdentity` 由任务、step、run 三部分组成，路径由数据层解析。
- [app/db](../../app/db/) 定义平台表的只读 ORM 和查询。HTTP 的请求与响应 DTO 由路由持有，端点契约见 [API 文档](../api/README.md)。
- **帧级检测同型**。`FrameDetection` 承载同一捕获帧的各检测器输出，分辨率来自该帧并随记录落盘。历史记录可能缺分辨率，由消费方按策略契约处理。在线写回时使用的 Session、失败原因和检测器级元数据不进入盘上格式。见 [帧检测类型](../../app/types/detection.py)、[检测记录编解码](../../app/storage/inference/_detection.py)。
- **时序事实使用帧捕获墙钟**。`ts`、`start` 和 `end` 为 epoch 浮点秒，与检测及 raw 逐帧时间戳同源。跨产物精确对齐保留原值，段索引与 HTTP 对外的整数毫秒是另一边界。`producer` 标识事实来源，`meta` 只载观测量。见 [时序类型](../../app/types/temporal.py)。

## 平台数据库（`app/db/`）只读

- [clean_task](../../app/db/tasks.py) 提供任务业务 ID、当前 step 和源 IP 等平台元数据。运行键用 `task_id`，`source_ip` 用于诊断与旧接口适配。
- [clean_alarm](../../app/db/alarms.py) 按任务或 step 读平台告警。旧数据含不同时间量纲，读取 `detected_at` 时统一经 `detected_at_ms`。写告警走外部 HTTP，见 [告警服务](SERVICE_ALARM.md)。
- 查询在 DB 层开关 ORM 会话，I/O 错误由边界按契约降级或响应。平台查询与本地存储互不依赖。

## 文件落盘：一次运行（run）一个目录，run 下按域隔离

```text
{storage_base_dir}/{task_id}/{step_id}/{run_id}/
  hls/        各轨 init、fMP4 段、JSONL 段索引、raw 逐帧时间戳
  inference/  检测、时序、类别概率、离线告警和策略缓存
```

step 下只有数字命名的 run 目录，run 下只放域目录。存储根还包含 `.trash/` 回收区、默认导出根 `.exports/` 和 `lab_runtime_config.json`；导出根可独立配置。[域定位](../../app/storage/utils/root.py) 解析存储根及域名，只有 [run 分配](../../app/storage/runs.py) 可建 run 目录。HLS 路径计算不建目录，写入方只创建域一级及暂存目录，不补建已回收的 run。

### run：分配、查询、可见性（`app/storage/runs.py`）

- 在任务锁内分配 run ID，基于墙钟毫秒，在仍保留的同 step run 中严格递增。重跑使用新目录，旧 run 保留到 step 回收。
- 点名 run ID 直接检查其目录。缺省 ID 选择**最新可见**的 run，可见标记是检测文件出现，或任一轨登记了段。若先看到检测、新 run 尚无录像，回放可能为空或 404。此时不会回落到旧 run。
- 跨多次读取时固定同一 run。存续期为自身至下一个已分配 run 的半开区间，时间单位是墙钟毫秒，用于将平台告警归到该次运行。参见 [run 查询](../../app/storage/runs.py)、[媒体回放](SERVICE_TRACEBACK_MEDIA.md)。
- [跨域任务枚举](../../app/storage/tasks.py) 的最近活动按最大 run ID 排序，可见性由 run 层另外判断。

### `hls/`：段索引是播放产物的真源

| 产物 | 格式与职责 |
| --- | --- |
| `{track}_init.mp4` | raw、processed 各自的 codec init，同轨复用首份。 |
| `{track}_segment_{start_ms}.mp4` | 已编码 fMP4 fragment；段键由 HLS 写侧将首帧墙钟秒精确向下取整到毫秒。 |
| `{track}_segments.jsonl` | 按发布顺序追加，每行只含非负整数 `start_ms`、`duration_ms`；顺序即播放顺序。 |
| `raw_segment_{start_ms}.timestamps.f64` | 按帧序保存原始 float64 墙钟秒，与检测记录精确对应；processed 不写此文件。 |
| `.stage_{track}_{start_ms}/` | 单段编码与 tfdt 修补的同卷暂存区，由写入方管理。 |

[录制服务](../../app/services/recording/service.py) 提交帧，HLS [写入口](../../app/storage/hls/_write.py) 先编码及修补，再尝试写 raw 逐帧时间戳、就位 init 与段文件，最后追加段索引。索引登记是发布点；登记失败可能留下未发布的媒体文件，读侧不会靠扫目录补入它们。

[`query_track`](../../app/storage/hls/_read.py) 一次读取索引，返回不可变 `TrackMeta`，保留索引顺序并计算墙钟范围、媒体时长和断流总量。缺索引表示空轨；坏行、字段或重复段键抛 `SegmentIndexCorrupt`，不能当空轨继续。文件存在性在媒体交付时由 `query_segment`、`query_init` 检查。段索引格式见 [编解码](../../app/storage/hls/_segment_index.py)。

常驻存储不再写 LIVE m3u8。浏览器与导出所需的 VOD 由 HLS 按需生成，`EXTINF` 是整数毫秒时长在清单边界的秒表示。墙钟轴包含断流，媒体轴由索引顺序与时长展开，见 [HLS 时间轴](DESIGN_HLS_TIMELINE.md)。

逐帧时间戳写失败只告警，视频仍可发布；[`iter_frames`](../../app/storage/hls/_decode.py) 读取选中 raw 段时，缺失或空时间戳文件会显式抛 `FrameTimestampsMissing`。离线 Worker 通过此入口提供 raw 帧，供 [DINOv2 Concat](../../app/services/inference/offline/segmentation/impl/clean_dinov2_concat/segmenter.py) 按检测时间戳匹配。旧 m3u8 索引与 `.idx` 没有运行时兼容读路径。

### `inference/`：推理产物

| 产物 | 写者与写入方式 | 读者与契约 |
| --- | --- | --- |
| `detections.jsonl` | 录制队列批量追加成功检测，一行一帧。 | 离线分割与规则层读取，run 层据文件存在判可见。成功但未检出的流保留空框，失败帧形成时间空洞。 |
| `temporal.jsonl` | 离线 Worker 整体替换，保留已有事件，覆盖旧分段。 | 时序查询读取，Lab 据分段是否存在判断结果。事实以类型区分，时间单位为墙钟秒。 |
| `label_probs.npz` | 离线 Worker 整体替换。 | Lab 可视化与合规证据判定共用。时间轴为无损 float64，概率以 float16 保存。 |
| `alarms.jsonl` | 合规检查整体替换。 | 离线告警接口读取。缺失表示未核对，空文件表示已核对且无告警，跳过或判定异常时可保留上次结果。 |
| `cache_{name}.npz` | 策略经离线 Worker 存中间数据。 | 仅属主策略解释内容和有效性。读失败当作未命中，随 step 回收。 |

检测回读按 ts 排序，坏记录隔离，文件缺失返回空。检测追加失败不可盲重试，以免重复写入。时序、概率、告警分别发布，改动时不要假定它们是一次事务。概率写失败可以继续分段，规则层此时可能读到旧概率。离线结果指示看是否有时序分段或概率文件，缓存和单独的时序事件不算。

格式以 [推理存储](../../app/storage/inference/) 为准。消费链见 [离线 Worker](../../app/services/inference/offline/worker.py) 与 [合规检查](../../app/services/inference/offline/compliance/checker.py)。离线提交门禁与文件何时停止变化的区别见 [迟到写入防护](DESIGN_STALE_WRITES.md)。

### TTL 回收：按 step 目录 mtime 整 step 删

- [清理 daemon](../../app/daemons/cleanup/) 扫描数字 task 和 step，按配置的 TTL 原子移走过期 step，之后清理回收区。rename 失败时原目录保留，后续重试。不兼容旧平铺布局，残留随 step 回收。
- 当前 TTL 依据 step 目录 mtime。在正常运行路径上，分配新 run 会更新时间，写段或写检测不会。清理不核对任务状态，活跃 run 不免疫。缩短 TTL 或延长连续运行时间时，需核对两者的边界。见 [保留配置](../../config/persistence_config.yaml) 和 [TTL 测试](../../tests/test_storage_cleanup_ttl.py)。

### 导出任务：独立目录、使用锁与独立 TTL

[`storage.exports`](../../app/storage/exports.py) 分配 `{export_root}/{uuid}/`，默认根是 `{storage_base_dir}/.exports`，覆盖入口为 Settings 的 `export_temp_dir`。每个任务创建并独占锁定 `.lease`；调用方必须在编码、上传或下载响应结束后关闭任务。关闭只刷新租约时间戳并释放锁，不删除文件；已关闭任务不能重开，重试应分配新任务。

[`CleanupWorker`](../../app/daemons/cleanup/worker.py) 的导出扫描独立于 step 扫描。它只回收过期且未持锁的任务，取得锁后重新读取租约时间；进程异常退出由操作系统释放锁。残留的旧命名导出文件和无租约任务按 mtime 回收，链接、junction 及未知条目跳过。导出回收区位于导出根下的 `.trash/`，自定义根也能同卷移走后删除。

成功、失败与中断的任务产物均按此机制回收，Lab 不再自行删除或在下一次导出时触发清扫。租约只保护导出任务文件，不保护源录像免于 step TTL 回收。开关、保留期与扫描周期归 [清理配置](SERVICE_CONFIG.md#录制与导出清理分开配置)，用例见 [导出回收测试](../../tests/test_export_cleanup.py)；响应持锁边界见 [Lab 服务](SERVICE_LAB.md)。
