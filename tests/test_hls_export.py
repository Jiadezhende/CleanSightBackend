"""导出契约：一次快照、临时目录、无覆盖发布、清理与媒体命令。"""

import errno
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.storage.hls import Track
from app.settings import settings
from app.storage import hls
from app.storage.hls import _export as hls_export, _layout
from factories import make_run, seed_hls_segments

TASK_ID = 1
STEP_ID = 1
TS0 = 1_700_000_000_000
_DEFAULT_EXTINF = 10.0


def _run():
    return make_run(TASK_ID, STEP_ID)


def _seed(items, *, track: Track = Track.RAW, with_init: bool = True):
    return seed_hls_segments(TASK_ID, STEP_ID, items, track=track, with_init=with_init)


def _contiguous(n: int, extinf_s: float = _DEFAULT_EXTINF):
    step_ms = int(extinf_s * 1000)
    return [(TS0 + i * step_ms, extinf_s) for i in range(n)]


def _capture(monkeypatch, *, returncode: int = 0, touch: bool = True, raises=None):
    """替换 ffmpeg 路径与 subprocess.run，返回记录 cmd / 清单内容的 dict。"""
    cap = {"calls": 0, "manifests": []}

    def fake_run(cmd, **kwargs):
        cap["calls"] += 1
        cap["cmd"] = cmd
        cap["kwargs"] = kwargs
        manifest = next((Path(c) for c in cmd if c.endswith(".m3u8")), None)
        if manifest is not None:
            cap["manifest_path"] = manifest
            cap["work_dir"] = manifest.parent
            cap["manifests"].append(manifest)
            if manifest.exists():
                cap["manifest_text"] = manifest.read_text(encoding="utf-8")
        staged = Path(cmd[-1])
        cap["staged"] = staged
        if raises is not None:
            raise raises
        if touch and returncode == 0:
            staged.write_bytes(b"fake-mp4")
        res = MagicMock()
        res.returncode = returncode
        res.stderr = "" if returncode == 0 else "fake ffmpeg error"
        return res

    monkeypatch.setattr(hls_export, "_ffmpeg_bin", lambda: "/fake/ffmpeg")
    monkeypatch.setattr(hls_export.subprocess, "run", fake_run)
    return cap


def _out(tmp_path: Path, name: str = "out.mp4") -> Path:
    return tmp_path / name


def _export(track: Track, output_path: Path) -> int:
    return hls.export_track(_run(), track, output_path=output_path).size_bytes


def _export_range(start_media_ms, end_media_ms, output_path, track=Track.RAW) -> int:
    return hls.export_clip(
        _run(), track, hls.MediaRange(start_media_ms, end_media_ms),
        output_path=output_path,
    ).size_bytes


