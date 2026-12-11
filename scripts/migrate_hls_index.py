"""停止录制后，显式转换指定旧轨清单或逐帧时间戳文件；保留源文件，不扫描目录。

用法：python scripts/migrate_hls_index.py <path/to/raw_playlist.m3u8>
清单生成同目录 segments.jsonl；raw_segment_*.idx 逐字节复制为 .timestamps.f64。
可传多个明确文件路径；已有目标时拒绝覆盖。
"""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import json
from pathlib import Path
import re


def convert(playlist: Path) -> Path:
    """完整校验旧清单后转换；无效输入不产生新索引，不修改旧媒体。"""
    match = re.fullmatch(r"(raw|processed)_playlist\.m3u8", playlist.name)
    if match is None:
        raise ValueError("expected raw_playlist.m3u8 or processed_playlist.m3u8")
    track = match[1]
    target = playlist.with_name(f"{track}_segments.jsonl")
    records = []
    seen = set()
    pending = None
    for lineno, raw in enumerate(playlist.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            if pending is not None or "," not in line:
                raise ValueError(f"invalid EXTINF at line {lineno}")
            try:
                duration = Decimal(line.removeprefix("#EXTINF:").split(",", 1)[0])
                if not duration.is_finite() or duration < 0:
                    raise ValueError("invalid duration")
                pending = int((duration * 1000).to_integral_value(rounding=ROUND_HALF_EVEN))
            except InvalidOperation as exc:
                raise ValueError(f"invalid duration at line {lineno}") from exc
        elif not line.startswith("#"):
            segment = re.fullmatch(rf"{track}_segment_(\d+)\.mp4", line)
            if segment is None or pending is None:
                raise ValueError(f"invalid segment at line {lineno}")
            start_ms = int(segment[1])
            if start_ms in seen:
                raise ValueError(f"duplicate segment at line {lineno}")
            seen.add(start_ms)
            records.append({"start_ms": start_ms, "duration_ms": pending})
            pending = None
    if pending is not None:
        raise ValueError("dangling EXTINF at end of playlist")
    body = "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records)
    with target.open("x", encoding="utf-8") as stream:
        stream.write(body)
    return target


def convert_frame_timestamps(source: Path) -> Path:
    """只改文件命名，复制原始字节，保留 float64 秒值和源文件。"""
    if re.fullmatch(r"raw_segment_\d+\.idx", source.name) is None:
        raise ValueError("expected raw_segment_<start_ms>.idx")
    payload = source.read_bytes()
    target = source.with_suffix(".timestamps.f64")
    with target.open("xb") as stream:
        stream.write(payload)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+")
    args = parser.parse_args()
    for source in args.paths:
        print(convert_frame_timestamps(source) if source.suffix == ".idx" else convert(source))
