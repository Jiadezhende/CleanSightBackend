"""串行写入一段：编码 → 修补 tfdt → 逐帧时间戳/init/段文件 → 追加段索引。

同一 (run, track) 由调用方串行化。段时长为整数 ms，索引登记是发布点。
编码和修补失败只清理 stage；登记失败可能留下未发布的产物。
"""

from __future__ import annotations

import logging
import math
import os
import shutil
from fractions import Fraction
from typing import Sequence

from app.storage.utils import fs as _fs
from app.types.frame import Frame
from app.types.run import RunIdentity

from . import _fmp4, _frame_timestamps, _layout, _segment_index
from .types import Track, SegmentMeta

logger = logging.getLogger(__name__)


class SegmentExists(Exception):
    """同一 `(run, track, start_ms)` 的段已存在；拒绝覆盖。"""


def _segment_start_ms(timestamp: float) -> int:
    """首帧墙钟秒 → 段键毫秒；按 float 精确值向下取整，段键不得晚于首帧。

    不能用 int(timestamp * 1000)：浮点乘法可能先向上舍入，破坏解帧粗选的定位约束。
    """
    return math.floor(Fraction(timestamp) * 1000)


def insert_segment(
    run: RunIdentity,
    track: Track,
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
        `SegmentMeta(start_ms, duration_ms)` —— 段键与整数毫秒媒体时长。完整身份由外部的
        `run`、本函数的 `track` 和 `start_ms` 组合得到。

    Raises:
        ValueError:`frames` 为空（空段是调用方算错了批次，不当成功），
            或段内帧尺寸不一致。
        SegmentExists: 同一 `(run, track, start_ms)` 已有段文件或段索引条目。
        SegmentIndexCorrupt: 既有段索引损坏；不按 0 累计 tfdt，也不发布本段。
        OSError: 建目录 / 落盘失败。
        subprocess.CalledProcessError | subprocess.TimeoutExpired | FileNotFoundError:
            ffmpeg 非零退出 / 超时 / 机器上没有 ffmpeg。
        RuntimeError: ffmpeg 报成功却没产出，或 tfdt 改写失败。

    失败要不要重试是调用方的策略；本层如实抛出；登记失败时已就位的媒体可能保留，但不进入段索引。
    两档失败的处置刻意不同：**tfdt 改写失败整段作废**（tfdt 没修好的 fragment 进入播放会
    覆盖前段的画面，且它只在 fragment 结构与预期不符时发生，属系统性问题）；**逐帧时间戳写
    失败只 warning**（它只服务离线反查，读侧本就把缺逐帧时间戳 视为该段不可反查）。
    """
    if not frames:
        raise ValueError(f"frames 为空，无法生成段: {run} track={track.value}")

    start_ts = frames[0].timestamp
    start_ms = _segment_start_ms(start_ts)
    segment_name = _layout.segment_name(track, start_ms)
    index = _layout.segment_index_path(run, track)
    segments = _segment_index.read(index)

    # 重复段在编码前就拒绝：不覆盖、不把同名段当成幂等成功。
    if os.path.lexists(_layout.segment_path(run, track, start_ms)):
        raise SegmentExists(f"Segment already exists: {segment_name} for {run}")
    if any(seg.start_ms == start_ms for seg in segments):
        raise SegmentExists(
            f"Segment already registered in the {track.value} segment index: {segment_name} for {run}"
        )

    # 编码帧率与媒体时长同源：fps 传给 ffmpeg；duration_ms 同时用于索引、VOD 和 tfdt 累计。
    fps, duration_ms = _fmp4.timing(frames)
    # 只创建 HLS 域这一级；run 被回收后不得重建父目录。
    _fs.ensure_dir(_layout.domain_dir(run))
    segment_target = _layout.segment_path(run, track, start_ms)
    init_target = _layout.init_path(run, track)

    stage = _layout.stage_dir(run, track, start_ms)
    # 入口清一次即幂等：同键重试会复用同一个目录名，不清则上次的半成品还在里面
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()

    try:
        # ① stage —— 锁外的重活：帧经 stdin 一次编码成 fMP4，产物全在 stage 里，读侧看不见
        fragment, init = _fmp4.encode(stage, frames, fps)

        # ② adjust —— 位置相关的最后修补：本段在媒体轴上的落点 = 此前所有 duration_ms 之和。
        # 必须在把本段条目追加进索引**之前**读，此刻索引恰好只含 0..N-1 段。
        offset_ms = sum(seg.duration_ms for seg in segments)
        if offset_ms > 0:  # 首段落点本就是 0，无需改写
            if not _fmp4.patch_tfdt(fragment, _fmp4.milliseconds_to_ticks(offset_ms)):
                raise RuntimeError(
                    f"tfdt 改写失败，整段作废（fragment 结构与预期不符）: {segment_target.name}"
                )

        # ③ commit —— 顺序即 W8，三条写反都不报错
        if track == Track.RAW:
            # 只有 raw 轨产出逐帧时间戳：processed 是渲染结果、离线不消费
            try:
                _frame_timestamps.write(
                    _layout.frame_timestamps_path(run, track, start_ms),
                    [frame.timestamp for frame in frames],
                )
            except OSError as e:
                logger.warning(
                    "[storage.hls] 逐帧时间戳写入失败，该段离线不可反查（视频照常落盘）: %s", e
                )

        if not init_target.exists():
            # 每 track 首次写入落盘；已存在则丢弃 stage 里那份 —— 同 track 同摄像头、
            # 同编码参数，SPS/PPS 一致，换成新的没有收益，却会让已发布的清单换 init
            os.replace(init, init_target)

        os.replace(fragment, segment_target)
        _segment_index.append(index, SegmentMeta(start_ms, duration_ms))
    finally:
        # 成功路径留下的是 ffmpeg 日志与它自己那份 index.m3u8；失败路径留下半成品。
        # 两种都该走，故放 finally 而不是 except。
        shutil.rmtree(stage, ignore_errors=True)

    logger.info(
        "[storage.hls] 段已落盘: task_id=%s step_id=%s %s frames=%d duration=%.3fs fps=%.2f",
        run.task_id, run.step_id, segment_name, len(frames), duration_ms / 1000, fps,
    )
    return SegmentMeta(start_ms=start_ms, duration_ms=duration_ms)
