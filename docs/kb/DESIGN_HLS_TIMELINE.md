> 更新时间：2026-12-12
> 依据来源：HLS 领域代码、单元测试与隔离 FFmpeg 往返脚本
> 可信级别：以当前代码、配置和测试为准；编码实测结果受 FFmpeg 版本约束

# HLS 时间线设计

墙钟轴记录帧的采集时刻，媒体轴记录播放器的播放位置。断流在墙钟轴上有宽度，在媒体轴上压缩成一个断点。`raw` 和 `processed` 各自切段，媒体刻度只对该轨成立。

录制调度归 [录制服务](SERVICE_RECORDING.md)，盘上布局与保留期归 [存储架构](ARCHITECTURE_STORAGE_AND_SCHEMA.md)，领域边界与发布规则见 [存储层设计](DESIGN_STORAGE_LAYER.md)。

## 1. 墙钟、媒体时长与编码时间基分开表达

| 时间量 | 语义 | 约束 |
| --- | --- | --- |
| `SegmentMeta.start_ms` | 段首帧采集墙钟，epoch 毫秒；也是轨内段键 | 按原始 float 时间戳的精确值向下取整，不能晚于首帧 |
| `SegmentMeta.duration_ms` | 编码声明的整数毫秒媒体时长 | 从帧数与编码帧率计算一次；不能用相邻段起点差代替 |
| `tfdt` | fragment 在媒体轴上的起点，单位是媒体 tick | 从此前已登记段的整数毫秒时长累计，再换成 tick |
| 逐帧时间戳 | 每帧原始采集墙钟，float64 秒值 | 保留原值，不能先转成段键毫秒再还原 |

段尾墙钟按 `start_ms + duration_ms` 计算；下一段起点与段尾之差才可能是录制停顿。段键取整属于 HLS 写入定位约束，由 `_write._segment_start_ms` 实现，调用方传原始帧而不预先计算段键。
[段模型](../../app/storage/hls/types.py) · [段键与发布](../../app/storage/hls/_write.py)

## 2. 编码、索引与媒体轴共享一次时长计算

编码帧率由帧数和首尾帧时间跨度反推；退化输入使用同一回退帧率编码和声明时长。`_fmp4.timing` 返回 fps 与 `round(N * 1000 / fps)`，后者包含末帧显示时长。段索引、轨道快照、媒体轴及 `tfdt` 累计全部复用这个整数毫秒值。

VOD 的 `EXTINF` 是输出表示，不是另一份时间源：仅在渲染边界用整数毫秒生成三位小数秒值。这样不会因多处独立浮点求和或舍入造成声明时间轴漂移。实际编码 sample duration 与毫秒声明仍可能存在亚毫秒量化差异。
[帧率与时长](../../app/storage/hls/_fmp4.py) · [VOD 渲染](../../app/storage/hls/_m3u8.py) · [整数段索引测试](../../tests/test_hls_segment_index.py)

## 3. 媒体时间基与 FFmpeg 约束

- 同轨 fragment 与复用的 init 使用固定 **90,000 tick/s**，每毫秒对应 90 tick。若让 FFmpeg 随段内帧率选择时间基，后续 fragment 会被播放器按首段尺度误读。
- 每段独立编码从零开始；发布前以已登记段的累计 `duration_ms` 修补 `tfdt`。修补失败整段作废，不登记。写侧 `tfdt`、浏览器按 `EXTINF` 累加的落点、后端媒体轴必须同源。
- 原始帧经 stdin 送编码器。帧规格必须一致，写入字节连续，stderr 避免无人读取的管道，并设置超时。
- 编码在独立 stage 中执行，子进程 `cwd` 指向 stage，输出只传 basename，兼容不同 FFmpeg 版本对 init 路径的处理。编码器产生的临时 m3u8 随 stage 删除，不作为运行时段目录。

[编码与 tfdt 修补](../../app/storage/hls/_fmp4.py)集中维护 timing、时间基、编码参数与执行。

## 4. 墙钟与媒体位置都按轨道段索引换算

先用 `query_track` 一次读取已发布段索引形成 `TrackMeta`，再用 `build_timeline` 纯计算 `MediaTimeline`，不为同一结果另读一份段集合。

- 媒体轴按索引顺序累计 `duration_ms`。取子集仍保留整轨媒体坐标，交给 FFmpeg 的偏移才减去窗口首段的媒体起点。
- `wall_ms_at` / `media_ms_at` 提供双向换算；超出范围时贴边，墙钟落在空洞中时吸附到下一段段首。空轨允许查询，换算则抛 `EmptyTimelineError`，不伪造时间零点。
- 裁剪的 `MediaRange` 是媒体毫秒半开区间 `[start_ms, end_ms)`；完全不相交时失败，越过轨尾时按实际可用时长截断。墙钟端点与成片使用同一次选段。
- 断流累计与跨断流裁剪拒绝共用 `_timeline` 内的阈值及相邻段缺口计算。它是 HLS 导出契约，不由 Lab 或回放层复制。累计值不能用墙钟跨度减媒体时长代替；应用层只消费 `gap_total_ms`，逐缺口与 `PlacedSegment` 留在包内。

