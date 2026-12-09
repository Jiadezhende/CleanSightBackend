"""导出契约：同目录清单、一次选段、媒体命令、失败残留与拒绝覆盖。"""
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.settings import settings
from app.storage import hls
from app.storage.hls import _export as hls_export, _layout
from factories import make_run, seed_hls_segments

TASK_ID = 1
STEP_ID = 1
TS0 = 1_700_000_000_000
_DEFAULT_EXTINF = 10.0


# ---------------------------------------------------------------------------
# 造数 / 替身
# ---------------------------------------------------------------------------


def _run():
    return make_run(TASK_ID, STEP_ID)


def _seed(items, *, track: str = "raw", with_init: bool = True):
    """在 `{task}/{step}/{run}/hls/` 下铺段 + init + LIVE 清单，返回域目录。"""
    return seed_hls_segments(TASK_ID, STEP_ID, items, track=track, with_init=with_init)


def _contiguous(n: int, extinf_s: float = _DEFAULT_EXTINF):
    """n 个首尾相接的段（墙钟间隔 = EXTINF，即无空洞）。"""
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
            cap["manifests"].append(manifest)
            if manifest.exists():                       # 成功与失败都保留清单
                cap["manifest_text"] = manifest.read_text(encoding="utf-8")
        if raises is not None:
            raise raises
        out = Path(cmd[-1])
        if touch and returncode == 0:
            out.write_bytes(b"fake-mp4")
        res = MagicMock()
        res.returncode = returncode
        res.stderr = "" if returncode == 0 else "fake ffmpeg error"
        return res

    monkeypatch.setattr(hls_export, "_ffmpeg_bin", lambda: "/fake/ffmpeg")
    monkeypatch.setattr(hls_export.subprocess, "run", fake_run)
    return cap


def _out(tmp_path: Path, name: str = "out.mp4") -> Path:
    return tmp_path / name


def _export(track: str, output_path: Path) -> int:
    return hls.export_track(_run(), track, output_path=output_path).size_bytes


def _export_range(start_media_ms, end_media_ms, output_path, track="raw") -> int:
    return hls.export_clip(
        _run(),
        track,
        start_media_ms=start_media_ms,
        end_media_ms=end_media_ms,
        output_path=output_path,
    ).size_bytes


# ---------------------------------------------------------------------------
# 整轨导出
# ---------------------------------------------------------------------------


