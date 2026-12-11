"""送标服务 `app.services.lab.service` 单元测试。

裁剪与上传用替身（fake hls.export_clip / fake LabelStudioClient，monkeypatch 到 service 模块上），
不跑 ffmpeg、不连 LS。裁剪行为见 test_lab_clip_builder.py，整轨导出见
test_lab_step_exporter.py；本文件覆盖编排（校验 → 裁剪 → 上传 → 使用权）与导出任务的归属。
"""


from typing import List

import pytest

from app.storage.hls import Track
from app.services.lab import runtime_config
from app.services.lab import service as lab_service
from app.services.lab.service import (
    StepExportError,
    StepExportNoSegments,
)
from app.services.lab.label_studio_client import LabelStudioTaskResult
from app.services.lab.types import ClipRange
from app.settings import settings
from app.storage import exports, hls
from app.types.exceptions import ValidationError
from factories import make_run


# ---------------------------------------------------------------------------
# 替身
# ---------------------------------------------------------------------------


class FakeBuild:
    """替身：记录 `hls.export_clip` 入参；`fail_by_start[start] = 异常实例`，其余成功。"""

    calls: List[dict] = []
    fail_by_start: dict = {}

    def __call__(self, run, track, media_range, *, output_path):
        clip = ClipRange(media_range.start_ms, media_range.end_ms)
        self.calls.append({
            "run": run, "clip": clip, "output_path": output_path,
            "track": track,
        })
        err = self.fail_by_start.get(clip.start_media_ms)
        if err is not None:
            raise err
        output_path.write_bytes(b"mp4")
        return hls.ClipExportResult(
            output_path=output_path, size_bytes=3, n_source_segments=1,
            start_wall_ms=1_000_000 + clip.start_media_ms,
            end_wall_ms=1_000_000 + clip.end_media_ms,
            duration_ms=clip.end_media_ms - clip.start_media_ms,
        )


class FakeLS:
    """`results_by_name[文件名] = LabelStudioTaskResult`，缺省成功（task_id=42）。"""

    instances: List["FakeLS"] = []
    results_by_name: dict = {}

    def __init__(self, base_url, token, timeout=60):
        self.args = (base_url, token, timeout)
        self.uploads: list = []
        FakeLS.instances.append(self)

    def import_clip(self, project_id, mp4_path, *, upload_name=None):
        self.uploads.append((project_id, mp4_path))
        return self.results_by_name.get(
            mp4_path.name,
            LabelStudioTaskResult(success=True, task_id=42, error=None, error_code=None),
        )


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    FakeBuild.calls, FakeBuild.fail_by_start = [], {}
    FakeLS.instances, FakeLS.results_by_name = [], {}
    monkeypatch.setattr(hls, "export_clip", FakeBuild())
    monkeypatch.setattr(lab_service, "LabelStudioClient", FakeLS)
    monkeypatch.setattr(settings, "export_temp_dir", str(tmp_path / "exports"))
    return tmp_path


def _submit(clips, keep=True):
    run = make_run(1, 1)
    return lab_service.submit_clips(
        run, clips, project_id=7, ls_url="http://ls", ls_token="tok",
        keep_artifacts_on_failure=keep,
    )


# ---------------------------------------------------------------------------
# require_label_studio / resolve_project_id
# ---------------------------------------------------------------------------


class TestRequireLabelStudio:
    @pytest.mark.parametrize("url,token", [("", "tok"), ("http://ls", ""), ("", "")])
    def test_missing_url_or_token_raises(self, monkeypatch, url, token):
        monkeypatch.setattr(runtime_config, "get_url", lambda: url)
        monkeypatch.setattr(runtime_config, "get_token", lambda: token)
        with pytest.raises(lab_service.LabelStudioNotConfiguredError):
            lab_service.require_label_studio()

    def test_configured_returns_pair(self, monkeypatch):
        monkeypatch.setattr(runtime_config, "get_url", lambda: "http://ls")
        monkeypatch.setattr(runtime_config, "get_token", lambda: "tok")
        assert lab_service.require_label_studio() == ("http://ls", "tok")