业务上的录像时间范围以 raw 轨为基准，不把 processed 轨的起止差异算入录制范围，见 [回放服务](SERVICE_TRACEBACK_MEDIA.md)。
[时间轴与断流判据](../../app/storage/hls/_timeline.py) · [快照查询](../../app/storage/hls/_read.py) · [断流测试](../../tests/test_hls_gaps.py)

## 5. 段集合只由已发布索引回答

**每轨 JSONL 段索引是已发布段的唯一真源**，每条记录只含 `start_ms` 与 `duration_ms`。查询保留登记顺序，不靠文件名扫描拼凑段集合，也不按墙钟重排；墙钟逆序记录会告警，调用方仍须遵守按时序串行写入的前提。

缺索引表示空轨。坏 JSON、字段/类型非法或重复段键抛 `SegmentIndexCorrupt`，不跳过坏行，不把损坏当空轨或按零累计后继续写入。

编码和修补在 stage 完成，**提交顺序为尝试写 raw 逐帧时间戳 → init → fragment → 追加段索引**。索引登记是读侧发布点。登记失败可留下孤儿文件，媒体交付仍要求段键已登记且文件存在；这可避免把在途或失败产物喂给播放器。
[段索引](../../app/storage/hls/_segment_index.py) · [写入发布](../../app/storage/hls/_write.py) · [媒体交付查询](../../app/storage/hls/_read.py)

## 6. init 与 URI 的规则由各自边界承担

每轨复用自己的首份 init，raw 与 processed 各有编码上下文。回放清单构建和整轨导出先判无段，再通过 `query_init` 验证 init 是文件；有段但缺 init 与空轨是不同失败事实。

回放与导出共用纯文本 `PlaylistRenderer`：先绑定 init URI 和段 URI 编码器，再渲染 `SegmentMeta` 集合，不保存段列表或渲染进度。浏览器用签名 URL 并输出 PDT，导出用素材绝对路径且不输出 PDT。领域公开的 `build_playlist` 分别接收 init、segment 编码器，不用空段键代表 init，也不暴露文件名拼装接口。
[回放构造](../../app/storage/hls/_read.py) · [清单格式与 URI 校验](../../app/storage/hls/_m3u8.py) · [导出清单](../../app/storage/hls/_export.py)

## 7. 同一 `(run, track)` 的写必须串行

两段并发读取同一份累计时长会得到相同 `tfdt`，后段可能覆盖前段的媒体落点。录制服务负责同轨串行，跨 run、跨轨通过身份与路径隔离。重复段键或同名段文件由写入口拒绝，不把重复写入视为幂等成功。
[录制队列](../../app/services/recording/service.py) · [段键冲突检查](../../app/storage/hls/_write.py)

## 8. 逐帧时间戳与离线帧反查

仅 raw 轨附带 `.timestamps.f64`，按帧序保存无头 float64 原始墙钟秒值。解码按段内帧号与时间戳下标一一对应；禁止用媒体时间 seek 替代帧号选择，否则像素与时间戳可能整体错配而无显式错误。

`iter_frames` 恒为 raw，不接受 track 参数；范围是墙钟秒闭区间，与导出的媒体毫秒半开区间不同。段级粗选保留区间起点所在段，再按逐帧时间戳精确过滤。范围筛选假定写入时间单调。

时间戳写入失败仍可发布视频，但解帧遇到缺失或空文件会抛 `FrameTimestampsMissing`，中断迭代，不静默跳段。时间戳仍需与同 run 的检测记录精确相等；不能先降为毫秒或用最近邻匹配代替。当前检查不等于已校验时间戳条数与视频帧数完全一致，解码短读会另抛失败。
[逐帧时间戳](../../app/storage/hls/_frame_timestamps.py) · [解帧与区间语义](../../app/storage/hls/_decode.py) · [离线调用](../../app/services/inference/offline/worker.py)

修改发布顺序、时间精度或边界时，核对 [HLS 单测](../../tests/test_storage_hls.py)、[导出测试](../../tests/test_hls_export.py) 与 [真实编码解帧往返](../../integration_tests/test_hls_frame_roundtrip.py)。往返脚本以合成素材和隔离存储根核对时间戳位级保真及像素帧号；它不替代调用侧同轨并发约束。
