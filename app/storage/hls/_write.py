"""串行写入一段：编码 → 修补 tfdt → sidecar/init/段文件 → 追加段索引。

同一 (run, track) 由调用方串行化。段时长为整数 ms，索引登记是发布点。
编码和修补失败只清理 stage；登记失败可能留下未发布的产物。
"""

from __future__ import annotations

import logging
import os
import shutil
from typing import Sequence

from app.types.frame import Frame
from app.types.run import RunIdentity

from . import _encode, _fmp4, _idx, _layout, _segment_index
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
        `SegmentMeta(start_ms, duration_ms)` —— 段键与整数毫秒媒体时长。完整身份由外部的
        `run`、本函数的 `track` 和 `start_ms` 组合得到。

    Raises:
        ValueError: track 非法，`frames` 为空（空段是调用方算错了批次，不当成功），
            或段内帧尺寸不一致。
        SegmentExists: 同一 `(run, track, start_ms)` 已有段文件或段索引条目。
        SegmentIndexCorrupt: 既有段索引损坏；不按 0 累计 tfdt，也不发布本段。
        OSError: 建目录 / 落盘失败。
        subprocess.CalledProcessError | subprocess.TimeoutExpired | FileNotFoundError:
            ffmpeg 非零退出 / 超时 / 机器上没有 ffmpeg。
        RuntimeError: ffmpeg 报成功却没产出，或 tfdt 改写失败。

    失败要不要重试是调用方的策略；本层如实抛出；登记失败时已就位的媒体可能保留，但不进入段索引。
    两档失败的处置刻意不同：**tfdt 改写失败整段作废**（tfdt 没修好的 fragment 进入播放会
    覆盖前段的画面，且它只在 fragment 结构与预期不符时发生，属系统性问题）；**sidecar 写
    失败只 warning**（它只服务离线反查，读侧本就把缺 sidecar 视为该段不可反查）。
    """
    _layout.require_track(track)
    if not frames:
        raise ValueError(f"frames 为空，无法生成段: {run} track={track}")

    start_ts = frames[0].timestamp
    start_ms = _layout.ts_to_ms(start_ts)
    segment_name = _layout.segment_name(track, start_ms)
    index = _layout.segment_index_path(run, track)
    segments = _segment_index.read(index)

    # 重复段在编码前就拒绝：不覆盖、不把同名段当成幂等成功。
    if os.path.lexists(_layout.segment_path(run, track, start_ms)):
        raise SegmentExists(f"Segment already exists: {segment_name} for {run}")
    if any(seg.start_ms == start_ms for seg in segments):
        raise SegmentExists(
            f"Segment already registered in the {track} segment index: {segment_name} for {run}"
        )

    # 编码帧率与媒体时长同源：fps 传给 ffmpeg；duration_ms 同时用于索引、VOD 和 tfdt 累计。
    fps, duration_ms = _encode.timing(frames)
    # TODO 目前采用了段级统一fps，另外需要存一个索引文件，把帧号与detection结果对应。你可以考虑下有没有更好的编码方式。
    # create=True 只在这里做一次，顺带把 hls/ 建出来（域名白名单在 `_root` 那步校验）
    segment_target = _layout.segment_path(run, track, start_ms, create=True)
    init_target = _layout.init_path(run, track)

    # TODO 这里初始化目录的职责怎么又上浮到write里了？和segment_path风格不同，请确定这部分职责归谁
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