class TestResolveProjectId:
    @pytest.mark.parametrize(
        "requested,default,expected",
        [(5, 9, 5), (None, 9, 9), (0, 9, 9)],   # 0 视同未传
    )
    def test_requested_wins_else_default(self, monkeypatch, requested, default, expected):
        monkeypatch.setattr(runtime_config, "get_default_project_id", lambda: default)
        assert lab_service.resolve_project_id(requested) == expected

    @pytest.mark.parametrize("requested,default", [(None, 0), (0, 0), (-3, 0), (None, -1)])
    def test_none_available_raises(self, monkeypatch, requested, default):
        monkeypatch.setattr(runtime_config, "get_default_project_id", lambda: default)
        with pytest.raises(ValidationError) as ei:
            lab_service.resolve_project_id(requested)
        assert ei.value.field == "project_id"
        assert str(ei.value.message) == (
            "project_id is required: pass it in the request body or set "
            "CLEANSIGHT_LABEL_STUDIO_DEFAULT_PROJECT_ID"
        )


# ---------------------------------------------------------------------------
# validate_clips
# ---------------------------------------------------------------------------


class TestValidateClips:
    @pytest.fixture(autouse=True)
    def _limits(self, monkeypatch):
        monkeypatch.setattr(lab_service, "_EXPORT_MAX_CLIPS_PER_SUBMIT", 3)
        monkeypatch.setattr(lab_service, "_EXPORT_MAX_CLIP_MS", 10_000)
        monkeypatch.setattr(lab_service, "_EXPORT_MAX_TOTAL_MS", 15_000)

    def _msg(self, clips) -> str:
        with pytest.raises(ValidationError) as ei:
            lab_service.validate_clips(clips)
        assert ei.value.field == "clips"
        return ei.value.message

    def test_empty_passes_through(self):
        assert lab_service.validate_clips([]) == []

    def test_sorted_by_start(self):
        out = lab_service.validate_clips([ClipRange(5_000, 6_000), ClipRange(0, 1_000)])
        assert out == [ClipRange(0, 1_000), ClipRange(5_000, 6_000)]

    def test_too_many(self):
        clips = [ClipRange(i * 10, i * 10 + 5) for i in range(4)]
        assert self._msg(clips) == "Too many clips: 4 > max 3"

    def test_end_not_after_start(self):
        assert self._msg([ClipRange(100, 100)]) == (
            "clip[0] end_media_ms (100) <= start_media_ms (100)"
        )

    def test_single_clip_too_long(self):
        assert self._msg([ClipRange(0, 10_001)]) == (
            "clip[0] duration 10001 ms exceeds max 10000 ms"
        )

    def test_overlap_reports_sorted_index(self):
        # 请求顺序里重叠的那段在下标 0，排序后才是 clip[1]
        msg = self._msg([ClipRange(500, 1_500), ClipRange(0, 1_000)])
        assert msg == "clip[1] overlaps with previous (start_media_ms=500 < prev.end_media_ms=1000)"

    def test_touching_is_not_overlap(self):
        assert len(lab_service.validate_clips([ClipRange(0, 1_000), ClipRange(1_000, 2_000)])) == 2

    def test_bad_range_index_is_sorted_index(self):
        msg = self._msg([ClipRange(9_000, 9_500), ClipRange(3_000, 2_000)])
        assert msg == "clip[0] end_media_ms (2000) <= start_media_ms (3000)"

    def test_total_too_long(self):
        clips = [ClipRange(0, 8_000), ClipRange(10_000, 18_000)]
        assert self._msg(clips) == "Total duration 16000 ms exceeds max 15000 ms"

    def test_limits_are_the_ones_validated_against(self):
        assert lab_service.submit_limits() == {"max_clips": 3, "max_clip_ms": 10_000, "max_total_ms": 15_000}


# ---------------------------------------------------------------------------
# submit_clips
# ---------------------------------------------------------------------------


