"""段索引与旧清单离线转换：精度、顺序、错误和源文件保留。"""
import importlib.util
import json
from pathlib import Path

import pytest

from app.storage.hls import SegmentMeta
from app.storage.hls import _segment_index

_spec = importlib.util.spec_from_file_location(
    "migrate_hls_index", Path(__file__).parents[1] / "scripts" / "migrate_hls_index.py",
)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)


def test_index_roundtrip_keeps_order_and_integer_precision(tmp_path):
    path = tmp_path / "raw_segments.jsonl"
    segments = (SegmentMeta(9000, 1235), SegmentMeta(1000, 267), SegmentMeta(5000, 0))
    for segment in segments:
        _segment_index.append(path, segment)
    assert _segment_index.read(path) == segments
    assert sum(s.duration_ms for s in _segment_index.read(path)) == 1502
    assert set(json.loads(path.read_text().splitlines()[0])) == {"start_ms", "duration_ms"}


def test_missing_index_is_empty_but_io_errors_propagate(tmp_path):
    assert _segment_index.read(tmp_path / "missing") == ()
    with pytest.raises(OSError):
        _segment_index.read(tmp_path)


@pytest.mark.parametrize("body", [
    "{", "[]\n", "\n", '{"start_ms":0}\n',
    '{"start_ms":0,"duration_ms":1.5}\n',
    '{"start_ms":false,"duration_ms":1}\n',
    '{"start_ms":-1,"duration_ms":1}\n',
    '{"start_ms":0,"duration_ms":-1}\n',
    '{"start_ms":0,"duration_ms":1,"name":"x"}\n',
    '{"start_ms":0,"duration_ms":1}\n{"start_ms":0,"duration_ms":2}\n',
])
def test_invalid_index_is_not_an_empty_track(tmp_path, body):
    path = tmp_path / "raw_segments.jsonl"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(_segment_index.SegmentIndexCorrupt):
        _segment_index.read(path)


def test_migration_preserves_source_order_and_quantizes_once(tmp_path):
    source = tmp_path / "raw_playlist.m3u8"
    text = '#EXTM3U\n#EXT-X-MAP:URI="raw_init.mp4"\n#EXTINF:1.2345,title\nraw_segment_9000.mp4\n#EXTINF:0.2675,\nraw_segment_1000.mp4\n'
    source.write_text(text, encoding="utf-8")
    target = _migration.convert(source)
    assert target.name == "raw_segments.jsonl"
    assert _segment_index.read(target) == (SegmentMeta(9000, 1234), SegmentMeta(1000, 268))
    assert source.read_text(encoding="utf-8") == text
    with pytest.raises(FileExistsError):
        _migration.convert(source)
    assert _segment_index.read(target) == (SegmentMeta(9000, 1234), SegmentMeta(1000, 268))


@pytest.mark.parametrize("body", [
    "#EXTINF:1,\n", "raw_segment_1.mp4\n", "#EXTINF:1\nraw_segment_1.mp4\n",
    "#EXTINF:nan,\nraw_segment_1.mp4\n", "#EXTINF:-1,\nraw_segment_1.mp4\n",
    "#EXTINF:1,\nprocessed_segment_1.mp4\n", "#EXTINF:1,\n../raw_segment_1.mp4\n",
    "#EXTINF:1,\n#EXTINF:2,\nraw_segment_1.mp4\n",
    "#EXTINF:1,\nraw_segment_1.mp4\n#EXTINF:2,\nraw_segment_1.mp4\n",
])
def test_invalid_migration_leaves_no_index(tmp_path, body):
    source = tmp_path / "raw_playlist.m3u8"
    source.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        _migration.convert(source)
    assert not (tmp_path / "raw_segments.jsonl").exists()
    assert source.read_text(encoding="utf-8") == body


def test_frame_timestamp_migration_preserves_bytes_and_source(tmp_path):
    import struct
    source = tmp_path / "raw_segment_123.idx"
    payload = struct.pack("=ddd", 1786731122.204701, 1786731122.2713666, 1786731122.3380344)
    source.write_bytes(payload)
    target = _migration.convert_frame_timestamps(source)
    assert target.name == "raw_segment_123.timestamps.f64"
    assert source.read_bytes() == target.read_bytes() == payload
    with pytest.raises(FileExistsError):
        _migration.convert_frame_timestamps(source)
    assert target.read_bytes() == payload


def test_frame_timestamp_migration_rejects_wrong_source_name(tmp_path):
    source = tmp_path / "processed_segment_123.idx"
    source.write_bytes(b"old")
    with pytest.raises(ValueError):
        _migration.convert_frame_timestamps(source)
    assert not source.with_suffix(".timestamps.f64").exists()