class TestExportWholeTrack:
    def test_returns_product_size(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2))
        _capture(monkeypatch)

        assert _export("raw", _out(tmp_storage)) == len(b"fake-mp4")

    def test_remuxes_never_reencodes(self, tmp_storage, monkeypatch):
        """段落盘时已是 H.264/yuv420p，整轨导出只换容器；重编码即画质白掉一次。"""
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export("raw", _out(tmp_storage))

        cmd = cap["cmd"]
        assert cmd[0] == "/fake/ffmpeg"
        assert cmd[cmd.index("-c") + 1] == "copy"
        assert "libx264" not in cmd and "-crf" not in cmd and "-ss" not in cmd
        assert "+faststart" in cmd
        # fMP4 fragment 无 moov：必须走 HLS demuxer，不能回到 -f concat
        assert "concat" not in cmd
        assert cmd[cmd.index("-allowed_extensions") + 1] == "ALL"
        assert cmd[cmd.index("-i") + 1].endswith(".m3u8")
        assert Path(cmd[-1]) == _out(tmp_storage)

    def test_manifest_lives_outside_the_media_dir(self, tmp_storage, monkeypatch):
        """清单与 MP4 同目录，留给统一 TTL；素材目录里不多一个文件。

        素材目录只读、同一素材并发导出都建立在"清单不写素材目录"之上。
        """
        hls_dir = _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export("raw", _out(tmp_storage))

        manifest = cap["manifest_path"]
        assert not manifest.is_relative_to(hls_dir)
        assert manifest == _out(tmp_storage).with_suffix(".m3u8")
        assert manifest.exists()                    # 清单留在任务目录
        assert sorted(p.name for p in hls_dir.glob("*.m3u8")) == ["raw_playlist.m3u8"]

    def test_manifest_uses_absolute_posix_paths(self, tmp_storage, monkeypatch):
        """条目必须能指回素材：绝对路径 + 正斜杠（Windows 反斜杠 ffmpeg 解析不到）。"""
        hls_dir = _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export("raw", _out(tmp_storage))

        text = cap["manifest_text"]
        assert f'#EXT-X-MAP:URI="{_layout.init_path(_run(), "raw").absolute().as_posix()}"' in text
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
        """EXTINF 是时长唯一真值；用相邻段 ts 差重推会与 fragment 媒体时长对不上。"""
        _seed([(TS0, 9.8), (TS0 + 10_000, 7.5)])
        cap = _capture(monkeypatch)

        _export("raw", _out(tmp_storage))

        text = cap["manifest_text"]
        assert "#EXTINF:9.800," in text and "#EXTINF:7.500," in text
        assert "#EXTINF:10.000," not in text

    def test_processed_track_selects_processed_segments(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2), track="raw")
        _seed(_contiguous(2), track="processed")
        cap = _capture(monkeypatch)

        _export("processed", _out(tmp_storage))

        text = cap["manifest_text"]
        assert "processed_segment_" in text and "raw_segment_" not in text

    def test_each_output_has_its_own_manifest(self, tmp_storage, monkeypatch):
        """同一素材的并发操作互不干扰：两次导出不会撞同一个临时清单。"""
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export("raw", _out(tmp_storage, "a.mp4"))
        _export("raw", _out(tmp_storage, "b.mp4"))

        first, second = cap["manifests"]
        assert first != second
        assert first.exists() and second.exists()

    def test_source_material_is_left_untouched(self, tmp_storage, monkeypatch):
        hls_dir = _seed(_contiguous(2))
        before = {p.name: p.read_bytes() for p in hls_dir.iterdir() if p.is_file()}
        _capture(monkeypatch)

        _export("raw", _out(tmp_storage))

        after = {p.name: p.read_bytes() for p in hls_dir.iterdir() if p.is_file()}
        assert after == before

    def test_rejects_missing_track(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)

        with pytest.raises(ValueError):
            _export("bogus", _out(tmp_storage))
        assert cap["calls"] == 0

    def test_paths_with_spaces_and_cjk(self, tmp_path, monkeypatch):
        """素材目录名带空格与中文时，清单里的绝对路径仍能被解析（下游 ffmpeg 只认字节）。"""
        root = tmp_path / "素材 目录"
        root.mkdir()
        monkeypatch.setattr(settings, "storage_dir", str(root))
        _seed(_contiguous(2))
        cap = _capture(monkeypatch)

        _export("raw", tmp_path / "out.mp4")

        assert "素材 目录" in cap["manifest_text"]
        assert "\\" not in cap["manifest_text"]

    def test_ffmpeg_is_decoded_leniently(self, tmp_storage, monkeypatch):
        """ffmpeg 的 stderr 可能带任意字节：按 locale 解码会在错误处理路径上再抛
        UnicodeDecodeError，把一次可翻译的失败变成未预期异常。"""
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)

        _export("raw", _out(tmp_storage))

        assert cap["kwargs"]["encoding"] == "utf-8"
        assert cap["kwargs"]["errors"] == "replace"


# ---------------------------------------------------------------------------
# 区间导出
# ---------------------------------------------------------------------------


class TestExportInRange:
    def test_crops_by_media_milliseconds(self, tmp_storage, monkeypatch):
        """偏移 = 目标刻度 − 窗口首段媒体起点；-ss/-to 必须是输出侧 seek。"""
        _seed(_contiguous(3))
        cap = _capture(monkeypatch)

        _export_range(12_345, 15_678, _out(tmp_storage))

        cmd = cap["cmd"]
        assert cmd[cmd.index("-ss") + 1] == "2.345"          # 12.345 − 10.000
        assert cmd[cmd.index("-to") + 1] == "5.678"          # + 3.333 时长
        assert cmd.index("-ss") > cmd.index("-i")            # 输出侧 seek，挪前面会产出空壳

    def test_reencodes_with_the_default_profile(self, tmp_storage, monkeypatch):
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
        """轨尾截断是允许的行为：`-to` 用请求区间，素材到哪算哪，不补黑、不报错。"""
        _seed(_contiguous(2))                                 # 媒体轴共 20s
        cap = _capture(monkeypatch)

        assert _export_range(15_000, 25_000, _out(tmp_storage)) > 0

        cmd = cap["cmd"]
        assert cmd[cmd.index("-ss") + 1] == "5.000"
        assert cmd[cmd.index("-to") + 1] == "10.000"          # 轨尾截断后的结束位置

    def test_processed_track_works(self, tmp_storage, monkeypatch):
        _seed(_contiguous(2), track="processed")
        cap = _capture(monkeypatch)

        assert _export_range(0, 5_000,
            _out(tmp_storage), track="processed",
        ) > 0
        assert "processed_segment_" in cap["manifest_text"]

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
        """跨真实断流的成片会声称一段并不存在的连续录像；文案要带空洞时长与两个段名。"""
        _seed([(TS0, 10.0), (TS0 + 30_000, 10.0)])            # 两段之间 20s 空洞
        cap = _capture(monkeypatch)

        with pytest.raises(hls.ExportRangeGapError, match=r"gap of 20\.00s"):
            _export_range(5_000, 15_000, _out(tmp_storage))
        assert cap["calls"] == 0

    def test_gap_check_precedes_init_check(self, tmp_storage, monkeypatch):
        """错误优先级是契约：区间 → 无段 → 窗口 → 断流 → init → 缺段。"""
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


