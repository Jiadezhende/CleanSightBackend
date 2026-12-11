"""`app.storage.hls`：`{step}/{run_id}/hls/` 的定位、快照、时间轴、写入事务与解码。

全程用 `tmp_storage` fixture（conftest）把存储根指到临时目录，不碰真实 `database/`。

覆盖：
1. 定位与段名往返（`track + start_ms`）
2. LIVE 清单严格读写
3. `query_track` 快照与媒体轴
4. `query_segment` / `query_init` 交付路径
5. `insert_segment` 事务不变式（T3）
6. sidecar / tfdt / eff_fps / 解码 seam 与真实 ffmpeg 往返
"""

import struct
import subprocess
from pathlib import Path

import numpy as np
import pytest

from factories import make_frame, seed_hls_segments
from app.types.frame import Frame
from app.types.run import RunIdentity
from app.settings import settings
from app.storage import hls
from app.storage.hls import (
    _decode, _encode, _fmp4, _idx, _layout, _m3u8, _read, _timeline,
)


# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------


def _frames(count=15, start=1700.0, fps=15.0, size=(16, 16)):
    """一段等间隔帧。默认 15 帧 @15fps → eff_fps 恰 15.0、EXTINF 恰 1.000。"""
    return [make_frame(ts=start + i / fps, shape=(*size, 3)) for i in range(count)]


RUN_ID = 7
RUN = RunIdentity(1, 2, RUN_ID)
TS0 = 1_700_000_000_000


def _hls_dir(root: Path, task_id=1, step_id=2) -> Path:
    return root / str(task_id) / str(step_id) / str(RUN_ID) / "hls"


@pytest.fixture
def tmp_storage(tmp_storage):
    """本文件的写入都进固定 run（`RUN_ID`）：先把 step 2 / 3 的 run 目录建好（分配者的职责）。"""
    for step_id in (2, 3):
        (tmp_storage / "1" / str(step_id) / str(RUN_ID)).mkdir(parents=True)
    return tmp_storage


def _box(typ: bytes, body: bytes) -> bytes:
    return struct.pack(">I", 8 + len(body)) + typ + body


def _fragment_bytes(tfdt_value: int = 0, version: int = 1) -> bytes:
    """最小合法 fMP4 fragment：`moof/traf/tfdt` + 一个 mdat。"""
    if version == 1:
        tfdt_body = b"\x01\x00\x00\x00" + struct.pack(">Q", tfdt_value)
    else:
        tfdt_body = b"\x00\x00\x00\x00" + struct.pack(">I", tfdt_value)
    moof = _box(b"moof", _box(b"traf", _box(b"tfdt", tfdt_body)))
    return moof + _box(b"mdat", b"\x00" * 16)


def _read_tfdt(path: Path) -> int:
    data = path.read_bytes()
    moof = _fmp4._find_box_path(data, 0, len(data), (b"moof",))
    traf = _fmp4._find_box_path(data, moof[0], moof[1], (b"traf",))
    tfdt = _fmp4._find_box_path(data, traf[0], traf[1], (b"tfdt",))
    return struct.unpack(">Q", data[tfdt[0] + 4 : tfdt[0] + 12])[0]


@pytest.fixture
def fake_pipeline(monkeypatch):
    """把 ① stage 那一步（帧经 stdin 灌 ffmpeg 编码）换成假的，只留事务骨架。"""

    class Pipeline:
        def __init__(self):
            self.encode_error = None
            self.tfdt_seed = 0

        def encode(self, stage, frames, fps):
            if self.encode_error is not None:
                raise self.encode_error
            fragment = stage / "fragment_0.mp4"
            fragment.write_bytes(_fragment_bytes(self.tfdt_seed))
            init = stage / "init.mp4"
            init.write_bytes(b"fake-init")
            return fragment, init

    pipeline = Pipeline()
    monkeypatch.setattr(_fmp4, "encode", pipeline.encode)
    return pipeline


def _seed(items, track="raw", **kwargs):
    """往固定 RUN 的某轨铺段并登记清单；items 是 [(ts_ms, extinf_s)]。"""
    return seed_hls_segments(RUN.task_id, RUN.step_id, items, track=track, **kwargs)


# ---------------------------------------------------------------------------
# 定位与命名
# ---------------------------------------------------------------------------


