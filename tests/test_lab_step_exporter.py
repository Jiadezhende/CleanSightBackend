"""step_exporter.export_track: output path handoff and error mapping."""

import inspect
from pathlib import Path

import pytest

from app.storage.hls import Track
from app.services.lab import step_exporter as exporter_module
from app.services.lab.step_exporter import (
    StepExportError,
    StepExportInitMissing,
    StepExportNoSegments,
    export_track,
)
from app.storage import hls
from app.storage.hls import _layout
from factories import make_run, seed_hls_segments

TASK_ID = 1
STEP_ID = 1
TS0 = 1_700_000_000_000
TS1 = TS0 + 10_000


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_step(segs_ts_ms, *, track: Track = Track.RAW, with_init: bool = True) -> Path:
    """在该 step 的 run 下造一组已登记的段 + init，返回域目录。"""
    items = [(ts, 10.0) for ts in segs_ts_ms]
    return seed_hls_segments(
        TASK_ID, STEP_ID, items, track=track, with_init=with_init
    )


def _fake_export(monkeypatch, *, error=None):
    """替换 `hls.export_track`，记录入参；`error` 非空时抛出它。"""
    seen = {}

    def fake(run, track, *, output_path):
        seen.update(run=run, track=track, output_path=output_path)
        if error is not None:
            raise error
        output_path.write_bytes(b"fake-mp4")
        return hls.ExportResult(output_path, len(b"fake-mp4"), 1)

    monkeypatch.setattr(exporter_module.hls, "export_track", fake)
    return seen


# ---------------------------------------------------------------------------
# 输出位置由调用方定
# ---------------------------------------------------------------------------


class TestHandoff:
    def test_output_path_comes_from_the_caller(self, tmp_storage, monkeypatch):
        """本模块只翻译与转交：目录、文件名、使用权都是调用方（service）的事。"""
        _make_step([TS0])
        seen = _fake_export(monkeypatch)
        out = tmp_storage / "job" / "output.mp4"
        out.parent.mkdir()

        res = export_track(make_run(TASK_ID, STEP_ID), Track.RAW, output_path=out)

        assert res.output_path == out
        assert seen["output_path"] == out
        assert seen["run"] == make_run(TASK_ID, STEP_ID)
        assert seen["track"] == Track.RAW

    def test_processed_track_is_passed_through(self, tmp_storage, monkeypatch):
        _make_step([TS0], track=Track.PROCESSED)
        seen = _fake_export(monkeypatch)

        export_track(make_run(TASK_ID, STEP_ID), Track.PROCESSED, output_path=tmp_storage / "out.mp4")

        assert seen["track"] == Track.PROCESSED

    def test_no_execution_configuration_crosses_the_boundary(self):
        """ffmpeg 路径 / 超时 / 临时根都不出现在本模块的参数里。"""
        params = set(inspect.signature(export_track).parameters)
        assert not params & {"ffmpeg_bin", "preset", "timeout", "crf", "temp_root"}


# ---------------------------------------------------------------------------
# 领域异常 → 路由可翻译的异常
# ---------------------------------------------------------------------------


class TestErrorMapping:
    @pytest.mark.parametrize(
        "domain_error, expected",
        [
            (hls.ExportNoSegments("No raw segments"), StepExportNoSegments),
            (hls.InitMissing("raw track's init segment is missing"), StepExportInitMissing),
            (hls.ExportSegmentMissing("segment gone"), StepExportError),
            (hls.ExportExecutionError("ffmpeg failed"), StepExportError),
        ],
        ids=lambda v: getattr(type(v), "__name__", ""),
    )
    def test_domain_errors_become_step_export_errors(
        self, tmp_storage, monkeypatch, domain_error, expected
    ):
        _make_step([TS0])
        _fake_export(monkeypatch, error=domain_error)

        with pytest.raises(expected) as ei:
            export_track(make_run(TASK_ID, STEP_ID), Track.RAW, output_path=tmp_storage / "out.mp4")
        assert str(ei.value) == str(domain_error)

    def test_no_segments_propagates_from_the_real_exporter(self, tmp_storage):
        """真链路：没有段时在调 ffmpeg 之前就把它翻成 StepExportNoSegments。"""
        _make_step([], with_init=False)

        with pytest.raises(StepExportNoSegments, match="No raw segments"):
            export_track(make_run(TASK_ID, STEP_ID), Track.RAW, output_path=tmp_storage / "out.mp4")

    def test_missing_init_propagates_from_the_real_exporter(self, tmp_storage):
        _make_step([TS0], with_init=False)

        with pytest.raises(StepExportInitMissing, match="raw track's init segment is missing"):
            export_track(make_run(TASK_ID, STEP_ID), Track.RAW, output_path=tmp_storage / "out.mp4")

    def test_in_flight_segments_are_not_exported(self, tmp_storage):
        """盘上有段文件但清单没条目 = 不是段：全在途即无可导出（HLS 的清单唯一真源）。"""
        run = make_run(TASK_ID, STEP_ID)
        for ts in (TS0, TS1):
            _layout.domain_dir(run).mkdir(exist_ok=True)
            _layout.segment_path(run, Track.RAW, ts).write_bytes(b"fake")
        _layout.init_path(run, Track.RAW).write_bytes(b"fake-init")
        _layout.segment_index_path(run, Track.RAW).write_text("", encoding="utf-8")

        with pytest.raises(StepExportNoSegments, match="No raw segments"):
            export_track(run, Track.RAW, output_path=tmp_storage / "out.mp4")

    def test_errors_are_all_step_export_errors(self):
        for exc in (StepExportNoSegments, StepExportInitMissing):
            assert issubclass(exc, StepExportError)
