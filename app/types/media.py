"""共享媒体时间换算：采集墙钟秒 → epoch 毫秒。

    from app.types.media import wall_ms
    start_ms = wall_ms(frame.timestamp)      # 段文件名 / 段键

**向下取整，不是四舍五入**：读侧段级定位建立在「段名 ts_ms ≤ 段内首帧 ts」之上，进位会
落到前一段。按 float 的精确值取整：`int(ts * 1000)` 的乘法会舍入，`0.29 * 1000 == 290.0`
而 0.29 的精确值略小于它，结果会比首帧晚。

HLS 落盘与 recording 的队列标签共用这一个实现，不能在两层各写一套舍入规则。

依赖上界：stdlib only。
"""

from __future__ import annotations

import math
from fractions import Fraction


def wall_ms(timestamp: float) -> int:
    """采集墙钟秒 → epoch 毫秒，按 float 精确值向下取整。"""
    return math.floor(Fraction(timestamp) * 1000)
