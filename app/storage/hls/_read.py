"""读侧组合动作 —— 清单快照、轨道元信息、回放清单、媒体定位与原始帧段级选择。

    query_track(run, track)                 该轨完整已发布段 + 同源汇总 → TrackMeta
    build_playlist(run, track, uri_encoder) 浏览器回放 VOD 清单文本
    query_segment(run, track, start_ms)     已发布且文件存在的段路径
    query_init(run, track)                  该轨 init 段的**已校验存在**路径（缺则 InitMissing）

**清单只读一次**：`_read_snapshot` 把清单解析成 `TrackMeta` 和保留原始 EXTINF 秒值的
`_SegmentRow` 元组；`query_track`、`build_playlist`、导出与解码都从同一次读取派生。段集合、
墙钟范围、媒体时长与累计缺口必须同源，汇总计算不再读盘。

**空清单与损坏清单必须分开**：文件不存在 → 空轨；权限 / 设备等 `OSError` 原样抛；坏
EXTINF、悬空条目、非法段名、异轨条目、重复 `start_ms` → `PlaylistCorrupt`。空轨不区分
尚未产出 / 已回收，也不定义过期状态。

**「有哪些段」只由清单回答**，盘上有文件不算数：在途段与登记失败的段喂给下游是 hls.js
缓冲洞或 ffmpeg 静默截短（`docs/kb/DESIGN_SEGMENT_CONCAT.md` §5.3）。`query_track` 不逐个
探测段文件；`query_segment` 才在交付前确认文件存在。

依赖上界：stdlib + `app.types` + 同包 `_layout` / `_m3u8` / `_timeline` / `_vod`。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from app.types.run import RunIdentity

from . import _layout, _m3u8, _timeline, _vod
from ._m3u8 import PlaylistCorrupt
from .types import SegmentMeta, Track, TrackMeta, UriEncoder

logger = logging.getLogger(__name__)


class NoSegments(Exception):
    """该轨没有已发布段（空清单 / 只登记了头）。"""


class SegmentMissing(Exception):
    """段未登记在已发布清单中，或清单登记了但文件不在盘上。"""


class InitMissing(Exception):
    """缺该轨 init 段：fMP4 fragment 没有 codec init，无法解码 / 导出。"""


@dataclass(frozen=True)
class _SegmentRow:
    """清单里的一行：段键 + 原始 EXTINF 秒值（渲染与导出保留这个精度）。"""

    start_ms: int
    duration_s: float


@dataclass(frozen=True)
class _TrackSnapshot:
    """同一次清单读取派生的轨道快照与原始行。"""

    meta: TrackMeta
    rows: Tuple[_SegmentRow, ...]


def _read_snapshot(run: RunIdentity, track: str) -> _TrackSnapshot:
    """读一次清单，构造 `TrackMeta` 与保留原始时长的行元组。包内入口。

    Raises:
        ValueError: track 非法。
        PlaylistCorrupt: 清单内容不完整或含非法段身份。
        OSError: 清单读取失败（权限 / 目录 / 设备）。
    """
    _layout.require_track(track)
    playlist = _layout.playlist_path(run, track)

    rows: List[_SegmentRow] = []
    seen: set[int] = set()
    last_start_ms: Optional[int] = None
    for name, duration_s in _m3u8.entries(playlist):
        start_ms = _layout.parse_segment_start(name, track)
        if start_ms is None:
            raise PlaylistCorrupt(
                f"Playlist entry is not a {track} segment for {run}: {name!r}"
            )
        if start_ms in seen:
            raise PlaylistCorrupt(
                f"Duplicate segment start_ms {start_ms} in the {track} playlist for {run}"
            )
        seen.add(start_ms)
        if last_start_ms is not None and start_ms < last_start_ms:
            # 保留播放顺序，不重排：重排会让读侧算出的媒体落点与 fragment 里的 tfdt 对不上。
            logger.warning(
                "[storage.hls] %s playlist is not wall-clock ascending; preserving playback order: "
                "task_id=%s step_id=%s start_ms=%s previous=%s",
                track, run.task_id, run.step_id, start_ms, last_start_ms,
            )
        last_start_ms = start_ms
        rows.append(_SegmentRow(start_ms=start_ms, duration_s=duration_s))

    segments = tuple(
        SegmentMeta(
            start_ms=row.start_ms,
            duration_ms=int(round(row.duration_s * 1000)),
        )
        for row in rows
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

    return _TrackSnapshot(
        meta=TrackMeta(
            track=track,  # type: ignore[arg-type]
            segments=segments,
            wall_start_ms=wall_start_ms,
            wall_end_ms=wall_end_ms,
            media_duration_ms=media_duration_ms,
            gap_total_ms=gap_total_ms,
        ),
        rows=tuple(rows),
    )


def query_track(run: RunIdentity, track: str) -> TrackMeta:
    """该轨的完整已发布段列表与同源汇总；无清单 / 无段返回空轨。

    查询代表当时已发布内容的快照，不代表录制结束，也不逐个探测段文件。

    Raises:
        ValueError: track 非法。
        PlaylistCorrupt: 清单内容损坏。
        OSError: 清单读取失败。
    """
    return _read_snapshot(run, track).meta


def build_playlist(
    run: RunIdentity,
    track: str,
    *,
    uri_encoder: UriEncoder,
) -> str:
    """构造浏览器回放的 VOD 清单文本；URI 由上游 `uri_encoder` 决定。

    内部只读一次清单形成快照，再遍历已发布段；`uri_encoder(run, track, None)` 取 init URI，
    `uri_encoder(run, track, start_ms)` 取段 URI。领域不解释 token、不决定 HTTP 路由、不
    自行解析 run；回调异常原样上抛，不输出部分清单。

    Raises:
        NoSegments: 该轨没有已发布段。
        InitMissing: 缺该轨 init 段。
        ValueError: track 非法，或编码器返回的 URI 含控制字符 / 空值。
        PlaylistCorrupt: 清单损坏。
    """
    snapshot = _read_snapshot(run, track)
    if not snapshot.meta.segments:
        raise NoSegments(f"No {track} segments for {run}")
    query_init(run, track)

    init_uri = uri_encoder(run, track, None)
    entries = [
        _vod.VodEntry(
            uri=uri_encoder(run, track, row.start_ms),
            duration_s=row.duration_s,
            wall_ms=row.start_ms,
        )
        for row in snapshot.rows
    ]
    return _vod.render_vod(entries, init_uri=init_uri)


def query_segment(run: RunIdentity, track: str, start_ms: int) -> Path:
    """按受控身份定位一个**已发布且文件存在**的段路径。

    先确认 `start_ms` 属于清单里的已发布段，再检查文件；不接收用户文件路径，不替代上游
    鉴权。返回路径与随后打开文件之间仍有回收竞争。

    Raises:
        ValueError: track 非法。
        SegmentMissing: 段未登记，或已登记但文件缺失。
        PlaylistCorrupt: 清单损坏。
    """
    snapshot = _read_snapshot(run, track)
    if not any(row.start_ms == start_ms for row in snapshot.rows):
        raise SegmentMissing(
            f"Segment {start_ms} is not registered in the {track} playlist for {run}"
        )
    path = _layout.segment_path(run, track, start_ms)
    if not path.is_file():
        raise SegmentMissing(
            f"Segment {start_ms} is registered in the {track} playlist for {run} "
            f"but missing on disk"
        )
    return path


def query_init(run: RunIdentity, track: str) -> Path:
    """该轨 init 段的**已校验存在**路径。缺文件抛 `InitMissing`。

    判据是 `is_file()` 而不是 `exists()`：同名目录、悬空链接都不算 init。

    Raises:
        InitMissing: 文件不在盘上（首段仍在编码，或产物被回收）。
        ValueError: track 非法。
    """
    path = _layout.init_path(run, track)
    if not path.is_file():
        raise InitMissing(
            f"The {track} track's init segment is missing for task {run.task_id} "
            f"step {run.step_id}. The first segment is still transcoding; it is not "
            "available yet."
        )
    return path


def _select_rows(
    rows: Sequence[_SegmentRow],
    *,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
) -> List[_SegmentRow]:
    """按墙钟闭区间做段级裁剪；判据是段起始 ts，保持清单顺序。包内解码用。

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
