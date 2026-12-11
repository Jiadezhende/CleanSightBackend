"""
媒体访问层 `/media/*`

前后端物理隔离的关键：所有视频/JSON 资源走 token 化 HTTP 路由，
URL 不暴露文件系统路径，避免越权枚举。

路由：
    GET /media/segment/{token}    流式返回 MP4 段（fMP4 fragment）
    GET /media/init/{token}       返回 HLS fMP4 init segment（step 级共享）

Token 校验由 MediaToken（HMAC-SHA256 + 短 TTL）完成。

**token 里没有外部字符串**：载荷是领域身份（`track` / `ts_ms`），由 `MediaToken` 验签并校验
形状，`track` 在此转换为 `hls.Track`，非法即 400；路径一律由 `hls.query_segment` /
`hls.query_init` 按领域身份定位。故这里没有 `relative_to(base)` 那类事后越界检查。
`query_segment` 同时确认段已登记在清单且文件存在；`query_init` 只返回已确认存在的 init
路径。缺文件由它们抛领域异常，本层映射成与其他媒体文件一致的 404。

run 取自 token 的 `run_id`（签发清单时锁定）；token 不带它时按最新可见 run 解析。run 已被
回收 → 404。
"""

import logging

from fastapi import APIRouter, HTTPException, Path as PathParam
from fastapi.responses import FileResponse

from app.storage import hls

from .utils.media_token import MediaToken, MediaTokenError
from .utils.runs import resolve_media_run

router = APIRouter(prefix="/media", tags=["media"])
logger = logging.getLogger(__name__)


def _reject(task_id: int, step_id: int, track: str, detail: str) -> HTTPException:
    """token 里的 track 不是本域轨道 —— 记一条 warning 并给出 400。

    签发侧已由 `traceback` 的 Query 模式限定 `raw|processed`，走到这里说明 token 不是本服务
    签的正常流程产物（伪造、或签发方改了约定），故按可疑请求记 warning。
    """
    logger.warning(
        "[Media] Rejected track: task_id=%s step_id=%s track=%r",
        task_id, step_id, track,
    )
    return HTTPException(status_code=400, detail=detail)


@router.get("/segment/{token}")
async def get_segment(token: str = PathParam(..., description="media segment token")):
    """流式返回单个 MP4 段。"""
    try:
        payload = MediaToken.default().verify(token, kind="segment")
    except MediaTokenError as e:
        logger.info("[Media] Segment token rejected: %s", e)
        raise HTTPException(status_code=403, detail="Invalid or expired token")

    try:
        track = hls.Track(payload.track)
    except ValueError:
        raise _reject(
            payload.task_id, payload.step_id, payload.track,
            "Token does not point to a valid track",
        )

    # ts_ms 非空由 `MediaToken.verify` 的 kind 组合校验保证（段 token 必带非负 ts_ms）
    if payload.ts_ms is None:
        raise HTTPException(status_code=404, detail="Media file not found")
    try:
        path = hls.query_segment(
            resolve_media_run(payload), track, payload.ts_ms,
        )
    except hls.SegmentMissing:
        raise HTTPException(status_code=404, detail="Media file not found") from None
    return FileResponse(
        path=str(path),
        media_type="video/mp4",
        headers={
            "Cache-Control": "private, max-age=60",
            "Content-Disposition": "inline",
        },
    )


@router.get("/init/{token}")
async def get_init(token: str = PathParam(..., description="media init segment token")):
    """返回 HLS fMP4 init segment（每 step 一份共享）。"""
    try:
        payload = MediaToken.default().verify(token, kind="init")
    except MediaTokenError as e:
        logger.info("[Media] Init token rejected: %s", e)
        raise HTTPException(status_code=403, detail="Invalid or expired token")

    # token 的字符串轨道在 HTTP 边界转换一次。
    try:
        track = hls.Track(payload.track)
    except ValueError:
        raise _reject(
            payload.task_id, payload.step_id, payload.track,
            "Token does not point to a valid track",
        )

    try:
        path = hls.query_init(resolve_media_run(payload), track)
    except hls.InitMissing:
        raise HTTPException(status_code=404, detail="Media file not found") from None
    return FileResponse(
        path=str(path),
        media_type="video/mp4",
        headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Disposition": "inline",
        },
    )
