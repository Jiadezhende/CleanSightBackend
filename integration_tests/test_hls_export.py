"""hls 导出面端到端验证：真实 ffmpeg + 真实落盘素材。

不需要后端服务、RTSP、数据库或推理引擎，只需 FFmpeg：用 `hls.insert_segment` 把**合成帧**
写成真实 fMP4 段（每段一个纯色，颜色同时编码段号），再走 `hls.export` / `hls.export_in_range`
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
    T4  临时清单不进素材目录：两次导出后 hls/ 下没有多出文件
    T5  已有目标拒绝覆盖：文件内容不变
    T6  区间跨断流拒绝：不启动 ffmpeg
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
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
from app.storage import hls, runs          # noqa: E402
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
        hls.insert_segment(run, "raw", _frames(index))
    return run


def main(keep: bool = False) -> int:
    root = Path(tempfile.mkdtemp(prefix="hls-export-e2e-"))
    out_dir = Path(tempfile.mkdtemp(prefix="hls-export-out-"))
    try:
        run = _setup(root)
        segments = hls.list_segments(run, "raw")
        check(
            "T0 素材就绪",
            len(segments) == N_SEG,
            f"segments={len(segments)} Σ_EXTINF={sum(s.duration_s for s in segments):.2f}s",
        )
        hls_dir = hls.init_path(run, "raw").parent
        snapshot = sorted(p.name for p in hls_dir.iterdir() if p.is_file())

        # ---- T1 整轨导出 ----
        whole = out_dir / "whole.mp4"
        size = hls.export(run, "raw", output_path=whole)
        total_s = sum(s.duration_s for s in segments)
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
        window = hls.query_timeline(run, "raw").select(2_500, 4_500)
        clip = out_dir / "clip.mp4"
        hls.export_in_range(
            run, "raw", window, start_media_ms=2_500, end_media_ms=4_500, output_path=clip,
        )
        clip_duration = _duration_s(clip)
        check("T2 区间时长 = 区间长", abs(clip_duration - 2.0) < 0.25, f"{clip_duration:.2f}s")
        check("T2 区间首帧颜色", _close(_mean_rgb(clip, 0.2), COLORS[1]),
              f"rgb={tuple(round(v) for v in _mean_rgb(clip, 0.2))}")
        check("T2 区间尾帧颜色", _close(_mean_rgb(clip, 1.6), COLORS[2]),
              f"rgb={tuple(round(v) for v in _mean_rgb(clip, 1.6))}")

        # ---- T3 轨尾截断 ----
        tail_window = hls.query_timeline(run, "raw").select(5_000, 8_000)
        tail = out_dir / "tail.mp4"
        hls.export_in_range(
            run, "raw", tail_window, start_media_ms=5_000, end_media_ms=8_000,
            output_path=tail,
        )
        tail_duration = _duration_s(tail)
        check(
            "T3 轨尾截断到素材末尾",
            0.6 < tail_duration < 1.4,
            f"{tail_duration:.2f}s（请求 3.0s，素材只剩 1.0s）",
        )

        # ---- T4 临时清单不进素材目录 ----
        after = sorted(p.name for p in hls_dir.iterdir() if p.is_file())
        check("T4 素材目录无新增文件", after == snapshot, f"新增={sorted(set(after) - set(snapshot))}")

        # ---- T5 已有目标拒绝覆盖 ----
        before = whole.read_bytes()
        try:
            hls.export(run, "raw", output_path=whole)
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
        hls.insert_segment(gap_run, "raw", _frames(0))
        shifted = [
            Frame(timestamp=f.timestamp + 20.0, frame=f.frame) for f in _frames(1)
        ]
        hls.insert_segment(gap_run, "raw", shifted)
        gap_window = hls.query_timeline(gap_run, "raw").select(500, 2_500)
        try:
            hls.export_in_range(
                gap_run, "raw", gap_window, start_media_ms=500, end_media_ms=2_500,
                output_path=out_dir / "gap.mp4",
            )
            rejected = False
        except hls.ExportRangeGapError:
            rejected = True
        check("T6 区间跨断流拒绝", rejected and not (out_dir / "gap.mp4").exists())

    finally:
        if keep:
            print(f"\n保留目录：{root}\n输出目录：{out_dir}")
        else:
            shutil.rmtree(root, ignore_errors=True)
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
