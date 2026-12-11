"""HLS 纯路径与命名；不创建目录。段集合来自每轨 JSONL 索引。"""
from __future__ import annotations

from pathlib import Path

from app.storage.utils import root as _root
from app.types.media import wall_ms
from app.types.run import RunIdentity

from .types import Track

_DOMAIN = "hls"
TRACKS: tuple[Track, ...] = tuple(Track)


def domain_dir(run: RunIdentity) -> Path:
    """定位已有 run 下的 HLS 目录，不创建任何目录。"""
    return _root.domain_dir(run, _DOMAIN)


def ts_to_ms(ts: float) -> int:
    """采集墙钟秒向下取整成段键毫秒。"""
    return wall_ms(ts)


def segment_name(track: Track, start_ms: int) -> str:
    return f"{track.value}_segment_{start_ms}.mp4"


def segment_path(run: RunIdentity, track: Track, start_ms: int) -> Path:
    return domain_dir(run) / segment_name(track, start_ms)


def frame_timestamps_path(run: RunIdentity, track: Track, start_ms: int) -> Path:
    """逐帧采集时间戳文件；仅 raw 写入，float64 秒值与帧序一一对应。"""
    return segment_path(run, track, start_ms).with_suffix(".timestamps.f64")


def init_name(track: Track) -> str:
    return f"{track.value}_init.mp4"


def init_path(run: RunIdentity, track: Track) -> Path:
    return domain_dir(run) / init_name(track)


def segment_index_path(run: RunIdentity, track: Track) -> Path:
    return domain_dir(run) / f"{track.value}_segments.jsonl"


def stage_dir(run: RunIdentity, track: Track, start_ms: int) -> Path:
    """同卷的每段暂存路径；生命周期由写入方负责。"""
    return domain_dir(run) / f".stage_{track.value}_{start_ms}"