class TestSourceChecks:
    def test_no_segments_export(self, tmp_storage, monkeypatch):
        _seed([])
        cap = _capture(monkeypatch)

        with pytest.raises(hls.ExportNoSegments, match="No raw segments"):
            _export("raw", _out(tmp_storage))
        assert cap["calls"] == 0

    def test_in_flight_segments_are_not_exported(self, tmp_storage, monkeypatch):
        """盘上有文件但清单没条目 = 不是段；全在途即无可导出。"""
        run = _run()
        for ts in (TS0, TS0 + 10_000):
            hls.segment_path(run, hls.SegmentRef("raw", ts), create=True).write_bytes(b"fake")
        cap = _capture(monkeypatch)

        with pytest.raises(hls.ExportNoSegments):
            _export("raw", _out(tmp_storage))
        assert cap["calls"] == 0

    def test_missing_init_fails_before_ffmpeg(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1), with_init=False)
        cap = _capture(monkeypatch)

        with pytest.raises(hls.InitMissing, match="raw track's init segment is missing"):
            _export("raw", _out(tmp_storage))
        assert cap["calls"] == 0

    def test_missing_segment_file_fails_before_ffmpeg(self, tmp_storage, monkeypatch):
        run = _run()
        _seed(_contiguous(2))
        hls.segment_path(run, hls.SegmentRef("raw", TS0 + 10_000)).unlink()
        cap = _capture(monkeypatch)

        with pytest.raises(hls.ExportSegmentMissing, match="raw_segment_1700000010000.mp4"):
            _export("raw", _out(tmp_storage))
        assert cap["calls"] == 0

    def test_missing_segment_in_range_also_fails(self, tmp_storage, monkeypatch):
        run = _run()
        _seed(_contiguous(2))
        hls.segment_path(run, hls.SegmentRef("raw", TS0)).unlink()
        cap = _capture(monkeypatch)

        with pytest.raises(hls.ExportSegmentMissing):
            _export_range(0, 5_000, _out(tmp_storage))
        assert cap["calls"] == 0


# ---------------------------------------------------------------------------
# 所有权与失败收尾
# ---------------------------------------------------------------------------


