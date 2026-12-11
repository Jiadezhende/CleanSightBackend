"""段的逐帧时间戳文件：`raw_segment_{ts_ms}.timestamps.f64`。

**二进制布局：float64 裸数组，每帧一条，无头无尾**（`np.ndarray.tofile` / `np.fromfile` 的
原生字节序）。没有 magic、没有长度字段——条数由文件大小 ÷ 8 得出。

**用途是离线反查**：段内第 k 帧的墙钟 ts 无法从 mp4 里问出来（媒体轴是压紧的），而离线要按
墙钟区间取帧。**段内帧号与本数组下标严格 1:1。** 只有 raw 轨产出它（processed 是渲染结果、
离线不消费），这条不对称是有意的。

依赖上界：numpy（本模块的货币就是 float64 数组，没法推迟到函数体内）+ stdlib。
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import numpy as np

from app.storage.utils import fs as _fs

_DTYPE = np.float64


def write(path: Path, timestamps: Sequence[float]) -> None:
    """原子写入时间戳数组（`_fs.replace`），读侧不会看到半截文件。

    Raises:
        OSError: 写入或换名失败。是否吞掉由调用方定。

    **位级保真是契约**（读回的帧 ts 要能与 detections 里的 ts 做相等比较），故走
    `np.asarray(..., dtype=float64)` 而不是逐个 `float()`。
    """
    array = np.asarray(list(timestamps), dtype=_DTYPE)

    def _write(tmp: Path) -> None:
        with open(tmp, "wb") as f:
            array.tofile(f)

    _fs.replace(path, _write)


def read(path: Path) -> np.ndarray:
    """回读时间戳数组（`write` 的逆运算）。

    文件不存在返回空数组；解码入口将缺失或空数组映射为 FrameTimestampsMissing。
    """
    if not path.exists():
        return np.empty(0, dtype=_DTYPE)
    return np.fromfile(path, dtype=_DTYPE)