class TestSubmitClips:
    def test_passes_policy_and_client_config(self, fakes, monkeypatch):
        monkeypatch.setattr(lab_service, "_EXPORT_MAX_CLIP_MS", 123_000)
        _submit([ClipRange(0, 1_000)])

        # service 执行单段上限；HLS 只收到 raw 轨与媒体范围。
        assert FakeBuild.calls[0]["track"] == Track.RAW
        rejected = _submit([ClipRange(0, 124_000)])
        assert rejected.clips[0].error_code == "ffmpeg_failed"
        assert len(FakeBuild.calls) == 1
        assert FakeLS.instances[0].args == ("http://ls", "tok", 60)

    def test_all_success_leaves_files_for_ttl(self, fakes):
        out = _submit([ClipRange(0, 1_000), ClipRange(2_000, 3_000)])
        calls = FakeBuild.calls

        assert out.job_dir is None
        assert all(c["output_path"].is_file() for c in calls)
        assert [c.success for c in out.clips] == [True, True]
        first = out.clips[0]
        assert (first.start_media_ms, first.end_media_ms) == (0, 1_000)
        assert (first.start_ms, first.end_ms) == (1_000_000, 1_001_000)
        assert first.label_studio_task_id == 42
        assert (first.duration_ms, first.size_bytes, first.n_source_segments) == (1_000, 3, 1)
        assert first.error_code is None and first.error is None
        assert [p for p, _ in FakeLS.instances[0].uploads] == [7, 7]
        assert [c["run"] for c in calls] == [make_run(1, 1)] * 2

    @pytest.mark.parametrize(
        "exc,code",
        [
            (hls.ExportNoSegments("oob"), "range_out_of_bounds"),
            (hls.ExportRangeGapError("gap"), "range_gap"),
            (hls.ExportExecutionError("boom"), "ffmpeg_failed"),
        ],
    )
    def test_build_failure_codes(self, fakes, exc, code):
        FakeBuild.fail_by_start = {0: exc}
        out = _submit([ClipRange(0, 1_000), ClipRange(2_000, 3_000)])

        failed, ok = out.clips
        assert (failed.success, failed.error_code, failed.error) == (False, code, str(exc))
        assert failed.start_ms is None and failed.duration_ms is None
        assert (failed.start_media_ms, failed.end_media_ms) == (0, 1_000)
        assert ok.success
        # 剪片失败的段不上传
        assert [p.name for _, p in FakeLS.instances[0].uploads] == ["clip_1.mp4"]

    def test_ls_failure_passes_client_code_and_keeps_wall_clock(self, fakes):
        FakeLS.results_by_name = {
            "clip_0.mp4": LabelStudioTaskResult(
                success=False, task_id=None, error="HTTP 401", error_code="ls_auth"
            ),
        }
        (c,) = _submit([ClipRange(0, 1_000)]).clips
        assert (c.success, c.error_code, c.error) == (False, "ls_auth", "HTTP 401")
        assert (c.start_ms, c.end_ms, c.duration_ms) == (1_000_000, 1_001_000, 1_000)
        assert c.label_studio_task_id is None

    def test_ls_failure_without_code_defaults_to_bad_response(self, fakes):
        FakeLS.results_by_name = {
            "clip_0.mp4": LabelStudioTaskResult(
                success=False, task_id=None, error="weird", error_code=None
            ),
        }
        (c,) = _submit([ClipRange(0, 1_000)]).clips
        assert c.error_code == "ls_bad_response"

    def test_failure_with_keep_retains_job_dir(self, fakes):
        FakeBuild.fail_by_start = {0: hls.ExportExecutionError("x")}
        out = _submit([ClipRange(0, 1_000)], keep=True)
        job_dir = FakeBuild.calls[0]["output_path"].parent
        assert out.job_dir == job_dir
        assert out.job_dir.is_dir()

    def test_failure_without_keep_hides_path_but_leaves_files(self, fakes):
        FakeBuild.fail_by_start = {0: hls.ExportExecutionError("x")}
        out = _submit([ClipRange(0, 1_000)], keep=False)
        assert out.job_dir is None
        assert FakeBuild.calls[0]["output_path"].parent.is_dir()

    def test_clips_processed_in_given_order(self, fakes):
        # submit 不排序也不校验：顺序就是 validate_clips 给的顺序
        _submit([ClipRange(5_000, 6_000), ClipRange(0, 1_000)])
        assert [c["clip"].start_media_ms for c in FakeBuild.calls] == [5_000, 0]


# ---------------------------------------------------------------------------
# export_step / ping_label_studio
# ---------------------------------------------------------------------------