class TestLayout:
    def test_segment_name_roundtrip(self):
        name = _layout.segment_name("processed", 1_700_000_123)
        assert name == "processed_segment_1700000123.mp4"
        assert _layout.parse_segment_start(name, "processed") == 1_700_000_123

    def test_parse_rejects_wrong_track(self):
        assert _layout.parse_segment_start("raw_segment_1.mp4", "processed") is None

    @pytest.mark.parametrize(
        "name",
        [
            "../raw_segment_1.mp4",
            "/abs/raw_segment_1.mp4",
            "sub/raw_segment_1.mp4",
            "other_segment_1.mp4",
            "raw_segment_abc.mp4",
            "raw_segment_1.mp4.tmp",
            "raw_segment_1.idx",
            "raw_init.mp4",
            "raw_playlist.m3u8",
            ".stage_raw_1",
        ],
    )
    def test_parse_rejects_non_segment_names(self, name):
        assert _layout.parse_segment_start(name, "raw") is None

    @pytest.mark.parametrize(
        "ts, expected",
        [
            (1.9999999, 1_999),
            (1.0005, 1_000),
            (2.0, 2_000),
            (1_700_000_000.123, 1_700_000_000_122),
        ],
    )
    def test_ts_to_ms_floors_not_rounds(self, ts, expected):
        assert _layout.ts_to_ms(ts) == expected

    @pytest.mark.parametrize("ts", [0.29, 0.57, 1.1, 1_700_000_000.123, 1_727_000_000.456789])
    def test_ts_to_ms_never_exceeds_the_exact_ts(self, ts):
        from fractions import Fraction

        ms = _layout.ts_to_ms(ts)
        assert Fraction(ms, 1000) <= Fraction(ts) < Fraction(ms + 1, 1000)
        assert ms <= ts * 1000

    def test_all_paths_land_in_hls_subdir(self, tmp_storage):
        expected = _hls_dir(tmp_storage)
        for path in (
            _layout.segment_path(RUN, "raw", 42),
            _layout.sidecar_path(RUN, "raw", 42),
            _layout.init_path(RUN, "raw"),
            _layout.playlist_path(RUN, "raw"),
            _layout.stage_dir(RUN, "raw", 42),
        ):
            assert path.parent == expected

    def test_sidecar_is_segment_with_idx_suffix(self, tmp_storage):
        assert (
            _layout.sidecar_path(RUN, "raw", 42)
            == _layout.segment_path(RUN, "raw", 42).with_suffix(".idx")
        )

    @pytest.mark.parametrize("track", ["RAW", "raw ", "detection", ""])
    def test_invalid_track_raises(self, track):
        with pytest.raises(ValueError):
            _layout.playlist_path(RUN, track)

    def test_locating_does_not_touch_disk(self, tmp_storage):
        _layout.segment_path(RUN, "raw", 42)
        assert not _hls_dir(tmp_storage).exists()


class TestInitNameBoundToPath:
    @pytest.mark.parametrize("track", ["raw", "processed"])
    def test_init_path_ends_with_init_name(self, tmp_storage, track):
        assert _layout.init_path(RUN, track).name == _layout.init_name(track)

    @pytest.mark.parametrize("track", ["RAW", "raw ", "detection", ""])
    def test_invalid_track_raises(self, track):
        with pytest.raises(ValueError):
            _layout.init_name(track)


class TestFacadeSurface:
    """对外面只留下目标模型、查询、交付、写入、导出与错误。"""

    TARGET = {
        "Track", "SegmentMeta", "TrackMeta", "MediaRange", "UriEncoder",
        "MediaTimeline", "build_timeline", "query_track", "build_playlist",
        "query_segment", "query_init", "insert_segment", "iter_frames",
        "export_track", "export_clip", "ExportResult", "ClipExportResult",
        "ExportError", "ExportNoSegments", "ExportRangeError",
        "ExportRangeGapError", "ExportSegmentMissing", "ExportExecutionError",
        "InitMissing", "NoSegments", "SegmentMissing", "PlaylistCorrupt",
        "SegmentExists", "EmptyTimelineError", "SidecarMissing", "TRACKS",
    }
    RETIRED = {
        "SegmentRef", "Segment", "HlsSpan", "PlacedSegment", "list_segments",
        "list_segments_in_range", "query_timeline", "query_span",
        "query_has_segments", "gaps", "first_gap", "total_gap_ms",
        "GAP_THRESHOLD_MS", "VodEntry", "render_vod", "read_segment",
        "segment_path", "sidecar_path", "playlist_path", "ts_to_ms",
    }

    def test_retired_members_are_gone(self):
        for name in self.RETIRED:
            assert name not in hls.__all__
            assert not hasattr(hls, name)

    def test_target_members_are_public(self):
        missing = sorted(self.TARGET - set(hls.__all__))
        assert not missing, f"facade 缺少目标成员: {missing}"


# ---------------------------------------------------------------------------
# LIVE 清单
# ---------------------------------------------------------------------------


