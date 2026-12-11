"""
追溯 API（`/traceback/*`）

提供任务 VOD 回放、任务时间轴打点两个接口。

数据底座：
- (task_id, step_id, 可选 run_id) → 入口处 `resolve_run` 解析一次 run，整个请求只读这个 run
  的 `{root}/{task_id}/{step_id}/{run_id}/hls/`（`app.storage.hls` 域）；缺省 run_id = 最新可见 run
- 轨道快照：`hls.query_track`（一次读清单同时给出已发布段与同源汇总）
- 回放清单：`hls.build_playlist`（URI 由本层编码，段与 EXTINF 归域）
- 媒体换算：`hls.build_timeline`（墙钟↔媒体），断流累计在 `TrackMeta.gap_total_ms`
- 媒体访问：HMAC token 化的 /media/* 路由（media_token + media router）

设计要点：
- 不再依赖 clean_task.source_ip —— 该字段会被业务侧覆写，无法作为可靠输入
- playlist/timeline 接口必填 step_id query 参数，仅返回该 step 的数据
- 逐缺口不对外：timeline 只给累计断流，区间导出在域内自行检查断流
"""

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app.db import alarms as db_alarms
from app.types.run import RunIdentity
from app.storage import hls, runs
from app.types.exceptions import DatabaseError, NotFoundError

from .utils.media_token import MediaToken
from .utils.runs import resolve_run, wall_span

router = APIRouter(prefix="/traceback", tags=["traceback"])
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 接口 1: 任务 VOD playlist
# ---------------------------------------------------------------------------


def _no_segments(task_id: int, step_id: int, track: str) -> NotFoundError:
    return NotFoundError(
        f"No {track} segments for task {task_id} step {step_id} "
        f"(wrong track, or the first segment is still transcoding)",
        resource_type="Segments",
        resource_id=f"task={task_id},step={step_id},track={track}",
    )


def _media_uri_encoder(request: Request) -> hls.UriEncoder:
    """闭包：把 `(run, track, start_ms)` 编码成 `/media/*` 的签名 URL。

    `start_ms is None` 表示 init，整数表示视频段；`0` 是合法段起点。闭包捕获 base_url、
    signer 与有效期配置，按资源类型选择 token 的 kind 和媒体路由。视频领域不导入
    `MediaToken`，只负责调用这个函数。
    """
    base_url = str(request.base_url).rstrip("/")
    signer = MediaToken.default()

    def encode(
        run: RunIdentity, track: hls.Track, start_ms: Optional[int],
    ) -> str:
        is_init = start_ms is None
        kind = "init" if is_init else "segment"
        token = signer.sign(
            run.task_id,
            run.step_id,
            kind,  # type: ignore[arg-type]
            track=track,
            ts_ms=None if is_init else start_ms,
            run_id=run.run_id,
        )
        route = "init" if is_init else "segment"
        return f"{base_url}/media/{route}/{token}"

    return encode


def _build_vod_playlist(request: Request, run: RunIdentity, track: str) -> str:
    """构造 VOD m3u8 文本体（供 `get_task_playlist` 使用）。

    分工：**段、EXTINF 与 m3u8 骨架**都由 `hls.build_playlist` 出；本函数只提供 URI 编码器
    并把领域失败翻译成 HTTP：
    - 清单里一个段都没有（挑错 track / step 不存在 / 首段仍在编码）→ 404
    - 有段但 init.mp4 缺失 → `InitMissing` → 503
    - 清单损坏 / 读取失败 → 500

    **段检查在 init 检查之前**：不存在的资源不能先撞上"缺 init"而得到 503（"请重试"语义）。
    """
    try:
        return hls.build_playlist(run, track, uri_encoder=_media_uri_encoder(request))
    except hls.NoSegments as e:
        raise _no_segments(run.task_id, run.step_id, track) from e
    except hls.InitMissing as e:
        raise HTTPException(
            status_code=503,
            detail={"error": "HLS init segment missing", "detail": str(e)},
        ) from e
    except hls.SegmentIndexCorrupt as e:
        logger.warning(
            "[HlsPlaylist] Corrupt playlist | task=%s step=%s track=%s | %s",
            run.task_id, run.step_id, track, e,
        )
        raise HTTPException(
            status_code=500,
            detail={"error": "HLS playlist is corrupt"},
        ) from e


