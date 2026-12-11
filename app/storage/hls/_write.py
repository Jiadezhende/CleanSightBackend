"""本域的写侧动作：`insert_segment`（写一段）。

`insert_segment` 一次调用，从内存帧序列到 `hls/` 目录里一个可播的段：调用方交出
`Sequence[Frame]`，拿回这段的 `SegmentMeta`（墙钟起点 + 清单媒体时长）。中间五步（编码、
位置修补、索引、init、清单）全在层内，**没有一步漏到签名上**。

## 事务形态：路线 A（规范 `docs/kb/DESIGN_STORAGE_LAYER.md` §5）

    ① stage    在 {run}/hls/.stage_{track}_{start_ms}/ 里造产物
               └ 帧经 stdin 灌 ffmpeg，一次编码得 fragment + init（_fmp4.encode）
    ② adjust   读既有清单求累计 EXTINF → hex-patch fragment 的 tfdt（位置相关）
    ③ commit   按 W8 的顺序把 stage 里的东西搬进域目录并登记：
               sidecar → init → 段文件 → 清单条目
    任一步异常 → 删 stage、不 rename、不登记，原异常上抛

**必须分 stage**：段文件名一出现读侧就认为它是合法产物，原地编码会留下一个"文件在、但 tfdt
还没修补"的窗口。`.stage_` 开头既不匹配段名正则、也不是文件。

**commit 的顺序（三条写反都不报错）**：

    sidecar 先于段文件      反过来会留下「段可见但索引未就位」的窗口，离线反查此时拿不到 ts
    init 先于清单头         清单头里的 EXT-X-MAP 指着 init，指向一个不存在的文件 = 播放器直接报错
    段文件先于清单条目      清单有行无文件 = 播放器直接报错

**重复段直接拒绝**：同一 `(run, track, start_ms)` 已存在段文件或清单条目时抛 `SegmentExists`，
不覆盖、不返回幂等成功。重试只在失败清理后、目标名尚未出现时才有意义。

## 并发：**本域不持锁，串行由调用侧的队列构造**

前提是：**同一 `(run, track)` 的 `insert_segment` 串行调用**——即提交到同一条
`app.services.utils.task_queue.SerialTaskQueue`。

破了这条前提会怎样：两段并发进来会读到同一个累计 EXTINF → tfdt 碰撞 → 后段在播放器里覆盖
前段，**不报错、不卡顿，只是画面丢一截**。别改成层内加锁（互斥挡不住一个没停的写者）；代价
是这个不变式落在层外、门禁抓不到，所以写在这里。

不同 track、不同 run 之间互不冲突：两轨各写各的段、init 与清单，没有共享产物。

依赖上界：`app.types`（域货币 `Frame`）+ stdlib。
"""

from __future__ import annotations

import logging
import os
import shutil
from typing import Sequence

from app.types.frame import Frame
from app.types.run import RunIdentity

from . import _encode, _fmp4, _idx, _layout, _m3u8
from .types import SegmentMeta

logger = logging.getLogger(__name__)


class SegmentExists(Exception):
    """同一 `(run, track, start_ms)` 的段已存在；拒绝覆盖。"""


