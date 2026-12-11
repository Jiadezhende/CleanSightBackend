"""段索引：整数精度、顺序与错误语义。"""
import json

import pytest

from app.storage.hls import SegmentMeta
from app.storage.hls import _segment_index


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
