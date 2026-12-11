"""service 裁剪：业务限制、墙钟结果和错误码映射。"""
import ast
import inspect
from pathlib import Path
from typing import List

import pytest

from app.services.lab import service as clip_module
from app.services.lab.label_studio_client import LabelStudioTaskResult
from app.services.lab.types import ClipRange
from app.storage import hls
from factories import make_run, seed_hls_segments

TASK_ID = 1
STEP_ID = 1
TS0 = 1_700_000_000_000            # 首段墙钟起点（epoch ms）
_DEFAULT_EXTINF = 10.0


# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------


def _seed(items, with_init: bool = True) -> Path:
    return seed_hls_segments(TASK_ID, STEP_ID, items, with_init=with_init)


def _contiguous(n: int, extinf_s: float = _DEFAULT_EXTINF) -> List[tuple]:
    """n 个首尾相接的段（墙钟间隔 = EXTINF，即无空洞）。"""
    step_ms = int(extinf_s * 1000)
    return [(TS0 + i * step_ms, extinf_s) for i in range(n)]


def _build(start_media_ms: int, end_media_ms: int, output_path: Path):
    class Client:
        def import_clip(self, *args, **kwargs):
            return LabelStudioTaskResult(success=True, task_id=42, error=None, error_code=None)

    return clip_module._process_one(
        make_run(TASK_ID, STEP_ID), ClipRange(start_media_ms, end_media_ms),
        Client(), 7, output_path,
    )


def _fake_export(monkeypatch, *, error=None):
    """替换 `hls.export_clip`，记录入参；`error` 非空时抛出它。"""
    seen = {}

    def fake(run, track, media_range, *, output_path):
        seen.update(
            run=run, track=track, media_range=media_range, output_path=output_path,
        )
        if error is not None:
            raise error
        window = hls.build_timeline(hls.query_track(run, track)).select(
            media_range.start_ms, media_range.end_ms,
        )
        if not window:
            raise hls.ExportNoSegments("No raw segments overlap")
        output_path.write_bytes(b"fake-mp4")
        end = min(media_range.end_ms, window.duration_ms)
        return hls.ClipExportResult(
            output_path, len(b"fake-mp4"), len(window),
            window.wall_ms_at(media_range.start_ms), window.wall_ms_at(end),
            end - media_range.start_ms,
        )

    monkeypatch.setattr(clip_module.hls, "export_clip", fake)
    return seen


class TestLabHoldsNoMediaExecution:
    """媒体执行必须只有 HLS 一处。Lab 侧出现这些就是第二份实现的开始。

    结构断言（AST），补的是"迁移只改了一半、旧辅助函数还留在文件里"这种看不见的回归。
    """

    APP = Path(__file__).resolve().parents[1] / "app" / "services" / "lab"

    FORBIDDEN_IMPORTS = {"subprocess", "tempfile", "app.services.utils.vod_playlist",
                         "app.services.utils.media_timeline"}
    # 命名 / 定位 / 存在性检查 / 段枚举：要么进 HLS，要么由 HLS 的导出动作内部完成。
    FORBIDDEN_HLS_MEMBERS = {
        "segment_name", "init_name", "segment_path", "init_path",
        "query_has_segments", "query_has_init", "query_init", "list_segments",
        "render_vod", "VodEntry", "query_timeline", "query_track",
        "build_playlist", "query_segment", "MediaTimeline", "build_timeline",
    }

    def _violations(self, filename: str):
        path = self.APP / filename
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        bad = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                bad += [f"{filename}:{node.lineno} import {a.name}"
                        for a in node.names if a.name in self.FORBIDDEN_IMPORTS]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                bad += [f"{filename}:{node.lineno} from {module}"
                        for _ in [0] if module in self.FORBIDDEN_IMPORTS]
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == "hls" and node.attr in self.FORBIDDEN_HLS_MEMBERS:
                    bad.append(f"{filename}:{node.lineno} hls.{node.attr}")
        return bad

    def test_no_media_execution_left_in_lab(self):
        filename = "service.py"
        assert not self._violations(filename), (
            "Lab 又持有了媒体职责（命名 / 定位 / 存在性检查 / 临时清单 / FFmpeg 执行）：\n  "
            + "\n  ".join(self._violations(filename))
        )


# ---------------------------------------------------------------------------
# 裁剪结果与三档拒绝
# ---------------------------------------------------------------------------


