"""段 fMP4 → 内存 `Frame` —— `_fmp4` 的读向对称件。

    meta = hls.query_track(run, hls.Track.RAW)                  # 交 run，拿轨道快照
    list(hls.iter_frames(run, width=W, height=H))       # 按墙钟区间流式取帧

**帧带的是墙钟 ts，不是媒体轴时刻**（媒体轴被 EXTINF/tfdt 压紧过，段间断流在那条轴上不
存在）。墙钟 ts 只存在于 timestamps，故每一帧都是「像素来自 mp4、时间来自 `.timestamps.f64`」的合成物。

## 段内帧号 = timestamps 下标

写侧逐帧写 ts、ffmpeg 按 N 帧编出 N 帧，两者 1:1。读侧要维持它，解码命令**三处不能动**：

    concat:{raw_init.mp4}|{raw_segment_*.mp4}   拼 init 才解得开 fragment
    -vf select=between(n,k1,k2)                 按**帧号**选，不是按时间
    不用 -ss                                    它按时间 seek，会让 n 的原点漂掉

加 `-ss` 做"优化"不报错，表现是帧号整体平移：帧上的 ts 仍取自 timestamps、看着正确，像素却是
别的帧。

## 只服务 raw 轨

`processed` 不落 timestamps（有意的不对称），给不出带墙钟 ts 的帧。故 `iter_frames` 连 `track`
参数都不设，`_read_segment` 收到非 raw 轨道直接 `ValueError`——不静默返回空，「这条路不通」
与「这段没数据」必须分得开。

## 区间语义

`start_ts` / `end_ts` 是**闭区间**的墙钟秒，`None` 表示该侧不设限。两级裁剪：段级选出可能
命中的段（省 ffmpeg 调用次数），帧级在段内选 `[k_start, k_end]`（不解无效像素）。

依赖上界：`app.types`（域货币 `Frame`）+ numpy（timestamps 的货币）+ stdlib。ffmpeg 是**运行时**
依赖，`settings.ffmpeg_path` 只在函数体内 import。
"""

from __future__ import annotations

import subprocess
import tempfile
import threading
from typing import Iterator, List, Optional, Sequence

import numpy as np

from app.types.frame import Frame
from app.types.run import RunIdentity

from .types import SegmentMeta, Track

from . import _frame_timestamps, _layout, _read

# 本模块唯一服务的轨道。见模块 docstring 的「只服务 raw 轨」。
_RAW_TRACK = Track.RAW

# 单段解码的 ffmpeg 预算：max(下限, 帧数 × 单位)。实测整段 150 帧解码 73 ms，此处余量约
# 400×——它只用于兜「坏盘/网络盘上永久阻塞」，不是性能阈值。
_DECODE_TIMEOUT_FLOOR_S = 30
_DECODE_TIMEOUT_PER_FRAME_S = 0.2

# 失败时带进异常的 ffmpeg stderr 尾部长度
_STDERR_TAIL_CHARS = 500


class FrameTimestampsMissing(Exception):
    """缺该段 timestamps（或文件为空），无法把像素还原到原始采集时间。"""


def _require_raw(track: Track) -> None:
    """非 raw 轨一律拒绝，并把理由写进消息——它不是"暂不支持"，是不该问。"""
    if track != _RAW_TRACK:
        raise ValueError(
            f"解码只服务 {_RAW_TRACK!r} 轨，收到 {track!r}："
            "processed 是画完框的渲染结果、按契约不落 timestamps，给不出带墙钟 ts 的帧；"
            "离线反查要的本就是原始帧"
        )


def _read_exact(stream, buf: bytearray) -> bool:
    """把 stream 读满 buf；EOF 提前到达返回 False（管道上单次 readinto 可能短读，故循环）。"""
    view = memoryview(buf)
    got = 0
    while got < len(buf):
        n = stream.readinto(view[got:])
        if not n:
            return False
        got += n
    return True