class TestExportWholeTrack:
    def test_returns_product_size_and_publishes_target(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        _capture(monkeypatch)

        assert _export(Track.RAW, _out(tmp_storage)) == len(b"fake-mp4")
        assert _out(tmp_storage).read_bytes() == b"fake-mp4"

    def test_remuxes_never_reencodes(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export(Track.RAW, _out(tmp_storage))

        cmd = cap["cmd"]
        assert cmd[0] == "/fake/ffmpeg"
        assert cmd[cmd.index("-c") + 1] == "copy"
        assert "libx264" not in cmd and "-crf" not in cmd and "-ss" not in cmd
        assert "+faststart" in cmd
        assert "concat" not in cmd
        assert cmd[cmd.index("-allowed_extensions") + 1] == "ALL"
        assert cmd[cmd.index("-i") + 1].endswith(".m3u8")

    def test_manifest_lives_in_private_work_dir_and_is_cleaned(self, tmp_storage, monkeypatch):
        hls_dir = _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export(Track.RAW, _out(tmp_storage))

        manifest = cap["manifest_path"]
        assert not manifest.is_relative_to(hls_dir)
        assert manifest == _out(tmp_storage).parent / manifest.parent.name / "manifest.m3u8"
        assert not cap["work_dir"].exists()
        assert not list(hls_dir.glob("*.m3u8"))

    def test_manifest_uses_absolute_posix_paths(self, tmp_storage, monkeypatch):
        hls_dir = _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export(Track.RAW, _out(tmp_storage))

        text = cap["manifest_text"]
        assert f'#EXT-X-MAP:URI="{_layout.init_path(_run(), Track.RAW).absolute().as_posix()}"' in text
        uris = [line for line in text.splitlines() if line and not line.startswith("#")]
        assert len(uris) == 2
        expected = {p.absolute().as_posix() for p in hls_dir.glob("raw_segment_*.mp4")}
        for uri in uris:
            assert Path(uri).is_absolute()
            assert "\\" not in uri
            assert uri in expected
        assert "#EXTINF:10.000," in text
        assert "#EXT-X-ENDLIST" in text

    def test_extinf_comes_from_playlist_not_ts_delta(self, tmp_storage, monkeypatch):
        _seed([(TS0, 9.8), (TS0 + 10_000, 7.5)])
        cap = _capture(monkeypatch)

        _export(Track.RAW, _out(tmp_storage))

        text = cap["manifest_text"]
        assert "#EXTINF:9.800," in text and "#EXTINF:7.500," in text
        assert "#EXTINF:10.000," not in text

    def test_processed_track_selects_processed_segments(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2), track=Track.RAW)
        _seed(_contiguous(2), track=Track.PROCESSED)
        cap = _capture(monkeypatch)

        _export(Track.PROCESSED, _out(tmp_storage))

        text = cap["manifest_text"]
        assert "processed_segment_" in text and "raw_segment_" not in text

    def test_each_output_has_its_own_work_dir(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export(Track.RAW, _out(tmp_storage, "a.mp4"))
        _export(Track.RAW, _out(tmp_storage, "b.mp4"))

        first, second = cap["manifests"]
        assert first != second
        assert not first.exists() and not second.exists()

    def test_source_material_is_left_untouched(self, tmp_storage, monkeypatch):
        hls_dir = _seed(_contiguous(2))
        before = {p.name: p.read_bytes() for p in hls_dir.iterdir() if p.is_file()}
        _capture(monkeypatch)

        _export(Track.RAW, _out(tmp_storage))

        after = {p.name: p.read_bytes() for p in hls_dir.iterdir() if p.is_file()}
        assert after == before

    def test_rejects_missing_track(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)

        with pytest.raises(ValueError):
            _export(Track("bogus"), _out(tmp_storage))
        assert cap["calls"] == 0

    def test_refuses_to_overwrite_an_existing_target(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)
        target = _out(tmp_storage)
        target.write_bytes(b"pre-existing")

        with pytest.raises(hls.ExportExecutionError, match="already exists"):
            _export(Track.RAW, target)

        assert cap["calls"] == 0
        assert target.read_bytes() == b"pre-existing"

    def test_refuses_to_write_over_a_source_segment(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)
        source = _layout.segment_path(_run(), Track.RAW, TS0)
        before = source.read_bytes()

        with pytest.raises(hls.ExportExecutionError, match="already exists"):
            _export(Track.RAW, source)

        assert cap["calls"] == 0
        assert source.read_bytes() == before

    def test_missing_parent_directory_is_a_domain_error(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)

        with pytest.raises(hls.ExportExecutionError, match="Output directory"):
            _export(Track.RAW, tmp_storage / "missing" / "out.mp4")
        assert cap["calls"] == 0

    def test_ffmpeg_failure_leaves_no_target_or_work_dir(self, tmp_storage, monkeypatch):
        hls_dir = _seed(_contiguous(1))
        cap = _capture(monkeypatch, returncode=1)
        target = _out(tmp_storage)

        with pytest.raises(hls.ExportExecutionError, match="ffmpeg failed"):
            _export(Track.RAW, target)

        assert not target.exists()
        assert not cap["work_dir"].exists()
        assert not list(hls_dir.glob("*.m3u8"))
        assert _layout.segment_path(_run(), Track.RAW, TS0).exists()

    def test_ffmpeg_timeout_is_domain_error(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch, raises=subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=1))
        target = _out(tmp_storage)

        with pytest.raises(hls.ExportExecutionError, match="timeout"):
            _export(Track.RAW, target)
        assert not target.exists()
        assert not cap["work_dir"].exists()

    def test_missing_binary_is_a_domain_error(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch, raises=FileNotFoundError("no ffmpeg"))
        target = _out(tmp_storage)

        with pytest.raises(hls.ExportExecutionError, match="binary not found"):
            _export(Track.RAW, target)
        assert not target.exists()
        assert not cap["work_dir"].exists()

    def test_missing_product_is_a_failure(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch, touch=False)
        target = _out(tmp_storage)

        with pytest.raises(hls.ExportExecutionError, match="missing after ffmpeg"):
            _export(Track.RAW, target)
        assert not target.exists()
        assert not cap["work_dir"].exists()

    def test_zero_byte_product_is_a_failure(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch, touch=False)
        target = _out(tmp_storage)

        def touching(cmd, **kwargs):
            manifest = next(Path(c) for c in cmd if c.endswith(".m3u8"))
            cap["work_dir"] = manifest.parent
            Path(cmd[-1]).write_bytes(b"")
            res = MagicMock()
            res.returncode = 0
            res.stderr = ""
            return res

        monkeypatch.setattr(hls_export.subprocess, "run", touching)

        with pytest.raises(hls.ExportExecutionError, match="is empty"):
            _export(Track.RAW, target)
        assert not target.exists()
        assert not cap["work_dir"].exists()

    def test_publish_conflict_is_a_domain_error(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        _capture(monkeypatch)
        monkeypatch.setattr(
            hls_export.os, "link",
            lambda *a, **k: (_ for _ in ()).throw(FileExistsError()),
        )

        with pytest.raises(hls.ExportExecutionError, match="already exists"):
            _export(Track.RAW, _out(tmp_storage))

    def test_hardlink_unavailable_falls_back_to_exclusive_copy(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        _capture(monkeypatch)
        monkeypatch.setattr(
            hls_export.os, "link",
            lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EXDEV, "cross-device")),
        )

        _export(Track.RAW, _out(tmp_storage))

        assert _out(tmp_storage).read_bytes() == b"fake-mp4"

    def test_cleanup_failure_does_not_mask_original_failure(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        _capture(monkeypatch, returncode=1)

        def boom(path):
            raise OSError("locked")

        monkeypatch.setattr(hls_export.shutil, "rmtree", boom)

        with pytest.raises(hls.ExportExecutionError, match="ffmpeg failed"):
            _export(Track.RAW, _out(tmp_storage))

    def test_paths_with_spaces_and_cjk(self, tmp_path, monkeypatch):
        root = tmp_path / "素材 目录"
        root.mkdir()
        monkeypatch.setattr(settings, "storage_dir", str(root))
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export(Track.RAW, tmp_path / "out.mp4")

        assert "素材 目录" in cap["manifest_text"]
        assert "\\" not in cap["manifest_text"]

    def test_ffmpeg_is_decoded_leniently(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)

        _export(Track.RAW, _out(tmp_storage))

        assert cap["kwargs"]["encoding"] == "utf-8"
        assert cap["kwargs"]["errors"] == "replace"


class TestSourceChecks:
    def test_no_segments_export(self, tmp_storage, monkeypatch):
        _seed([])
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportNoSegments, match="No raw segments"):
            _export(Track.RAW, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_in_flight_segments_are_not_exported(self, tmp_storage, monkeypatch):
        run = _run()
        for ts in (TS0, TS0 + 10_000):
            _layout.domain_dir(run).mkdir(exist_ok=True)
            _layout.segment_path(run, Track.RAW, ts).write_bytes(b"fake")
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportNoSegments):
            _export(Track.RAW, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_missing_init_fails_before_ffmpeg(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1), with_init=False)
        cap = _capture(monkeypatch)
        with pytest.raises(hls.InitMissing, match="raw track's init segment is missing"):
            _export(Track.RAW, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_missing_segment_file_fails_before_ffmpeg(self, tmp_storage, monkeypatch):
        run = _run()
        _seed(_contiguous(2))
        _layout.segment_path(run, Track.RAW, TS0 + 10_000).unlink()
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportSegmentMissing, match="raw_segment_1700000010000.mp4"):
            _export(Track.RAW, _out(tmp_storage))
        assert cap["calls"] == 0


class TestExportInRange:
    def test_crops_by_media_milliseconds(self, tmp_storage, monkeypatch):
        _seed(_contiguous(3))
        cap = _capture(monkeypatch)

        _export_range(12_345, 15_678, _out(tmp_storage))

        cmd = cap["cmd"]
        assert cmd[cmd.index("-ss") + 1] == "2.345"
        assert cmd[cmd.index("-to") + 1] == "5.678"
        assert cmd.index("-ss") > cmd.index("-i")

    def test_reencodes_with_default_profile(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export_range(0, 5_000, _out(tmp_storage))

        cmd = cap["cmd"]
        assert cmd[cmd.index("-c:v") + 1] == "libx264"
        assert cmd[cmd.index("-preset") + 1] == "veryfast"
        assert cmd[cmd.index("-crf") + 1] == "23"
        assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"
        assert "-an" in cmd and "+faststart" in cmd

    def test_range_past_the_track_end_is_truncated_not_rejected(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        result = hls.export_clip(
            _run(), Track.RAW, hls.MediaRange(15_000, 25_000),
            output_path=_out(tmp_storage),
        )

        assert result.duration_ms == 5_000
        assert (result.end_wall_ms, result.start_wall_ms) == (TS0 + 20_000, TS0 + 15_000)
        cmd = cap["cmd"]
        assert cmd[cmd.index("-ss") + 1] == "5.000"
        assert cmd[cmd.index("-to") + 1] == "10.000"

    @pytest.mark.parametrize("start, end", [(5_000, 5_000), (5_000, 4_000), (0, 0)])
    def test_rejects_invalid_ranges(self, tmp_storage, monkeypatch, start, end):
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportRangeError, match="Invalid range"):
            _export_range(start, end, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_rejects_negative_start(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportRangeError, match="start_media_ms=-1"):
            _export_range(-1, 5_000, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_rejects_a_window_spanning_a_gap(self, tmp_storage, monkeypatch):
        _seed([(TS0, 10.0), (TS0 + 30_000, 10.0)])
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportRangeGapError, match=r"gap of 20\.00s"):
            _export_range(5_000, 15_000, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_gap_check_precedes_init_check(self, tmp_storage, monkeypatch):
        _seed([(TS0, 10.0), (TS0 + 30_000, 10.0)], with_init=False)
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportRangeGapError):
            _export_range(5_000, 15_000, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_no_segments_precedes_source_checks(self, tmp_storage, monkeypatch):
        _seed([], with_init=True)
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportNoSegments):
            _export_range(0, 5_000, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_missing_segment_in_range_also_fails(self, tmp_storage, monkeypatch):
        run = _run()
        _seed(_contiguous(2))
        _layout.segment_path(run, Track.RAW, TS0).unlink()
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportSegmentMissing):
            _export_range(0, 5_000, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_clip_metadata_and_input_share_one_snapshot(self, tmp_storage, monkeypatch):
        _seed(_contiguous(3))
        cap = _capture(monkeypatch)
        original = hls_export._read.query_track
        calls = []

        def once(*args):
            calls.append(args)
            return original(*args)

        monkeypatch.setattr(hls_export._read, "query_track", once)

        result = hls.export_clip(
            _run(), Track.RAW, hls.MediaRange(5_000, 25_000),
            output_path=_out(tmp_storage),
        )

        assert len(calls) == 1
        assert result.n_source_segments == 3
        assert (result.start_wall_ms, result.end_wall_ms, result.duration_ms) == (
            TS0 + 5_000, TS0 + 25_000, 20_000,
        )
        assert cap["manifest_text"].count("#EXTINF") == 3
        assert "-n" in cap["cmd"] and "-y" not in cap["cmd"]

    def test_gap_outside_requested_range_does_not_reject(self, tmp_storage, monkeypatch):
        _seed([(TS0, 10.0), (TS0 + 30_000, 10.0)])
        _capture(monkeypatch)
        assert _export_range(0, 5_000, _out(tmp_storage)) > 0

    def test_out_of_bounds_is_no_segments(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)
        with pytest.raises(hls.ExportNoSegments):
            _export_range(10_000, 20_000, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_tail_metadata_is_clamped(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        _capture(monkeypatch)
        result = hls.export_clip(
            _run(), Track.RAW, hls.MediaRange(15_000, 25_000),
            output_path=_out(tmp_storage),
        )
        assert (result.end_wall_ms, result.duration_ms) == (TS0 + 20_000, 5_000)
