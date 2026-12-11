"""VOD 形态 m3u8 —— 不落盘，每次导出 / 回放请求现生成，带 `EXT-X-ENDLIST`。

    text = render_vod(entries, init_uri=uri_of_init)

**包内格式实现，不出包**：`build_playlist` 与域内导出共用这一份骨架，上游不再组装
`VodEntry`。两类消费者各自保持自己的输入语义：

    ffmpeg 域内导出   条目是**源素材的绝对文件路径**（正斜杠），清单落在独立临时目录
    浏览器回放       条目是签名 HTTP URL，`EXT-X-MAP` 同样带 token

**"段 URI 长什么样"不进本模块**：裸文件名、绝对路径、token 化 URL 都由调用方定好了再交进来。
本模块只统一 m3u8 的骨架，对 `MediaToken`、HTTP 与文件系统零认知。URI 做 HLS 基本校验：
空值或含 CR/LF / 控制字符的值拒绝，避免注入新条目。

与写侧落盘的 LIVE 清单（`_m3u8.header` + `entry`）是两种形态，不能互相替代：**缺
`ENDLIST` 会让 ffmpeg 当直播流只读 live edge，前面的段全丢**；播放器则会一直轮询清单等新段。

## 为什么收 `VodEntry` 而不收 `SegmentMeta`

**时长从哪来是调用方的判断**，本模块只统一骨架。收 `VodEntry` 而不是 `SegmentMeta` 让本模块
保持 stdlib only、不依赖本域的资源模型——这是它能同时服务浏览器与 ffmpeg 两类消费者的前提。
`VodEntry` 是技术装配类型，不能替代 `SegmentMeta`，也不能将 token 或 URI 反向存入轨道快照。

> ⚠ 这里曾写着「`lab/clip_builder` 的 EXTINF 取相邻段 ts 差而非清单 EXTINF，因为 `-ss` 的
> seek 基准是墙钟」。**实测推翻了它**：ffmpeg 的时间轴完全来自 fragment 自己的 `tfdt` +
> sample duration，改写清单 EXTINF 是空操作（`docs/update/20260919_VIDEO_TIMEBASE_SELECTION.md`
> §4）。现在所有消费方**一律**传清单 EXTINF 真值，别再照旧说法把 ts 差捡回来。

依赖上界：stdlib only。
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import NamedTuple, Optional, Sequence


class VodEntry(NamedTuple):
    """VOD 清单里的一个段条目：**已经定好的** URI + 该段时长。

    `uri` 由调用方给，本模块不生成也不改写——它可能是源素材的绝对文件路径（域内导出喂
    ffmpeg）、或 token 化的 HTTP URL（浏览器回放）。**"段 URI 长什么样"是调用方的表示语义**。

    `duration_s` 一律取同一次清单读取的 EXTINF 原始秒值（`build_playlist` / 导出快照给），
    所有消费方都是。**不能用相邻段 ts 差重推**——那是墙钟量，断流时会把整个停顿算进段长，
    也不能从查询模型的整数毫秒反推。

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
