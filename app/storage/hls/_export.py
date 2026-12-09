"""录制媒体导出 —— 整轨转封装与媒体区间裁剪，源检查、清单、执行、产物检查与失败收尾都在域内。

    size = hls.export(run, "raw", output_path=out)               # 整轨：-c copy 换容器
    size = hls.export_in_range(run, "raw", window,               # 区间：重编码 + 精确裁剪
                               start_media_ms=1_000, end_media_ms=4_500,
                               output_path=out)

调用方只决定「导哪条轨、导哪一段、产物落在哪」；临时清单、ffmpeg 命令、超时与失败清理都
不出域。`window` 是调用方用 `query_timeline(run, track).select(...)` 选好的窗口，本域再校验
它与轨、顺序和范围的相容性——墙钟元数据与导出素材必须是同一批段。

四条会**静默出错**的前提（每条都踩过，别绕开）：

- **段只从清单来**（`_read.list_segments`）。喂未登记的段给 ffmpeg 会 exit 0、无任何日志、
  产出少一截的 mp4，见 `docs/kb/DESIGN_SEGMENT_CONCAT.md` §5.3。
- **不用 `-f concat`**：fMP4 fragment 无 moov，单独 demux 解不出 codec init（同上文 §2）。
- **`-ss` 必须在 `-i` 之后**（输出侧 seek）。挪到输入侧 exit 0，产出零流空壳。
- **清单不能落在素材目录**：每次操作建独立临时目录，条目写源素材的**绝对路径 + 正斜杠**
  （Windows 反斜杠会被 HLS demuxer 当相对 URI，实测首段即加载失败）。素材目录只读、同一
  素材并发导出都靠这一条。

## 产物所有权

输出位置由调用方决定。**已有目标一律拒绝**（不覆盖、也不在失败时删它）；失败只回收本次
新建的产物与临时目录，成功产物交给调用方管理。清理失败只记 warning，不掩盖原始异常。

依赖上界：stdlib + `app.types`；`app.settings` 只在执行时于函数体内读（导入预算与
facade 不触发配置实例初始化）。
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, List, Sequence

from app.types.run import RunIdentity

from . import _layout, _read, _timeline, _vod
from ._timeline import MediaTimeline, PlacedSegment
from .types import Segment

logger = logging.getLogger(__name__)

# 区间导出的编码默认值。`veryfast` 是既有契约（送标素材要能在交互时限内出片），不走配置。
_CLIP_PRESET = "veryfast"
_CLIP_CRF = "23"
_CLIP_PIX_FMT = "yuv420p"

# 超时按段数 / 时长估。remux 是磁盘速度（无解码编码），5s/段 是很宽的余量；重编码按时长
# 给 4s/s 的余量，两者都有下限。
_REMUX_TIMEOUT_PER_SEGMENT_S = 5
_REMUX_TIMEOUT_FLOOR_S = 120
_CLIP_TIMEOUT_PER_SECOND_S = 4
_CLIP_TIMEOUT_FLOOR_S = 60

# 每次操作一个独立临时目录；前缀只用于人工排查残留。
_TEMP_PREFIX = "cleansight-hls-export-"


# ---------------------------------------------------------------------------
# 领域异常：业务层按子类翻译成自己的错误码 / HTTP 状态，领域里没有 HTTP 与 Lab 词汇
# ---------------------------------------------------------------------------


class ExportError(Exception):
    """导出失败基类。调用方按子类翻译；只有子类带信息量，基类不直接抛。"""


class ExportNoSegments(ExportError):
    """该轨没有已登记的段（清单为空 / 全是在途段）。"""


class ExportInitMissing(ExportError):
    """缺 `{track}_init.mp4`：fMP4 fragment 需要 `EXT-X-MAP` 才能解码。"""


class ExportSegmentMissing(ExportError):
    """清单登记了段，但段文件不在盘上（源素材被回收 / 未落盘完成）。"""


class ExportRangeError(ExportError):
    """区间或窗口与轨不相容：区间非法、窗口不属于该轨、顺序错乱或不是该轨的连续切片。"""


class ExportRangeGapError(ExportError):
    """区间跨真实录制停顿；跨越它的成片会声称一段并不存在的连续录像。"""


class ExportExecutionError(ExportError):
    """执行或产物失败：ffmpeg 非零退出 / 超时 / 缺二进制、临时清单写失败、目标冲突、产物缺失或为空。"""


# ---------------------------------------------------------------------------
# 对外动作
# ---------------------------------------------------------------------------


def export(run: RunIdentity, track: str, *, output_path: Path) -> int:
    """把该 run 该轨**此刻已登记**的段转封装成单个 mp4，返回产物字节数。

    纯 `-c copy`：段落盘时已是 H.264/yuv420p，换容器即可（磁盘速度、零二次画质损失）。
    不等待后续录制——导的是本次读到的清单快照。

    Args:
        run: 导出哪个 run。
        track: `"raw"` 或 `"processed"`。
        output_path: 产物路径。由调用方决定；**已存在即拒绝**，成功后归调用方管理。

    Raises:
        ExportNoSegments: 清单里没有段。
        ExportInitMissing: 缺该轨的 init 段。
        ExportSegmentMissing: 登记过的段文件不在盘上。
        ExportExecutionError: 目标已存在 / 清单写失败 / ffmpeg 失败、超时、缺二进制 / 产物缺失。
    """
    _layout.require_track(track)

    segments = _read.list_segments(run, track)
    if not segments:
        raise ExportNoSegments(
            f"No {track} segments for task_id={run.task_id}, step_id={run.step_id} "
            f"(wrong track, or the first segment is still transcoding)"
        )
    _require_init(run, track)
    _require_sources(run, segments)

    target = _claim_output(output_path)
    return _execute(
        run,
        track,
        segments,
        target=target,
        execute=lambda manifest, out: _run_remux(
            manifest, out, n_segments=len(segments)
        ),
    )


def export_in_range(
    run: RunIdentity,
    track: str,
    window: MediaTimeline,
    *,
    start_media_ms: int,
    end_media_ms: int,
    output_path: Path,
) -> int:
    """把媒体轴半开区间 `[start_media_ms, end_media_ms)` 裁成 mp4，返回产物字节数。

    重编码（libx264 / `veryfast` / crf 23 / yuv420p），`-ss`/`-to` 放在 `-i` 之后做输出侧
    精确裁剪。区间尾越过轨尾时产物自然截到素材末尾——**轨尾截断是允许的**，不补黑、不报错。

    Args:
        run / track: 素材所在 run 与轨道。
        window: 调用方选好的窗口（`query_timeline(...).select(start, end)`）。域内校验它
            属于该轨、墙钟升序、媒体轴上首尾相接，且与当前清单的落点一致。
        start_media_ms / end_media_ms: **媒体轴毫秒**（不是 `list_segments_in_range` 的墙钟
            秒），`end_media_ms` 必须大于 `start_media_ms`。
        output_path: 产物路径。由调用方决定；**已存在即拒绝**，成功后归调用方管理。

    Raises:
        ExportRangeError: 区间非法，或窗口与轨 / 顺序 / 范围不相容。
        ExportNoSegments: 该轨没有已登记段。
        ExportRangeGapError: 区间跨真实录制停顿。
        ExportInitMissing / ExportSegmentMissing: 源素材缺失。
        ExportExecutionError: 目标已存在 / 清单写失败 / ffmpeg 失败、超时、缺二进制 / 产物缺失。

    **检查顺序是契约**：区间 → 无段 → 窗口 → 断流 → init → 缺段 → 目标 → 执行。
    前置检查失败不计一次 ffmpeg 调用；错误优先级与迁移前 Lab 逐条一致。
    """
    _layout.require_track(track)
    _require_range(start_media_ms, end_media_ms)

    timeline = _read.query_timeline(run, track)
    if not timeline:
        raise ExportNoSegments(
            f"No {track} segments for task_id={run.task_id}, step_id={run.step_id} "
            f"(wrong track, or the first segment is still transcoding)"
        )

    placed = _validated_window(
        timeline, window, track,
        start_media_ms=start_media_ms, end_media_ms=end_media_ms,
    )
    _require_no_gap(window)
    _require_init(run, track)
    _require_sources(run, [p.seg for p in placed])

    # 校验保证 start 落在窗口首段起点之后，故偏移非负；取子集时 ffmpeg 把首段 tfdt 归一到
    # 0，所以偏移是纯减法，不需要知道整条轨的原点在哪。
    offset_s = window.media_offset_ms(start_media_ms) / 1000.0
    duration_s = (end_media_ms - start_media_ms) / 1000.0

    target = _claim_output(output_path)
    return _execute(
        run,
        track,
        [p.seg for p in placed],
        target=target,
        execute=lambda manifest, out: _run_clip(
            manifest, out, offset_s=offset_s, duration_s=duration_s
        ),
    )


# ---------------------------------------------------------------------------
# 前置检查：源素材、范围、窗口
# ---------------------------------------------------------------------------


def _require_init(run: RunIdentity, track: str) -> None:
    """缺 init 就没有 codec init：先报这一档，别让 ffmpeg 用一条晦涩的退出码替我们报。

    文案与回放的 503 同句：只带 task / step / track。文件名（`{track}_init.mp4`）是落盘
    实现细节，调用方无法据此做任何分支；给了反而把命名规则带到错误契约里。
    """
    if not _layout.init_path(run, track).is_file():
        raise ExportInitMissing(
            f"The {track} track's init segment is missing for task {run.task_id} "
            f"step {run.step_id}. The first segment is still transcoding; it is not "
            f"available yet."
        )


def _require_sources(run: RunIdentity, segments: Sequence[Segment]) -> None:
    """清单登记过的段必须都还在盘上。

    清单是"有哪些段"的唯一真源，但它不锁文件：源资源回收与本次读取仍可能竞争。缺一个就
    失败，而不是把这几段喂给 ffmpeg——少段的表现是一段静默截短或一条晦涩的退出码。
    """
    for seg in segments:
        path = _layout.segment_path(run, seg.ref)
        if not path.is_file():
            raise ExportSegmentMissing(
                f"{_layout.segment_name(seg.ref)} is registered in the {seg.ref.track} "
                f"playlist but missing on disk: {path}"
            )


def _require_range(start_media_ms: int, end_media_ms: int) -> None:
    """媒体毫秒区间的基本合法性。**别拿 `list_segments_in_range` 的墙钟秒来套。**"""
    if start_media_ms < 0:
        raise ExportRangeError(
            f"Invalid range: start_media_ms={start_media_ms} < 0"
        )
    if end_media_ms <= start_media_ms:
        raise ExportRangeError(
            f"Invalid range: end_media_ms={end_media_ms} <= "
            f"start_media_ms={start_media_ms}"
        )


def _validated_window(
    timeline: MediaTimeline,
    window: MediaTimeline,
    track: str,
    *,
    start_media_ms: int,
    end_media_ms: int,
) -> List[PlacedSegment]:
    """校验调用方交来的窗口是本轨当前媒体轴的**连续切片**，且区间起点落在窗口内。

    「同一批段」是墙钟元数据与导出素材一致的全部前提：Lab 用这个窗口算出 `start_ms` /
    `end_ms` 落库，导出必须用同一批段的同一落点。窗口要是别的轨的、重排过的，或与当前
    清单的媒体落点对不上（清单在两次读取之间被追加/回收），两者的时长与起点就会静默错位。
    """
    placed = list(window)
    if not placed:
        raise ExportRangeError(f"Window is empty for {track} track")
    for p in placed:
        if p.seg.ref.track != track:
            raise ExportRangeError(
                f"Window segment {_layout.segment_name(p.seg.ref)} does not belong to "
                f"track {track!r}"
            )
    for prev, cur in zip(placed, placed[1:]):
        if cur.seg.ref.ts_ms <= prev.seg.ref.ts_ms:
            raise ExportRangeError(
                f"Window is not ordered by wall clock: "
                f"{_layout.segment_name(cur.seg.ref)} follows "
                f"{_layout.segment_name(prev.seg.ref)}"
            )
        if cur.media_start_ms != prev.media_end_ms:
            raise ExportRangeError(
                f"Window is not contiguous on the media axis: "
                f"{_layout.segment_name(prev.seg.ref)} ends at {prev.media_end_ms} ms but "
                f"{_layout.segment_name(cur.seg.ref)} starts at {cur.media_start_ms} ms"
            )

    expected = {p.seg.ref: p.media_start_ms for p in timeline}
    for p in placed:
        offset = expected.get(p.seg.ref)
        if offset != p.media_start_ms:
            raise ExportRangeError(
                f"Window segment {_layout.segment_name(p.seg.ref)} is at media "
                f"{p.media_start_ms} ms but the current {track} playlist places it at "
                f"{offset}; the manifest changed since the window was selected"
            )

    first, last = placed[0], placed[-1]
    if not first.media_start_ms <= start_media_ms < last.media_end_ms:
        raise ExportRangeError(
            f"Range start {start_media_ms} ms is outside the selected window "
            f"[{first.media_start_ms}, {last.media_end_ms}) ms"
        )
    return placed


def _require_no_gap(window: MediaTimeline) -> None:
    """区间跨真实断流即拒绝——成片会声称一段并不存在的连续录像。

    断流判据（阈值 + 墙钟空隙）在 `_timeline`，与回放时间轴的 `range_gap` / `gap_total_ms`
    同源。
    """
    gap = _timeline.first_gap(window)
    if gap is None:
        return
    cur, nxt, gap_ms = gap
    raise ExportRangeGapError(
        f"Recording gap of {gap_ms / 1000:.2f}s between "
        f"{_layout.segment_name(cur.seg.ref)} and {_layout.segment_name(nxt.seg.ref)} "
        f"(threshold {_timeline.GAP_THRESHOLD_MS / 1000:.2f}s); a clip spanning it would "
        f"claim continuous footage that does not exist"
    )


# ---------------------------------------------------------------------------
# 执行：临时清单 → ffmpeg → 产物检查，失败回收
# ---------------------------------------------------------------------------


def _claim_output(output_path: Path) -> Path:
    """认领输出位置：**已存在一律拒绝**。

    不覆盖、也不在失败时删它——调用前就在盘上的文件不属于本次操作。源素材同样因此受保护：
    段文件本就存在，把它当目标会在这一步被拦下，不会走到 ffmpeg。
    """
    target = Path(output_path)
    if target.exists():
        raise ExportExecutionError(f"Output target already exists: {target}")
    return target


def _execute(
    run: RunIdentity,
    track: str,
    segments: Sequence[Segment],
    *,
    target: Path,
    execute: Callable[[Path, Path], None],
) -> int:
    """在独立临时目录里写清单、执行 ffmpeg、检查产物；失败回收本次产物与临时目录。"""
    try:
        with _workdir() as work:
            manifest = _write_manifest(
                work / "vod.m3u8",
                run,
                track,
                segments,
            )
            execute(manifest, target)
            size = _checked_size(target)
            logger.info(
                "[storage.hls] 导出完成: task_id=%s step_id=%s track=%s segments=%d "
                "bytes=%d output=%s",
                run.task_id, run.step_id, track, len(segments), size, target,
            )
            return size
    except BaseException:
        # 也覆盖 KeyboardInterrupt / 取消：本次新建的产物不能留下，否则下一次同位置会撞上
        # 「目标已存在」。抛原始异常——回收失败只记 warning（`_discard` 内部处理）。
        _discard(target)
        raise


@contextmanager
def _workdir() -> Iterator[Path]:
    """本次操作的独立临时目录；退出时回收，失败只记 warning 不掩盖原始异常。"""
    path = Path(tempfile.mkdtemp(prefix=_TEMP_PREFIX))
    try:
        yield path
    finally:
        try:
            shutil.rmtree(path)
        except OSError as e:
            logger.warning("[storage.hls] 临时目录回收失败，留待系统清理: %s (%s)", path, e)


def _write_manifest(
    path: Path,
    run: RunIdentity,
    track: str,
    segments: Sequence[Segment],
) -> Path:
    """写本次操作的 VOD 清单：条目是源素材的绝对路径，清单落在临时目录。

    HLS demuxer 按**清单自身所在目录**解析相对 URI，所以素材不在清单旁边时必须写绝对路径。
    URI 用正斜杠：Windows 反斜杠形态 ffmpeg 解析不到（实测首段即失败）。
    """
    entries = [
        _vod.VodEntry(
            uri=_uri(_layout.segment_path(run, seg.ref)),
            duration_s=seg.duration_s,
        )
        for seg in segments
    ]
    try:
        path.write_text(
            _vod.render_vod(entries, map_uri=_uri(_layout.init_path(run, track))),
            encoding="utf-8",
        )
    except OSError as e:
        raise ExportExecutionError(
            f"Failed to write temporary playlist {path}: {e}"
        ) from e
    return path


def _uri(path: Path) -> str:
    """源素材在清单里的 URI：绝对路径 + 正斜杠。"""
    return path.absolute().as_posix()


def _run_remux(manifest: Path, target: Path, *, n_segments: int) -> None:
    """HLS demuxer 串 fragment → mp4 容器，纯 remux 不重编码。"""
    cmd = [
        _ffmpeg_bin(),
        "-y", "-loglevel", "error",
        "-allowed_extensions", "ALL",
        "-i", str(manifest),
        # 段本就是 H.264/yuv420p（`_fmp4` 落盘时已转），换容器即可：磁盘速度、零二次画质损失。
        "-c", "copy",
        # moov 前置，边下边播 / 拖动 seek 不用等整个文件
        "-movflags", "+faststart",
        "-f", "mp4",
        str(target),
    ]
    _run(cmd, timeout=max(_REMUX_TIMEOUT_FLOOR_S, n_segments * _REMUX_TIMEOUT_PER_SEGMENT_S))


def _run_clip(manifest: Path, target: Path, *, offset_s: float, duration_s: float) -> None:
    """区间裁剪：输出侧 seek + 重编码，得到 ms 精度的独立 mp4。"""
    cmd = [
        _ffmpeg_bin(),
        "-y", "-loglevel", "error",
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
    _run(cmd, timeout=max(_CLIP_TIMEOUT_FLOOR_S, int(duration_s * _CLIP_TIMEOUT_PER_SECOND_S)))


def _run(cmd: List[str], *, timeout: int) -> None:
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


def _checked_size(target: Path) -> int:
    """产物检查：在盘且非空。空壳（0 字节）不能算成功，`-ss` 踩空时会产出它。"""
    try:
        size = target.stat().st_size
    except OSError as e:
        raise ExportExecutionError(
            f"Output file missing after ffmpeg: {target} ({e})"
        ) from e
    if size <= 0:
        raise ExportExecutionError(f"Output file is empty after ffmpeg: {target}")
    return size


def _discard(target: Path) -> None:
    """回收本次失败产物。目标本就不存在时是空操作；删不掉只记 warning。"""
    try:
        target.unlink(missing_ok=True)
    except OSError as e:
        logger.warning("[storage.hls] 失败产物回收失败: %s (%s)", target, e)


def _ffmpeg_bin() -> str:
    """执行时读取 FFmpeg 路径。

    **不在模块级 import `app.settings`**：facade 的导入不该实例化配置。路径解析、编码默认值
    与超时是域内执行配置，公开接口不接收它们。
    """
    from app.settings import settings

    return str(settings.ffmpeg_path)
