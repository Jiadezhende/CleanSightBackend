"""读侧入口处解析一次 run：之后整个请求只用这个 `RunIdentity`。

    run = resolve_run(task_id, step_id, run_id)   # 点名的 run 不在 → 404；缺省且无可见 run → None
    if run is None:
        raise no_run(task_id, step_id)            # 端点必须有 run 时，None 分支的 404
    run, tl = resolve_timeline(task_id, step_id, run_id, track)   # 再要求该轨有段，否则 404
    run = resolve_media_run(payload)              # /media/*：token 锁定的 run，不在 → HTTP 404

缺省 `run_id` 时 `resolve_run` 返回 None 而不是 404：老前端不带 `run_id`，各端点对「这个 step
没数据」原有的响应（404 / 全 0）保持不变，由调用方按原样处理。

## 跨轨墙钟跨度

`query_track` 只回答单轨。需要双轨并集时由本层分别查询后组装 `WallSpan`（`wall_span` /
`query_wall_span`）；不承诺跨轨原子快照。任务级 / 跨 run 聚合同样留在应用层。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

from fastapi import HTTPException

from app.types.run import RunIdentity
from app.storage import hls, runs
from app.types.exceptions import NotFoundError

from .media_token import MediaTokenPayload


@dataclass(frozen=True)
class WallSpan:
    """一个 run 若干轨的已发布段在墙钟上的并集跨度（应用层组装，不进出域）。"""

    tracks: Tuple[hls.Track, ...]   # 有段的那些轨，保持入参顺序
    start_ms: int             # 最早段起点
    last_start_ms: int        # 最晚段起点
    end_ms: int               # 最晚段尾（起点 + 清单时长）


def wall_span(metas: Sequence[hls.TrackMeta]) -> Optional[WallSpan]:
    """把若干 `TrackMeta` 合并成墙钟并集；全都没段返回 `None`。"""
    present = []
    start_ms: Optional[int] = None
    last_start_ms = 0
    end_ms = 0
    for meta in metas:
        if not meta.segments:
            continue
        present.append(meta.track)
        first = (
            meta.wall_start_ms
            if meta.wall_start_ms is not None
            else meta.segments[0].start_ms
        )
        last = max(seg.start_ms for seg in meta.segments)
        track_end = (
            meta.wall_end_ms
            if meta.wall_end_ms is not None
            else max(seg.start_ms + seg.duration_ms for seg in meta.segments)
        )
        if start_ms is None:
            start_ms, last_start_ms, end_ms = first, last, track_end
        else:
            start_ms = min(start_ms, first)
            last_start_ms = max(last_start_ms, last)
            end_ms = max(end_ms, track_end)
    if start_ms is None:
        return None
    return WallSpan(
        tracks=tuple(present),
        start_ms=start_ms,
        last_start_ms=last_start_ms,
        end_ms=end_ms,
    )


def query_wall_span(
    run: RunIdentity, tracks: Sequence[hls.Track] = hls.TRACKS,
) -> Optional[WallSpan]:
    """分别查询 `tracks` 各轨后合并墙钟跨度；全都没段返回 `None`。"""
    return wall_span([hls.query_track(run, track) for track in tracks])


def resolve_run(task_id: int, step_id: int, run_id: Optional[int]) -> Optional[RunIdentity]:
    """`runs.query` + 点名不中的 404。"""
    run = runs.query(task_id, step_id, run_id)
    if run is None and run_id is not None:
        raise NotFoundError(
            f"Run {run_id} not found for task {task_id} step {step_id} (wrong id, or reclaimed by TTL)",
            resource_type="Run",
            resource_id=f"task={task_id},step={step_id},run={run_id}",
        )
    return run


def no_run(task_id: int, step_id: int) -> NotFoundError:
    """`resolve_run` 缺省 `run_id` 且该 step 无可见 run 时，要求必须有 run 的端点抛这个。"""
    return NotFoundError(
        f"no visible run for task {task_id} step {step_id}",
        resource_type="Run", resource_id=f"task={task_id},step={step_id}",
    )


def resolve_timeline(
    task_id: int, step_id: int, run_id: Optional[int], track: hls.Track
) -> Tuple[RunIdentity, hls.MediaTimeline]:
    """`resolve_run` + 该轨轨道快照展开的媒体轴；无可见 run 或该轨无段 → 404（Segments）。"""
    run = resolve_run(task_id, step_id, run_id)
    if run is None:
        raise NotFoundError(
            f"No {track.value} segments for task {task_id} step {step_id}",
            resource_type="Segments",
            resource_id=f"task={task_id},step={step_id},track={track.value}",
        )
    meta = hls.query_track(run, track)
    if not meta.segments:
        raise NotFoundError(
            f"No {track.value} segments for task {task_id} step {step_id}",
            resource_type="Segments",
            resource_id=f"task={task_id},step={step_id},track={track.value}",
        )
    return run, hls.build_timeline(meta)


def resolve_media_run(payload: MediaTokenPayload) -> RunIdentity:
    """token 锁定的 run；token 不带 `run_id` 时按最新可见 run 解析。run 已回收或不存在 → 404。

    `sign` 允许不传 `run_id`（媒体路由据此回落）。上一版载荷里的文件名已不再编码身份，换版后
    旧 token 不可能通过校验，故这条回落只剩"签发侧主动不锁定"这一种来源。

    不并进 `resolve_run`：媒体路由对「run 不在」一律回 `HTTPException` 的
    "Media file not found"，不分点名 / 缺省，也不走 `NotFoundError` 的结构化错误体。
    """
    run = runs.query(payload.task_id, payload.step_id, payload.run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Media file not found")
    return run
