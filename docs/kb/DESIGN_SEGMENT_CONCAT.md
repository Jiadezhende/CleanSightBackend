> 更新时间：2026-11-30
> 依据来源：Windows FFmpeg n7.1.4-9 实测记录、当前代码
> 可信级别：实测结论限于当时素材与版本。现状以仓库代码为准

# 分段 fMP4 拼接：选路看两条轴，验收看内容

## 1. fragment 依赖同轨 init

本项目复用一份轨道 init。它携带 codec、track 和 timescale，fragment 携带媒体样本。选拼接方式前先问段能否单独解封装，再问前置 init 后能否按字节组成同一条流。

## 2. 两条正交的轴

`-f concat` demuxer 为清单每项开启独立解封装上下文，init 里的轨道信息不会传给下一项。把 init 放在第一行也会失败。
`concat:` / `concatf:` 协议拼接各项字节，然后作为同一 MP4 输入解封装。HLS demuxer 则通过 `EXT-X-MAP` 取同轨 init，再读取各 fragment。

## 3. 落盘容器服务于播放器

现役格式为 fMP4 fragment 加按轨复用的 init，已验证兼容 hls.js / MSE、HLS demuxer 及字节拼接。
曾试过独立普通 MP4 分段，hls.js 按段播放出现 `fragParsingError`。更换容器时先验证浏览器回放及现有两条 FFmpeg 消费路径。
[编码器兼容说明](../../app/storage/hls/_fmp4.py) · [HLS 两套时间轴](DESIGN_HLS_TIMELINE.md)

## 4. 按消费者选拼接路径

| 消费者 | 现役选择 | 适用条件 |
|---|---|---|
| 浏览器回放 | 带 HTTP 媒体 URI 的 VOD 清单 | 播放器按清单加载各段与 init |
| 整轨导出、区间裁剪 | 同目录 VOD 清单，用 `EXT-X-MAP` 引用 init | 段目录可写、清单随调用清理，命令长度与段数无关 |
| 离线按帧号取像素 | `concat:` 拼同轨 init 和单段 fragment | 段内从帧号零开始，避免时间 seek 改变帧号起点 |

`concat:` 的参数随段数和路径增长，Windows 要以实际命令长度评估上限。`concatf:` 可把长列表放在独立文件，但 Windows 实测要求文件内使用正斜杠。stdin 清单中的绝对 URI 也受这个限制。
现役同目录清单使用裸文件名，避开绝对路径的跨平台差异。

取一组连续段时，Windows 实测 HLS demuxer 和 `concat:` 都将首段媒体起点归零，可用「目标媒体位置减子集首段位置」算输出侧裁剪偏移。
FFmpeg 时间轴来自 fragment 的 `tfdt` 和样本时长，改写 `EXTINF` 不会修复错误的片段时间戳。
[整轨导出](../../app/services/lab/step_exporter.py) · [裁剪](../../app/services/lab/clip_builder.py) · [按帧取像素](../../app/storage/hls/_decode.py)

## 5. 产物验收与失败模式

### 5.1 空壳产物

`-f concat` 清单包含 init 时，实测可返回 0 并产出结构可读的 261 字节 MP4，里面没有媒体流。验收时用 `ffprobe` 确认存在预期视频流。
时间裁剪当前在 FFmpeg 输出侧 seek，旧实现说明记录了挪到输入侧时的同类空壳现象，尚待复验。

### 5.2 LIVE 清单不结束

将录制中的清单直接喂给 FFmpeg，会等待未来的段直到超时。离线处理要生成带 `EXT-X-ENDLIST` 的 VOD 清单，并让调用方用超时报告失败。
[VOD 生成器](../../app/services/utils/vod_playlist.py)

### 5.3 坏段或未登记段会静默截短

Windows 实测取 6 秒、10 fps 的 `testsrc`，生成三个 2 秒的 fragment，然后把中段换成 4,000 字节的随机数据。FFmpeg 退出码为 0，无错误输出，产物可播但只有 2 秒。加 `-xerror` 仍然如此。
目录扫描还可能把未登记、未写完的段交给 FFmpeg，因此素材集合以 [HLS 清单](DESIGN_HLS_TIMELINE.md#5-段集合只由清单回答) 为准。

要检出静默截短，用 `ffprobe` 将产物时长与预期比较，容差按帧间隔和封装精度确定。整轨预期是快照清单的 `EXTINF` 之和，裁剪预期按所选窗口及轨尾截断计算。
**当前两个 Lab 调用点均只检查 FFmpeg 退出状态和文件属性能否读取，尚无媒体流与实测时长校验。**
[整轨导出](../../app/services/lab/step_exporter.py) · [裁剪](../../app/services/lab/clip_builder.py)

## 6. 验证与来源

改选段、清单或 FFmpeg 输入方式时，至少用三个相邻片段做一次健康基线，再分别检查中段损坏、清单无结束标记、仅有 init 信息的输入。比对退出状态、视频流与产物时长。路径调整时同时验证 Windows 清单路径。
[段枚举实现](../../app/storage/hls/_read.py) · [VOD 清单测试](../../tests/test_utils_vod_playlist.py)