class TestPlaylistCodec:
    def test_header_written_once_and_declares_init(self, tmp_path):
        playlist = tmp_path / "raw_playlist.m3u8"
        _m3u8.append(playlist, "raw_init.mp4", 1.0, "raw_segment_0.mp4")
        _m3u8.append(playlist, "raw_init.mp4", 1.0, "raw_segment_1.mp4")
        text = playlist.read_text(encoding="utf-8")
        assert text.count("#EXTM3U") == 1
        assert text.count('#EXT-X-MAP:URI="raw_init.mp4"') == 1
        assert text.count("#EXTINF:") == 2

    def test_no_endlist_in_live_playlist(self, tmp_path):
        playlist = tmp_path / "raw_playlist.m3u8"
        _m3u8.append(playlist, "raw_init.mp4", 1.0, "raw_segment_0.mp4")
        assert "#EXT-X-ENDLIST" not in playlist.read_text(encoding="utf-8")

    def test_missing_playlist_is_empty(self, tmp_path):
        assert _m3u8.entries(tmp_path / "nope.m3u8") == []
        assert _m3u8.total_duration(tmp_path / "nope.m3u8") == 0.0

    def test_roundtrip_with_append(self, tmp_path):
        playlist = tmp_path / "raw_playlist.m3u8"
        written = [("raw_segment_0.mp4", 1.0), ("raw_segment_1.mp4", 2.5), ("raw_segment_2.mp4", 0.125)]
        for name, duration in written:
            _m3u8.append(playlist, "raw_init.mp4", duration, name)

        got = _m3u8.entries(playlist)
        assert got == pytest.approx(written)
        assert sum(d for _, d in got) == pytest.approx(_m3u8.total_duration(playlist))
        assert _m3u8.has_entry(playlist, "raw_segment_1.mp4") is True
        assert _m3u8.has_entry(playlist, "raw_segment_9.mp4") is False

    def test_order_is_the_playlist_order(self, tmp_path):
        playlist = tmp_path / "raw_playlist.m3u8"
        for name in ["raw_segment_9.mp4", "raw_segment_1.mp4", "raw_segment_5.mp4"]:
            _m3u8.append(playlist, "raw_init.mp4", 1.0, name)

        assert [n for n, _ in _m3u8.entries(playlist)] == [
            "raw_segment_9.mp4", "raw_segment_1.mp4", "raw_segment_5.mp4"
        ]

    def test_header_only_playlist_is_empty(self, tmp_path):
        playlist = tmp_path / "raw_playlist.m3u8"
        playlist.write_text(_m3u8.header("raw_init.mp4"), encoding="utf-8")
        assert _m3u8.entries(playlist) == []

    @pytest.mark.parametrize(
        "body",
        [
            "#EXTM3U\n#EXTINF:nan-ish,\na.mp4\n",
            "#EXTM3U\n#EXTINF:1.000\n",
            "#EXTM3U\n#EXTINF:1.000,\n",
            "#EXTM3U\na.mp4\n",
            "#EXTM3U\n#EXTINF:1.000,\na.mp4\n#EXTINF:2.000,\n",
        ],
    )
    def test_corrupt_playlist_raises(self, tmp_path, body):
        playlist = tmp_path / "raw_playlist.m3u8"
        playlist.write_text(body, encoding="utf-8")
        with pytest.raises(_m3u8.PlaylistCorrupt):
            _m3u8.entries(playlist)

    def test_optionally_titled_extinf_is_accepted(self, tmp_path):
        playlist = tmp_path / "raw_playlist.m3u8"
        playlist.write_text(
            "#EXTM3U\n#EXT-X-PROGRAM-DATE-TIME:2026-09-19T12:00:00.000Z\n"
            "#EXTINF:1.000,segment title\nraw_segment_1.mp4\n",
            encoding="utf-8",
        )
        assert _m3u8.entries(playlist) == [("raw_segment_1.mp4", 1.0)]


# ---------------------------------------------------------------------------
# 轨道快照 / 媒体轴
# ---------------------------------------------------------------------------


def _contiguous(n: int, extinf_s: float = 10.0):
    step_ms = int(extinf_s * 1000)
    return [(TS0 + i * step_ms, extinf_s) for i in range(n)]


def _with_gap(gap_s: float, extinf_s: float = 10.0):
    second = TS0 + int((extinf_s + gap_s) * 1000)
    return [(TS0, extinf_s), (second, extinf_s)]


def _timeline_for(meta):
    return hls.build_timeline(meta)


class TestQueryTrack:
    def test_summary_is_derived_from_segments(self, tmp_storage):
        _seed(_contiguous(3))

        meta = hls.query_track(RUN, "raw")

        assert [seg.start_ms for seg in meta.segments] == [TS0, TS0 + 10_000, TS0 + 20_000]
        assert meta.wall_start_ms == TS0
        assert meta.wall_end_ms == TS0 + 30_000
        assert meta.media_duration_ms == 30_000
        assert meta.gap_total_ms == 0

    def test_gap_total_counts_adjacent_wall_holes(self, tmp_storage):
        _seed(_with_gap(20.0))

        meta = hls.query_track(RUN, "raw")

        assert meta.gap_total_ms == 20_000
        assert meta.wall_start_ms == TS0
        assert meta.wall_end_ms == TS0 + 40_000
        assert meta.media_duration_ms == 20_000

    def test_missing_playlist_is_empty_track(self, tmp_storage):
        meta = hls.query_track(RUN, "raw")
        assert meta.segments == ()
        assert meta.wall_start_ms is None and meta.wall_end_ms is None
        assert meta.media_duration_ms == 0 and meta.gap_total_ms == 0

    def test_header_only_is_empty_track(self, tmp_storage):
        _seed([])
        assert hls.query_track(RUN, "raw").segments == ()

    def test_orphan_file_is_not_a_segment(self, tmp_storage):
        _seed([(TS0, 10.0)])
        ( _hls_dir(tmp_storage) / f"raw_segment_{TS0 + 50_000}.mp4" ).write_bytes(b"orphan")
        assert [seg.start_ms for seg in hls.query_track(RUN, "raw").segments] == [TS0]

    @pytest.mark.parametrize(
        "entry_name",
        ["somebody_elses_file.mp4", "processed_segment_1700000000000.mp4"],
    )
    def test_invalid_playlist_entry_is_corrupt(self, tmp_storage, entry_name):
        _seed([(TS0, 10.0)])
        _m3u8.append(_layout.playlist_path(RUN, "raw"), "raw_init.mp4", 1.0, entry_name)
        with pytest.raises(hls.PlaylistCorrupt):
            hls.query_track(RUN, "raw")

    def test_duplicate_start_is_corrupt(self, tmp_storage):
        _seed([(TS0, 10.0)])
        _m3u8.append(
            _layout.playlist_path(RUN, "raw"), "raw_init.mp4", 1.0,
            _layout.segment_name("raw", TS0),
        )
        with pytest.raises(hls.PlaylistCorrupt):
            hls.query_track(RUN, "raw")

    def test_playlist_order_is_preserved_not_sorted(self, tmp_storage):
        _seed([(1900, 10.0), (1700, 10.0), (1800, 10.0)])
        meta = hls.query_track(RUN, "raw")
        assert [seg.start_ms for seg in meta.segments] == [1900, 1700, 1800]
        assert meta.wall_start_ms == 1700
        assert meta.wall_end_ms == 1900 + 10_000

    @pytest.mark.parametrize("track", ["RAW", "detection", ""])
    def test_invalid_track_raises(self, tmp_storage, track):
        with pytest.raises(ValueError):
            hls.query_track(RUN, track)


