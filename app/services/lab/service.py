"""送标服务：校验区间 → 剪片 → 上传 Label Studio → 释放使用权；另有整段导出与 LS 探活。无活体，模块函数。

    ls_url, ls_token = require_label_studio()            # 未配置 → LabelStudioNotConfiguredError
    project_id = resolve_project_id(requested)           # → ValidationError
    clips = validate_clips(ranges)                       # → ValidationError；返回按起点排序后的列表
    limits = submit_limits()                             # 校验用的那组上限，供前端显示与预检
    out = submit_clips(run, clips, project_id=project_id, ls_url=ls_url, ls_token=ls_token,
                       keep_artifacts_on_failure=True)   # 阻塞：ffmpeg + urlopen，别在事件循环上调
    download = export_step(run, track)                       # 阻塞；使用权交给响应
    reachable, err = ping_label_studio(ls_url, ls_token) # 阻塞；不抛

- **`submit_clips` 不校验**：`clips` 必须是 `validate_clips` 的返回值；「run 有没有 raw 段」由调用方先判。
- 校验文案里的 `clip[{i}]` 是**排序后**下标，不是请求里的原始下标。
- 单段失败不抛，落在 `ClipOutcome.error_code`；只有非预期异常会冒出（此时也释放使用权，残留交给 TTL）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from app.storage import hls
from app.types.exceptions import ValidationError
from app.types.run import RunIdentity
from app.storage import exports

from . import runtime_config
from .label_studio_client import LabelStudioClient
from .types import (
    ERR_FFMPEG_FAILED,
    ERR_LS_BAD_RESPONSE,
    ERR_RANGE_GAP,
    ERR_RANGE_OUT_OF_BOUNDS,
    ClipOutcome,
    ClipRange,
    SubmitOutcome,
)


# 导出策略由 Lab 维护；接口返回和提交校验共用同一组上限。媒体执行配置（ffmpeg 路径、编码
# preset）不在这里——它在 `app.storage.hls` 执行时自读。
_EXPORT_MAX_CLIP_MS = 300_000
_EXPORT_MAX_TOTAL_MS = 1_800_000
_EXPORT_MAX_CLIPS_PER_SUBMIT = 20


class LabelStudioNotConfiguredError(Exception):
    """LS url 或 token 未配置（url 在送标页面设，token 只来自 env）。"""


class StepExportError(Exception):
    """整轨导出失败基类，路由映射 500。"""


class StepExportNoSegments(StepExportError):
    """该 run 该轨没有可导出的段，路由映射 404。"""


class StepExportInitMissing(StepExportError):
    """该轨缺 init，路由映射 503。"""


def require_label_studio() -> Tuple[str, str]:
    """返回生效的 `(url, token)`；任一为空抛 `LabelStudioNotConfiguredError`。"""
    url = runtime_config.get_url()
    token = runtime_config.get_token()
    if not url or not token:
        raise LabelStudioNotConfiguredError("Label Studio not configured")
    return url, token


def resolve_project_id(requested: Optional[int]) -> int:
    """`requested` 优先（0 / None 视为未传），否则取运行时默认值；都没有抛 `ValidationError`。"""
    pid = requested if requested else runtime_config.get_default_project_id()
    if not pid or pid <= 0:
        raise ValidationError(
            "project_id is required: pass it in the request body or set "
            "CLEANSIGHT_LABEL_STUDIO_DEFAULT_PROJECT_ID",
            field="project_id",
        )
    return int(pid)


def submit_limits() -> Dict[str, int]:
    """送标上限 `{max_clips, max_clip_ms, max_total_ms}`，与 `validate_clips` 共用。"""
    return {
        "max_clips": _EXPORT_MAX_CLIPS_PER_SUBMIT,
        "max_clip_ms": _EXPORT_MAX_CLIP_MS,
        "max_total_ms": _EXPORT_MAX_TOTAL_MS,
    }


def validate_clips(clips: Sequence[ClipRange]) -> List[ClipRange]:
    """按 `start_media_ms` 升序排好并校验数量、单段时长、不重叠、总时长；上限取 `submit_limits()`。

    空列表原样放行（HTTP 层 `min_length=1` 已拦）。
    """
    limits = submit_limits()
    max_clips = limits["max_clips"]
    max_clip_ms = limits["max_clip_ms"]
    max_total_ms = limits["max_total_ms"]

    if len(clips) > max_clips:
        raise ValidationError(
            f"Too many clips: {len(clips)} > max {max_clips}",
            field="clips",
        )

    ordered = sorted(clips, key=lambda c: c.start_media_ms)

    total_ms = 0
    for i, c in enumerate(ordered):
        if c.end_media_ms <= c.start_media_ms:
            raise ValidationError(
                f"clip[{i}] end_media_ms ({c.end_media_ms}) <= start_media_ms ({c.start_media_ms})",
                field="clips",
            )
        duration = c.end_media_ms - c.start_media_ms
        if duration > max_clip_ms:
            raise ValidationError(
                f"clip[{i}] duration {duration} ms exceeds max {max_clip_ms} ms",
                field="clips",
            )
        total_ms += duration

        if i > 0 and c.start_media_ms < ordered[i - 1].end_media_ms:
            raise ValidationError(
                f"clip[{i}] overlaps with previous "
                f"(start_media_ms={c.start_media_ms} "
                f"< prev.end_media_ms={ordered[i - 1].end_media_ms})",
                field="clips",
            )

    if total_ms > max_total_ms:
        raise ValidationError(
            f"Total duration {total_ms} ms exceeds max {max_total_ms} ms",
            field="clips",
        )

    return ordered


def submit_clips(
    run: RunIdentity,
    clips: Sequence[ClipRange],
    *,
    project_id: int,
    ls_url: str,
    ls_token: str,
    keep_artifacts_on_failure: bool,
) -> SubmitOutcome:
    """逐段裁剪并上传；锁覆盖整个提交，失败目录按需回显，文件统一 TTL 回收。"""
    ls = LabelStudioClient(base_url=ls_url, token=ls_token)
    with exports.allocate() as job:
        results: List[ClipOutcome] = []
        for index, clip in enumerate(clips):
            results.append(_process_one(run, clip, ls, project_id, job.file(f"clip_{index}.mp4")))
        retained = job.path if keep_artifacts_on_failure and not all(r.success for r in results) else None
        return SubmitOutcome(job_dir=retained, clips=results)


def _process_one(
    run: RunIdentity,
    clip: ClipRange,
    ls: LabelStudioClient,
    project_id: int,
    output_path: Path,
) -> ClipOutcome:
    """裁剪 → 上传，返回单段结果（业务失败不抛）。"""
    duration_ms = clip.end_media_ms - clip.start_media_ms
    error = None
    if duration_ms <= 0:
        error = f"Invalid range: {clip.start_media_ms}, {clip.end_media_ms}"
    elif duration_ms > _EXPORT_MAX_CLIP_MS:
        error = f"Clip duration {duration_ms} ms exceeds max {_EXPORT_MAX_CLIP_MS} ms"
    if error is not None:
        return ClipOutcome(
            start_media_ms=clip.start_media_ms, end_media_ms=clip.end_media_ms, success=False,
            error_code=ERR_FFMPEG_FAILED, error=error,
        )

    try:
        # 送标只吃 raw 原始画面，墙钟端点由 HLS 同一次选段返回。
        clip_res = hls.export_clip(
            run, hls.Track.RAW, hls.MediaRange(clip.start_media_ms, clip.end_media_ms),
            output_path=output_path,
        )
    except hls.ExportNoSegments as e:
        return ClipOutcome(
            start_media_ms=clip.start_media_ms, end_media_ms=clip.end_media_ms, success=False,
            error_code=ERR_RANGE_OUT_OF_BOUNDS, error=str(e),
        )
    except hls.ExportRangeGapError as e:
        return ClipOutcome(
            start_media_ms=clip.start_media_ms, end_media_ms=clip.end_media_ms, success=False,
            error_code=ERR_RANGE_GAP, error=str(e),
        )
    except (hls.InitMissing, hls.ExportError) as e:
        return ClipOutcome(
            start_media_ms=clip.start_media_ms, end_media_ms=clip.end_media_ms, success=False,
            error_code=ERR_FFMPEG_FAILED, error=str(e),
        )

    # 不带元数据：LS /import 文件上传模式忽略 multipart 里的非文件字段，导出按序号命名，上传文件名保留墙钟区间与序号。
    ls_res = ls.import_clip(
        project_id, clip_res.output_path,
        upload_name=f"{clip_res.output_path.stem}_{clip_res.start_wall_ms}_{clip_res.end_wall_ms}.mp4",
    )
    if not ls_res.success:
        return ClipOutcome(
            start_media_ms=clip.start_media_ms, end_media_ms=clip.end_media_ms, success=False,
            start_ms=clip_res.start_wall_ms, end_ms=clip_res.end_wall_ms,
            duration_ms=clip_res.duration_ms,
            size_bytes=clip_res.size_bytes,
            n_source_segments=clip_res.n_source_segments,
            error_code=ls_res.error_code or ERR_LS_BAD_RESPONSE,
            error=ls_res.error,
        )

    return ClipOutcome(
        start_media_ms=clip.start_media_ms, end_media_ms=clip.end_media_ms, success=True,
        start_ms=clip_res.start_wall_ms, end_ms=clip_res.end_wall_ms,
        label_studio_task_id=ls_res.task_id,
        duration_ms=clip_res.duration_ms,
        size_bytes=clip_res.size_bytes,
        n_source_segments=clip_res.n_source_segments,
    )


@dataclass(frozen=True)
class StepDownload:
    """整轨导出产物与使用权；调用方在响应结束（含失败 / 断开 / 取消）时 `job.close()`。"""

    output_path: Path
    job: exports.ExportJob


def export_step(run: RunIdentity, track: hls.Track) -> StepDownload:
    """把该 run 某轨全部落盘段 remux 成单个 mp4，返回产物与使用权（调用方在响应结束时释放锁）。

    异常分三档：`StepExportNoSegments` / `StepExportInitMissing` /
    `StepExportError`（前两者是它的子类，调用方先接子类）。失败也释放锁，文件交给 TTL。
    """
    job = exports.allocate()
    try:
        try:
            result = hls.export_track(run, track, output_path=job.file("output.mp4"))
        except hls.ExportNoSegments as e:
            raise StepExportNoSegments(str(e)) from e
        except hls.InitMissing as e:
            raise StepExportInitMissing(str(e)) from e
        except hls.ExportError as e:
            raise StepExportError(str(e)) from e
    except BaseException:
        job.close()
        raise
    return StepDownload(result.output_path, job)


def ping_label_studio(url: str, token: str) -> Tuple[bool, Optional[str]]:
    """`GET /api/version` 探活（超时 10s）。不抛：任何异常折成 `(False, "类型: 消息")`。"""
    try:
        cli = LabelStudioClient(url, token, timeout=10)
        return cli.ping()
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
