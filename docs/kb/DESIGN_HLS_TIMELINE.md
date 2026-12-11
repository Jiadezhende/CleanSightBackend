> 更新时间：2026-11-30
> 依据来源：代码分析、HLS 测试与 FFmpeg 实验记录
> 可信级别：现状以当前代码、配置和测试为准。实测结果受所用 FFmpeg 版本约束

# HLS 时间线设计

墙钟轴记录帧的采集时刻，媒体轴记录播放器的播放位置。断流在墙钟轴上有宽度，在媒体轴上压缩成一个断点。`raw` 和 `processed` 各自切段，媒体刻度只对该轨成立。

录制时机与队列归 [录制服务](SERVICE_RECORDING.md)，路径与保留期归 [存储架构](ARCHITECTURE_STORAGE_AND_SCHEMA.md)，通用写入规则归 [存储层设计](DESIGN_STORAGE_LAYER.md)。

## 1. 三个时间量各答一个问题

| 时间量 | 代表什么 | 使用方 |
|---|---|---|
| 段名 `ts_ms` | 首帧采集时刻，epoch 毫秒，按帧时间戳向下取整 | 墙钟定位、告警、段级检索 |
| `EXTINF` | 该段的媒体时长，清单以秒表示并保留毫秒精度 | 播放器、导出、媒体轴换算 |
| `tfdt` | 该段在媒体轴上的起点，以轨道时间基的 tick 表示 | fMP4 解封装与播放 |

墙钟段尾取「段起点 + `EXTINF`」，查询多轨墙钟跨度取各轨段尾的最大值。相邻段起点的差包含段间停顿，不能当作段时长。
[段名和时间戳](../../app/storage/hls/_layout.py) · [墙钟跨度与清单读取](../../app/storage/hls/_read.py)

## 2. 编码帧率和清单时长同源

编码帧率由该段实际帧时间戳反推，媒体时长是帧数除以编码帧率，包含末帧的显示时长。退化输入用同一个回退帧率编码和声明时长，播放仍自洽，墙钟换算精度会下降。固定沿用上游帧率会让低帧率素材快放。
[帧率与时长](../../app/storage/hls/_encode.py)

## 3. 媒体时间基与 FFmpeg 约束

- 同轨所有 fragment 与复用的 init 使用固定 **90,000 tick/s**。若让 FFmpeg 随段内帧率选择时间基，后续 fragment 被播放器按首段尺度解释，可能出现秒级缓冲洞。
- 独立编码的 fragment 落点从零开始，发布前按已登记清单累计时长修正 `tfdt`。修正失败时整段作废。写侧 `tfdt`、播放器按清单累加的落点、后端时间轴必须对齐。
  修改 `EXTINF` 精度时同步检查三处的毫秒取整。
- 原始帧通过 stdin 送编码器。保证帧规格一致、写入字节连续，避免 stderr 阻塞写端，给进程设置超时。输出目录用子进程工作目录传入，文件参数用 basename，保留不同 FFmpeg 版本的路径兼容性。

[fMP4 编码实现](../../app/storage/hls/_fmp4.py)包含时间基、输出路径约定和 `tfdt` 修补。

## 4. 墙钟与媒体位置都按轨道清单换算

- 后端通过 `MediaTimeline` 换算，以清单 `EXTINF` 累计段起点。切子集时保留整轨坐标，给 FFmpeg 的相对偏移再从子集首段算起。
  浏览器按同一清单的段墙钟锚点换算，见 [回放服务](SERVICE_TRACEBACK_MEDIA.md)。
- 墙钟落在断流空洞时，后端定位吸附到下一段段首。超出轨道范围时贴边，裁剪调用方应按实际覆盖范围缩短结果。
- 断流按同轨相邻段的墙钟间隙 `下一段起点 − (本段起点 + EXTINF)` 判定。存储层只给间隙，业务层用阈值过滤帧间抖动。这是从正常帧间残差与重连级停顿的量级差得出的护栏。
  累计断流应相加超阈值的间隙，双轨并集墙钟跨度减单轨媒体时长会把两轨起止偏差算作断流。

[后端换算](../../app/storage/hls/_timeline.py) · [业务断流规则](../../app/services/utils/media_timeline.py) · [时间轴测试](../../tests/test_media_timeline.py)

## 5. 段集合只由清单回答

编码和时间修补先在暂存目录完成。**提交顺序为 raw 索引 → init → 段文件 → 清单条目**，清单登记是读侧的发布点。
登记失败可留下孤儿文件，读侧仍只从清单枚举。目录扫描可能交出尚未登记或未完成的段，导致缓冲洞或 [FFmpeg 静默截短](DESIGN_SEGMENT_CONCAT.md#53-坏段或未登记段会静默截短)。
清单逆序意味着按时间重排后算出的媒体落点可能与 `tfdt` 不符，读侧会记录告警。
[写入和登记](../../app/storage/hls/_write.py) · [读侧枚举](../../app/storage/hls/_read.py)

## 6. init 按轨分存

每轨复用自己的首份 init，清单通过 `EXT-X-MAP` 引用。raw 与 processed 各有编码上下文。回放与整轨导出先判缺段，再判有段但缺 init，分别表示无可用录像和录像暂不可用。
正常发布时 init 已就位，缺失是防御分支。 [回放与导出边界](SERVICE_TRACEBACK_MEDIA.md)

## 7. 同一 `(run, track)` 的写必须串行

两段并发读取同一份累计 `EXTINF` 会产生相同的 `tfdt`，后段可能在播放时覆盖前段而无显式报错。由录制服务保证同一 `(run, track)` 的写入顺序。不同 run 或轨的媒体产物相互独立。
[录制写队列](../../app/services/recording/service.py)

## 8. 逐帧 ts sidecar（`.idx`）与离线帧反查

仅 raw 段附带 `.idx`，按帧序保存原始墙钟时间戳（无头的 `float64` 秒值）。解码按段内帧号与索引一一对应，避免按媒体时间 seek 后把正确的 ts 配给错误像素。
时间戳必须与同 run 的检测记录精确相等，避免精度中转或最近邻匹配。段定位需保住区间起点所在段，帧级边界再过滤。批量查询优先顺序迭代。
[索引格式](../../app/storage/hls/_frame_timestamps.py) · [解帧入口](../../app/storage/hls/_decode.py)

离线 worker 已将 raw 帧迭代提供给 DINOv2 Concat，用于按检测时间戳取手部画面。索引写失败时视频仍可发布，解帧会跳过缺索引的段。分割缺少所需 raw 帧时会显式失败。
[worker 接线](../../app/services/inference/offline/worker.py) · [DINOv2 Concat](../../app/services/inference/offline/segmentation/impl/clean_dinov2_concat/segmenter.py)

改发布顺序、时间精度或帧裁剪边界时，查 [HLS 单测](../../tests/test_storage_hls.py) 与 [FFmpeg 往返脚本](../../integration_tests/test_hls_frame_roundtrip.py)。
往返用独立测试存储根走真实编码和解码，逐帧核对时间戳及像素里的帧编号。
