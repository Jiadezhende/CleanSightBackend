"""hls 域对外收发的数据形状 —— 轨道快照、媒体区间与导出结果。

    Track        本轮支持的轨道词汇：raw / processed
    SegmentMeta  一个已发布段：墙钟起点 + 媒体时长（ms）
    TrackMeta    一条轨的已发布段快照与同源汇总
    MediaRange   媒体轴半开区间
    ExportResult / ClipExportResult  导出产物与裁剪元数据

**段没有独立身份对象**：完整身份由外部 `RunIdentity`、所属 `TrackMeta.track` 和
`SegmentMeta.start_ms` 组合得到。域内定位也直接收 `track + start_ms`，不另建
`SegmentRef` / `SegmentIdentity`。只有完整身份需要在多个模块间独立流转时，再评估是否
用组合值对象封装。

本模块只放对外契约，且是子包的底：stdlib + `app.types.run`，不 import 同包任何模块。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Optional, Tuple

from app.types.run import RunIdentity

class Track(str, Enum):
    RAW = "raw"
    PROCESSED = "processed"


TRACKS: tuple[Track, ...] = tuple(Track)


@dataclass(frozen=True)
class SegmentMeta:
    """一个已发布段：段首帧采集墙钟（epoch ms）+ 索引登记的媒体时长（ms）。

    `start_ms` 同时是段在 `(run, track)` 内的定位键，不是媒体轴位置。`duration_ms` 是编码 timing
    一次舍入后的整数毫秒，索引、媒体轴和 tfdt 累计共用它；只在协议输出时转为秒，不能用相邻段起点差替代。
    """

    start_ms: int
    duration_ms: int


@dataclass(frozen=True)
class TrackMeta:
    """一条轨的已发布段快照与同源汇总。

    调用方从 `segments` 取待播放段，不再为同一份数据分别查询摘要和段列表。`segments`
    保持索引播放顺序；`segment_count` 由 `len(segments)` 得到，不另存字段。
    `wall_start_ms` / `wall_end_ms` 是索引读取时本轨已发布段的最早 / 最晚墙钟边界
    （段尾 = 起点 + 时长），空轨为 `None`；`media_duration_ms` 与 `gap_total_ms` 空轨为 0。
    构造方负责保证汇总值与 `segments` 一致。
    """

    track: Track
    segments: Tuple[SegmentMeta, ...]
    wall_start_ms: Optional[int]
    wall_end_ms: Optional[int]
    media_duration_ms: int
    gap_total_ms: int


@dataclass(frozen=True)
class MediaRange:
    """媒体轴半开区间 `[start_ms, end_ms)`，相对整条轨媒体原点。

    `0 <= start_ms < end_ms` 是调用方必须满足的约束；导出入口会校验并抛
    `ExportRangeError`，值对象本身不重复抛。
    """

    start_ms: int
    end_ms: int


# 两类资源分别编码，不使用空段键表示 init。
InitUriEncoder = Callable[[RunIdentity, Track], str]
SegmentUriEncoder = Callable[[RunIdentity, Track, int], str]


@dataclass(frozen=True)
class ExportResult:
    """导出文件及本次素材快照的段数。"""

    output_path: Path
    size_bytes: int
    n_source_segments: int


@dataclass(frozen=True)
class ClipExportResult(ExportResult):
    """裁剪后的墙钟端点与媒体时长，来自同一次选段。"""

    start_wall_ms: int
    end_wall_ms: int
    duration_ms: int
