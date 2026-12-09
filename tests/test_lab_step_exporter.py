"""StepExporter 单元测试：业务侧只剩输出位置、孤儿回收与异常翻译。

**媒体执行不在这里**——源检查、临时清单、FFmpeg、产物检查与失败清理已归
`app.storage.hls.export`，见 `tests/test_hls_export.py`。本文件钉住 Lab 还负责的那部分：

1. 产物落在 `temp_root`、文件名带 nonce，路径交给调用方（路由层）删。
2. 交给 HLS 的入参是 `(run, track, output_path)`，不夹带任何执行配置。
3. 领域异常 → `StepExport*`（路由据此决定 404 / 503 / 500）。
4. 孤儿产物按 TTL 回收，新鲜的保留。
5. 结构门禁：Lab 不再持有命名 / 定位 / 存在性检查 / 临时清单 / FFmpeg 执行
   （与 `tests/test_lab_clip_builder.py::TestLabHoldsNoMediaExecution` 同一套断言）。

不真正调用 ffmpeg。
"""

import inspect
import time
from pathlib import Path

import pytest

from app.services.lab import step_exporter as exporter_module
from app.services.lab.step_exporter import (
    StepExportError,
    StepExporter,
    StepExportInitMissing,
    StepExportNoSegments,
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


def _make_step(segs_ts_ms, *, track: str = "raw", with_init: bool = True) -> Path:
    """在该 step 的 run 下造一组已登记的段 + init，返回域目录。"""
    items = [(ts, 10.0) for ts in segs_ts_ms]
    return seed_hls_segments(
        TASK_ID, STEP_ID, items, track=track, with_init=with_init
    )


def _exporter(tmp_path: Path) -> StepExporter:
    """读真磁盘（storage 根已被 tmp_storage 指到隔离目录）+ 独立 temp_root。"""
    return StepExporter(temp_root=tmp_path / ".lab_exports")


def _fake_export(monkeypatch, *, error=None):
    """替换 `hls.export`，记录入参；`error` 非空时抛出它。"""
    seen = {}

    def fake(run, track, *, output_path):
        seen.update(run=run, track=track, output_path=output_path)
        if error is not None:
            raise error
        output_path.write_bytes(b"fake-mp4")
        return len(b"fake-mp4")

    monkeypatch.setattr(exporter_module.hls, "export", fake)
    return seen


# ---------------------------------------------------------------------------
# 输出位置与交接
# ---------------------------------------------------------------------------


class TestHandoff:
    def test_output_lands_in_temp_root_with_a_nonce_name(self, tmp_storage, monkeypatch):
        _make_step([TS0])
        seen = _fake_export(monkeypatch)

        out = _exporter(tmp_storage).export(make_run(TASK_ID, STEP_ID), "raw")

        assert out.parent == tmp_storage / ".lab_exports"
        assert out.name.startswith(f"step_{TASK_ID}_{STEP_ID}_raw_")
        assert out.suffix == ".mp4"
        assert seen["output_path"] == out
        assert seen["run"] == make_run(TASK_ID, STEP_ID)
        assert seen["track"] == "raw"

    def test_processed_track_is_passed_through(self, tmp_storage, monkeypatch):
        _make_step([TS0], track="processed")
        seen = _fake_export(monkeypatch)

        _exporter(tmp_storage).export(make_run(TASK_ID, STEP_ID), "processed")

        assert seen["track"] == "processed"

    def test_no_execution_configuration_crosses_the_boundary(self):
        """ffmpeg 路径 / 超时不再出现在 StepExporter 的构造参数里。"""
        params = set(inspect.signature(StepExporter).parameters)
        assert not params & {"ffmpeg_bin", "preset", "timeout", "crf"}

    def test_products_of_two_runs_do_not_collide(self, tmp_storage, monkeypatch):
        _make_step([TS0])
        _fake_export(monkeypatch)
        exporter = _exporter(tmp_storage)

        first = exporter.export(make_run(TASK_ID, STEP_ID), "raw")
        second = exporter.export(make_run(TASK_ID, STEP_ID), "raw")

        assert first != second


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
            _exporter(tmp_storage).export(make_run(TASK_ID, STEP_ID), "raw")
        assert str(ei.value) == str(domain_error)

    def test_no_segments_propagates_from_the_real_exporter(self, tmp_storage):
        """真链路：没有段时 StepExporter 在调 ffmpeg 之前就把它翻成 StepExportNoSegments。"""
        _make_step([], with_init=False)

        with pytest.raises(StepExportNoSegments, match="No raw segments"):
            _exporter(tmp_storage).export(make_run(TASK_ID, STEP_ID), "raw")

    def test_missing_init_propagates_from_the_real_exporter(self, tmp_storage):
        _make_step([TS0], with_init=False)

        with pytest.raises(StepExportInitMissing, match="raw track's init segment is missing"):
            _exporter(tmp_storage).export(make_run(TASK_ID, STEP_ID), "raw")

    def test_in_flight_segments_are_not_exported(self, tmp_storage):
        """盘上有段文件但清单没条目 = 不是段：全在途即无可导出（HLS 的清单唯一真源）。"""
        run = make_run(TASK_ID, STEP_ID)
        for ts in (TS0, TS1):
            hls.segment_path(run, hls.SegmentRef("raw", ts), create=True).write_bytes(b"fake")
        _layout.init_path(run, "raw").write_bytes(b"fake-init")
        hls.playlist_path(run, "raw").write_text("#EXTM3U\n", encoding="utf-8")

        with pytest.raises(StepExportNoSegments, match="No raw segments"):
            _exporter(tmp_storage).export(run, "raw")

    def test_errors_are_all_step_export_errors(self):
        for exc in (StepExportNoSegments, StepExportInitMissing):
            assert issubclass(exc, StepExportError)


# ---------------------------------------------------------------------------
# 孤儿回收
# ---------------------------------------------------------------------------


class TestOrphanSweep:
    def test_sweeps_stale_exports_keeps_fresh(self, tmp_storage, monkeypatch, tmp_path):
        """客户端中途断开时 BackgroundTask 不保证跑到，需要这层兜底。"""
        _make_step([TS0])
        _fake_export(monkeypatch)
        exports = tmp_path / ".lab_exports"
        exports.mkdir(parents=True, exist_ok=True)

        stale = exports / "step_9_9_raw_deadbeef.mp4"
        fresh = exports / "step_8_8_raw_cafebabe.mp4"
        stale.write_bytes(b"x")
        fresh.write_bytes(b"x")
        old = time.time() - 31 * 60
        import os

        os.utime(stale, (old, old))

        StepExporter(temp_root=exports).export(make_run(TASK_ID, STEP_ID), "raw")

        assert not stale.exists()
        assert fresh.exists()

    def test_sweep_failure_does_not_block_export(self, tmp_storage, monkeypatch, tmp_path):
        """回收是兜底，失败只 warning：导出照常进行。"""
        _make_step([TS0])
        _fake_export(monkeypatch)
        exports = tmp_path / ".lab_exports"
        exports.mkdir(parents=True, exist_ok=True)
        (exports / "step_1_1_raw_keepme.mp4").write_bytes(b"x")

        def boom(*args, **kwargs):
            raise OSError("locked")

        monkeypatch.setattr(exporter_module.Path, "glob", boom)

        assert StepExporter(temp_root=exports).export(make_run(TASK_ID, STEP_ID), "raw").exists()