# HEAD 与 GET 同注册：原生 HLS 播放栈（Safari/AVPlayer 等）在取 playlist 前会自动
# 发 HEAD 探可用性，这是浏览器媒体栈行为、前端 JS 拦不住。FastAPI 的 APIRoute 不像
# Starlette 原生 Route 那样给 GET 自动补 HEAD，漏注册即 405——既不合 RFC 9110，又会
# 被 Gateway 反扫描当扫描特征计数（阈值 10 次/300s → 封 IP 1h）。
# body 由 h11 在传输层抑制，Content-Length 仍为真值，handler 照常执行以给出 200/404。
@router.api_route(
    "/task/{task_id}/playlist.m3u8",
    methods=["GET", "HEAD"],
    response_class=PlainTextResponse,
    responses={
        200: {
            "content": {"application/vnd.apple.mpegurl": {}},
            "description": "Generated VOD m3u8",
        }
    },
)
async def get_task_playlist(
    request: Request,
    task_id: int,
    step_id: int = Query(..., description="洗消步骤 id（必填，仅返回该 step 的回放）"),
    track: str = Query(default="processed", pattern="^(raw|processed)$"),
    run_id: Optional[int] = Query(default=None, description="锁定哪个 run；缺省 = 该 step 最新可见 run"),
):
    """单个洗消步骤的完整回放 VOD m3u8（动态生成，带 #EXT-X-ENDLIST）。

    仅返回该 step 一个 run 的段。任务级跨 step 聚合本期不支持。

    相比直接 serve 落盘 LIVE playlist：
    - 保证 VOD 完整性（即使任务未封档）
    - URL 走 token 化 /media/segment/*，不暴露文件系统路径
    """
    run = resolve_run(task_id, step_id, run_id)
    if run is None:
        raise _no_segments(task_id, step_id, track)
    body = _build_vod_playlist(request, run, track)
    return PlainTextResponse(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# 接口 2: 任务时间轴打点
# ---------------------------------------------------------------------------


@router.get("/task/{task_id}/timeline")
async def get_task_timeline(
    task_id: int,
    step_id: int = Query(..., description="洗消步骤 id（必填，仅返回该 step 的事件）"),
    track: str = Query(
        default="raw",
        pattern="^(raw|processed)$",
        description="媒体坐标按哪条轨算（两轨各自独立切段，媒体轴不同尺）",
    ),
    run_id: Optional[int] = Query(default=None, description="锁定哪个 run；缺省 = 该 step 最新可见 run"),
):
    """单个洗消步骤的时间轴打点（前端在视频进度条上叠加告警标记）。

    仅扫该 step 一个 run 的段；告警只取该 run 存续期内的：`[run_id 时刻, 同 step 下一个 run 的
    run_id 时刻)`，最新 run 没有上界。DB 告警没有 run 维度，区间两端取自盘上的 run_id；结算告警
    时间戳是停止时刻、晚于最后一段，但一定早于下一个 run 的分配，故落在本区间内。该 step 没有
    可见 run（且没点名）时不过滤、坐标全 0。

    告警事件来自 DB；DB 不可用时退化为空 events（仍返回段时长），不 503，
    DB 恢复后自动恢复告警标记。

    ## 两套坐标，各自回答不同的问题

        墙钟   start_ms / end_ms / duration_ms / 每个事件的 ts_ms
               "这件事几点发生的" —— 审计、检索、跨 step 对照用
        媒体   media_duration_ms / gap_total_ms / 每个事件的 media_offset_ms
               "在播放器的第几秒" —— 进度条、标记落点、跳转用

    **进度条必须用媒体坐标**：`<video>.currentTime` 与 `duration` 都是媒体量，而告警的
    `ts_ms` 是墙钟。两者混用就是"比例不同尺"——断流 20s 的 step 里，指针按墙钟全长走只能
    走到 96.7%，且告警标记与画面差整整一个空洞。换算要清单，所以它在这里做，不在浏览器做。

    `media_offset_ms` 随 `track` 变：两轨各自独立切段，Σ EXTINF 不同。前端切轨要重取。

    `gap_total_ms` 是该轨累计断流时长，**必须由后端按逐段精确判据算**——前端拿
    `duration_ms − media_duration_ms` 去凑会在零断流时误报：前者是双轨并集墙钟跨度、
    后者是单轨 Σ EXTINF，两者不同尺，差值里混着"两轨起止不对齐"这一项（推理起步晚于
    取流时 processed 首段必然晚于 raw 首段）。

    **逐缺口不返回**：HTTP 只给累计断流总量，断流内部判据归域。
    """
    run = resolve_run(task_id, step_id, run_id)
    empty_timeline = hls.build_timeline(
        hls.TrackMeta(
            track=track,  # type: ignore[arg-type]
            segments=(),
            wall_start_ms=None,
            wall_end_ms=None,
            media_duration_ms=0,
            gap_total_ms=0,
        )
    )
    lo_ms: Optional[int] = None
    hi_ms: Optional[int] = None
    span = None
    timeline = empty_timeline
    gap_total_ms = 0
    if run is not None:
        metas = [hls.query_track(run, candidate) for candidate in hls.TRACKS]
        span = wall_span(metas)
        meta = next(meta for meta in metas if meta.track == track)
        timeline = hls.build_timeline(meta)
        gap_total_ms = meta.gap_total_ms
        lo_ms, hi_ms = runs.query_lifespan_ms(run)
    if span is None:
        start_ms, end_ms, duration_ms = 0, 0, 0
    else:
        start_ms, end_ms = span.start_ms, span.end_ms
        duration_ms = max(0, span.end_ms - span.start_ms)

    # 段时长来自磁盘，告警事件来自 DB。DB 不可用时退化为「无告警标记」的时间轴，
    # 不让整条加载链路 503；DB 恢复后自动重新带回标记（自愈，无需切换任何开关）。
    events: List[Dict[str, Any]] = []
    try:
        alarms = db_alarms.query_step_alarms(task_id, step_id)
    except DatabaseError:
        logger.warning(
            "[Timeline] DB 不可用，task=%s step=%s 退化为无告警时间轴", task_id, step_id
        )
        alarms = []

    for a in alarms:
        if a.detected_at is None:
            continue
        ts_ms = db_alarms.detected_at_ms(a.detected_at)
        if lo_ms is not None and ts_ms < lo_ms:
            continue
        if hi_ms is not None and ts_ms >= hi_ms:
            continue
        events.append(
            {
                "ts_ms": ts_ms,
                # 告警落在哪一帧 → 播放器的第几毫秒。落进空洞的墙钟吸附到下一段段首
                # （那段时间在媒体轴上宽度为零，没有"对应刻度"可言）。空轨不换算，直接 0。
                "media_offset_ms": timeline.media_ms_at(ts_ms) if timeline else 0,
                "type": "alarm",
                "alarm_id": int(a.alarm_id),
                "alarm_type": a.alarm_type,
                "severity": a.severity,
                "step_id": int(a.step_id) if a.step_id is not None else None,
                "step_name": a.step_name,
                "message": a.message,
            }
        )

    events.sort(key=lambda e: e["ts_ms"])

    return {
        "task_id": task_id,
        "step_id": step_id,
        "run_id": run.run_id if run is not None else None,
        "track": track,
        # 墙钟：双轨并集的跨度（含断流空洞）
        "start_ms": start_ms,
        "end_ms": end_ms,
        "duration_ms": duration_ms,
        # 媒体：该轨 Σ EXTINF，与 `<video>.duration` 同源 —— 进度条全长用它
        "media_duration_ms": timeline.duration_ms,
        "gap_total_ms": gap_total_ms,
        "has_gap": gap_total_ms > 0,
        "events": events,
    }