class TestTimeline:
    def test_media_starts_accumulate_durations(self, tmp_storage):
        _seed(_contiguous(3))
        timeline = _timeline_for(hls.query_track(RUN, "raw"))

        assert [placed.media_start_ms for placed in timeline._placed] == [0, 10_000, 20_000]
        assert timeline.duration_ms == 30_000

    def test_media_axis_is_compressed_across_a_gap(self, tmp_storage):
        _seed(_with_gap(20.0))
        timeline = _timeline_for(hls.query_track(RUN, "raw"))

        assert [placed.media_start_ms for placed in timeline._placed] == [0, 10_000]
        assert timeline.duration_ms == 20_000

    def test_select_keeps_absolute_coordinates(self, tmp_storage):
        _seed(_contiguous(3))
        timeline = _timeline_for(hls.query_track(RUN, "raw"))

        window = timeline._select(15_000, 25_000)

        assert [placed.media_start_ms for placed in window._placed] == [10_000, 20_000]
        assert window._media_offset_ms(15_000) == 5_000

    def test_wall_from_media_jumps_across_gap(self, tmp_storage):
        _seed(_with_gap(20.0))
        timeline = _timeline_for(hls.query_track(RUN, "raw"))

        assert timeline.wall_ms_at(9_999) == TS0 + 9_999
        assert timeline.wall_ms_at(10_000) == TS0 + 30_000
        assert timeline.wall_ms_at(10**9) == TS0 + 40_000

    def test_wall_inside_gap_snaps_to_next_segment(self, tmp_storage):
        _seed(_with_gap(20.0))
        timeline = _timeline_for(hls.query_track(RUN, "raw"))

        assert timeline.media_ms_at(TS0 + 15_000) == 10_000
        assert timeline.media_ms_at(TS0 + 29_999) == 10_000
        assert timeline.media_ms_at(TS0 - 5_000) == 0
        assert timeline.media_ms_at(TS0 + 10**6) == 20_000

    def test_empty_timeline_conversions_raise(self):
        timeline = _timeline_for(hls.TrackMeta("raw", (), None, None, 0, 0))
        assert not timeline
        assert timeline.duration_ms == 0
        with pytest.raises(hls.EmptyTimelineError):
            timeline.wall_ms_at(0)
        with pytest.raises(hls.EmptyTimelineError):
            timeline.media_ms_at(0)


# ---------------------------------------------------------------------------
# 媒体交付
# ---------------------------------------------------------------------------


class TestQuerySegment:
    def test_returns_registered_and_existing_path(self, tmp_storage):
        _seed([(TS0, 10.0)])
        assert hls.query_segment(RUN, "raw", TS0) == _layout.segment_path(RUN, "raw", TS0)

    def test_unregistered_segment_is_missing(self, tmp_storage):
        _seed([(TS0, 10.0)])
        with pytest.raises(hls.SegmentMissing):
            hls.query_segment(RUN, "raw", TS0 + 1)

    def test_registered_but_missing_file_is_missing(self, tmp_storage):
        _seed([(TS0, 10.0)])
        _layout.segment_path(RUN, "raw", TS0).unlink()
        with pytest.raises(hls.SegmentMissing):
            hls.query_segment(RUN, "raw", TS0)

    def test_orphan_file_is_not_deliverable(self, tmp_storage):
        target = _hls_dir(tmp_storage)
        target.mkdir(parents=True)
        _layout.segment_path(RUN, "raw", TS0).write_bytes(b"orphan")
        with pytest.raises(hls.SegmentMissing):
            hls.query_segment(RUN, "raw", TS0)


