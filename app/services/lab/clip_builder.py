"""Lab 区间裁剪：业务时长限制与异常翻译；媒体执行与墙钟元数据都在 HLS 导出里。

    result = build_clip(run, ClipRange(12_000, 15_000), output_path, max_duration_ms=300_000)
    result.start_wall_ms, result.end_wall_ms     # 绝对墙钟，由同一次选段算出

**媒体执行（临时清单 / FFmpeg / 失败清理）全在 `app.storage.hls.export_clip`**：本模块不持有
ffmpeg 路径、不写清单、不做资源存在性检查——不要再在这里长出第二份实现。
"""

from __future__ import annotations

from pathlib import Path

from app.storage import hls
from app.types.run import RunIdentity

from .types import ClipRange

# 送标只吃 raw：processed 是渲染结果，标注要的是原始画面。
RAW_TRACK = hls.Track.RAW


class ClipBuildError(Exception):
    """单段裁剪失败基类；子类决定 `ClipOutcome.error_code`。"""


class ClipRangeOutOfBoundsError(ClipBuildError):
    """目标媒体区间整个落在该 step 的媒体轴之外，一个段都没选中。"""


class ClipRangeGapError(ClipBuildError):
    """选中的相邻段之间有真实录制停顿；跨越它的区间不产出成片。"""


def build_clip(
    run: RunIdentity,
    clip: ClipRange,
    output_path: Path,
    *,
    max_duration_ms: int,
) -> hls.ClipExportResult:
    """按媒体区间裁一个 mp4，返回产物与 HLS 换算的墙钟端点。

    Args:
        clip: 媒体坐标区间；`end_media_ms` 必须大于 `start_media_ms`
        max_duration_ms: 单段时长上限（调用方的业务策略，本模块不另立默认值）

    Raises:
        ClipRangeOutOfBoundsError: 区间与任何段都不相交
        ClipRangeGapError: 区间跨越真实录制停顿
        ClipBuildError: 入参非法 / 超时长上限 / 缺 init / 缺段 / ffmpeg 失败
    """
    duration_ms = clip.end_media_ms - clip.start_media_ms
    if duration_ms <= 0:
        raise ClipBuildError(f"Invalid range: {clip.start_media_ms}, {clip.end_media_ms}")
    if duration_ms > max_duration_ms:
        raise ClipBuildError(f"Clip duration {duration_ms} ms exceeds max {max_duration_ms} ms")
    try:
        return hls.export_clip(
            run,
            RAW_TRACK,
            hls.MediaRange(clip.start_media_ms, clip.end_media_ms),
            output_path=output_path,
        )
    except hls.ExportRangeGapError as e:
        raise ClipRangeGapError(str(e)) from e
    except hls.ExportNoSegments as e:
        raise ClipRangeOutOfBoundsError(str(e)) from e
    except (hls.InitMissing, hls.ExportError) as e:
        raise ClipBuildError(str(e)) from e