def _build_cmd(
    run: RunIdentity,
    track: Track,
    start_ms: int,
    start: int,
    end: int,
    width: int,
    height: int,
) -> List[str]:
    """解出 `[start, end]` 闭区间帧号的 ffmpeg 命令（rawvideo bgr24 走管道）。

    四处不能动：`concat:` 拼 init、`select` 按帧号、**没有 `-ss`**（前三条见模块 docstring）、
    `select` 排在 `scale` 之前（反过来会把注定丢弃的帧也缩放一遍）。
    """
    from app.settings import settings  # 同 `_fmp4.encode`

    init = _layout.init_path(run, track)
    segment = _layout.segment_path(run, track, start_ms)
    return [
        settings.ffmpeg_path,
        "-loglevel", "error", "-hide_banner",
        "-i", f"concat:{init}|{segment}",
        "-vf", f"select=between(n\\,{start}\\,{end}),scale={width}:{height}",
        "-vframes", str(end - start + 1),
        "-vsync", "0",
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "pipe:1",
    ]


def _decode_failure(
    track: Track,
    start_ms: int,
    k: int,
    k_start: int,
    k_end: int,
    timed_out: threading.Event,
    budget: float,
    errf,
) -> str:
    """拼解码失败信息，带上 ffmpeg stderr 尾部（否则定位只能靠猜）。"""
    tail = ""
    try:
        errf.seek(0)
        tail = errf.read().decode("utf-8", "replace").strip()[-_STDERR_TAIL_CHARS:]
    except OSError:
        pass
    what = f"ffmpeg timeout after {budget:g}s" if timed_out.is_set() else "Incomplete frame"
    msg = (
        f"{what} from {_layout.segment_name(track, start_ms)} @ 段内帧 {k}"
        f"（请求区间 [{k_start},{k_end}]）"
    )
    return f"{msg}; ffmpeg stderr: {tail}" if tail else msg


def _run_ffmpeg(
    run: RunIdentity,
    track: Track,
    start_ms: int,
    timestamps: np.ndarray,
    k_start: int,
    k_end: int,
    width: int,
    height: int,
) -> Iterator[Frame]:
    """解出段内 `[k_start, k_end]` 闭区间的帧，逐帧 yield（像素来自管道、ts 来自 `timestamps[k]`）。

    这是本域**唯一的解码 I/O 边界**，测试把它换掉就能不起 ffmpeg 覆盖全部裁剪数学。
    """
    frame_size = width * height * 3
    n_frames = k_end - k_start + 1
    budget = max(_DECODE_TIMEOUT_FLOOR_S, n_frames * _DECODE_TIMEOUT_PER_FRAME_S)
    cmd = _build_cmd(run, track, start_ms, k_start, k_end, width, height)
    timed_out = threading.Event()

    # stderr 落临时文件而非 PIPE：PIPE 没人读，写满即死锁（`-loglevel error` 只是让它
    # 不容易写满，不是保证）。落文件后失败时还能把 ffmpeg 的原话带进异常，不必靠猜。
    with tempfile.TemporaryFile() as errf:
        with subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errf
        ) as proc:
            # 看门狗：坏盘/网络盘上 readinto 会无上限阻塞。kill 后 stdout 见 EOF →
            # 下面短读抛错。不在 BufferedReader 上混用 select（缓冲区里已有的数据
            # select 看不见）。
            def _on_timeout() -> None:
                timed_out.set()
                proc.kill()

            watchdog = threading.Timer(budget, _on_timeout)
            watchdog.daemon = True
            watchdog.start()
            try:
                for k in range(k_start, k_end + 1):
                    # 每帧新建 buffer：np.frombuffer 与它共享内存，上一帧已经交给调用方，
                    # 复用会就地改写别人手里的像素。顺带让返回的帧**可写**（下游 cv2
                    # 原地操作要），np.frombuffer 出来的数组本身是只读的。
                    buf = bytearray(frame_size)
                    if not _read_exact(proc.stdout, buf):
                        raise RuntimeError(
                            _decode_failure(
                                track, start_ms, k, k_start, k_end, timed_out, budget, errf,
                            )
                        )
                    yield Frame(
                        timestamp=float(timestamps[k]),
                        frame=np.frombuffer(buf, np.uint8).reshape((height, width, 3)),
                    )
            finally:
                watchdog.cancel()
                proc.kill()
                proc.wait()


