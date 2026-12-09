"""读侧组合动作 —— 与 `_write.py` 对称：一次调用回答一个完整的读侧问题。

    list_segments(run, track)               有哪些段、各自多长（**段枚举的唯一入口**）
    list_segments_in_range(run, track, ...) 其中落在这个墙钟区间里的那些
    query_timeline(run, track)              该轨展开成媒体轴 → MediaTimeline（换算见 `_timeline`）
    query_span(run, tracks)                 若干轨的段在墙钟上的跨度 → HlsSpan / None
    query_has_segments(run, track)          该轨有没有段
    query_init(run, track)                  该轨 init 段的**已校验存在**路径（缺则抛 InitMissing）

前两个同源、同返回类型（`List[Segment]`），后者只是前者加一次区间切片；`query_*` 都建立在
`list_segments` 上（`query_init` 除外：init 不进清单）。

**`query_init` 是唯一一条会抛异常的读侧查询**：缺 init 是格式事实（fMP4 fragment 没有 codec
init 就解不了码），不是业务判断；所有消费方（回放清单、媒体交付、导出、解码）都需要一个
真实存在的文件，故由本函数统一用 `is_file()` 判定并给出失败原因。文案只带 task / step /
track——文件名是落盘实现细节，调用方无法据此分支。

**「有哪些段」只由清单回答**，盘上有文件不算数：在途段与登记失败的段喂给下游是 hls.js
缓冲洞或 ffmpeg 静默截短（`docs/kb/DESIGN_SEGMENT_CONCAT.md` §5.3）。代价（未登记段的帧
离线反查不可达）与取舍见 `docs/update/20260919_VIDEO_TIMEBASE_SELECTION.md` §5.2。

**升序是返回值的契约**，下游的 `bisect_right - 1` 段级定位建立在它上面。

依赖上界：stdlib only（与 `_decode` 分模块正是为此：那边吃 numpy + ffmpeg 子进程）。
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from pathlib import Path
from typing import List, Optional, Sequence

from app.types.run import RunIdentity

from . import _layout, _m3u8
from ._timeline import MediaTimeline, PlacedSegment
from .types import HlsSpan, Segment

logger = logging.getLogger(__name__)


def list_segments(run: RunIdentity, track: str) -> List[Segment]:
    """该轨的段与各自的 EXTINF，按 `ts_ms` 升序。清单缺失返回 `[]`。

    本域"有哪些段"的唯一出口——一行清单条目同时给出墙钟锚点（URI 里的 `ts_ms`）与媒体长度
    （EXTINF），不需要跟文件系统 join。**不枚举目录**：盘上有文件而清单无条目的不是段。

    Raises:
        ValueError: track 非法。
    """
    _layout.require_track(track)

    out: List[Segment] = []
    for name, duration_s in _m3u8.entries(_layout.playlist_path(run, track)):
        ref = _layout.parse_segment_name(name)
        if ref is None or ref.track != track:
            # 手写进来的条目 / 别的轨的段名：不是本轨的合法段，跳过而不抛
            continue
        out.append(Segment(ref=ref, duration_s=duration_s))

    # 清单只追加，所以清单顺序本就是时序；仍显式排一次，因为**升序是返回值的契约**，
    # 下游的 `bisect_right - 1` 段级定位直接建立在它上面。
    #
    # 但排序**不能静悄悄地**：写侧的 `tfdt` 是按**清单顺序**累加 EXTINF 算出来的
    # （`_write` 的 ② adjust 步），媒体轴上的落点也按同样顺序推。两者只在"清单顺序 ==
    # ts 顺序"时一致，而那个前提恰好是 `_write` 反复警告的并发失效点（同 step 并发写 →
    # tfdt 碰撞）。真出现逆序时，这里排一下会让读侧算出的媒体偏移与文件里实际的 tfdt
    # 对不上——seek 到错误的帧，且不报错。所以要留一条日志，把静默错变成查得到的异常。
    if any(a.ref.ts_ms > b.ref.ts_ms for a, b in zip(out, out[1:])):
        logger.warning(
            "[storage.hls] 清单顺序与 ts 顺序不一致，已重排；tfdt 可能与媒体轴落点对不上: "
            "task_id=%s step_id=%s track=%s",
            run.task_id, run.step_id, track,
        )
        out.sort(key=lambda s: s.ref.ts_ms)
    return out


def list_segments_in_range(
    run: RunIdentity,
    track: str,
    *,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
) -> List[Segment]:
    """`list_segments` 里落在墙钟区间 `[start_ts, end_ts]` 的那些，按 `ts_ms` 升序。

    Args:
        run: 该 run。
        track: 轨道名。
        start_ts / end_ts: 闭区间的墙钟秒，`None` 表示该侧不设限。

    Returns:
        段列表；没有段、或区间与任何段都不沾边时返回 `[]`。

    Raises:
        ValueError: track 非法。

    **判据是段的起始 ts，不是段的覆盖区间**：本函数的用途是给解码省 ffmpeg 调用次数，选宽
    一点只是多解一段（帧级裁剪会滤掉多余的帧），选窄了才是丢帧。要"与区间严格重叠"的调用方
    自己拿段尾口径（`ts_s + duration_s`）去筛。
    """
    segs = list_segments(run, track)
    if not segs:
        return []

    # 要找的是**包含** start_ts 的那一段，故 'right' - 1：'left' 取到的是 start_ts 之后的
    # 段，且段名 ts_ms 是向下取整值，「start_ts 恰为该段首帧」时它同样会跳过该段 —— 无条件错。
    # 用 stdlib bisect 而非 np.searchsorted：ts_ms < 2^53 时两者逐值等价。
    lo = (
        0
        if start_ts is None
        else max(0, bisect_right(segs, start_ts * 1000, key=lambda s: s.ref.ts_ms) - 1)
    )
    hi = (
        len(segs) - 1
        if end_ts is None
        else bisect_right(segs, end_ts * 1000, key=lambda s: s.ref.ts_ms) - 1
    )
    if lo > hi:  # end_ts 早于首段起点时 hi = -1，在此被拦下；刻意不 clamp 成 0
        return []

    return segs[lo : hi + 1]


def query_timeline(run: RunIdentity, track: str) -> MediaTimeline:
    """读该轨清单并展开成媒体轴：段的媒体落点 = 此前所有 EXTINF 之和。清单缺失得空轨。

        tl = hls.query_timeline(run, "raw")

    累加用 float 秒、只在出口取整到 ms（逐段取整再累加，误差随段数线性累积）。**无损依赖
    EXTINF 落盘精度是 ms 整数倍**（`_m3u8.entry()` 的 `:.3f`）：改了那个精度这里要换成整数
    累加，否则段间 ±1ms 错位，`select()` 在边界漏段。

    Raises:
        ValueError: track 非法。
    """
    placed: List[PlacedSegment] = []
    cursor_s = 0.0
    for seg in list_segments(run, track):
        placed.append(PlacedSegment(seg=seg, media_start_ms=int(round(cursor_s * 1000))))
        cursor_s += seg.duration_s
    return MediaTimeline(placed)


def query_span(run: RunIdentity, tracks: Sequence[str] = _layout.TRACKS) -> Optional[HlsSpan]:
    """`tracks` 各轨的段在墙钟上的并集跨度；全都没段返回 `None`。

        span = hls.query_span(run)                 # 双轨并集
        span = hls.query_span(run, ("raw",))       # 只看 raw

    段尾 = 段起点 + round(EXTINF)，与 `<video>.duration` 同源。

    Raises:
        ValueError: track 非法。
    """
    present: List[str] = []
    start_ms: Optional[int] = None
    last_start_ms = end_ms = 0
    for track in tracks:
        segs = list_segments(run, track)
        if not segs:
            continue
        present.append(track)
        # list_segments 升序是契约，首末即最早 / 最晚起点；段尾仍逐段取 max（EXTINF 不等长）
        first, last = segs[0].ref.ts_ms, segs[-1].ref.ts_ms
        track_end = max(s.ref.ts_ms + int(round(s.duration_s * 1000)) for s in segs)
        if start_ms is None:
            start_ms, last_start_ms, end_ms = first, last, track_end
        else:
            start_ms = min(start_ms, first)
            last_start_ms = max(last_start_ms, last)
            end_ms = max(end_ms, track_end)
    if start_ms is None:
        return None
    return HlsSpan(
        tracks=tuple(present), start_ms=start_ms, last_start_ms=last_start_ms, end_ms=end_ms,
    )


def query_has_segments(run: RunIdentity, track: str) -> bool:
    """该轨清单里有没有段（盘上有文件不算，同 `list_segments`）。

    Raises:
        ValueError: track 非法。
    """
    return bool(list_segments(run, track))


class InitMissing(Exception):
    """缺该轨 init 段：fMP4 fragment 没有 codec init，无法解码 / 导出。"""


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