class TestQueryInit:
    def test_returns_the_validated_path(self, tmp_storage):
        _seed([(TS0, 10.0)], with_init=True)
        path = hls.query_init(RUN, "raw")
        assert path == _layout.init_path(RUN, "raw")
        assert path.is_file()

    def test_missing_even_with_segments_raises(self, tmp_storage):
        _seed([(TS0, 10.0)], with_init=False)
        with pytest.raises(hls.InitMissing, match="raw track's init segment is missing"):
            hls.query_init(RUN, "raw")

    def test_directory_named_like_init_is_not_an_init(self, tmp_storage):
        _layout.init_path(RUN, "raw").mkdir(parents=True)
        with pytest.raises(hls.InitMissing):
            hls.query_init(RUN, "raw")

    def test_invalid_track_raises(self, tmp_storage):
        with pytest.raises(ValueError):
            hls.query_init(RUN, "detection")


class TestBuildPlaylist:
    def test_passes_init_none_and_segment_start_to_encoder(self, tmp_storage):
        _seed([(TS0, 1.234), (TS0 + 1_234, 2.0)])
        calls = []

        def encode(run, track, start_ms):
            calls.append((run, track, start_ms))
            return f"uri:{track}:{start_ms}"

        text = hls.build_playlist(RUN, "raw", uri_encoder=encode)

        assert calls == [
            (RUN, "raw", None),
            (RUN, "raw", TS0),
            (RUN, "raw", TS0 + 1_234),
        ]
        assert "#EXTINF:1.234,\nuri:raw:1700000000000\n" in text
        assert "#EXTINF:2.000,\nuri:raw:1700000001234\n" in text
        assert '#EXT-X-MAP:URI="uri:raw:None"' in text
        assert "#EXT-X-PROGRAM-DATE-TIME:" in text

    def test_zero_start_is_not_treated_as_init(self, tmp_storage):
        _seed([(0, 1.0)])
        starts = []

        def encode(run, track, start_ms):
            starts.append(start_ms)
            return f"uri:{start_ms}"

        hls.build_playlist(RUN, "raw", uri_encoder=encode)

        assert starts == [None, 0]

    def test_empty_track_is_no_segments(self, tmp_storage):
        with pytest.raises(hls.NoSegments):
            hls.build_playlist(RUN, "raw", uri_encoder=lambda *a: "u")

    def test_missing_init_is_init_missing(self, tmp_storage):
        _seed([(TS0, 1.0)], with_init=False)
        with pytest.raises(hls.InitMissing):
            hls.build_playlist(RUN, "raw", uri_encoder=lambda *a: "u")

    def test_encoder_exception_propagates_without_partial_output(self, tmp_storage):
        _seed([(TS0, 1.0)])
        with pytest.raises(RuntimeError, match="encode failed"):
            hls.build_playlist(
                RUN, "raw",
                uri_encoder=lambda *a: (_ for _ in ()).throw(RuntimeError("encode failed")),
            )

    @pytest.mark.parametrize("bad", ["a\nb", "", 'a"b'])
    def test_bad_uri_is_rejected(self, tmp_storage, bad):
        _seed([(TS0, 1.0)])
        with pytest.raises(ValueError):
            hls.build_playlist(RUN, "raw", uri_encoder=lambda *a: bad)


# ---------------------------------------------------------------------------
# sidecar / tfdt / eff_fps
# ---------------------------------------------------------------------------


class TestSidecarCodec:
    def test_roundtrip_is_bit_exact(self, tmp_path):
        timestamps = [1700.0, 1700.0666666666667, 1700.1333333333334]
        path = tmp_path / "raw_segment_1.idx"
        _idx.write(path, timestamps)
        assert list(_idx.read(path)) == timestamps

    def test_layout_is_bare_float64_array(self, tmp_path):
        path = tmp_path / "raw_segment_1.idx"
        _idx.write(path, [1.0, 2.0, 3.0])
        assert path.stat().st_size == 3 * 8
        assert list(np.fromfile(path, dtype=np.float64)) == [1.0, 2.0, 3.0]

    def test_write_leaves_no_tmp(self, tmp_path):
        _idx.write(tmp_path / "raw_segment_1.idx", [1.0])
        assert [p.name for p in tmp_path.iterdir()] == ["raw_segment_1.idx"]


class TestTfdtPatch:
    def test_patch_v1_writes_value(self, tmp_path):
        fragment = tmp_path / "fragment_0.mp4"
        fragment.write_bytes(_fragment_bytes(0))
        assert _fmp4.patch_tfdt(fragment, 900_000) is True
        assert _read_tfdt(fragment) == 900_000

    @pytest.mark.parametrize(
        "data",
        [
            b"not-an-mp4-at-all",
            _box(b"moof", b"\x00" * 8),
            _box(b"moof", _box(b"traf", b"\x00" * 8)),
        ],
    )
    def test_patch_returns_false_on_unexpected_shape(self, tmp_path, data):
        fragment = tmp_path / "fragment_0.mp4"
        fragment.write_bytes(data)
        assert _fmp4.patch_tfdt(fragment, 900_000) is False

    def test_patch_refuses_v0_overflow(self, tmp_path):
        fragment = tmp_path / "fragment_0.mp4"
        fragment.write_bytes(_fragment_bytes(0, version=0))
        assert _fmp4.patch_tfdt(fragment, 0xFFFFFFFF + 1) is False

    def test_seconds_to_ticks_uses_pinned_timescale(self):
        assert _fmp4.TIMESCALE == 90000
        assert _fmp4.seconds_to_ticks(10.013) == 901_170


