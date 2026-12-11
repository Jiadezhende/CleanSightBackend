"""hls 导出面端到端验证：真实 ffmpeg + 真实落盘素材。

不需要后端服务、RTSP、数据库或推理引擎，只需 FFmpeg：用 `hls.insert_segment` 把**合成帧**
写成真实 fMP4 段（每段一个纯色，颜色同时编码段号），再走 `hls.export_track` / `hls.export_clip`
出片，用 ffmpeg 探时长、抽帧验色——**时长与内容都对得上**才算过。

单测（`tests/test_hls_export.py`）mock 掉 ffmpeg，抓不到"清单里的绝对路径真的能被 HLS
demuxer 解析"这件事；两者互补，都要跑。

用法:
    python integration_tests/test_hls_export.py [--keep]

参数:
    --keep   保留生成的临时存储根（默认结束即删）

测试项:
    T1  整轨导出：时长 = Σ EXTINF，三段颜色依次对得上
    T2  区间导出：起点落段中部，产物时长 = 区间长，首帧颜色是起点所在段
    T3  轨尾截断：区间越过轨尾 → 产物截到素材末尾，不报错
    T4  临时清单不进素材目录：两次导出后 hls/ 下没有多出条目
    T5  已有目标拒绝覆盖：文件内容不变
    T6  区间跨断流拒绝：不启动 ffmpeg
    T7  同一素材并发导出：各自独立临时目录，互不干扰
    T8  执行失败回收：损坏 init → 明确异常、不留下成品/清单/临时目录

素材放在带空格 / 中文 / `@` 的目录下，同时验证"清单条目是素材绝对路径"在特殊字符路径上成立。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Tuple

import numpy as np

# 本脚本不碰 DB / 告警：缺省填不可达占位值，避免读到部署配置里的真实库（同 tests/conftest.py）。
os.environ.setdefault("CLEANSIGHT_DB_HOST", "db.invalid")
os.environ.setdefault("CLEANSIGHT_DB_PORT", "5432")
os.environ.setdefault("CLEANSIGHT_DB_NAME", "test")
os.environ.setdefault("CLEANSIGHT_DB_USER", "test")
os.environ.setdefault("CLEANSIGHT_DB_PASSWORD", "test")
os.environ.setdefault("CLEANSIGHT_ALARM_REPORT_URL", "http://alarm.invalid/report")

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.settings import settings          # noqa: E402  —— 必须先改 storage_dir 再落盘
from app.storage import hls, runs
from app.storage.hls import Track          # noqa: E402
from app.storage.hls import _layout      # noqa: E402
from app.types.frame import Frame          # noqa: E402
from app.types.run import RunIdentity      # noqa: E402

FPS = 15.0
FRAMES_PER_SEG = 30                        # 2.0 s/段
N_SEG = 3
W, H = 320, 240
BASE_TS = 1_700_000_000.0

# BGR（`Frame.frame` 按 cv2 约定是 BGR）。三段彼此可分，且与 YUV 转换后的残差足够远。
COLORS: List[Tuple[int, int, int]] = [
    (30, 30, 30),        # 近黑
    (30, 30, 210),       # 红
    (210, 30, 30),       # 蓝
]

_RESULTS: List[Tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{('  ' + detail) if detail else ''}")


def _frames(index: int) -> List[Frame]:
    """第 index 段的帧序列：纯色 + 逐帧递增 ts（段内 fps=15）。"""
    b, g, r = COLORS[index]
    start = BASE_TS + index * FRAMES_PER_SEG / FPS
    pixels = np.zeros((H, W, 3), dtype=np.uint8)
    pixels[:, :] = (b, g, r)
    return [
        Frame(timestamp=start + i / FPS, frame=pixels.copy())
        for i in range(FRAMES_PER_SEG)
    ]


def _ffmpeg(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(settings.ffmpeg_path), "-hide_banner", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _duration_s(path: Path) -> float:
    """读容器声明的时长（秒）。"""
    out = _ffmpeg("-i", str(path)).stderr
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Duration:"):
            hh, mm, ss = line.split(",")[0].split(":")[1:]
            return int(hh) * 3600 + int(mm) * 60 + float(ss)
    return 0.0


def _mean_rgb(path: Path, at_s: float) -> Tuple[float, float, float]:
    """抽 at_s 处一帧，返回 RGB 三通道均值（输出侧 seek，落点精确）。"""
    proc = subprocess.run(
        [
            str(settings.ffmpeg_path), "-hide_banner", "-loglevel", "error",
            "-i", str(path), "-ss", f"{at_s:.3f}", "-frames:v", "1",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        capture_output=True,
    )
    frame = np.frombuffer(proc.stdout, dtype=np.uint8)
    if frame.size != W * H * 3:
        return (-1.0, -1.0, -1.0)
    return tuple(float(v) for v in frame.reshape(-1, 3).mean(axis=0))  # type: ignore[return-value]


def _close(actual: Tuple[float, float, float], expected: Tuple[int, int, int], tol: int = 40) -> bool:
    """BGR 输入 → 解码出的 RGB：逐通道比，容差吸收 YUV 量化与有损压缩。"""
    b, g, r = expected
    return all(abs(a - e) <= tol for a, e in zip(actual, (r, g, b)))


def _setup(run_root: Path) -> RunIdentity:
    settings.storage_dir = str(run_root)
    run = runs.allocate(9900001, 1)
    for index in range(N_SEG):
        hls.insert_segment(run, Track.RAW, _frames(index))
    return run


def main(keep: bool = False) -> int:
    base = Path(tempfile.mkdtemp(prefix="hls-export-e2e-"))
    # 素材放在带空格 / 中文 / 特殊字符的目录里：清单里的绝对路径要能被 ffmpeg 原样解析。
    root = base / "素材 目录 @2026"
    root.mkdir()
    out_dir = Path(tempfile.mkdtemp(prefix="hls-export-out-"))
    try:
        run = _setup(root)
        segments = hls.query_track(run, Track.RAW).segments
        check(
            "T0 素材就绪",
            len(segments) == N_SEG,
            f"segments={len(segments)} Σ_EXTINF={sum(s.duration_ms for s in segments) / 1000:.2f}s "
            f"root={root.name!r}",
        )
        hls_dir = _layout.init_path(run, Track.RAW).parent
        snapshot = sorted(p.name for p in hls_dir.iterdir())

        # ---- T1 整轨导出 ----
        whole = out_dir / "whole.mp4"
        size = hls.export_track(run, Track.RAW, output_path=whole).size_bytes
        total_s = sum(s.duration_ms for s in segments) / 1000
        check("T1 整轨产物非空", size == whole.stat().st_size and size > 0, f"bytes={size}")
        check(
            "T1 整轨时长 = Σ EXTINF",
            abs(_duration_s(whole) - total_s) < 0.25,
            f"{_duration_s(whole):.2f}s vs {total_s:.2f}s",
        )
        for index in range(N_SEG):
            at = index * 2.0 + 0.5
            rgb = _mean_rgb(whole, at)
            check(
                f"T1 整轨第 {index} 段颜色",
                _close(rgb, COLORS[index]),
                f"t={at:.1f}s rgb={tuple(round(v) for v in rgb)}",
            )

        # ---- T2 区间导出（起点落第二段中部） ----
        clip = out_dir / "clip.mp4"
        hls.export_clip(
            run, Track.RAW, hls.MediaRange(2_500, 4_500), output_path=clip,
        )
        clip_duration = _duration_s(clip)
        check("T2 区间时长 = 区间长", abs(clip_duration - 2.0) < 0.25, f"{clip_duration:.2f}s")
        check("T2 区间首帧颜色", _close(_mean_rgb(clip, 0.2), COLORS[1]),
              f"rgb={tuple(round(v) for v in _mean_rgb(clip, 0.2))}")
        check("T2 区间尾帧颜色", _close(_mean_rgb(clip, 1.6), COLORS[2]),
              f"rgb={tuple(round(v) for v in _mean_rgb(clip, 1.6))}")

        # ---- T3 轨尾截断 ----
        tail = out_dir / "tail.mp4"
        hls.export_clip(
            run, Track.RAW, hls.MediaRange(5_000, 8_000),
            output_path=tail,
        )
        tail_duration = _duration_s(tail)
        check(
            "T3 轨尾截断到素材末尾",
            0.6 < tail_duration < 1.4,
            f"{tail_duration:.2f}s（请求 3.0s，素材只剩 1.0s）",
        )

        # ---- T4 临时清单不进素材目录 ----
        after = sorted(p.name for p in hls_dir.iterdir())
        check("T4 素材目录无新增条目", after == snapshot, f"新增={sorted(set(after) - set(snapshot))}")

        # ---- T5 已有目标拒绝覆盖 ----
        before = whole.read_bytes()
        try:
            hls.export_track(run, Track.RAW, output_path=whole)
            refused = False
        except hls.ExportExecutionError:
            refused = True
        check(
            "T5 拒绝覆盖已有目标",
            refused and whole.read_bytes() == before,
            "内容未变" if whole.read_bytes() == before else "内容被改写",
        )

        # ---- T6 跨断流拒绝 ----
        # 造一条带真实断流的轨：第二段晚 20s 落盘
        gap_run = runs.allocate(9900002, 1)
        hls.insert_segment(gap_run, Track.RAW, _frames(0))
        shifted = [
            Frame(timestamp=f.timestamp + 20.0, frame=f.frame) for f in _frames(1)
        ]
        hls.insert_segment(gap_run, Track.RAW, shifted)
        try:
            hls.export_clip(
                gap_run, Track.RAW, hls.MediaRange(500, 2_500),
                output_path=out_dir / "gap.mp4",
            )
            rejected = False
        except hls.ExportRangeGapError:
            rejected = True
        check("T6 区间跨断流拒绝", rejected and not (out_dir / "gap.mp4").exists())

        # ---- T7 同一素材并发导出 ----
        # 每次操作各有独立临时目录：两条线程同时导同一 run 不会撞清单、不会互相删产物。
        def _export_one(index: int) -> int:
            return hls.export_track(run, Track.RAW, output_path=out_dir / f"conc_{index}.mp4").size_bytes

        with ThreadPoolExecutor(max_workers=2) as pool:
            sizes = list(pool.map(_export_one, range(2)))
        check(
            "T7 并发导出互不干扰",
            all(s > 0 for s in sizes)
            and all(abs(_duration_s(out_dir / f"conc_{i}.mp4") - total_s) < 0.25 for i in range(2)),
            f"sizes={sizes}",
        )

        # ---- T8 执行失败回收 ----
        # 把 init 写坏：文件在（过得了"缺 init"检查），但 ffmpeg 解不出 codec init → 执行失败。
        # 新语义：失败必须清掉本次临时目录、不留下 output_path 与同名清单。
        bad_run = runs.allocate(9900003, 1)
        hls.insert_segment(bad_run, Track.RAW, _frames(0))
        _layout.init_path(bad_run, Track.RAW).write_bytes(b"not-an-init-segment")
        temp_before = set(Path(tempfile.gettempdir()).glob("cleansight-hls-export-*"))
        broken_out = out_dir / "broken.mp4"
        try:
            hls.export_track(bad_run, Track.RAW, output_path=broken_out)
            failed_as_expected = False
        except hls.ExportExecutionError:
            failed_as_expected = True
        temp_after = set(Path(tempfile.gettempdir()).glob("cleansight-hls-export-*"))
        leftovers = sorted(p.name for p in out_dir.iterdir() if p.name.startswith(".hls-export-"))
        check(
            "T8 执行失败不留成品/清单/临时目录",
            failed_as_expected
            and not broken_out.exists()
            and not broken_out.with_suffix(".m3u8").exists()
            and not leftovers
            and temp_after == temp_before,
            f"临时残留={leftovers}，系统临时目录新增={sorted(p.name for p in temp_after - temp_before)}",
        )

    finally:
        if keep:
            print(f"\n保留目录：{root}\n输出目录：{out_dir}")
        else:
            shutil.rmtree(base, ignore_errors=True)
            shutil.rmtree(out_dir, ignore_errors=True)

    failed = [name for name, ok, _ in _RESULTS if not ok]
    print(f"\n{len(_RESULTS) - len(failed)}/{len(_RESULTS)} passed")
    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="保留临时目录")
    sys.exit(main(keep=parser.parse_args().keep))