class TestBuildClip:
    def test_returns_wall_clock_converted_by_the_backend(self, tmp_storage, monkeypatch):
        """入参是媒体刻度，产出带回绝对墙钟 —— 落库与 LS 元数据要的是后者。"""
        _seed(_contiguous(3))
        _fake_export(monkeypatch)
        out = tmp_storage / "clip_0.mp4"

        res = _build(12_000, 15_000, out)

        assert (res.start_ms, res.end_ms) == (TS0 + 12_000, TS0 + 15_000)
        assert res.duration_ms == 3_000
        assert res.n_source_segments == 1
        assert res.size_bytes == len(b"fake-mp4")
        assert res.success and out.is_file()

    def test_wall_clock_accounts_for_a_gap_before_the_window(self, tmp_storage, monkeypatch):
        """窗口之前有空洞时，同一个媒体刻度对应的墙钟要晚整整一个空洞。

        这是缺陷 #1 的后端一半：前端按「W0 + currentTime」上报会偏早 Σgap，改由后端换算
        之后，偏移由清单逐段算出，空洞不再被吞掉。
        """
        _seed([(TS0, 10.0), (TS0 + 30_000, 10.0)])       # 两段之间 20s 空洞
        _fake_export(monkeypatch)

        res = _build(12_000, 15_000, tmp_storage / "clip_0.mp4")

        # 媒体 12s 落在第二段内 2s 处 → 墙钟 = 第二段起点 + 2s（而不是 W0 + 12s）
        assert res.start_ms == TS0 + 30_000 + 2_000

    def test_rejects_a_window_spanning_a_gap(self, tmp_storage, monkeypatch):
        """跨断流由 HLS 拒绝，Lab 翻译成 range_gap。"""
        _seed([(TS0, 10.0), (TS0 + 30_000, 10.0)])
        _fake_export(monkeypatch, error=hls.ExportRangeGapError("gap of 20.00s"))

        res = _build(5_000, 15_000, tmp_storage / "clip_0.mp4")
        assert res.error_code == "range_gap" and res.error == "gap of 20.00s"

    def test_rejects_a_range_outside_the_media_axis(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        _fake_export(monkeypatch)

        res = _build(60_000, 70_000, tmp_storage / "clip_0.mp4")
        assert res.error_code == "range_out_of_bounds" and res.error == "No raw segments overlap"

    def test_rejects_inverted_range(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        calls = _fake_export(monkeypatch)
        res = _build(5_000, 5_000, tmp_storage)
        assert res.error_code == "ffmpeg_failed" and "Invalid range" in res.error
        assert calls == {}, "前置拒绝不该走到 HLS 导出"

    def test_rejects_over_long_clip(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        calls = _fake_export(monkeypatch)
        monkeypatch.setattr(clip_module, "_EXPORT_MAX_CLIP_MS", 1_000)
        res = _build(0, 5_000, tmp_storage)
        assert res.error_code == "ffmpeg_failed" and "exceeds max" in res.error
        assert calls == {}, "业务上限不该走到 HLS 导出"

    def test_duration_is_clamped_when_the_range_runs_past_the_end(
        self, tmp_storage, monkeypatch
    ):
        """区间尾越过轨尾时，`duration_ms` 要跟着收到 `end_ms − start_ms`。

        否则落库与 LS 元数据里的时长比真实 mp4 长——产物只到末段段尾为止，而 `duration_ms`
        还是请求的原值。UI 侧越不过 `<video>.duration`，直调 API 容易踩。
        """
        _seed(_contiguous(2))                       # 媒体轴共 20s
        _fake_export(monkeypatch)

        res = _build(15_000, 25_000, tmp_storage / "clip_0.mp4")

        assert res.end_ms - res.start_ms == 5_000   # 只剩 5s 可用
        assert res.duration_ms == 5_000                       # 不是请求的 10_000


# ---------------------------------------------------------------------------
# 交给 HLS 的入参
# ---------------------------------------------------------------------------


class TestHlsHandoff:
    def test_passes_media_range_without_window(self, tmp_storage, monkeypatch):
        """调用方只传媒体范围，元数据由 HLS 返回。"""
        _seed(_contiguous(3))
        seen = _fake_export(monkeypatch)
        out = tmp_storage / "clip_0.mp4"

        _build(12_000, 15_000, out)

        assert seen["run"] == make_run(TASK_ID, STEP_ID)
        assert seen["track"] == hls.Track.RAW
        assert "window" not in seen
        assert seen["media_range"] == hls.MediaRange(12_000, 15_000)
        assert seen["output_path"] == out

    def test_no_ffmpeg_configuration_crosses_the_boundary(self):
        """执行配置（ffmpeg 路径 / preset）不再出现在裁剪入口的参数里。"""
        params = set(inspect.signature(clip_module._process_one).parameters)
        assert not params & {"ffmpeg_bin", "preset", "crf", "timeout"}


# ---------------------------------------------------------------------------
# 领域异常 → 送标异常映射
# ---------------------------------------------------------------------------


class TestErrorMapping:
    @pytest.mark.parametrize(
        "domain_error, expected",
        [
            (hls.ExportNoSegments("none"), "range_out_of_bounds"),
            (hls.ExportRangeGapError("gap"), "range_gap"),
            (hls.ExportRangeError("bad range"), "ffmpeg_failed"),
            (hls.InitMissing("no init"), "ffmpeg_failed"),
            (hls.ExportSegmentMissing("no segment"), "ffmpeg_failed"),
            (hls.ExportExecutionError("ffmpeg failed"), "ffmpeg_failed"),
        ],
        ids=lambda v: getattr(v, "__name__", ""),
    )
    def test_domain_errors_become_clip_errors(self, tmp_storage, monkeypatch, domain_error, expected):
        _seed(_contiguous(2))
        _fake_export(monkeypatch, error=domain_error)

        res = _build(0, 5_000, tmp_storage / "clip_0.mp4")
        assert not res.success and res.error_code == expected
        assert res.error == str(domain_error)