class TestEffectiveFps:
    def test_reads_rate_from_timestamps(self):
        assert _encode.effective_fps(_frames(15, fps=15.0)) == pytest.approx(15.0)

    @pytest.mark.parametrize(
        "frames",
        [
            _frames(1),
            [make_frame(ts=5.0)] * 3,
            [make_frame(ts=10.0), make_frame(ts=9.0)],
            _frames(3, fps=1000.0),
            _frames(3, fps=0.1),
        ],
    )
    def test_degenerate_segments_fall_back(self, frames):
        assert _encode.effective_fps(frames) == 15.0

    def test_duration_is_frames_over_fps_not_ts_span(self):
        frames = _frames(15, fps=15.0)
        fps = _encode.effective_fps(frames)
        span = frames[-1].timestamp - frames[0].timestamp
        assert _encode.media_duration(len(frames), fps) == pytest.approx(span + 1 / 15)


# ---------------------------------------------------------------------------
# 写入事务
# ---------------------------------------------------------------------------


class TestInsertSegment:
    def test_raw_insert_produces_full_set_and_meta(self, tmp_storage, fake_pipeline):
        meta = hls.insert_segment(RUN, "raw", _frames())
        assert meta == hls.SegmentMeta(start_ms=1_700_000, duration_ms=1_000)

        names = sorted(p.name for p in _hls_dir(tmp_storage).iterdir())
        assert names == [
            "raw_init.mp4",
            "raw_playlist.m3u8",
            "raw_segment_1700000.idx",
            "raw_segment_1700000.mp4",
        ]

    def test_processed_track_writes_no_sidecar(self, tmp_storage, fake_pipeline):
        hls.insert_segment(RUN, "processed", _frames())
        assert not list(_hls_dir(tmp_storage).glob("*.idx"))

    def test_extinf_matches_frames_over_eff_fps(self, tmp_storage, fake_pipeline):
        hls.insert_segment(RUN, "raw", _frames())
        text = _layout.playlist_path(RUN, "raw").read_text(encoding="utf-8")
        assert "#EXTINF:1.000,\nraw_segment_1700000.mp4\n" in text

    def test_sidecar_holds_every_frame_ts(self, tmp_storage, fake_pipeline):
        meta = hls.insert_segment(RUN, "raw", _frames())
        stored = _idx.read(_layout.sidecar_path(RUN, "raw", meta.start_ms))
        assert list(stored) == [f.timestamp for f in _frames()]

    def test_second_segment_tfdt_equals_accumulated_extinf(self, tmp_storage, fake_pipeline):
        first = hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        second = hls.insert_segment(RUN, "raw", _frames(start=1800.0))

        assert _read_tfdt(_layout.segment_path(RUN, "raw", first.start_ms)) == 0
        assert _read_tfdt(_layout.segment_path(RUN, "raw", second.start_ms)) == 90_000

    def test_gap_in_wall_clock_leaves_no_gap_on_media_axis(self, tmp_storage, fake_pipeline):
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        hls.insert_segment(RUN, "raw", _frames(start=1701.0))
        third = hls.insert_segment(RUN, "raw", _frames(start=1801.0))
        assert _read_tfdt(_layout.segment_path(RUN, "raw", third.start_ms)) == 180_000

    def test_init_written_once_per_track(self, tmp_storage, fake_pipeline):
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        init = _layout.init_path(RUN, "raw")
        init.write_bytes(b"first-init-kept")
        hls.insert_segment(RUN, "raw", _frames(start=1701.0))
        assert init.read_bytes() == b"first-init-kept"

    def test_empty_frames_raises(self, tmp_storage, fake_pipeline):
        with pytest.raises(ValueError):
            hls.insert_segment(RUN, "raw", [])

    def test_unknown_track_raises_before_touching_disk(self, tmp_storage, fake_pipeline):
        with pytest.raises(ValueError):
            hls.insert_segment(RUN, "detection", _frames())
        assert not _hls_dir(tmp_storage).exists()

    def test_duplicate_segment_file_is_rejected(self, tmp_storage, fake_pipeline):
        hls.insert_segment(RUN, "raw", _frames())
        with pytest.raises(hls.SegmentExists):
            hls.insert_segment(RUN, "raw", _frames())
        assert _layout.playlist_path(RUN, "raw").read_text(encoding="utf-8").count("#EXTINF:") == 1

    def test_duplicate_playlist_entry_is_rejected(self, tmp_storage, fake_pipeline):
        _seed([(1_700_000, 1.0)])
        with pytest.raises(hls.SegmentExists):
            hls.insert_segment(RUN, "raw", _frames())

    def test_corrupt_playlist_aborts_without_publishing(self, tmp_storage, fake_pipeline):
        playlist = _layout.playlist_path(RUN, "raw")
        playlist.parent.mkdir(parents=True)
        playlist.write_text("#EXTM3U\n#EXTINF:nan-ish,\n", encoding="utf-8")
        with pytest.raises(hls.PlaylistCorrupt):
            hls.insert_segment(RUN, "raw", _frames())
        assert not _layout.segment_path(RUN, "raw", 1_700_000).exists()

    def test_stage_failure_publishes_nothing(self, tmp_storage, fake_pipeline):
        fake_pipeline.encode_error = OSError("boom")
        with pytest.raises(OSError):
            hls.insert_segment(RUN, "raw", _frames())
        assert list(_hls_dir(tmp_storage).iterdir()) == []

    def test_tfdt_patch_failure_aborts_whole_segment(self, tmp_storage, fake_pipeline, monkeypatch):
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        monkeypatch.setattr(_fmp4, "patch_tfdt", lambda fragment, tick: False)

        with pytest.raises(RuntimeError):
            hls.insert_segment(RUN, "raw", _frames(start=1800.0))

        names = sorted(p.name for p in _hls_dir(tmp_storage).iterdir())
        assert "raw_segment_1800000.mp4" not in names
        assert "raw_segment_1800000.idx" not in names
        assert _layout.playlist_path(RUN, "raw").read_text(encoding="utf-8").count("#EXTINF:") == 1

    def test_retry_reuses_stage_key(self, tmp_storage, fake_pipeline):
        stage = _layout.stage_dir(RUN, "raw", 1_700_000)
        stage.mkdir(parents=True)
        (stage / "leftover.bin").write_bytes(b"from a crashed run")
        assert hls.insert_segment(RUN, "raw", _frames()).start_ms == 1_700_000
        assert not stage.exists()

    def test_sidecar_failure_does_not_sink_segment(self, tmp_storage, fake_pipeline, monkeypatch):
        def boom(path, timestamps):
            raise OSError("read-only")

        monkeypatch.setattr(_idx, "write", boom)
        meta = hls.insert_segment(RUN, "raw", _frames())
        assert _layout.segment_path(RUN, "raw", meta.start_ms).exists()
        assert not _layout.sidecar_path(RUN, "raw", meta.start_ms).exists()
        assert "#EXTINF:" in _layout.playlist_path(RUN, "raw").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 解码 seam
