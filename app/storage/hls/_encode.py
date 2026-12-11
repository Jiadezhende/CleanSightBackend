"""从帧时间戳一次计算 CFR 编码帧率与整数毫秒时长。"""
from __future__ import annotations

from typing import NamedTuple, Sequence

from app.types.frame import Frame

_EFF_FPS_MIN = 1.0
_EFF_FPS_MAX = 60.0
_DEGENERATE_FALLBACK_FPS = 15.0


class Timing(NamedTuple):
    fps: float
    duration_ms: int


def timing(frames: Sequence[Frame]) -> Timing:
    """反推 (N-1)/跨度；无法估计时使用 15 fps。时长 N/fps 只舍入一次。"""
    if not frames:
        raise ValueError("frames must not be empty")
    fps = _DEGENERATE_FALLBACK_FPS
    if len(frames) > 1:
        span = frames[-1].timestamp - frames[0].timestamp
        if span > 0:
            candidate = (len(frames) - 1) / span
            if _EFF_FPS_MIN <= candidate <= _EFF_FPS_MAX:
                fps = candidate
    return Timing(fps, round(len(frames) * 1000 / fps))