def _read_segment(
    run: RunIdentity,
    track: Track,
    start_ms: int,
    *,
    width: int,
    height: int,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
) -> Iterator[Frame]:
    """单段解码 —— `insert_segment` 的逆运算；包内实现，公开面只用 `iter_frames`。

    Args:
        run: 该 run。
        track: 必须 `"raw"`。
        start_ms: 段键（索引里的墙钟起点毫秒）。
        width / height: 输出分辨率。**无默认值**——静默产出一个尺寸会在下游变成
            train-serve skew。
        start_ts / end_ts: 闭区间的墙钟秒，`None` 为该侧不设限。

    Returns:
        帧迭代器，按段内顺序。`timestamp` **位级等于**写入时的 `frame.timestamp`
        （timestamps 存的是 float64 原值），可直接与内存里的 ts 做 `==`。

    Raises:
        ValueError: `track` 不是 raw。
        FrameTimestampsMissing: 该段缺 `.timestamps.f64` 或索引为空，无法还原原始采集时间。
        RuntimeError: 解码短读或超时（消息带 ffmpeg stderr 尾部）。
        FileNotFoundError | OSError: 机器上没有 ffmpeg / 起不了子进程。

    **缺 timestamps 默认报错**：静默跳过会让离线分析结果缺帧却不被发现；本次不提供容错跳过
    模式。参数校验是即时的：本函数自己不是生成器，写错轨道在调用那一行就炸，不会潜伏到
    循环深处。
    """
    _require_raw(track)

    frame_timestamps_path = _layout.frame_timestamps_path(run, track, start_ms)
    if not frame_timestamps_path.is_file():
        raise FrameTimestampsMissing(
            f"Frame timestamps are missing for {track.value} segment {start_ms} of {run}: {frame_timestamps_path}"
        )
    timestamps = _frame_timestamps.read(frame_timestamps_path)
    if len(timestamps) == 0:
        raise FrameTimestampsMissing(
            f"Frame timestamps are empty for {track.value} segment {start_ms} of {run}: {frame_timestamps_path}"
        )

    # searchsorted 的返回天然自洽：k_start ∈ [0, len]、k_end ∈ [-1, len-1]，空区间
    # 一律落到 k_start > k_end。刻意不 clamp —— 把 k_end = -1（end_ts 早于本段首帧）
    # 救成 0 会把空区间误判成命中第 0 帧。
    k_start = 0 if start_ts is None else int(np.searchsorted(timestamps, start_ts, side="left"))
    k_end = (
        len(timestamps) - 1
        if end_ts is None
        else int(np.searchsorted(timestamps, end_ts, side="right")) - 1
    )
    if k_start > k_end:
        return iter(())

    return _run_ffmpeg(run, track, start_ms, timestamps, k_start, k_end, width, height)


def _select_segments(
    rows: Sequence[SegmentMeta],
    *,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
) -> List[SegmentMeta]:
    """按墙钟闭区间做段级裁剪；判据是段起始 ts，保持段索引顺序。仅用于解码；输入墙钟单调。

    `None` 表示该侧不设限。起点落在段中部时保留包含它的那一段；终点按段起始筛选。
    """
    if not rows:
        return []

    lo = 0
    if start_ts is not None:
        key = start_ts * 1000
        containing = [index for index, row in enumerate(rows) if row.start_ms <= key]
        lo = containing[-1] if containing else 0

    hi = len(rows) - 1
    if end_ts is not None:
        key = end_ts * 1000
        containing = [index for index, row in enumerate(rows) if row.start_ms <= key]
        hi = containing[-1] if containing else -1

    if lo > hi:
        return []
    return list(rows[lo : hi + 1])


def iter_frames(
    run: RunIdentity,
    *,
    width: int,
    height: int,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
) -> Iterator[Frame]:
    """跨段流式取帧：段级裁剪后逐段解码，按时序拼成一条。

    **无 `track` 参数，恒为 raw。** 内存占用 O(1 帧)：每段起一次 ffmpeg、边解边出。

    两级裁剪 = 轨道快照的段级区间（`_select_segments`）+ `_read_segment`（帧级）。
    `None` 表示该侧不设限，两级都原样收——**不能拿段起始数组的首尾当时间轴首尾**，那是段
    **起始** ts，末段的段首之后还有整整一段的帧。

    Raises: 同 `_read_segment`（首次迭代时才发生，本函数是生成器）。
    """
    snapshot = _read.query_track(run, _RAW_TRACK)
    for row in _select_segments(snapshot.segments, start_ts=start_ts, end_ts=end_ts):
        yield from _read_segment(
            run, _RAW_TRACK, row.start_ms,
            width=width, height=height, start_ts=start_ts, end_ts=end_ts,
        )
