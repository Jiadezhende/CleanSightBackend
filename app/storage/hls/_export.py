"""HLS 整轨转封装与区间裁剪：一次选段，生成清单、出片并返回素材元数据。

调用方只提供 `output_path`；领域在目标父目录下创建本次独立临时子目录，清单与未发布成品
都放里面。成功校验后以不覆盖方式发布到 `output_path`，再清理临时目录；失败清理本次临时
资源，清理异常只 warning，不遮蔽原始失败。

素材以段索引为唯一来源；输出清单使用绝对路径，不得写入素材目录。区间为媒体轴半开区间，
轨尾允许截断；墙钟元数据与出片使用同一次选段。FFmpeg 配置在执行时读取，导入不初始化
Settings。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Sequence

from app.types.run import RunIdentity
from . import _layout, _read, _timeline, _vod
from ._read import NoSegments, SegmentMissing
from ._timeline import MediaTimeline
from .types import ClipExportResult, ExportResult, MediaRange, SegmentMeta

logger = logging.getLogger(__name__)
_CLIP_PRESET = "veryfast"
_CLIP_CRF = "23"
_CLIP_PIX_FMT = "yuv420p"
_REMUX_TIMEOUT_PER_SEGMENT_S = 5
_REMUX_TIMEOUT_FLOOR_S = 120
_CLIP_TIMEOUT_PER_SECOND_S = 4
_CLIP_TIMEOUT_FLOOR_S = 60
_WORK_DIR_PREFIX = ".hls-export-"


class ExportError(Exception):
    """导出失败基类。调用方按子类翻译；只有子类带信息量，基类不直接抛。"""


class ExportNoSegments(NoSegments, ExportError):
    """该轨没有已登记的段，或请求区间与所有已登记段都不相交。"""


class ExportSegmentMissing(SegmentMissing, ExportError):
    """段索引登记了段，但段文件不在盘上（源素材被回收 / 未落盘完成）。"""


class ExportRangeError(ExportError):
    """媒体区间非法。"""


class ExportRangeGapError(ExportError):
    """区间跨真实录制停顿；跨越它的成片会声称一段并不存在的连续录像。"""


class ExportExecutionError(ExportError):
    """执行或产物失败：ffmpeg 非零退出 / 超时 / 缺二进制、临时清单写失败、目标冲突、产物缺失或为空。"""


def export_track(run: RunIdentity, track: str, *, output_path: Path) -> ExportResult:
    """转封装当前已登记段；缺段/init、目标冲突或执行失败时抛领域异常。"""
    _layout.require_track(track)
    snapshot = _read.query_track(run, track)
    rows: List[SegmentMeta] = list(snapshot.segments)
    if not rows:
        raise ExportNoSegments(f"No {track} segments for {run}")
    init_path = _read.query_init(run, track)
    _require_segment_files(run, track, rows)
    target = Path(output_path)
    _prepare_target(target, init_path)

    work = _make_work_dir(target)
    try:
        staged = work / "output.mp4"
        manifest = _write_manifest(
            work / "manifest.m3u8", run, track, rows, init_path=init_path,
        )
        _run_remux(manifest, staged, n_segments=len(rows))
        size = _require_nonempty_output(staged)
        _publish(staged, target)
        return ExportResult(target, size, len(rows))
    finally:
        _cleanup_work(work)


def export_clip(
    run: RunIdentity, track: str, media_range: MediaRange, *, output_path: Path,
) -> ClipExportResult:
    """裁剪媒体半开区间；先校验范围、选段、断流，再检查素材与执行。

    无轨或区间完全出界均抛 ExportNoSegments；非法范围抛 ExportRangeError。
    返回的 duration_ms 是轨尾截断后的媒体时长，不是墙钟差或探测时长。
    """
    _layout.require_track(track)
    _require_media_range(media_range)
    snapshot = _read.query_track(run, track)
    if not snapshot.segments:
        raise ExportNoSegments(f"No {track} segments for {run}")
    timeline = _timeline.build_timeline(snapshot)
    window = timeline._select(media_range.start_ms, media_range.end_ms)
    if not window:
        raise ExportNoSegments(
            f"No {track} segments overlap media range "
            f"[{media_range.start_ms}, {media_range.end_ms}) for {run}"
        )
    _require_no_gap(window, track)
    init_path = _read.query_init(run, track)

    rows = [placed.segment for placed in window._placed]
    _require_segment_files(run, track, rows)

    actual_end = min(media_range.end_ms, window.duration_ms)
    duration_ms = actual_end - media_range.start_ms
    target = Path(output_path)
    _prepare_target(target, init_path)

    work = _make_work_dir(target)
    try:
        staged = work / "output.mp4"
        manifest = _write_manifest(
            work / "manifest.m3u8", run, track, rows, init_path=init_path,
        )
        _run_clip(
            manifest,
            staged,
            offset_s=window._media_offset_ms(media_range.start_ms) / 1000,
            duration_s=duration_ms / 1000,
        )
        size = _require_nonempty_output(staged)
        _publish(staged, target)
        return ClipExportResult(
            target, size, len(rows),
            window.wall_ms_at(media_range.start_ms),
            window.wall_ms_at(actual_end),
            duration_ms,
        )
    finally:
        _cleanup_work(work)


def _prepare_target(target: Path, init_path: Path) -> None:
    """目标校验：后缀、父目录、已存在、不能写回源素材目录。"""
    if os.path.lexists(target):
        raise ExportExecutionError(f"Output target already exists: {target}")
    if target.suffix.lower() != ".mp4":
        raise ExportExecutionError(f"Output target must have .mp4 suffix: {target}")
    if not target.parent.is_dir():
        raise ExportExecutionError(f"Output directory does not exist: {target.parent}")
    if target.parent.resolve() == init_path.parent.resolve():
        raise ExportExecutionError("Export output must be outside the source directory")


def _make_work_dir(target: Path) -> Path:
    """在目标父目录下创建本次独立临时子目录；与成品同卷，便于硬链接发布。"""
    try:
        return Path(tempfile.mkdtemp(prefix=_WORK_DIR_PREFIX, dir=str(target.parent)))
    except OSError as e:
        raise ExportExecutionError(
            f"Failed to create export work directory under {target.parent}: {e}"
        ) from e


def _cleanup_work(work: Path) -> None:
    """清理本次临时资源；失败只 warning，交给上层 TTL 兜底。"""
    try:
        shutil.rmtree(work)
    except OSError as e:
        logger.warning("[HlsExport] Failed to clean export work directory | path=%s | %s", work, e)


def _require_media_range(media_range: MediaRange) -> None:
    if media_range.start_ms < 0:
        raise ExportRangeError(
            f"Invalid range: start_media_ms={media_range.start_ms} < 0"
        )
    if media_range.end_ms <= media_range.start_ms:
        raise ExportRangeError(
            f"Invalid range: end_media_ms={media_range.end_ms} <= "
            f"start_media_ms={media_range.start_ms}"
        )


def _require_segment_files(
    run: RunIdentity, track: str, rows: Sequence[SegmentMeta],
) -> None:
    """清单登记过的段必须都还在盘上。

    清单是"有哪些段"的唯一真源，但它不锁文件：源资源回收与本次读取仍可能竞争。缺一个就
    失败，而不是把这几段喂给 ffmpeg——少段的表现是一段静默截短或一条晦涩的退出码。
    """
    for row in rows:
        path = _layout.segment_path(run, track, row.start_ms)
        if not path.is_file():
            raise ExportSegmentMissing(
                f"{_layout.segment_name(track, row.start_ms)} is registered in the {track} "
                f"playlist but missing on disk: {path}"
            )


def _require_no_gap(window: MediaTimeline, track: str) -> None:
    """区间跨真实断流即拒绝——成片会声称一段并不存在的连续录像。

    断流判据（阈值 + 墙钟空隙）在 `_timeline`，与 `TrackMeta.gap_total_ms` 同源。
    """
    gap = _timeline.first_gap(window)
    if gap is None:
        return
    cur, nxt, gap_ms = gap
    raise ExportRangeGapError(
        f"Recording gap of {gap_ms / 1000:.2f}s between "
        f"{_layout.segment_name(track, cur.segment.start_ms)} and "
        f"{_layout.segment_name(track, nxt.segment.start_ms)} "
        f"(threshold {_timeline.GAP_THRESHOLD_MS / 1000:.2f}s); a clip spanning it would "
        f"claim continuous footage that does not exist"
    )

# TODO 建议把清单完整生命周期：构造、uri_encoder(可选)编码、渲染成str（注意不负责写入文件）的流程整合成一个_m3u8里的函数
# 目前这套编排在_export,_read都有重复
def _write_manifest(
    path: Path,
    run: RunIdentity,
    track: str,
    rows: Sequence[SegmentMeta],
    *,
    init_path: Path,
) -> Path:
    """写本次操作的 VOD 清单：条目是源素材的绝对路径，清单在本次临时目录里。

    `init_path` 由调用方传入（已用 `_read.query_init` 校验过），本函数不再重建路径。
    HLS demuxer 按**清单自身所在目录**解析相对 URI，所以素材不在清单旁边时必须写绝对路径。
    URI 用正斜杠：Windows 反斜杠形态 ffmpeg 解析不到（实测首段即失败）。
    """
    entries = [
        _vod.VodEntry(
            uri=_to_abs_posix_uri(_layout.segment_path(run, track, row.start_ms)),
            duration_s=row.duration_ms / 1000,
        )
        for row in rows
    ]
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(_vod.render_vod(entries, init_uri=_to_abs_posix_uri(init_path)))
    except OSError as e:
        raise ExportExecutionError(
            f"Failed to write temporary playlist {path}: {e}"
        ) from e
    return path


def _publish(staged: Path, target: Path) -> None:
    """把已校验成品发布到目标，绝不覆盖已有文件。

    优先 `os.link`：同卷硬链接在目标名上原子出现，且目标已存在时 `FileExistsError`。
    文件系统不支持硬链接时退回 `O_CREAT|O_EXCL` 独占创建 + 复制；复制失败只删除本次创建
    的目标，不碰调用方已有文件。
    """
    try:
        os.link(staged, target)
        return
    except FileExistsError as e:
        raise ExportExecutionError(f"Output target already exists: {target}") from e
    except OSError as e:
        logger.info(
            "[HlsExport] hardlink unavailable, falling back to exclusive copy | %s", e,
        )
    _publish_copy(staged, target)


def _publish_copy(staged: Path, target: Path) -> None:
    created = False
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        created = True
        with os.fdopen(fd, "wb") as dst, staged.open("rb") as src:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
    except FileExistsError as e:
        raise ExportExecutionError(f"Output target already exists: {target}") from e
    except OSError as e:
        if created:
            try:
                target.unlink()
            except OSError:
                logger.warning(
                    "[HlsExport] Failed to remove partial output after publish failure | path=%s",
                    target,
                )
        raise ExportExecutionError(f"Failed to publish output {target}: {e}") from e


def _to_abs_posix_uri(path: Path) -> str:
    """清单里的 URI：绝对路径 + 正斜杠。"""
    return path.absolute().as_posix()


def _run_remux(manifest: Path, target: Path, *, n_segments: int) -> None:
    """HLS demuxer 串 fragment → mp4 容器，纯 remux 不重编码。"""
    cmd = [
        _ffmpeg_bin(),
        "-n", "-nostdin", "-loglevel", "error",
        "-allowed_extensions", "ALL",
        "-i", str(manifest),
        # 段本就是 H.264/yuv420p（`_fmp4` 落盘时已转），换容器即可：磁盘速度、零二次画质损失。
        "-c", "copy",
        # moov 前置，边下边播 / 拖动 seek 不用等整个文件
        "-movflags", "+faststart",
        "-f", "mp4",
        str(target),
    ]
    _run_ffmpeg(cmd, timeout=max(_REMUX_TIMEOUT_FLOOR_S, n_segments * _REMUX_TIMEOUT_PER_SEGMENT_S))


def _run_clip(manifest: Path, target: Path, *, offset_s: float, duration_s: float) -> None:
    """区间裁剪：输出侧 seek + 重编码，得到 ms 精度的独立 mp4。"""
    cmd = [
        _ffmpeg_bin(),
        "-n", "-nostdin", "-loglevel", "error",
        "-allowed_extensions", "ALL",
        "-i", str(manifest),
        # -ss/-to 在 -i 之后 = 输出侧 seek，别挪到前面（见模块 docstring）
        "-ss", f"{offset_s:.3f}",
        "-to", f"{offset_s + duration_s:.3f}",
        "-c:v", "libx264",
        "-preset", _CLIP_PRESET,
        "-crf", _CLIP_CRF,
        "-pix_fmt", _CLIP_PIX_FMT,
        "-an",
        "-movflags", "+faststart",
        "-f", "mp4",
        str(target),
    ]
    _run_ffmpeg(cmd, timeout=max(_CLIP_TIMEOUT_FLOOR_S, int(duration_s * _CLIP_TIMEOUT_PER_SECOND_S)))


def _run_ffmpeg(cmd: List[str], *, timeout: int) -> None:
    """跑一次 ffmpeg；非零退出 / 超时 / 缺二进制统一折成 `ExportExecutionError`。

    `encoding="utf-8", errors="replace"`：ffmpeg 的 stderr 里可能带任意字节（中文路径、
    终端 locale 不同），按 locale 解码会在错误处理路径上再抛 `UnicodeDecodeError`，
    把一次本该可翻译的失败变成 500。
    """
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise ExportExecutionError(f"ffmpeg timeout after {timeout}s") from e
    except FileNotFoundError as e:
        raise ExportExecutionError(f"ffmpeg binary not found: {cmd[0]}") from e
    if result.returncode != 0:
        raise ExportExecutionError(
            f"ffmpeg failed (exit={result.returncode}): {(result.stderr or '')[-1500:]}"
        )


def _require_nonempty_output(target: Path) -> int:
    """产物检查：在盘且非空。只验证文件非空，不保证视频流或实际时长正确。"""
    try:
        size = target.stat().st_size
    except OSError as e:
        raise ExportExecutionError(
            f"Output file missing after ffmpeg: {target} ({e})"
        ) from e
    if size <= 0:
        raise ExportExecutionError(f"Output file is empty after ffmpeg: {target}")
    logger.info("[HlsExport] Export completed | output=%s | bytes=%d", target, size)
    return size


def _ffmpeg_bin() -> str:
    """执行时读取 FFmpeg 路径。

    **不在模块级 import `app.settings`**：facade 的导入不该实例化配置。路径解析、编码默认值
    与超时是域内执行配置，公开接口不接收它们。
    """
    from app.settings import settings

    return str(settings.ffmpeg_path)
