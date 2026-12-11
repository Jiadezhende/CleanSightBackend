"""clip_builder.build_clip: policy, result assembly and domain error translation."""
import ast
import inspect
from pathlib import Path
from typing import List

import pytest

from app.services.lab import clip_builder as clip_module
from app.services.lab.clip_builder import (
    RAW_TRACK,
    ClipBuildError,
    ClipRangeGapError,
    ClipRangeOutOfBoundsError,
    build_clip,
)
from app.services.lab.types import ClipRange
from app.storage import hls
from factories import make_run, seed_hls_segments

TASK_ID = 1
STEP_ID = 1
TS0 = 1_700_000_000_000            # 首段墙钟起点（epoch ms）
_DEFAULT_EXTINF = 10.0
_MAX_CLIP_MS = 300_000


# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------


def _seed(items, with_init: bool = True) -> Path:
    return seed_hls_segments(TASK_ID, STEP_ID, items, with_init=with_init)


def _contiguous(n: int, extinf_s: float = _DEFAULT_EXTINF) -> List[tuple]:
    """n 个首尾相接的段（墙钟间隔 = EXTINF，即无空洞）。"""
    step_ms = int(extinf_s * 1000)
    return [(TS0 + i * step_ms, extinf_s) for i in range(n)]


def _build(start_media_ms: int, end_media_ms: int, output_path: Path, *, max_duration_ms: int = _MAX_CLIP_MS):
    return build_clip(
        make_run(TASK_ID, STEP_ID),
        ClipRange(start_media_ms, end_media_ms),
        output_path,
        max_duration_ms=max_duration_ms,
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
        window = hls.build_timeline(hls.query_track(run, track))._select(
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


# ---------------------------------------------------------------------------
# 结构：service 调 `build_clip` 时传的每个 kwarg 都必须还在签名里
# ---------------------------------------------------------------------------


class TestServiceCallStaysInSync:
    """补的是一个真窟窿：参数随判据换输入而退役，而构造方漏改仍在传——只有线上真请求
    才会撞上 `TypeError`，整个送标端点 500（历史事故见 `gap_tolerance_ms`）。

    构造点从类换成模块函数后，断言对象随之改成 `build_clip`。读 AST 不需要起服务、不需要
    LS/DB 替身；若 service 改成别的调用方式，本条会先红而不是静默失效。行为测试见
    test_lab_service.py。
    """

    APP = Path(__file__).resolve().parents[1] / "app" / "services" / "lab"

    def test_every_kwarg_exists_in_the_signature(self):
        source = (self.APP / "service.py").read_text(encoding="utf-8")
        calls = [
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "build_clip"
        ]
        assert calls, "service.py 里没有 build_clip 调用：本用例的前提没了，请复核（是真不调了，还是改名了）"

        accepted = set(inspect.signature(build_clip).parameters)
        for call in calls:
            passed = {kw.arg for kw in call.keywords if kw.arg is not None}
            assert passed <= accepted, (
                f"service.py:{call.lineno} 给 build_clip 传了签名里没有的参数："
                f"{sorted(passed - accepted)}"
            )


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

    @pytest.mark.parametrize("filename", ["clip_builder.py", "step_exporter.py"])
    def test_no_media_execution_left_in_lab(self, filename):
        assert not self._violations(filename), (
            "Lab 又持有了媒体职责（命名 / 定位 / 存在性检查 / 临时清单 / FFmpeg 执行）：\n  "
            + "\n  ".join(self._violations(filename))
        )


# ---------------------------------------------------------------------------
# build_clip：装配与三档拒绝
# ---------------------------------------------------------------------------


class TestBuildClip:
    def test_returns_wall_clock_converted_by_the_backend(self, tmp_storage, monkeypatch):
        """入参是媒体刻度，产出带回绝对墙钟 —— 落库与 LS 元数据要的是后者。"""
        _seed(_contiguous(3))
        _fake_export(monkeypatch)
        out = tmp_storage / "clip_0.mp4"

        res = _build(12_000, 15_000, out)

        assert (res.start_wall_ms, res.end_wall_ms) == (TS0 + 12_000, TS0 + 15_000)
        assert res.duration_ms == 3_000
        assert res.n_source_segments == 1
        assert res.size_bytes == len(b"fake-mp4")
        assert res.output_path == out

    def test_wall_clock_accounts_for_a_gap_before_the_window(self, tmp_storage, monkeypatch):
        """窗口之前有空洞时，同一个媒体刻度对应的墙钟要晚整整一个空洞。

        这是缺陷 #1 的后端一半：前端按「W0 + currentTime」上报会偏早 Σgap，改由后端换算
        之后，偏移由清单逐段算出，空洞不再被吞掉。
        """
        _seed([(TS0, 10.0), (TS0 + 30_000, 10.0)])       # 两段之间 20s 空洞
        _fake_export(monkeypatch)

        res = _build(12_000, 15_000, tmp_storage / "clip_0.mp4")

        # 媒体 12s 落在第二段内 2s 处 → 墙钟 = 第二段起点 + 2s（而不是 W0 + 12s）
        assert res.start_wall_ms == TS0 + 30_000 + 2_000

    def test_rejects_a_window_spanning_a_gap(self, tmp_storage, monkeypatch):
        """跨断流由 HLS 拒绝，Lab 翻译成 range_gap。"""
        _seed([(TS0, 10.0), (TS0 + 30_000, 10.0)])
        _fake_export(monkeypatch, error=hls.ExportRangeGapError("gap of 20.00s"))

        with pytest.raises(ClipRangeGapError, match=r"gap of 20\.00s"):
            _build(5_000, 15_000, tmp_storage / "clip_0.mp4")

    def test_rejects_a_range_outside_the_media_axis(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        _fake_export(monkeypatch)

        with pytest.raises(ClipRangeOutOfBoundsError, match="No raw segments overlap"):
            _build(60_000, 70_000, tmp_storage / "clip_0.mp4")

    def test_rejects_inverted_range(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        calls = _fake_export(monkeypatch)
        with pytest.raises(ClipBuildError, match="Invalid range"):
            _build(5_000, 5_000, tmp_storage)
        assert calls == {}, "前置拒绝不该走到 HLS 导出"

    def test_rejects_over_long_clip(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        calls = _fake_export(monkeypatch)
        with pytest.raises(ClipBuildError, match="exceeds max"):
            _build(0, 5_000, tmp_storage, max_duration_ms=1_000)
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

        assert res.end_wall_ms - res.start_wall_ms == 5_000   # 只剩 5s 可用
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
        assert seen["track"] == RAW_TRACK
        assert "window" not in seen
        assert seen["media_range"] == hls.MediaRange(12_000, 15_000)
        assert seen["output_path"] == out

    def test_no_ffmpeg_configuration_crosses_the_boundary(self):
        """执行配置（ffmpeg 路径 / preset）不再出现在裁剪入口的参数里。"""
        params = set(inspect.signature(build_clip).parameters)
        assert not params & {"ffmpeg_bin", "preset", "crf", "timeout"}


# ---------------------------------------------------------------------------
# 领域异常 → 送标异常映射
# ---------------------------------------------------------------------------


class TestErrorMapping:
    @pytest.mark.parametrize(
        "domain_error, expected",
        [
            (hls.ExportNoSegments("none"), ClipRangeOutOfBoundsError),
            (hls.ExportRangeGapError("gap"), ClipRangeGapError),
            (hls.ExportRangeError("bad range"), ClipBuildError),
            (hls.InitMissing("no init"), ClipBuildError),
            (hls.ExportSegmentMissing("no segment"), ClipBuildError),
            (hls.ExportExecutionError("ffmpeg failed"), ClipBuildError),
        ],
        ids=lambda v: getattr(v, "__name__", ""),
    )
    def test_domain_errors_become_clip_errors(self, tmp_storage, monkeypatch, domain_error, expected):
        _seed(_contiguous(2))
        _fake_export(monkeypatch, error=domain_error)

        with pytest.raises(expected) as ei:
            _build(0, 5_000, tmp_storage / "clip_0.mp4")
        assert str(ei.value) == str(domain_error)

    def test_domain_errors_stay_inside_clip_build_error(self):
        """上层（service）只 catch ClipBuildError 的三个子类，映射目标必须在族内。"""
        for exc in (ClipRangeOutOfBoundsError, ClipRangeGapError, ClipBuildError):
            assert issubclass(exc, ClipBuildError)
