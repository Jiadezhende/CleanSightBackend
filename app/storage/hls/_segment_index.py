"""每轨追加式 JSONL 段索引：只保存段键和整数毫秒时长，顺序即播放顺序。"""
from __future__ import annotations

import json
from pathlib import Path

from .types import SegmentMeta


class SegmentIndexCorrupt(Exception):
    """索引记录损坏或包含重复段键。"""


def read(path: Path) -> tuple[SegmentMeta, ...]:
    """读取一次完整索引；文件不存在返回空轨，I/O 失败原样抛出。"""
    try:
        stream = path.open(encoding="utf-8")
    except FileNotFoundError:
        return ()
    segments = []
    seen = set()
    with stream:
        for lineno, line in enumerate(stream, 1):
            try:
                record = json.loads(line)
                if not isinstance(record, dict) or set(record) != {"start_ms", "duration_ms"}:
                    raise ValueError("expected start_ms and duration_ms")
                if any(type(value) is not int or value < 0 for value in record.values()):
                    raise ValueError("expected nonnegative integer milliseconds")
                segment = SegmentMeta(**record)
                if segment.start_ms in seen:
                    raise ValueError("duplicate start_ms")
            except (ValueError, TypeError) as exc:
                raise SegmentIndexCorrupt(f"Invalid segment index at {path}:{lineno}: {exc}") from exc
            seen.add(segment.start_ms)
            segments.append(segment)
    return tuple(segments)


def append(path: Path, segment: SegmentMeta) -> None:
    """登记一个已就位段；同轨串行及段键唯一由写入入口保证。"""
    record = {"start_ms": segment.start_ms, "duration_ms": segment.duration_ms}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, separators=(",", ":")) + "\n")
