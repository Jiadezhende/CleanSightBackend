"""HLS 领域：按 RunIdentity 读写、播放、解帧与导出媒体。

每轨 {track}_segments.jsonl 保存有序 SegmentMeta（start_ms、duration_ms）。
查询返回 TrackMeta，媒体时间轴累计整数 ms；浏览器与导出按需生成 VOD。
原始逐帧时间戳仍存 .timestamps.f64，精确对应检测记录的 float64 秒值。
同一 (run, track) 的写入必须由调用方串行化。内部路径与文件格式不出包。
"""

from ._decode import FrameTimestampsMissing, iter_frames
from ._export import (
    ExportError,
    ExportExecutionError,
    ExportNoSegments,
    ExportRangeError,
    ExportRangeGapError,
    ExportSegmentMissing,
    export_clip,
    export_track,
)
from ._layout import TRACKS
from ._read import (
    InitMissing,
    NoSegments,
    SegmentIndexCorrupt,
    SegmentMissing,
    build_playlist,
    query_init,
    query_segment,
    query_track,
)
from ._timeline import EmptyTimelineError, MediaTimeline, build_timeline
from ._write import SegmentExists, insert_segment
from .types import (
    ClipExportResult,
    ExportResult,
    MediaRange,
    SegmentMeta,
    Track,
    TrackMeta,
    InitUriEncoder,
    SegmentUriEncoder,
)

__all__ = [
    "ClipExportResult",
    "EmptyTimelineError",
    "ExportError",
    "ExportExecutionError",
    "ExportNoSegments",
    "ExportRangeError",
    "ExportRangeGapError",
    "ExportResult",
    "ExportSegmentMissing",
    "InitMissing",
    "MediaRange",
    "MediaTimeline",
    "NoSegments",
    "SegmentIndexCorrupt",
    "SegmentExists",
    "SegmentMeta",
    "SegmentMissing",
    "FrameTimestampsMissing",
    "TRACKS",
    "Track",
    "TrackMeta",
    "InitUriEncoder",
    "SegmentUriEncoder",
    "build_playlist",
    "build_timeline",
    "export_clip",
    "export_track",
    "insert_segment",
    "iter_frames",
    "query_init",
    "query_segment",
    "query_track",
]