class TestOwnership:
    def test_refuses_to_overwrite_an_existing_target(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)
        target = _out(tmp_storage)
        target.write_bytes(b"pre-existing")

        with pytest.raises(hls.ExportExecutionError, match="already exists"):
            _export("raw", target)

        assert cap["calls"] == 0
        # 调用前就有的文件不属于本次操作：不许删、不许改
        assert target.read_bytes() == b"pre-existing"

    def test_refuses_to_write_over_a_source_segment(self, tmp_storage, monkeypatch):
        """把素材路径当目标同样拦在 exec 之前——源素材不因一次误调用被清空。"""
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)
        source = hls.segment_path(_run(), hls.SegmentRef("raw", TS0))
        before = source.read_bytes()

        with pytest.raises(hls.ExportExecutionError, match="already exists"):
            _export("raw", source)

        assert cap["calls"] == 0
        assert source.read_bytes() == before

    def test_ffmpeg_failure_preserves_manifest(self, tmp_storage, monkeypatch):
        hls_dir = _seed(_contiguous(1))
        cap = _capture(monkeypatch, returncode=1)
        target = _out(tmp_storage)

        with pytest.raises(hls.ExportExecutionError, match="ffmpeg failed"):
            _export("raw", target)

        assert not target.exists()
        assert cap["manifest_path"].exists()
        assert sorted(p.name for p in hls_dir.glob("*.m3u8")) == ["raw_playlist.m3u8"]
        # 源素材原样
        assert hls.segment_path(_run(), hls.SegmentRef("raw", TS0)).exists()

    def test_ffmpeg_timeout_is_domain_error(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        _capture(
            monkeypatch,
            raises=subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=1),
        )
        target = _out(tmp_storage)

        with pytest.raises(hls.ExportExecutionError, match="timeout"):
            _export("raw", target)
        assert not target.exists()

    def test_missing_binary_is_a_domain_error(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        _capture(monkeypatch, raises=FileNotFoundError("no ffmpeg"))
        target = _out(tmp_storage)

        with pytest.raises(hls.ExportExecutionError, match="binary not found"):
            _export("raw", target)
        assert not target.exists()

    def test_existing_manifest_is_not_overwritten(self, tmp_storage, monkeypatch):
        _seed(_contiguous(1))
        cap = _capture(monkeypatch)
        target = _out(tmp_storage)
        target.with_suffix(".m3u8").write_text("keep", encoding="utf-8")
        with pytest.raises(hls.ExportExecutionError, match="Failed to write"):
            _export("raw", target)
        assert cap["calls"] == 0
        assert target.with_suffix(".m3u8").read_text() == "keep"

    def test_missing_product_is_a_failure(self, tmp_storage, monkeypatch):
        """ffmpeg exit 0 却没产出 = 失败，不能把"没文件"当成功。"""
        _seed(_contiguous(1))
        _capture(monkeypatch, touch=False)
        target = _out(tmp_storage)

        with pytest.raises(hls.ExportExecutionError, match="missing after ffmpeg"):
            _export("raw", target)
        assert not target.exists()

    def test_zero_byte_product_is_a_failure(self, tmp_storage, monkeypatch):
        """空壳（0 字节）不能算成功：`-ss` 踩空时 ffmpeg 会 exit 0 产出它。"""
        _seed(_contiguous(1))
        _capture(monkeypatch, touch=False)
        target = _out(tmp_storage)

        def touching(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"")
            res = MagicMock()
            res.returncode = 0
            res.stderr = ""
            return res

        monkeypatch.setattr(hls_export.subprocess, "run", touching)

        with pytest.raises(hls.ExportExecutionError, match="is empty"):
            _export("raw", target)
        assert target.exists()



@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("ffmpeg", 1), KeyboardInterrupt(), None])
def test_partial_product_is_never_deleted(tmp_storage, monkeypatch, failure):
    _seed(_contiguous(1))
    _capture(monkeypatch)
    target = _out(tmp_storage)
    def fail(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"partial")
        if failure is not None:
            raise failure
        return MagicMock(returncode=1, stderr="failed")
    monkeypatch.setattr(hls_export.subprocess, "run", fail)
    expected = KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else hls.ExportExecutionError
    with pytest.raises(expected):
        _export("raw", target)
    assert target.read_bytes() == b"partial"
    assert target.with_suffix(".m3u8").exists()


def test_clip_metadata_and_input_share_one_snapshot(tmp_storage, monkeypatch):
    _seed(_contiguous(3))
    cap = _capture(monkeypatch)
    original = hls_export._read.query_timeline
    calls = []
    def once(*args):
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(hls_export._read, "query_timeline", once)
    result = hls.export_clip(_run(), "raw", start_media_ms=5_000, end_media_ms=25_000,
                             output_path=_out(tmp_storage))
    assert len(calls) == 1
    assert result.n_source_segments == 3
    assert (result.start_wall_ms, result.end_wall_ms, result.duration_ms) == (TS0+5000, TS0+25000, 20000)
    assert cap["manifest_text"].count("#EXTINF") == 3
    assert "-n" in cap["cmd"] and "-y" not in cap["cmd"]


def test_gap_outside_requested_range_does_not_reject(tmp_storage, monkeypatch):
    _seed([(TS0, 10.0), (TS0+30_000, 10.0)])
    _capture(monkeypatch)
    assert _export_range(0, 5_000, _out(tmp_storage)) > 0


def test_out_of_bounds_is_no_segments(tmp_storage, monkeypatch):
    _seed(_contiguous(1))
    cap = _capture(monkeypatch)
    with pytest.raises(hls.ExportNoSegments):
        _export_range(10_000, 20_000, _out(tmp_storage))
    assert cap["calls"] == 0


def test_tail_metadata_is_clamped(tmp_storage, monkeypatch):
    _seed(_contiguous(2))
    _capture(monkeypatch)
    result = hls.export_clip(_run(), "raw", start_media_ms=15_000, end_media_ms=25_000,
                             output_path=_out(tmp_storage))
    assert (result.end_wall_ms, result.duration_ms) == (TS0+20_000, 5_000)
