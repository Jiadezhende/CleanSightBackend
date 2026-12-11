"""媒体轴：一条轨的段序列展开成可定位的时间轴，以及墙钟↔媒体的双向换算。

    meta = hls.query_track(run, hls.Track.RAW)       # 读段索引形成的快照（`_read.py`）
    tl = hls.build_timeline(meta)            # 纯计算，不碰盘
    tl.wall_ms_at(12_345)                    # 媒体刻度 → 绝对墙钟
    tl.media_ms_at(ts_ms)                    # 绝对墙钟 → 媒体刻度（告警标记落点用它）

**媒体轴是压紧的墙钟**：断流那段时间在它上面宽度为零。所以「首段墙钟 + 媒体刻度」这个换算
只在从没断过流时成立，别在调用侧自己凑——换算要段索引，只有本模块有。推导与三个同源表示见
`docs/update/20260919_VIDEO_TIMEBASE_SELECTION.md` §1、§5.3。

**「多大的空隙算断流」不是盘上事实，是本层的导出契约**：区间导出拒绝跨真实断流的区间，
`TrackMeta.gap_total_ms` 按同一判据累计。阈值与判定在本文件，导出与快照共享，别在调用侧
另立一套。逐缺口不对外公开：HTTP 只给累计值，区间导出在域内自行检查。

空轨：`duration_ms == 0`、`bool(tl) is False`；`wall_ms_at` / `media_ms_at` 抛
`EmptyTimelineError`，不伪造 0 时间。

依赖上界：stdlib + `.types`（本模块不碰盘）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, List, Optional, Sequence, Tuple

from .types import SegmentMeta, Track, TrackMeta


class EmptyTimelineError(Exception):
    """空轨没有可换算的媒体时刻；调用方应先判断 `bool(timeline)`。"""


@dataclass(frozen=True)
class PlacedSegment:
    """一个段 + 它在媒体轴上的起点（ms）。内部计算类型，不出包。"""

    segment: SegmentMeta
    media_start_ms: int

    @property
    def media_end_ms(self) -> int:
        return self.media_start_ms + self.segment.duration_ms

    @property
    def wall_start_ms(self) -> int:
        return self.segment.start_ms

    @property
    def wall_end_ms(self) -> int:
        """段尾墙钟 = 段起点 + duration_ms。

        **不能用"下一段起点"代替**：那会把断流停顿算进段长，而这个差值正是判空洞要的量。
        """
        return self.wall_start_ms + self.segment.duration_ms

    def wall_ms_at(self, media_ms: int) -> int:
        """段内某个媒体刻度对应的绝对墙钟（线性插值，误差 ≤ 一帧）。"""
        return self.wall_start_ms + (media_ms - self.media_start_ms)

    def media_ms_at(self, wall_ms: int) -> int:
        """段内某个墙钟对应的媒体刻度（上式的逆）。"""
        return self.media_start_ms + (wall_ms - self.wall_start_ms)


class MediaTimeline:
    """一条轨的段序列在媒体轴上的展开。由 `build_timeline` 构造。

    `placed`、`select`、`media_offset_ms` 供包内导出协作使用，不是 facade 的独立入口。
    刻度一律**相对整条轨的原点**，取子集后也不重新归零——否则调用方手上那个绝对刻度就
    没法直接相减。逐段落点与选段是包内细节，对外只有换算。
    """

    def __init__(self, track: Track, placed: Sequence[PlacedSegment]):
        self.track = track
        self.placed: Tuple[PlacedSegment, ...] = tuple(placed)

    # -------- 容器 --------

    def __len__(self) -> int:
        return len(self.placed)

    def __bool__(self) -> bool:
        return bool(self.placed)

    @property
    def duration_ms(self) -> int:
        """媒体轴总长（Σ duration_ms）—— 与 `<video>.duration` 同源。空轨为 0。"""
        return self.placed[-1].media_end_ms if self.placed else 0

    # -------- 换算 --------

    def wall_ms_at(self, media_ms: int) -> int:
        """媒体刻度 → 绝对墙钟。超出范围时贴到最近的一端。

        Raises:
            EmptyTimelineError: 空轨没有可换算的时刻。
        """
        if not self.placed:
            raise EmptyTimelineError("Cannot convert media time on an empty track")
        for placed in self.placed:
            if media_ms < placed.media_end_ms:
                return placed.wall_ms_at(max(media_ms, placed.media_start_ms))
        last = self.placed[-1]
        return last.wall_ms_at(last.media_end_ms)

    def media_ms_at(self, wall_ms: int) -> int:
        """绝对墙钟 → 媒体刻度。超出范围时贴到最近的一端。

        **落进空洞的墙钟吸附到下一段的段首**：那段时间在媒体轴上不存在，宽度为零，没有
        "对应刻度"可言；吸到下一段段首是唯一不撒谎的选择（不会声称某一帧拍于空洞之中）。

        Raises:
            EmptyTimelineError: 空轨没有可换算的时刻。
        """
        if not self.placed:
            raise EmptyTimelineError("Cannot convert wall time on an empty track")
        first = self.placed[0]
        if wall_ms < first.wall_start_ms:
            return 0
        for placed in self.placed:
            if placed.wall_start_ms <= wall_ms < placed.wall_end_ms:
                return placed.media_ms_at(wall_ms)
        last = self.placed[-1]
        if wall_ms >= last.wall_end_ms:
            return self.duration_ms
        # 墙钟落在空洞里：按播放顺序吸附到其后第一段的段首。
        for placed in self.placed:
            if placed.wall_start_ms > wall_ms:
                return placed.media_start_ms
        return self.duration_ms

    # -------- 包内选段 --------

    def select(self, start_media_ms: int, end_media_ms: int) -> "MediaTimeline":
        """与 `[start_media_ms, end_media_ms)` 相交的那些段，坐标不变。"""
        return MediaTimeline(
            self.track,
            [
                placed
                for placed in self.placed
                # 标准区间相交：a_start < b_end AND a_end > b_start
                if placed.media_start_ms < end_media_ms
                and placed.media_end_ms > start_media_ms
            ],
        )

    def media_offset_ms(self, media_ms: int) -> int:
        """相对本窗口首段起点的偏移 —— 交给 ffmpeg `-ss` 的就是这个数。

        取子集时 ffmpeg 会把首段的 `tfdt` 归一到 0（实测：绝对落点 100s 的子集照样得到
        `start_time=0`），所以偏移是纯减法，不需要知道整条轨的原点在哪。
        """
        return media_ms - self.placed[0].media_start_ms


def build_timeline(meta: TrackMeta) -> MediaTimeline:
    """由轨道快照纯计算生成媒体轴；不读盘，不再取第二份真源。"""
    placed: List[PlacedSegment] = []
    cursor_ms = 0
    for segment in meta.segments:
        placed.append(PlacedSegment(segment=segment, media_start_ms=cursor_ms))
        cursor_ms += segment.duration_ms
    return MediaTimeline(meta.track, placed)


# ---------------------------------------------------------------------------
# 断流判定：相邻段的墙钟空隙超过阈值即算一次真实录制停顿
# ---------------------------------------------------------------------------

# 判为"真实录制停顿"的相邻段间隙下限。
#
# **保守护栏，不是精确判据。** 下界：正常段边界的残差是帧间隔量级——`EXTINF = N/eff_fps` 比
# 段的墙钟跨度多整一个帧间隔，正好抵掉跨边界那一次，于是残差是「本次帧间隔 − 段内平均帧间
# 隔」，典型 ≈0、尾部几十 ms。上界：能触发重连的断流 = decoder 进程退出 → 健康检查发现
# （`check_interval` 1s 内）→ respawn → RTSP 重连，量级是秒。
#
# 0.5s 落在这一到两个数量级的空当里，且**不随段长或 fps 变**。精确判据要等空洞轮
# （那时 health_monitor 会声明断点真值）。
GAP_THRESHOLD_MS = 500


def _wall_gap(cur: PlacedSegment, nxt: PlacedSegment) -> int:
    return nxt.wall_start_ms - cur.wall_end_ms


def gap_total_ms(segments: Sequence[SegmentMeta]) -> int:
    """按相邻段墙钟缺口累计的断流时长；空轨 / 单段为 0。

    判据：`下一段起点 − (本段起点 + EXTINF) > GAP_THRESHOLD_MS`。**别用「墙钟跨度 −
    Σ EXTINF」去凑**：回放录像范围取 raw、Σ EXTINF 属于所选轨，差值可能混着两轨
    起止不对齐。
    """
    total = 0
    for cur, nxt in zip(segments, segments[1:]):
        gap_ms = nxt.start_ms - (cur.start_ms + cur.duration_ms)
        if gap_ms > GAP_THRESHOLD_MS:
            total += gap_ms
    return total


def _wall_gaps(
    placed: Sequence[PlacedSegment],
) -> Iterator[Tuple[PlacedSegment, PlacedSegment, int]]:
    """每对相邻段的墙钟空隙，不带阈值；空隙可正可负（帧间隔抖动）。"""
    for cur, nxt in zip(placed, placed[1:]):
        yield cur, nxt, _wall_gap(cur, nxt)


def first_gap(
    timeline: MediaTimeline,
) -> Optional[Tuple[PlacedSegment, PlacedSegment, int]]:
    """第一处真实录制停顿 `(前段, 后段, 空洞 ms)`；没有则 None。内部导出检查用。"""
    for cur, nxt, gap_ms in _wall_gaps(timeline.placed):
        if gap_ms > GAP_THRESHOLD_MS:
            return cur, nxt, gap_ms
    return None
