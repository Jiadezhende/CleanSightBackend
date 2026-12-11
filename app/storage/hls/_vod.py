"""VOD 文本渲染，不落盘；浏览器使用签名 URL，导出使用绝对路径。

输入时长由段模型 duration_ms 在渲染边界换算成秒。
ENDLIST、init URI 和可选 PDT 由本模块统一生成。
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import NamedTuple, Optional, Sequence


class VodEntry(NamedTuple):
    """VOD 清单里的一个段条目：**已经定好的** URI + 该段时长。

    `uri` 由调用方给，本模块不生成也不改写——它可能是源素材的绝对文件路径（域内导出喂
    ffmpeg）、或 token 化的 HTTP URL（浏览器回放）。**"段 URI 长什么样"是调用方的表示语义**。

    `duration_s` 由同一次索引读取的段模型 duration_ms / 1000 得到，
    所有消费方都是。**不能用相邻段 ts 差重推**——那是墙钟量，断流时会把整个停顿算进段长，
    不另行估算媒体时长。

    `wall_ms` 是该段墙钟起点（epoch ms）：给了就在该段前写 `#EXT-X-PROGRAM-DATE-TIME`，
    浏览器据此把两轨对到同一墙钟。喂 ffmpeg 的清单不填。
    """

    uri: str
    duration_s: float
    wall_ms: Optional[int] = None


def _program_date_time(wall_ms: int) -> str:
    """epoch ms → `2026-10-24T06:03:11.800Z`（RFC 8216 要求带时区的 ISO 8601）。"""
    dt = datetime.fromtimestamp(wall_ms / 1000, tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _require_uri(value: str, what: str) -> str:
    """HLS 行内 URI 的基本校验：非空、无 CR/LF / 控制字符 / 裸引号。"""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} must be a non-empty string")
    if '"' in value:
        raise ValueError(f"{what} must not contain a raw quote: {value!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{what} must not contain control characters: {value!r}")
    return value


def render_vod(entries: Sequence[VodEntry], *, init_uri: str) -> str:
    """有序条目 + init 引用 → VOD 形态清单全文（含 `EXT-X-ENDLIST`）。

    **本函数只管 m3u8 的文本格式**：URI 长什么样（绝对路径 / token 化 URL）由调用方定好了
    再交进来。URI 做基本校验，不能允许换行等控制字符注入新条目。

    `init_uri` 就是 `EXT-X-MAP:URI` 的取值，形态同样由调用方定（回放给签名 URL，导出给
    绝对路径）。

    `init_uri` 必填、无默认（R4）：漏传该是 `TypeError`。fMP4 fragment 没有 `EXT-X-MAP`
    就解不出 codec init，播放器与 ffmpeg 都会失败——而那是运行时才炸。

    `TARGETDURATION` 取 `ceil(最长 EXTINF)` 下限 1 —— RFC 8216 要求它 **≥** 每段 EXTINF，
    用 `round` 会在段长 10.4 s 时写出 10 而违规。

    Raises:
        ValueError: `entries` 为空，或某个 URI 为空 / 含控制字符 / 裸引号。
    """
    if not entries:
        raise ValueError("Cannot render a VOD playlist with no entries")
    init_uri = _require_uri(init_uri, "init_uri")

    target_duration = max(math.ceil(max(e.duration_s for e in entries)), 1)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXT-X-TARGETDURATION:{target_duration}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        f'#EXT-X-MAP:URI="{init_uri}"',
    ]
    for e in entries:
        if e.wall_ms is not None:
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{_program_date_time(e.wall_ms)}")
        lines.append(f"#EXTINF:{e.duration_s:.3f},")
        lines.append(_require_uri(e.uri, "segment uri"))
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"