# ---------------------------------------------------------------------------


_DEC_FPS = 15.0
_DEC_PER_SEG = 10
_DEC_N_SEG = 4
_DEC_BASE = 1786731122.204701


def _dec_ts(gid: int) -> float:
    return _DEC_BASE + gid / _DEC_FPS + 0.004 * np.sin(gid * 1.7)


def _dec_frames(seg_index: int, size=(16, 16)):
    return [
        make_frame(ts=_dec_ts(seg_index * _DEC_PER_SEG + i), shape=(*size, 3))
        for i in range(_DEC_PER_SEG)
    ]


@pytest.fixture
def decodable(tmp_storage, fake_pipeline):
    for s in range(_DEC_N_SEG):
        hls.insert_segment(RUN, "raw", _dec_frames(s))
    return tmp_storage


@pytest.fixture
def fake_decode(monkeypatch):
    calls = []

    def _fake(run, track, start_ms, sidecar, k_start, k_end, width, height):
        calls.append((_layout.segment_name(track, start_ms), k_start, k_end))
        for k in range(k_start, k_end + 1):
            yield make_frame(ts=float(sidecar[k]), shape=(height, width, 3))

    monkeypatch.setattr(_decode, "_run_ffmpeg", _fake)
    return calls


def _ts_out(**kwargs):
    return [f.timestamp for f in hls.iter_frames(RUN, width=2, height=2, **kwargs)]


class TestSegmentLevelTrim:
    def test_full_sweep_includes_last_segment(self, decodable, fake_decode):
        assert _ts_out() == [_dec_ts(g) for g in range(_DEC_N_SEG * _DEC_PER_SEG)]

    def test_start_inside_segment_keeps_that_segment(self, decodable, fake_decode):
        g = _DEC_PER_SEG + 4
        assert _ts_out(start_ts=_dec_ts(g), end_ts=_dec_ts(g + 3)) == [
            _dec_ts(k) for k in range(g, g + 4)
        ]

    def test_start_exactly_on_segment_first_frame(self, decodable, fake_decode):
        g = 2 * _DEC_PER_SEG
        assert _ts_out(start_ts=_dec_ts(g), end_ts=_dec_ts(g + 2)) == [
            _dec_ts(k) for k in range(g, g + 3)
        ]

    def test_cross_segment_range_touches_only_needed_segments(self, decodable, fake_decode):
        g0, g1 = _DEC_PER_SEG + 6, 3 * _DEC_PER_SEG + 2
        assert _ts_out(start_ts=_dec_ts(g0), end_ts=_dec_ts(g1)) == [
            _dec_ts(k) for k in range(g0, g1 + 1)
        ]
        assert len(fake_decode) == 3

    def test_start_before_first_segment_clamps_to_head(self, decodable, fake_decode):
        assert _ts_out(start_ts=_DEC_BASE - 100, end_ts=_dec_ts(2)) == [
            _dec_ts(0), _dec_ts(1), _dec_ts(2)
        ]

    def test_no_segments_yields_nothing(self, tmp_storage, fake_decode):
        assert _ts_out() == []