class TestExportStep:
    def _patch_export(self, monkeypatch, *, error=None):
        """替换 `hls.export_track`：翻译层自身的行为见 test_lab_step_exporter.py。"""
        seen = {}

        def fake(run, track, *, output_path):
            seen.update(run=run, track=track, output_path=output_path)
            output_path.write_bytes(b"partial" if error is not None else b"mp4")
            if error is not None:
                raise error
            return hls.ExportResult(output_path=output_path, size_bytes=3, n_source_segments=1)

        monkeypatch.setattr(hls, "export_track", fake)
        return seen

    def test_allocates_under_settings_temp_dir_and_returns_lease(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "export_temp_dir", str(tmp_path / "exp"))
        seen = self._patch_export(monkeypatch)
        run = make_run(1, 1)

        download = lab_service.export_step(run, Track.PROCESSED)
        try:
            assert seen == {"run": run, "track": Track.PROCESSED.value, "output_path": download.output_path}
            assert download.output_path.parent.parent == tmp_path / "exp"
            assert not download.job.closed
        finally:
            download.job.close()

    def test_empty_temp_dir_setting_means_default_root(self, tmp_storage, monkeypatch):
        monkeypatch.setattr(settings, "export_temp_dir", "")
        self._patch_export(monkeypatch)

        download = lab_service.export_step(make_run(1, 1), Track.RAW)
        try:
            assert download.output_path.parent.parent == settings.storage_base_dir / ".exports"
        finally:
            download.job.close()

    def test_failure_releases_lease_without_removing_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "export_temp_dir", str(tmp_path / "exp"))
        seen = self._patch_export(monkeypatch, error=hls.ExportExecutionError("failed"))

        with pytest.raises(StepExportError):
            lab_service.export_step(make_run(1, 1), Track.RAW)
        assert seen["output_path"].read_bytes() == b"partial"
        with (seen["output_path"].parent / ".lease").open("r+b") as stream:
            assert exports.try_lock(stream)

    def test_two_exports_do_not_collide(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "export_temp_dir", str(tmp_path / "exp"))
        self._patch_export(monkeypatch)

        first = lab_service.export_step(make_run(1, 1), Track.RAW)
        second = lab_service.export_step(make_run(1, 1), Track.RAW)
        try:
            assert first.output_path != second.output_path
        finally:
            first.job.close()
            second.job.close()

    def test_no_segments_propagates_and_releases_lease(self, tmp_path, monkeypatch):
        # 真 export_track 链路：无段时在调 ffmpeg 之前就抛，任务锁也要释放
        monkeypatch.setattr(settings, "export_temp_dir", str(tmp_path / "exp"))
        with pytest.raises(StepExportNoSegments):
            lab_service.export_step(make_run(1, 1), Track.RAW)
        (job_dir,) = (tmp_path / "exp").iterdir()
        with (job_dir / ".lease").open("r+b") as stream:
            assert exports.try_lock(stream)


class TestPingLabelStudio:
    def test_delegates_to_client_with_10s_timeout(self, monkeypatch):
        seen = {}

        class FakeClient:
            def __init__(self, base_url, token, timeout=60):
                seen["args"] = (base_url, token, timeout)

            def ping(self):
                return False, "HTTP 401: Unauthorized"

        monkeypatch.setattr(lab_service, "LabelStudioClient", FakeClient)
        assert lab_service.ping_label_studio("http://ls", "tok") == (
            False, "HTTP 401: Unauthorized",
        )
        assert seen["args"] == ("http://ls", "tok", 10)

    def test_exception_folded_into_error(self):
        # 真客户端：空 url 在构造时抛 ValueError
        assert lab_service.ping_label_studio("", "tok") == (
            False, "ValueError: LabelStudioClient: base_url is required",
        )


def test_duplicate_ranges_get_separate_files_and_upload_names(fakes):
    result = _submit([ClipRange(0, 1000), ClipRange(0, 1000)])
    assert all(c.success for c in result.clips)
    paths = [p for _, p in FakeLS.instances[0].uploads]
    assert paths[0] != paths[1]
    assert all(p.exists() for p in paths)


def test_upload_is_protected_and_exception_releases_lease(fakes, monkeypatch):
    from app.daemons.cleanup.worker import CleanupWorker
    from app.storage import exports
    import os
    import time
    seen = []
    def fail(self, project_id, path, **kwargs):
        seen.append(path)
        old = time.time() - 3600
        os.utime(path.parent / ".lease", (old, old))
        scan = CleanupWorker(fakes, 7, export_root=path.parent.parent)
        assert scan._scan_exports() == 0
        assert kwargs["upload_name"] == "clip_0_1000000_1001000.mp4"
        raise RuntimeError("unexpected upload failure")
    monkeypatch.setattr(FakeLS, "import_clip", fail)
    with pytest.raises(RuntimeError, match="unexpected"):
        _submit([ClipRange(0, 1000)])
    with (seen[0].parent / ".lease").open("r+b") as stream:
        assert exports.try_lock(stream)
    assert seen[0].exists()