def insert_segment(
    run: RunIdentity,
    track: str,
    frames: Sequence[Frame],
) -> SegmentMeta:
    """把一段帧写成该 run 下 `track` 轨的一个 HLS 段，返回它的元信息。

    Args:
        run: 写入哪个 run。只建 `{run}/hls/` 这一级，run 目录不在即 `FileNotFoundError`
            （回收后的迟到写入在此失败）。
        track: `"raw"` 或 `"processed"`。**无默认值**——写错轨不会报错，只是回放时
            两条轨的画面串了（两轨各自独立、都合法）。
        frames: 该段的帧序列，按时间升序。段的起始时刻取首帧 ts。

    Returns:
        `SegmentMeta(start_ms, duration_ms)` —— 段键与清单媒体时长。完整身份由外部的
        `run`、本函数的 `track` 和 `start_ms` 组合得到。

    Raises:
        ValueError: track 非法，`frames` 为空（空段是调用方算错了批次，不当成功），
            或段内帧尺寸不一致。
        SegmentExists: 同一 `(run, track, start_ms)` 已有段文件或清单条目。
        PlaylistCorrupt: 既有清单损坏；不按 0 累计 tfdt，也不发布本段。
        OSError: 建目录 / 落盘失败。
        subprocess.CalledProcessError | subprocess.TimeoutExpired | FileNotFoundError:
            ffmpeg 非零退出 / 超时 / 机器上没有 ffmpeg。
        RuntimeError: ffmpeg 报成功却没产出，或 tfdt 改写失败。

    失败要不要重试是调用方的策略；本层只保证如实抛出，且失败时域目录里不多一个产物。
    两档失败的处置刻意不同：**tfdt 改写失败整段作废**（tfdt 没修好的 fragment 进了清单会
    覆盖前段的画面，且它只在 fragment 结构与预期不符时发生，属系统性问题）；**sidecar 写
    失败只 warning**（它只服务离线反查，读侧本就把缺 sidecar 视为该段不可反查）。
    """
    _layout.require_track(track)
    if not frames:
        raise ValueError(f"frames 为空，无法生成段: {run} track={track}")

    start_ts = frames[0].timestamp
    start_ms = _layout.ts_to_ms(start_ts)
    segment_name = _layout.segment_name(track, start_ms)
    playlist = _layout.playlist_path(run, track)

    # 重复段在编码前就拒绝：不覆盖、不把同名段当成幂等成功。
    if os.path.lexists(_layout.segment_path(run, track, start_ms)):
        raise SegmentExists(f"Segment already exists: {segment_name} for {run}")
    if _m3u8.has_entry(playlist, segment_name):
        raise SegmentExists(
            f"Segment already registered in the {track} playlist: {segment_name} for {run}"
        )

    # 编码帧率与媒体时长同源：ffmpeg -framerate 用它、EXTINF 用它、tfdt 由 EXTINF 累加而来。
    fps = _encode.effective_fps(frames)
    duration_s = _encode.media_duration(len(frames), fps)

    # create=True 只在这里做一次，顺带把 hls/ 建出来（域名白名单在 `_root` 那步校验）
    segment_target = _layout.segment_path(run, track, start_ms, create=True)
    init_target = _layout.init_path(run, track)

    stage = _layout.stage_dir(run, track, start_ms)
    # 入口清一次即幂等：同键重试会复用同一个目录名，不清则上次的半成品还在里面
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()

    try:
        # ① stage —— 锁外的重活：帧经 stdin 一次编码成 fMP4，产物全在 stage 里，读侧看不见
        fragment, init = _fmp4.encode(stage, frames, fps)

        # ② adjust —— 位置相关的最后修补：本段在媒体轴上的落点 = 此前所有 EXTINF 之和。
        # 必须在把本段条目追加进清单**之前**读，此刻清单恰好只含 0..N-1 段。
        offset_s = _m3u8.total_duration(playlist)
        if offset_s > 0.0:  # 首段落点本就是 0，无需改写
            if not _fmp4.patch_tfdt(fragment, _fmp4.seconds_to_ticks(offset_s)):
                raise RuntimeError(
                    f"tfdt 改写失败，整段作废（fragment 结构与预期不符）: {segment_target.name}"
                )

        # ③ commit —— 顺序即 W8，三条写反都不报错
        if track == "raw":
            # 只有 raw 轨产出 sidecar：processed 是渲染结果、离线不消费
            try:
                _idx.write(
                    _layout.sidecar_path(run, track, start_ms),
                    [frame.timestamp for frame in frames],
                )
            except OSError as e:
                logger.warning(
                    "[storage.hls] sidecar 写入失败，该段离线不可反查（视频照常落盘）: %s", e
                )

        if not init_target.exists():
            # 每 track 首次写入落盘；已存在则丢弃 stage 里那份 —— 同 track 同摄像头、
            # 同编码参数，SPS/PPS 一致，换成新的没有收益，却会让已发布的清单换 init
            os.replace(init, init_target)

        os.replace(fragment, segment_target)
        _m3u8.append(playlist, _layout.init_name(track), duration_s, segment_target.name)
    finally:
        # 成功路径留下的是 ffmpeg 日志与它自己那份 index.m3u8；失败路径留下半成品。
        # 两种都该走，故放 finally 而不是 except。
        shutil.rmtree(stage, ignore_errors=True)

    logger.info(
        "[storage.hls] 段已落盘: task_id=%s step_id=%s %s frames=%d duration=%.3fs fps=%.2f",
        run.task_id, run.step_id, segment_name, len(frames), duration_s, fps,
    )
    return SegmentMeta(start_ms=start_ms, duration_ms=int(round(duration_s * 1000)))
