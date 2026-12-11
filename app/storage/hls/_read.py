"""读取每轨段索引，生成唯一 TrackMeta 快照并提供回放与媒体定位。

段顺序来自索引；只在交付文件时检查文件是否存在。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Optional, Sequence

from app.types.run import RunIdentity

from . import _layout, _segment_index, _timeline, _m3u8
from ._segment_index import SegmentIndexCorrupt
from .types import Track, SegmentMeta, TrackMeta, InitUriEncoder, SegmentUriEncoder

logger = logging.getLogger(__name__)


class NoSegments(Exception):
    """该轨没有已发布段（空段索引）。"""


class SegmentMissing(Exception):
    """段未登记在已发布段索引中，或段索引登记了但文件不在盘上。"""


class InitMissing(Exception):
    """缺该轨 init 段：fMP4 fragment 没有 codec init，无法解码 / 导出。"""


def query_track(run: RunIdentity, track: Track) -> TrackMeta:
    """读取一次已发布段索引并计算轨道摘要；缺索引返回空轨，坏索引抛错。"""
    segments = _segment_index.read(_layout.segment_index_path(run, track))
    for previous, current in zip(segments, segments[1:]):
        if current.start_ms < previous.start_ms:
            logger.warning(
                "[storage.hls] %s index is not wall-clock ascending; preserving playback order: "
                "task_id=%s step_id=%s start_ms=%s previous=%s",
                track, run.task_id, run.step_id, current.start_ms, previous.start_ms,
            )
    if segments:
        wall_start_ms = min(seg.start_ms for seg in segments)
        wall_end_ms = max(seg.start_ms + seg.duration_ms for seg in segments)
        media_duration_ms = sum(seg.duration_ms for seg in segments)
        gap_total_ms = _timeline.gap_total_ms(segments)
    else:
        wall_start_ms = None
        wall_end_ms = None
        media_duration_ms = 0
        gap_total_ms = 0

    return TrackMeta(
        track=track,
        segments=segments,
        wall_start_ms=wall_start_ms,
        wall_end_ms=wall_end_ms,
        media_duration_ms=media_duration_ms,
        gap_total_ms=gap_total_ms,
    )


def build_playlist(
    run: RunIdentity,
    track: Track,
    *,
    init_uri_encoder: InitUriEncoder,
    segment_uri_encoder: SegmentUriEncoder,
) -> str:
    """读一次段索引并构造带 PDT 的 VOD；两类 URI 编码器由调用方显式提供。"""
    snapshot = query_track(run, track)
    if not snapshot.segments:
        raise NoSegments(f"No {track.value} segments for {run}")
    query_init(run, track)
    renderer = _m3u8.PlaylistRenderer(
        init_uri=init_uri_encoder(run, track),
        uri_encoder=lambda start_ms: segment_uri_encoder(run, track, start_ms),
    )
    return renderer.render(snapshot.segments, include_program_date_time=True)


def query_segment(run: RunIdentity, track: Track, start_ms: int) -> Path:
    """按受控身份定位一个**已发布且文件存在**的段路径。

    先确认 `start_ms` 属于段索引里的已发布段，再检查文件；不接收用户文件路径，不替代上游
    鉴权。返回路径与随后打开文件之间仍有回收竞争。

    Raises:
        ValueError: track 非法。
        SegmentMissing: 段未登记，或已登记但文件缺失。
        SegmentIndexCorrupt: 段索引损坏。
    """
    snapshot = query_track(run, track)
    if not any(row.start_ms == start_ms for row in snapshot.segments):
        raise SegmentMissing(
            f"Segment {start_ms} is not registered in the {track.value} segment index for {run}"
        )
    path = _layout.segment_path(run, track, start_ms)
    if not path.is_file():
        raise SegmentMissing(
            f"Segment {start_ms} is registered in the {track.value} segment index for {run} "
            f"but missing on disk"
        )
    return path


def query_init(run: RunIdentity, track: Track) -> Path:
    """该轨 init 段的**已校验存在**路径。缺文件抛 `InitMissing`。

    判据是 `is_file()` 而不是 `exists()`：同名目录、悬空链接都不算 init。

    Raises:
        InitMissing: 文件不在盘上（首段仍在编码，或产物被回收）。
        ValueError: track 非法。
    """
    path = _layout.init_path(run, track)
    if not path.is_file():
        raise InitMissing(
            f"The {track.value} track's init segment is missing for task {run.task_id} "
            f"step {run.step_id}. The first segment is still transcoding; it is not "
            "available yet."
        )
    return path


def select_segments(
    rows: Sequence[SegmentMeta],
    *,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
) -> List[SegmentMeta]:
    """按墙钟闭区间做段级裁剪；判据是段起始 ts，保持段索引顺序。包内解码用。

    `None` 表示该侧不设限。起点落在段中部时保留包含它的那一段；终点按段起始筛选。
    """
    if not rows:
        return []

    lo = 0
    if start_ts is not None:
        key = start_ts * 1000
        containing = [index for index, row in enumerate(rows) if row.start_ms <= key]
        lo = containing[-1] if containing else 0

    hi = len(rows) - 1
    if end_ts is not None:
        key = end_ts * 1000
        containing = [index for index, row in enumerate(rows) if row.start_ms <= key]
        hi = containing[-1] if containing else -1

    if lo > hi:
        return []
    return list(rows[lo : hi + 1])