class TestFrameLevelTrim:
    def _start_ms(self, seg_index: int) -> int:
        return _layout.ts_to_ms(_dec_ts(seg_index * _DEC_PER_SEG))

    def _seg_out(self, seg_index: int, **kwargs):
        frames = _decode.read_segment(
            RUN, "raw", self._start_ms(seg_index), width=2, height=2, **kwargs,
        )
        return [f.timestamp for f in frames]

    def test_range_between_two_frames_is_empty(self, decodable, fake_decode):
        mid = (_dec_ts(3) + _dec_ts(4)) / 2
        assert self._seg_out(0, start_ts=mid - 1e-6, end_ts=mid + 1e-6) == []

    def test_single_frame_range(self, decodable, fake_decode):
        assert self._seg_out(0, start_ts=_dec_ts(5), end_ts=_dec_ts(5)) == [_dec_ts(5)]

    def test_seam_adjacent_frames_across_segments(self, decodable, fake_decode):
        g = _DEC_PER_SEG - 1
        assert _ts_out(start_ts=_dec_ts(g), end_ts=_dec_ts(g + 1)) == [
            _dec_ts(g), _dec_ts(g + 1)
        ]

    def test_missing_sidecar_raises_not_silently_skips(self, decodable, fake_decode):
        _layout.sidecar_path(RUN, "raw", self._start_ms(1)).unlink()
        with pytest.raises(hls.SidecarMissing):
            _ts_out()

    def test_read_segment_rejects_processed(self, decodable, fake_decode):
        with pytest.raises(ValueError, match="raw"):
            _decode.read_segment(
                RUN, "processed", self._start_ms(0), width=2, height=2,
            )

    def test_iter_frames_has_no_track_parameter(self, decodable, fake_decode):
        with pytest.raises(TypeError):
            list(hls.iter_frames(RUN, "raw", width=2, height=2))

    @pytest.mark.parametrize("missing", ["width", "height"])
    def test_resolution_has_no_default(self, decodable, fake_decode, missing):
        kwargs = {"width": 2, "height": 2}
        kwargs.pop(missing)
        with pytest.raises(TypeError):
            list(hls.iter_frames(RUN, **kwargs))


class TestDecodeCommand:
    def test_keeps_the_frame_index_contract(self, tmp_storage):
        cmd = _decode._build_cmd(RunIdentity(1, 2, 9), "raw", 42, 3, 7, 64, 48)
        source = cmd[cmd.index("-i") + 1]
        assert "-ss" not in cmd
        assert source.startswith("concat:")
        assert "raw_init.mp4" in source

        vf = cmd[cmd.index("-vf") + 1]
        assert vf.index("select=") < vf.index("scale=")
        assert "between(n\\,3\\,7)" in vf

    def test_uses_the_raw_track_init(self, tmp_storage):
        run = RunIdentity(1, 2, 9)
        cmd = _decode._build_cmd(run, "raw", 42, 0, 0, 8, 8)
        source = cmd[cmd.index("-i") + 1]
        assert str(_layout.init_path(run, "raw")) in source
        assert str(_layout.init_path(run, "processed")) not in source
        assert str(_layout.segment_path(run, "raw", 42)) in source


# ---------------------------------------------------------------------------
# 真实 ffmpeg（可选）
# ---------------------------------------------------------------------------


def _external_tools_available() -> bool:
    return Path(settings.ffmpeg_path).exists()


@pytest.mark.skipif(not _external_tools_available(), reason="需要项目自带 ffmpeg")
class TestInsertSegmentEndToEnd:
    def test_two_real_segments(self, tmp_storage):
        first = hls.insert_segment(RUN, "raw", _frames(start=1700.0, size=(64, 64)))
        second = hls.insert_segment(RUN, "raw", _frames(start=1800.0, size=(64, 64)))

        fragment = _layout.segment_path(RUN, "raw", second.start_ms)
        head = fragment.read_bytes()
        assert head[4:8] == b"styp" and b"moof" in head
        assert _layout.init_path(RUN, "raw").read_bytes()[4:8] == b"ftyp"

        playlist = _layout.playlist_path(RUN, "raw").read_text(encoding="utf-8")
        assert playlist.count("#EXTINF:1.000,") == 2
        assert _read_tfdt(_layout.segment_path(RUN, "raw", first.start_ms)) == 0
        assert _read_tfdt(fragment) == _fmp4.seconds_to_ticks(1.0)
        assert list(_idx.read(_layout.sidecar_path(RUN, "raw", first.start_ms))) == [
            f.timestamp for f in _frames(start=1700.0)
        ]
        assert not list(_hls_dir(tmp_storage).glob(".stage_*"))

    def test_missing_ffmpeg_aborts_without_publishing(self, tmp_storage, monkeypatch):
        monkeypatch.setattr(settings, "ffmpeg_path", "definitely-not-ffmpeg")
        with pytest.raises((FileNotFoundError, OSError, subprocess.SubprocessError)):
            hls.insert_segment(RUN, "raw", _frames(size=(64, 64)))
        assert list(_hls_dir(tmp_storage).iterdir()) == []


class TestEncodeInputGuard:
    def test_mixed_frame_sizes_rejected_before_spawning(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "ffmpeg_path", "definitely-not-ffmpeg")
        frames = _frames(2, size=(16, 16)) + _frames(1, start=1800.0, size=(8, 8))
        with pytest.raises(ValueError):
            _fmp4.encode(tmp_path, frames, 15.0)
