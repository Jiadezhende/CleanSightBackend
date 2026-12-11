"""VOD 文本渲染，不落盘；浏览器使用签名 URL，导出使用绝对路径。

输入时长由段模型 duration_ms 在渲染边界换算成秒。
ENDLIST、init URI 和可选 PDT 由本模块统一生成。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Sequence

from .types import SegmentMeta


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


class PlaylistRenderer:
    """绑定资源 URI 规则，再独立渲染段集合；不保存段列表或渲染进度。"""

    def __init__(self, *, init_uri: str, uri_encoder: Callable[[int], str]):
        self._init_uri = _require_uri(init_uri, "init_uri")
        self._uri_encoder = uri_encoder

    def render(
        self,
        segments: Sequence[SegmentMeta],
        *,
        include_program_date_time: bool,
    ) -> str:
        """已选段 → VOD 文本；不读盘、不选段、不写文件。"""
        if not segments:
            raise ValueError("Cannot render a VOD playlist with no entries")
        target_duration = max((max(seg.duration_ms for seg in segments) + 999) // 1000, 1)
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            f"#EXT-X-TARGETDURATION:{target_duration}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            f'#EXT-X-MAP:URI="{self._init_uri}"',
        ]
        for segment in segments:
            if include_program_date_time:
                lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{_program_date_time(segment.start_ms)}")
            seconds, milliseconds = divmod(segment.duration_ms, 1000)
            lines.append(f"#EXTINF:{seconds}.{milliseconds:03d},")
            lines.append(_require_uri(self._uri_encoder(segment.start_ms), "segment uri"))
        lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"
