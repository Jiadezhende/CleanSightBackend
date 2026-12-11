"""`{track}_playlist.m3u8` 的文本格式 —— 写侧维护的 LIVE 形态清单。

    #EXTM3U
    #EXT-X-VERSION:7
    #EXT-X-TARGETDURATION:10
    #EXT-X-MAP:URI="raw_init.mp4"          ← 整条清单共用一个 init
    #EXTINF:10.013,
    raw_segment_1700000000000.mp4
    ...                                     ← 每段两行，只追加，不写 ENDLIST

## 本模块只管这一份 LIVE 清单，写一路 + 读一路

    写侧   header / entry / append / total_duration   建清单、追条目、求累计（tfdt 输入）
    读侧   entries / has_entry                        有序 (段名, EXTINF)，服务 _read 快照

**读侧是严格的**：文件不存在 → `[]`；权限 / 设备 / 目录等 `OSError` 原样抛；坏 EXTINF、
悬空 `#EXTINF`、无 `#EXTINF` 的 URI → `PlaylistCorrupt`。损坏的清单不能伪装成空轨，也不
能让写侧按 0 累计 `tfdt`。

三条格式事实（全部会静默出错，别绕开）：

- **不写 `#EXT-X-ENDLIST`**：这是随录随追的 LIVE 清单；VOD 形态由 `_vod.render_vod` 按需生成。
- **EXTINF 是段时长的唯一真值**，不能用相邻段文件名的 ts 差重推（那是墙钟量，比媒体时长多
  出帧间隔与断流停顿）。累计 EXTINF 同时是下一段 tfdt 的落点，故求和函数是写入事务
  ② adjust 步的输入。
- **这份清单就是"有哪些段"的唯一真源**：段文件名一出现在盘上读侧就看得见，但它此刻可能还在
  编码、也可能登记失败，两种喂给下游都是缓冲洞或静默截短。所以 EXTINF 行必须**最后**追加
  ——条目出现的那一刻就是段可见的那一刻。

**VOD 形态在 `_vod.py`**：本模块只出 LIVE 清单的事实——哪些段登记了、各自多长。

依赖上界：stdlib only。
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import List, Tuple

# 播放器用它预留缓冲；段长由上游按帧数切，实测 ~10 s。
_TARGET_DURATION = 10

# `#EXTINF:10.013,` 及 RFC 8216 允许的逗号后标题。标题本域从不写，但读侧要能读回。
_EXTINF_RE = re.compile(r"^#EXTINF:(?P<duration>[0-9.]+),(?P<title>.*)$")


class PlaylistCorrupt(Exception):
    """清单内容不完整或不符合本域写侧格式；不能当作空轨处理。"""


def header(init_name: str) -> str:
    """清单头（含 `EXT-X-MAP`）。首段登记前写一次，整条清单只有这一份。

    `EXT-X-MAP` 的 URI 是**文件名**不是绝对路径（播放器按相对 playlist 的位置解析）。
    """
    return (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        f"#EXT-X-TARGETDURATION:{_TARGET_DURATION}\n"
        f'#EXT-X-MAP:URI="{init_name}"\n'
    )


def entry(duration_s: float, segment_name: str) -> str:
    """一个段的两行条目。三位小数是既有落盘格式，读侧按它解析。"""
    return f"#EXTINF:{duration_s:.3f},\n{segment_name}\n"


def _require_duration(text: str, playlist: Path, lineno: int) -> float:
    try:
        value = float(text)
    except ValueError as e:
        raise PlaylistCorrupt(
            f"Invalid EXTINF duration {text!r} at {playlist}:{lineno}"
        ) from e
    if not math.isfinite(value) or value < 0:
        raise PlaylistCorrupt(
            f"Invalid EXTINF duration {text!r} at {playlist}:{lineno}"
        )
    return value


def entries(playlist: Path) -> List[Tuple[str, float]]:
    """清单里的 `(段文件名, EXTINF 秒)`，**按清单顺序**；文件不存在返回 `[]`。

    Raises:
        PlaylistCorrupt: 坏 EXTINF、悬空 `#EXTINF`、无前置 `#EXTINF` 的 URI。
        OSError: 权限 / 目录 / 设备等读取失败（`FileNotFoundError` 归一为空清单）。
    """
    out: List[Tuple[str, float]] = []
    pending = None
    try:
        with playlist.open("r", encoding="utf-8") as stream:
            for lineno, raw in enumerate(stream, 1):
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("#EXTINF:"):
                    if pending is not None:
                        raise PlaylistCorrupt(
                            f"EXTINF without a following URI at {playlist}:{lineno}"
                        )
                    match = _EXTINF_RE.match(line)
                    if match is None:
                        raise PlaylistCorrupt(
                            f"Malformed EXTINF line at {playlist}:{lineno}: {line!r}"
                        )
                    pending = _require_duration(match.group("duration"), playlist, lineno)
                elif line.startswith("#"):
                    # 未知标签（VERSION / MAP / PDT / ENDLIST 等）不是 URI，原样跳过。
                    continue
                else:
                    if pending is None:
                        raise PlaylistCorrupt(
                            f"URI without a preceding EXTINF at {playlist}:{lineno}: {line!r}"
                        )
                    out.append((line, pending))
                    pending = None
    except FileNotFoundError:
        return []
    if pending is not None:
        raise PlaylistCorrupt(f"Dangling EXTINF at end of {playlist}")
    return out


def has_entry(playlist: Path, segment_name: str) -> bool:
    """清单里是否已登记该段名。文件不存在返回 `False`；损坏照常抛。"""
    return any(name == segment_name for name, _ in entries(playlist))


def total_duration(playlist: Path) -> float:
    """清单里所有 `#EXTINF` 之和（秒）；文件不存在返回 `0.0`。

    这是「本段之前的媒体轴长度」= 本段的 tfdt 起点，**必须在追加本段条目之前调用**。
    **损坏时抛 `PlaylistCorrupt`**：按 0 继续会把新段 tfdt 写在错误位置，且不报错。
    """
    return max(0.0, sum(duration for _, duration in entries(playlist)))


def append(playlist: Path, init_name: str, duration_s: float, segment_name: str) -> None:
    """登记一个段：清单不存在则先写头，再追加条目。

    Raises:
        OSError: 写失败。此时段文件已就位但没进清单，表现为一个永久"在途"的段（读侧只
            以清单为准，不会把它喂给播放器），不是坏数据。
    """
    if not playlist.exists():
        with playlist.open("w", encoding="utf-8") as f:
            f.write(header(init_name))
    with playlist.open("a", encoding="utf-8") as f:
        f.write(entry(duration_s, segment_name))
