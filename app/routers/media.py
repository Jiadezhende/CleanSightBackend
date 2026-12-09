"""
媒体访问层 `/media/*`

前后端物理隔离的关键：所有视频/JSON 资源走 token 化 HTTP 路由，
URL 不暴露文件系统路径，避免越权枚举。

路由：
    GET /media/segment/{token}    流式返回 MP4 段（fMP4 fragment）
    GET /media/init/{token}       返回 HLS fMP4 init segment（step 级共享）

Token 校验由 MediaToken（HMAC-SHA256 + 短 TTL）完成。

**token 里没有外部字符串**：载荷是领域身份（`track` / `ts_ms`），由 `MediaToken` 验签并校验
形状，`track` 再经 `hls.TRACKS` 白名单确认，非法即 400；路径一律由 `hls.segment_path` /
`hls.query_init` 按落盘结构重建。故这里没有 `relative_to(base)` 那类事后越界检查——能拼出来的
路径只可能落在该 run 的 `hls/` 域目录里。`query_init` 只返回已确认存在的 init 路径；缺文件
由它抛 `InitMissing`，本层映射成与其他媒体文件一致的 404。

run 取自 token 的 `run_id`（签发清单时锁定）；token 不带它时按最新可见 run 解析。run 已被
回收 → 404。
"""

import logging
from pathlib import Path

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


def _existing_file(path: Path) -> Path:
    """产物必须真的在盘上；不在就 404（区别于 400 的"名字非法"）。"""
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")
    return path


@router.get("/segment/{token}")
async def get_segment(token: str = PathParam(..., description="media segment token")):
    """流式返回单个 MP4 段。"""
    try:
        payload = MediaToken.default().verify(token, kind="segment")
    except MediaTokenError as e:
        logger.info("[Media] Segment token rejected: %s", e)
        raise HTTPException(status_code=403, detail="Invalid or expired token")

    if payload.track not in hls.TRACKS:
        raise _reject(
            payload.task_id, payload.step_id, payload.track,
            "Token does not point to a valid track",
        )

    # ts_ms 非空由 `MediaToken.verify` 的 kind 组合校验保证（段 token 必带非负 ts_ms）
    ref = hls.SegmentRef(track=payload.track, ts_ms=payload.ts_ms)
    path = _existing_file(hls.segment_path(resolve_media_run(payload), ref))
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

    # track 是签发时进签名的身份；这里再核一次白名单（签发与消费两处独立把关）。
    if payload.track not in hls.TRACKS:
        raise _reject(
            payload.task_id, payload.step_id, payload.track,
            "Token does not point to a valid track",
        )

    try:
        path = hls.query_init(resolve_media_run(payload), payload.track)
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
