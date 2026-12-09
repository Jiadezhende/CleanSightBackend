"""`app.storage.hls`：`{step}/{run_id}/hls/` 的定位、编解码与写入事务。

全程用 `tmp_storage` fixture（conftest）把存储根指到临时目录，不碰真实 `database/`。

四类断言，按规范 §7.6 排：

1. **往返**（T1/T2）：段名 ↔ SegmentRef、sidecar 二进制 ↔ float64 数组、EXTINF 行 ↔
   累计时长。`ts_ms` 的往返只在 **ms 域**闭合（向下取整有损，读侧的 `bisect` 建立在它上面）。
2. **事务不变式**（T3）：`insert_segment` 的 stage/commit 顺序与失败作废，用假的
   编码器测——最该测的断言不能躲在需要 ffmpeg 的函数背后。
3. **落位**：产物只进 run 下的 `hls/` 子目录，run 根下不留文件；stage 目录 commit 后即消失。
4. **端到端**（T4）：真 ffmpeg 跑一遍，只这一条依赖外部二进制，缺料时 skip。

并发（T5）本期无断言：串行调度另有统一基建，本域刻意不加锁（见 `_insert` docstring）。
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
from app.storage.hls import _decode, _encode, _fmp4, _idx, _layout, _m3u8


# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------


def _frames(count=15, start=1700.0, fps=15.0, size=(16, 16)):
    """一段等间隔帧。默认 15 帧 @15fps → eff_fps 恰 15.0、EXTINF 恰 1.000。"""
    return [make_frame(ts=start + i / fps, shape=(*size, 3)) for i in range(count)]


RUN_ID = 7
RUN = RunIdentity(1, 2, RUN_ID)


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
    """最小合法 fMP4 fragment：`moof/traf/tfdt` + 一个 mdat。

    手工造而不是让 ffmpeg 产，正是 T3 要的——事务不变式的断言不能依赖外部二进制。
    """
    if version == 1:
        tfdt_body = b"\x01\x00\x00\x00" + struct.pack(">Q", tfdt_value)
    else:
        tfdt_body = b"\x00\x00\x00\x00" + struct.pack(">I", tfdt_value)
    moof = _box(b"moof", _box(b"traf", _box(b"tfdt", tfdt_body)))
    return moof + _box(b"mdat", b"\x00" * 16)


def _read_tfdt(path: Path) -> int:
    """从 fragment 里读回 baseMediaDecodeTime（v1）。"""
    data = path.read_bytes()
    moof = _fmp4._find_box_path(data, 0, len(data), (b"moof",))
    traf = _fmp4._find_box_path(data, moof[0], moof[1], (b"traf",))
    tfdt = _fmp4._find_box_path(data, traf[0], traf[1], (b"tfdt",))
    return struct.unpack(">Q", data[tfdt[0] + 4 : tfdt[0] + 12])[0]


@pytest.fixture
def fake_pipeline(monkeypatch):
    """把 ① stage 那一步（帧经 stdin 灌 ffmpeg 编码）换成假的，只留事务骨架。

    返回一个记录器，测试可以用它改写"编码产出什么"或让编码失败。
    """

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


# ---------------------------------------------------------------------------
# 定位与命名（T1 / T2 / L2）
# ---------------------------------------------------------------------------


class TestLayout:
    def test_segment_name_roundtrip(self):
        ref = _layout.SegmentRef(track="processed", ts_ms=1_700_000_123)
        assert _layout.parse_segment_name(_layout.segment_name(ref)) == ref
        assert _layout.segment_name(ref) == "processed_segment_1700000123.mp4"

    def test_ts_roundtrip_closes_in_ms_domain(self):
        """T2：往返在 ms 域闭合，**不是**回到原始 float ts —— 向下取整是有意有损。"""
        ts = 1_700_000_000.0019
        ref = _layout.SegmentRef("raw", hls.ts_to_ms(ts))
        assert _layout.parse_segment_name(_layout.segment_name(ref)).ts_ms == 1_700_000_000_001

    @pytest.mark.parametrize(
        "ts, expected",
        [
            (1.9999999, 1_999),          # 进位会让读侧段级定位的 `bisect_right - 1` 落到前一段
            (1.0005, 1_000),             # 半毫秒不进位
            (2.0, 2_000),                # 整毫秒原样
            (1_700_000_000.123, 1_700_000_000_122),   # float 精确值是 …0.12299990…
        ],
    )
    def test_ts_to_ms_floors_not_rounds(self, ts, expected):
        assert hls.ts_to_ms(ts) == expected

    @pytest.mark.parametrize("ts", [0.29, 0.57, 1.1, 1_700_000_000.123, 1_727_000_000.456789])
    def test_ts_to_ms_never_exceeds_the_exact_ts(self, ts):
        """「段名 ≤ 段内首帧」按 float 精确值成立：`0.29 * 1000 == 290.0`，但 0.29 的精确值
        略小于 0.29，`int(ts * 1000)` 会给出比首帧晚的段名。"""
        from fractions import Fraction

        ms = hls.ts_to_ms(ts)
        assert Fraction(ms, 1000) <= Fraction(ts) < Fraction(ms + 1, 1000)
        assert ms / 1000 <= ts                     # 读侧 `SegmentRef.ts_s` 口径
        assert ms <= ts * 1000                     # 读侧 bisect 的 `start_ts * 1000` 口径

    @pytest.mark.parametrize(
        "name",
        [
            "../raw_segment_1.mp4",          # 路径逃逸
            "/abs/raw_segment_1.mp4",        # 绝对路径
            "sub/raw_segment_1.mp4",         # 带目录
            "other_segment_1.mp4",           # 非法 track
            "raw_segment_abc.mp4",           # 非数字 ts
            "raw_segment_1.mp4.tmp",         # 半成品
            "raw_segment_1.idx",             # sidecar 不是段
            "raw_init.mp4",
            "raw_playlist.m3u8",
            ".stage_raw_1",
        ],
    )
    def test_parse_rejects_non_segment_names(self, name):
        """段名解析只服务域内读回清单条目：逃逸结构、非法 track 与非数字 ts 一律解不出。"""
        assert _layout.parse_segment_name(name) is None

    def test_all_paths_land_in_hls_subdir(self, tmp_storage):
        ref = _layout.SegmentRef("raw", 42)
        expected = _hls_dir(tmp_storage)
        for path in (
            hls.segment_path(RUN, ref),
            hls.sidecar_path(RUN, ref),
            _layout.init_path(RUN, "raw"),
            hls.playlist_path(RUN, "raw"),
            _layout.stage_dir(RUN, ref),
        ):
            assert path.parent == expected

    def test_sidecar_is_segment_with_idx_suffix(self, tmp_storage):
        """读侧用 `with_suffix('.idx')` 找 sidecar，写侧不能另拼一套名字。"""
        ref = _layout.SegmentRef("raw", 42)
        assert hls.sidecar_path(RUN, ref) == hls.segment_path(RUN, ref).with_suffix(".idx")

    @pytest.mark.parametrize("track", ["RAW", "raw ", "detection", ""])
    def test_invalid_track_raises(self, tmp_storage, track):
        with pytest.raises(ValueError):
            hls.playlist_path(RUN, track)

    def test_locating_does_not_touch_disk(self, tmp_storage):
        hls.segment_path(RUN, _layout.SegmentRef("raw", 42))
        assert not _hls_dir(tmp_storage).exists()


class TestInitNameBoundToPath:
    """`_layout.init_name` 与 `init_path` 必须同键 —— 名字是包内词汇，路径由域重建。

    名字已不在 facade 公开面（外部装配清单不需要它：回放给签名 URL、导出给绝对路径）。
    `parse_init_name` 早前随媒体 token 改身份载荷删除（token 不再携带文件名），故这里在包内
    钉住"名字 ↔ 路径"的绑定，防止两者分家。
    """

    @pytest.mark.parametrize("track", ["raw", "processed"])
    def test_init_path_ends_with_init_name(self, tmp_storage, track):
        assert _layout.init_path(RUN, track).name == _layout.init_name(track)

    @pytest.mark.parametrize("track", ["RAW", "raw ", "detection", ""])
    def test_invalid_track_raises(self, track):
        with pytest.raises(ValueError):
            _layout.init_name(track)


class TestFacadeSurface:
    """对外面只留定位、导出与格式：命名函数退回包内。

    域外装配清单不需要名字——回放清单的 URI 是签名 HTTP URL，域内导出清单的 URI 是素材绝对
    路径。媒体路由需要的是"按身份重建路径"，那是定位不是命名。
    """

    @pytest.mark.parametrize("name", ["segment_name", "init_name", "parse_segment_name"])
    def test_naming_functions_are_not_public(self, name):
        assert name not in hls.__all__
        assert not hasattr(hls, name)

    def test_media_delivery_keeps_its_locators(self):
        """媒体交付要的是“定位 + 已校验的 init 路径”，不是命名或裸路径。"""
        for name in ("TRACKS", "SegmentRef", "segment_path", "query_init"):
            assert name in hls.__all__

    def test_init_path_and_has_init_are_not_public(self):
        """`init_path` 退回包内；`query_has_init` 由带校验的 `query_init` 取代。

        外部拿不到“可能存在也可能不存在”的 init 路径，也拿不到第二个问“在不在”的入口。
        """
        for name in ("init_path", "query_has_init"):
            assert name not in hls.__all__
            assert not hasattr(hls, name)

    def test_export_and_format_are_public(self):
        for name in ("export_track", "export_clip", "ExportResult", "ClipExportResult", "ExportError", "VodEntry", "render_vod"):
            assert name in hls.__all__

    def test_init_missing_is_public(self):
        """业务层要接住缺 init 这一档，异常名必须在公开面。"""
        assert "InitMissing" in hls.__all__


# ---------------------------------------------------------------------------
# sidecar 二进制（T1）
# ---------------------------------------------------------------------------


class TestSidecarCodec:
    def test_roundtrip_is_bit_exact(self, tmp_path):
        """离线反查拿 sidecar 值与内存帧 ts 做**相等**比较，位级保真是契约。"""
        timestamps = [1700.0, 1700.0666666666667, 1700.1333333333334]
        path = tmp_path / "raw_segment_1.idx"
        _idx.write(path, timestamps)
        assert list(_idx.read(path)) == timestamps

    def test_layout_is_bare_float64_array(self, tmp_path):
        path = tmp_path / "raw_segment_1.idx"
        _idx.write(path, [1.0, 2.0, 3.0])
        assert path.stat().st_size == 3 * 8
        assert list(np.fromfile(path, dtype=np.float64)) == [1.0, 2.0, 3.0]

    def test_missing_file_reads_empty(self, tmp_path):
        assert len(_idx.read(tmp_path / "nope.idx")) == 0

    def test_write_leaves_no_tmp(self, tmp_path):
        _idx.write(tmp_path / "raw_segment_1.idx", [1.0])
        assert [p.name for p in tmp_path.iterdir()] == ["raw_segment_1.idx"]


# ---------------------------------------------------------------------------
# playlist 文本（T1）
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
        """写侧维护的是 LIVE 清单，VOD 形态由读侧另生成。"""
        playlist = tmp_path / "raw_playlist.m3u8"
        _m3u8.append(playlist, "raw_init.mp4", 1.0, "raw_segment_0.mp4")
        assert "#EXT-X-ENDLIST" not in playlist.read_text(encoding="utf-8")

    def test_missing_playlist_totals_zero(self, tmp_path):
        """首段读不到任何条目 → tfdt 落点 0。"""
        assert _m3u8.total_duration(tmp_path / "nope.m3u8") == 0.0

    def test_corrupt_extinf_line_is_skipped(self, tmp_path):
        playlist = tmp_path / "raw_playlist.m3u8"
        playlist.write_text(
            "#EXTM3U\n#EXTINF:1.000,\na.mp4\n#EXTINF:nan-ish,\nb.mp4\n#EXTINF:2.000,\nc.mp4\n",
            encoding="utf-8",
        )
        assert _m3u8.total_duration(playlist) == pytest.approx(3.0)


# ---------------------------------------------------------------------------
# 读侧：逐段 EXTINF（T1，与写侧 append 互为逆运算）
# ---------------------------------------------------------------------------


class TestPlaylistEntries:
    def test_roundtrip_with_append(self, tmp_path):
        """写侧写进去的 EXTINF，读侧逐段读回；求和与 total_duration 同源。"""
        playlist = tmp_path / "raw_playlist.m3u8"
        written = [("raw_segment_0.mp4", 1.0), ("raw_segment_1.mp4", 2.5), ("raw_segment_2.mp4", 0.125)]
        for name, duration in written:
            _m3u8.append(playlist, "raw_init.mp4", duration, name)

        got = _m3u8.entries(playlist)
        assert got == pytest.approx(written)
        assert sum(d for _, d in got) == pytest.approx(_m3u8.total_duration(playlist))

    def test_order_is_the_playlist_order(self, tmp_path):
        """**顺序是契约**：清单只追加，所以清单顺序 = 登记顺序 = 时序。

        钉住它是因为读侧的段级定位（`bisect_right - 1`）建立在有序之上，而"清单本来就有序"
        正是收口后不再需要第二次扫盘排序的理由。
        """
        playlist = tmp_path / "raw_playlist.m3u8"
        for name in ["raw_segment_9.mp4", "raw_segment_1.mp4", "raw_segment_5.mp4"]:
            _m3u8.append(playlist, "raw_init.mp4", 1.0, name)

        assert [n for n, _ in _m3u8.entries(playlist)] == [
            "raw_segment_9.mp4", "raw_segment_1.mp4", "raw_segment_5.mp4"
        ]

    def test_missing_playlist_is_empty(self, tmp_path):
        assert _m3u8.entries(tmp_path / "nope.m3u8") == []

    def test_header_only_playlist_is_empty(self, tmp_path):
        playlist = tmp_path / "raw_playlist.m3u8"
        playlist.write_text(_m3u8.header("raw_init.mp4"), encoding="utf-8")
        assert _m3u8.entries(playlist) == []

    def test_corrupt_extinf_isolates_only_its_own_entry(self, tmp_path):
        """R6：内容坏了逐行隔离 —— 一条坏 EXTINF 不许带走它后面的段。"""
        playlist = tmp_path / "raw_playlist.m3u8"
        playlist.write_text(
            "#EXTM3U\n#EXTINF:1.000,\na.mp4\n#EXTINF:nan-ish,\nb.mp4\n#EXTINF:2.000,\nc.mp4\n",
            encoding="utf-8",
        )
        assert _m3u8.entries(playlist) == [("a.mp4", 1.0), ("c.mp4", 2.0)]

    def test_unknown_tag_lines_are_not_mistaken_for_uris(self, tmp_path):
        """`#` 开头的都不是 URI —— 清单将来多几行标签（如 PDT）不该把段吃掉。"""
        playlist = tmp_path / "raw_playlist.m3u8"
        playlist.write_text(
            "#EXTM3U\n"
            "#EXT-X-PROGRAM-DATE-TIME:2026-09-19T12:00:00.000Z\n"
            "#EXTINF:1.000,\n"
            "a.mp4\n",
            encoding="utf-8",
        )
        assert _m3u8.entries(playlist) == [("a.mp4", 1.0)]


# ---------------------------------------------------------------------------
# 读侧产出①：段容器（清单枚举 / 区间定位）
# ---------------------------------------------------------------------------


class TestSegments:
    def test_filters_segments_missing_from_playlist(self, tmp_storage, fake_pipeline):
        """判据是"在不在清单里"，不是"盘上有没有这个文件"。

        造的是登记失败那一档：段文件已就位、清单里没它（`_m3u8.append` 抛 `OSError`，或进程
        崩在 `os.replace(段)` 与 append 之间）。在途段同理。
        """
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        orphan = _hls_dir(tmp_storage) / "raw_segment_9999999.mp4"
        orphan.write_bytes(b"not-registered")

        assert orphan.exists()                                 # 盘上确实躺着它
        got = hls.list_segments(RUN, "raw")
        assert [s.ref.ts_ms for s in got] == [1_700_000]   # 但它不是段

    def test_non_segment_uri_in_the_playlist_is_skipped(self, tmp_storage, fake_pipeline):
        """手写进清单的条目不是段——名字过不了段名正则就不认，跳过而不是抛。"""
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        playlist = _layout.playlist_path(RUN, "raw")
        _m3u8.append(playlist, "raw_init.mp4", 5.0, "somebody_elses_file.mp4")

        assert [s.ref.ts_ms for s in hls.list_segments(RUN, "raw")] == [1_700_000]

    def test_other_track_segment_name_in_the_playlist_is_skipped(self, tmp_storage, fake_pipeline):
        """两轨各有各的清单；写串了也不该让 raw 的枚举里冒出 processed 的段。"""
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        _m3u8.append(
            _layout.playlist_path(RUN, "raw"),
            "raw_init.mp4", 1.0, "processed_segment_1800000.mp4",
        )

        got = hls.list_segments(RUN, "raw")
        assert [s.ref.track for s in got] == ["raw"]

    def test_returns_ts_ascending_with_durations(self, tmp_storage, fake_pipeline):
        for start in (1900.0, 1700.0, 1800.0):                 # 刻意不按序写
            hls.insert_segment(RUN, "raw", _frames(start=start))

        got = hls.list_segments(RUN, "raw")
        assert [s.ref.ts_ms for s in got] == [1_700_000, 1_800_000, 1_900_000]
        assert [s.duration_s for s in got] == pytest.approx([1.0, 1.0, 1.0])

    def test_tracks_do_not_cross(self, tmp_storage, fake_pipeline):
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        hls.insert_segment(RUN, "processed", _frames(start=1800.0))

        assert [s.ref.track for s in hls.list_segments(RUN, "raw")] == ["raw"]
        assert [s.ref.ts_ms for s in hls.list_segments(RUN, "processed")] == [1_800_000]

    def test_missing_domain_dir_is_empty(self, tmp_storage):
        assert hls.list_segments(RUN, "raw") == []

    def test_missing_playlist_is_empty(self, tmp_storage):
        """段文件在、清单不在 → 一个段都没有（不是"全都算段"）。"""
        target = _hls_dir(tmp_storage)
        target.mkdir(parents=True)
        (target / "raw_segment_1700000.mp4").write_bytes(b"orphan")

        assert hls.list_segments(RUN, "raw") == []

    @pytest.mark.parametrize("track", ["RAW", "detection", ""])
    def test_invalid_track_raises(self, tmp_storage, track):
        with pytest.raises(ValueError):
            hls.list_segments(RUN, track)


class TestSelectSegments:
    """段级区间定位。判据是**段起始 ts**，不是段的覆盖区间（理由见函数 docstring）。

    返回类型与 `list_segments` 同（`Segment`，带 EXTINF）——两个枚举器同源，下游不必按调用
    的是哪一个来分支。

    VOD 渲染的用例在 `tests/test_hls_vod.py`（`render_vod` 仍是本域能力）；断流判定的用例在
    `tests/test_hls_gaps.py`。
    """

    @staticmethod
    def _seed(count=3, first=1700.0, gap=1.0):
        """连续 count 段，段起始间隔 gap 秒。默认 1700 / 1701 / 1702。"""
        for i in range(count):
            hls.insert_segment(RUN, "raw", _frames(start=first + i * gap))

    def test_no_bounds_returns_everything(self, tmp_storage, fake_pipeline):
        self._seed()
        assert hls.list_segments_in_range(RUN, "raw") == hls.list_segments(RUN, "raw")

    def test_returns_the_same_container_as_list_segments(self, tmp_storage, fake_pipeline):
        """带 EXTINF 的同一个容器，不是只剩身份键的另一种形状。"""
        self._seed()
        got = hls.list_segments_in_range(RUN, "raw", start_ts=1701.2, end_ts=1701.8)
        assert [s.duration_s for s in got] == pytest.approx([1.0])

    def test_picks_the_segment_containing_start(self, tmp_storage, fake_pipeline):
        """start_ts 落在第二段中间 → 从第二段开始，不是从第三段。"""
        self._seed()
        got = hls.list_segments_in_range(RUN, "raw", start_ts=1701.5)
        assert [s.ref.ts_ms for s in got] == [1_701_000, 1_702_000]

    def test_start_exactly_at_first_frame_keeps_that_segment(self, tmp_storage, fake_pipeline):
        """段名 ts_ms 是**向下取整**值，故 start_ts*1000 > ts_ms —— 用 'left' 会漏掉整段。

        这不是"大部分情况下对"，是无条件错：任何 ts 只要亚毫秒部分非零就踩。
        """
        self._seed(first=1700.0019)                  # 取整后段名是 1700001
        got = hls.list_segments_in_range(RUN, "raw", start_ts=1700.0019)
        assert got[0].ref.ts_ms == 1_700_001         # 第一段还在

    def test_end_before_first_segment_is_empty(self, tmp_storage, fake_pipeline):
        """hi = -1 时刻意不 clamp 成 0：救成 0 会把空区间误判成命中第 0 段。"""
        self._seed()
        assert hls.list_segments_in_range(RUN, "raw", end_ts=1699.0) == []

    def test_end_inside_a_segment_keeps_it(self, tmp_storage, fake_pipeline):
        self._seed()
        got = hls.list_segments_in_range(RUN, "raw", end_ts=1701.5)
        assert [s.ref.ts_ms for s in got] == [1_700_000, 1_701_000]

    def test_window_inside_one_segment(self, tmp_storage, fake_pipeline):
        self._seed()
        got = hls.list_segments_in_range(RUN, "raw", start_ts=1701.2, end_ts=1701.8)
        assert [s.ref.ts_ms for s in got] == [1_701_000]

    def test_start_after_last_segment_start_keeps_the_last_segment(self, tmp_storage, fake_pipeline):
        """start_ts 晚于末段段首 → 末段仍入选：判据是段起始，末段可能覆盖到它。"""
        self._seed()
        got = hls.list_segments_in_range(RUN, "raw", start_ts=1703.0)
        assert [s.ref.ts_ms for s in got] == [1_702_000]

    def test_point_range_on_a_segment_start_keeps_that_segment(self, tmp_storage, fake_pipeline):
        """start_ts == end_ts == 段首：两侧都用 'right'，end 恰在段首也不漏掉该段。"""
        self._seed()
        got = hls.list_segments_in_range(RUN, "raw", start_ts=1701.0, end_ts=1701.0)
        assert [s.ref.ts_ms for s in got] == [1_701_000]

    def test_missing_domain_dir_is_empty(self, tmp_storage):
        assert hls.list_segments_in_range(RUN, "raw", start_ts=0.0, end_ts=1.0) == []

    @pytest.mark.parametrize("track", ["RAW", "detection", ""])
    def test_invalid_track_raises(self, tmp_storage, track):
        with pytest.raises(ValueError):
            hls.list_segments_in_range(RUN, track)


# ---------------------------------------------------------------------------
# 读侧查询：query_span / query_has_segments / query_init
# ---------------------------------------------------------------------------

TS0 = 1_700_000_000_000            # 造数用的首段墙钟起点（epoch ms）


def _seed_track(items, track="raw", **kw):
    """往 `RUN`（step 2 的固定 run）的某轨铺段并登记进清单。items: [(ts_ms, extinf_s)]。"""
    return seed_hls_segments(RUN.task_id, RUN.step_id, items, track=track, **kw)


class TestQuerySpan:
    """一个函数替三处旧实现：timeline 的双轨并集时长、历史清单的 step 摘要、lab 存储模式的
    raw 起止。每条用例标注它钉的是哪一处的语义。"""

    def test_no_segments_on_any_track_is_none(self, tmp_storage):
        """timeline：无段 → router 回 (0, 0, 0)；历史清单：两轨都没段 → 丢掉该 step。"""
        assert hls.query_span(RUN) is None
        assert hls.query_span(RUN, ("raw",)) is None

    def test_playlist_without_entries_is_none(self, tmp_storage):
        """只有 init、清单里没有段条目（起流即失败的那档）——不是跨度。"""
        _seed_track([], with_init=True)
        assert hls.query_span(RUN) is None

    def test_end_includes_the_last_segment_extinf(self, tmp_storage):
        """timeline：段尾 = 末段起点 + EXTINF，不是末段起点（后者漏掉末段自身长度）。"""
        _seed_track([(TS0, 10.0), (TS0 + 10_000, 4.0)])

        span = hls.query_span(RUN)

        assert span.start_ms == TS0
        assert span.last_start_ms == TS0 + 10_000
        assert span.end_ms == TS0 + 14_000

    def test_union_of_both_tracks(self, tmp_storage):
        """timeline / 历史清单：双轨取并集——起点取最早、末段起点与段尾取最晚，可以来自不同轨。"""
        _seed_track([(TS0, 10.0), (TS0 + 10_000, 10.0)], track="raw")
        _seed_track([(TS0 + 3_000, 10.0), (TS0 + 13_000, 10.0)], track="processed")

        span = hls.query_span(RUN)

        assert span.tracks == ("raw", "processed")
        assert span.start_ms == TS0                        # raw 首段
        assert span.last_start_ms == TS0 + 13_000      # processed 末段
        assert span.end_ms == TS0 + 23_000             # processed 段尾

    def test_tracks_lists_only_those_with_segments(self, tmp_storage):
        """历史清单：`tracks` 只列有段的轨。"""
        _seed_track([(TS0, 10.0)], track="processed")

        span = hls.query_span(RUN)

        assert span.tracks == ("processed",)
        assert (span.start_ms, span.last_start_ms) == (TS0, TS0)

    def test_tracks_keep_argument_order(self, tmp_storage):
        _seed_track([(TS0, 10.0)], track="raw")
        _seed_track([(TS0, 10.0)], track="processed")

        assert hls.query_span(RUN, ("processed", "raw")).tracks == ("processed", "raw")

    def test_restricting_to_raw_ignores_processed(self, tmp_storage):
        """lab 存储模式：只看 raw 轨，processed 更晚的段尾不算。"""
        _seed_track([(TS0, 10.0)], track="raw")
        _seed_track([(TS0 + 20_000, 10.0)], track="processed")

        span = hls.query_span(RUN, ("raw",))

        assert span.tracks == ("raw",)
        assert span.end_ms == TS0 + 10_000

    def test_only_requested_track_empty_is_none(self, tmp_storage):
        """lab 存储模式：raw 没段而 processed 有 → 对 raw 的查询是 None。"""
        _seed_track([(TS0, 10.0)], track="processed")
        assert hls.query_span(RUN, ("raw",)) is None

    def test_extinf_is_rounded_not_truncated(self, tmp_storage):
        """统一 round：`1.001 * 1000` 在 float 下是 1000.99…，截断会少 1ms。"""
        _seed_track([(TS0, 1.001)])
        assert hls.query_span(RUN).end_ms == TS0 + 1_001

    def test_segments_missing_from_playlist_do_not_count(self, tmp_storage):
        """与 `list_segments` 同源：盘上有文件而清单没条目的不是段。"""
        domain = _seed_track([(TS0, 10.0)])
        (domain / f"raw_segment_{TS0 + 50_000}.mp4").write_bytes(b"orphan")

        assert hls.query_span(RUN).end_ms == TS0 + 10_000

    @pytest.mark.parametrize("track", ["RAW", "detection", ""])
    def test_invalid_track_raises(self, tmp_storage, track):
        with pytest.raises(ValueError):
            hls.query_span(RUN, (track,))


class TestQueryHasSegments:
    def test_true_when_the_playlist_has_entries(self, tmp_storage):
        _seed_track([(TS0, 10.0)])
        assert hls.query_has_segments(RUN, "raw") is True

    def test_tracks_are_independent(self, tmp_storage):
        _seed_track([(TS0, 10.0)], track="processed")
        assert hls.query_has_segments(RUN, "raw") is False

    def test_orphan_file_is_not_a_segment(self, tmp_storage):
        target = _hls_dir(tmp_storage)
        target.mkdir(parents=True)
        (target / f"raw_segment_{TS0}.mp4").write_bytes(b"orphan")
        assert hls.query_has_segments(RUN, "raw") is False

    def test_invalid_track_raises(self, tmp_storage):
        with pytest.raises(ValueError):
            hls.query_has_segments(RUN, "detection")


class TestQueryInit:
    """`query_init` 是 init 的唯一对外入口：返回路径即已校验存在，缺则抛 `InitMissing`。"""

    def test_returns_the_validated_path(self, tmp_storage):
        _seed_track([(TS0, 10.0)], with_init=True)

        path = hls.query_init(RUN, "raw")

        assert path == _layout.init_path(RUN, "raw")
        assert path.is_file()

    def test_missing_even_with_segments_raises(self, tmp_storage):
        """首段编码途中：段已登记、init 还没落——回放据此回 503。"""
        _seed_track([(TS0, 10.0)], with_init=False)

        with pytest.raises(hls.InitMissing, match="raw track's init segment is missing"):
            hls.query_init(RUN, "raw")

    def test_directory_named_like_init_is_not_an_init(self, tmp_storage):
        """判据是 `is_file()` 而不是 `exists()`：同名目录过不了这一关。"""
        _layout.init_path(RUN, "raw").mkdir(parents=True)

        with pytest.raises(hls.InitMissing):
            hls.query_init(RUN, "raw")

    def test_tracks_are_independent(self, tmp_storage):
        _seed_track([(TS0, 10.0)], track="processed", with_init=True)

        assert hls.query_init(RUN, "processed").is_file()
        with pytest.raises(hls.InitMissing):
            hls.query_init(RUN, "raw")

    def test_invalid_track_raises(self, tmp_storage):
        with pytest.raises(ValueError):
            hls.query_init(RUN, "detection")


# ---------------------------------------------------------------------------
# 媒体轴（query_timeline / MediaTimeline）
#
# 被测的核心事实只有一条：**媒体轴是压紧的墙钟**。段间空隙在它上面不存在，于是「首段墙钟 +
# 媒体刻度」这个换算只在从没断过流时成立，断过就偏早整整一个空洞。先钉落点怎么算，再钉两个
# 方向的换算在跨空洞时各自给出什么，最后钉不带阈值的相邻段空隙。断流阈值判定见
# `tests/test_hls_gaps.py`。
# ---------------------------------------------------------------------------


def _timeline(track="raw"):
    return hls.query_timeline(RUN, track)


def _contiguous(n: int, extinf_s: float = 10.0):
    """n 个首尾相接的段（墙钟间隔 = EXTINF，即无空洞）。"""
    step_ms = int(extinf_s * 1000)
    return [(TS0 + i * step_ms, extinf_s) for i in range(n)]


def _with_gap(gap_s: float, extinf_s: float = 10.0):
    """两段，中间隔着 `gap_s` 秒的空洞。"""
    second = TS0 + int((extinf_s + gap_s) * 1000)
    return [(TS0, extinf_s), (second, extinf_s)]


# ---------------------------------------------------------------------------
# 媒体轴 query_timeline：展开——段从哪来、落点怎么算
# ---------------------------------------------------------------------------


class TestTimelineLoad:
    def test_media_starts_accumulate_extinf(self, tmp_storage):
        """段的媒体落点 = 此前所有 EXTINF 之和。

        这个值与另外两个是同一个数：写侧 hex-patch 进 fragment 的 `tfdt`（= 它 × 90000），
        以及 hls.js 解析清单后给出的 `fragment.start`。三者同源是整套换算的地基。
        """
        _seed_track([(TS0, 10.0), (TS0 + 10_000, 9.8), (TS0 + 19_800, 10.2)])

        tl = _timeline()

        assert [p.media_start_ms for p in tl] == [0, 10_000, 19_800]
        assert tl.duration_ms == 30_000

    def test_media_axis_is_compressed_across_a_gap(self, tmp_storage):
        """**媒体轴是压紧的**：断流 20s 之后，下一段的媒体起点仍然紧接上一段。

        这正是不能让前端自己换算墙钟的原因，也是空洞判据不能挪到媒体轴上的原因。
        """
        _seed_track(_with_gap(20.0))

        tl = _timeline()

        assert [p.media_start_ms for p in tl] == [0, 10_000]
        assert tl.duration_ms == 20_000

    def test_tracks_are_independent(self, tmp_storage):
        """两轨各自独立切段，媒体轴也各是各的。"""
        _seed_track(_contiguous(3), track="raw")
        _seed_track([(TS0, 5.0)], track="processed")

        assert _timeline("raw").duration_ms == 30_000
        assert _timeline("processed").duration_ms == 5_000

    def test_missing_playlist_is_empty(self, tmp_storage):
        tl = _timeline()
        assert not tl
        assert len(tl) == 0
        assert tl.duration_ms == 0


# ---------------------------------------------------------------------------
# 媒体轴：选段
# ---------------------------------------------------------------------------


class TestTimelineSelect:
    def test_picks_only_the_overlapping_ones(self, tmp_storage):
        _seed_track(_contiguous(4))

        window = _timeline().select(15_000, 25_000)

        assert [p.media_start_ms for p in window] == [10_000, 20_000]

    def test_segment_end_comes_from_extinf(self, tmp_storage):
        """段尾 = 起点 + EXTINF。末段尤其——它没有"下一段"可以拿来推。"""
        _seed_track([(TS0, 4.0)])                                  # 只覆盖 [0, 4000) ms
        tl = _timeline()

        assert len(tl.select(3_900, 5_000)) == 1             # 尾巴还沾边
        assert len(tl.select(4_000, 5_000)) == 0             # 刚好出界

    def test_selected_window_keeps_absolute_coordinates(self, tmp_storage):
        """子集不重新归零 —— 否则调用方手上那个绝对刻度没法直接相减。"""
        _seed_track(_contiguous(3))

        window = _timeline().select(15_000, 25_000)

        assert window.media_offset_ms(15_000) == 5_000       # 相对窗口首段（媒体 10_000）


# ---------------------------------------------------------------------------
# 媒体轴换算：媒体 → 墙钟
# ---------------------------------------------------------------------------


class TestWallFromMedia:
    def test_inside_a_segment_is_linear(self, tmp_storage):
        _seed_track(_contiguous(3))
        tl = _timeline()

        assert tl.wall_ms_at(0) == TS0
        assert tl.wall_ms_at(12_345) == TS0 + 12_345

    def test_jumps_across_a_gap(self, tmp_storage):
        """媒体轴上相邻的两个刻度，墙钟上可以差一整个空洞 —— 换算必须逐段做。

        全局线性（`W0 + media_ms`）在这里会给出 +10_000 而不是 +30_000，差的正是那 20s。
        这就是缺陷 #1 的根：前端按全局线性上报，裁出来的 clip 整体早了 Σgap。
        """
        _seed_track(_with_gap(20.0))
        tl = _timeline()

        assert tl.wall_ms_at(9_999) == TS0 + 9_999
        assert tl.wall_ms_at(10_000) == TS0 + 30_000

    def test_beyond_the_end_clamps_to_the_last_segment_end(self, tmp_storage):
        _seed_track(_contiguous(2))

        assert _timeline().wall_ms_at(10**9) == TS0 + 20_000


# ---------------------------------------------------------------------------
# 媒体轴换算：墙钟 → 媒体（上一节的逆，告警标记落点用它）
# ---------------------------------------------------------------------------


class TestMediaFromWall:
    def test_roundtrips_inside_a_segment(self, tmp_storage):
        _seed_track(_contiguous(3))
        tl = _timeline()

        for media_ms in (0, 7, 9_999, 10_000, 25_500):
            assert tl.media_ms_at(tl.wall_ms_at(media_ms)) == media_ms

    def test_roundtrips_across_a_gap(self, tmp_storage):
        """空洞两侧都要能往返 —— 告警标记正落在这些位置上。"""
        _seed_track(_with_gap(20.0))
        tl = _timeline()

        for media_ms in (0, 9_999, 10_000, 19_999):
            assert tl.media_ms_at(tl.wall_ms_at(media_ms)) == media_ms

    def test_wall_inside_a_gap_snaps_to_the_next_segment(self, tmp_storage):
        """空洞里的墙钟在媒体轴上没有对应刻度（宽度为零），吸附到下一段段首。

        吸到下一段而不是上一段段尾，是为了不声称"某一帧拍于空洞之中"。
        """
        _seed_track(_with_gap(20.0))
        tl = _timeline()

        assert tl.media_ms_at(TS0 + 15_000) == 10_000     # 空洞中段 → 第二段段首
        assert tl.media_ms_at(TS0 + 29_999) == 10_000     # 空洞末尾 → 同上

    def test_clamps_outside_the_track(self, tmp_storage):
        _seed_track(_contiguous(2))
        tl = _timeline()

        assert tl.media_ms_at(TS0 - 5_000) == 0           # 早于首段
        assert tl.media_ms_at(TS0 + 10**6) == 20_000      # 晚于末段

    def test_empty_timeline_is_zero(self, tmp_storage):
        assert _timeline().media_ms_at(TS0) == 0


class TestTimelineWallGaps:
    """`wall_gaps()` 是不带阈值的原始量：每对相邻段一条，可正可负。"""

    def test_one_entry_per_adjacent_pair(self, tmp_storage):
        _seed_track([
            (TS0, 10.0),
            (TS0 + 10_000, 10.0),        # 首尾相接：0
            (TS0 + 40_000, 10.0),        # 空洞 20s
        ])

        gaps = list(_timeline().wall_gaps())

        assert [g for _, _, g in gaps] == [0, 20_000]
        assert [(c.seg.ref.ts_ms, n.seg.ref.ts_ms) for c, n, _ in gaps] == [
            (TS0, TS0 + 10_000), (TS0 + 10_000, TS0 + 40_000),
        ]

    def test_overlap_is_negative(self, tmp_storage):
        """帧间隔抖动让下一段起点早于本段段尾——原样给负数，不截成 0。"""
        _seed_track([(TS0, 10.0), (TS0 + 9_950, 10.0)])
        assert [g for _, _, g in _timeline().wall_gaps()] == [-50]

    def test_single_segment_or_empty_has_none(self, tmp_storage):
        assert list(_timeline().wall_gaps()) == []
        _seed_track([(TS0, 10.0)])
        assert list(_timeline().wall_gaps()) == []

    def test_empty_constructor_is_an_empty_track(self):
        tl = hls.MediaTimeline([])
        assert not tl and tl.duration_ms == 0 and tl.media_ms_at(TS0) == 0


# ---------------------------------------------------------------------------
# tfdt 改写（T3：不依赖外部工具）
# ---------------------------------------------------------------------------


class TestTfdtPatch:
    def test_patch_v1_writes_value(self, tmp_path):
        fragment = tmp_path / "fragment_0.mp4"
        fragment.write_bytes(_fragment_bytes(0))
        assert _fmp4.patch_tfdt(fragment, 900_000) is True
        assert _read_tfdt(fragment) == 900_000

    def test_patch_keeps_file_size(self, tmp_path):
        """纯 metadata 改写：box size 不变，mdat 不动。"""
        fragment = tmp_path / "fragment_0.mp4"
        fragment.write_bytes(_fragment_bytes(0))
        before = fragment.stat().st_size
        _fmp4.patch_tfdt(fragment, 12345)
        assert fragment.stat().st_size == before

    @pytest.mark.parametrize(
        "data",
        [
            b"not-an-mp4-at-all",
            _box(b"moof", b"\x00" * 8),                      # 有 moof 无 traf
            _box(b"moof", _box(b"traf", b"\x00" * 8)),       # 有 traf 无 tfdt
        ],
    )
    def test_patch_returns_false_on_unexpected_shape(self, tmp_path, data):
        """结构与预期不符是**内容事实**，返回 False 交调用方定夺，不抛。"""
        fragment = tmp_path / "fragment_0.mp4"
        fragment.write_bytes(data)
        assert _fmp4.patch_tfdt(fragment, 900_000) is False

    def test_patch_refuses_v0_overflow(self, tmp_path):
        """32 位放不下时宁可不改 —— 截断出来是个错位的落点，比不改更坏。"""
        fragment = tmp_path / "fragment_0.mp4"
        fragment.write_bytes(_fragment_bytes(0, version=0))
        assert _fmp4.patch_tfdt(fragment, 0xFFFFFFFF + 1) is False

    def test_seconds_to_ticks_uses_pinned_timescale(self):
        assert _fmp4.TIMESCALE == 90000
        assert _fmp4.seconds_to_ticks(10.013) == 901_170


# ---------------------------------------------------------------------------
# eff_fps（三个值的同源点）
# ---------------------------------------------------------------------------


class TestEffectiveFps:
    def test_reads_rate_from_timestamps(self):
        assert _encode.effective_fps(_frames(15, fps=15.0)) == pytest.approx(15.0)

    @pytest.mark.parametrize(
        "frames",
        [
            _frames(1),                                   # 单帧
            [make_frame(ts=5.0)] * 3,                     # span=0
            [make_frame(ts=10.0), make_frame(ts=9.0)],    # 时间戳逆序（span<0）
            _frames(3, fps=1000.0),                       # 带外（>60）
            _frames(3, fps=0.1),                          # 带外（<1）
        ],
    )
    def test_degenerate_segments_fall_back(self, frames):
        assert _encode.effective_fps(frames) == 15.0

    def test_duration_is_frames_over_fps_not_ts_span(self):
        """EXTINF 比首末帧跨度多一个帧间隔 —— 末帧自身的显示时长。"""
        frames = _frames(15, fps=15.0)
        fps = _encode.effective_fps(frames)
        span = frames[-1].timestamp - frames[0].timestamp
        assert _encode.media_duration(len(frames), fps) == pytest.approx(span + 1 / 15)


# ---------------------------------------------------------------------------
# insert_segment：事务不变式（T3）
# ---------------------------------------------------------------------------


class TestInsertSegment:
    def test_raw_insert_produces_the_full_set(self, tmp_storage, fake_pipeline):
        ref = hls.insert_segment(RUN, "raw", _frames())
        assert ref == _layout.SegmentRef("raw", 1_700_000)

        names = sorted(p.name for p in _hls_dir(tmp_storage).iterdir())
        assert names == [
            "raw_init.mp4",
            "raw_playlist.m3u8",
            "raw_segment_1700000.idx",
            "raw_segment_1700000.mp4",
        ]

    def test_run_root_holds_only_domain_dirs(self, tmp_storage, fake_pipeline):
        """域隔离的执行力：run 根下只有 `hls/`，没有文件。"""
        hls.insert_segment(RUN, "raw", _frames())
        assert [p.name for p in (tmp_storage / "1" / "2" / str(RUN_ID)).iterdir()] == ["hls"]

    def test_processed_track_writes_no_sidecar(self, tmp_storage, fake_pipeline):
        """processed 是渲染结果、离线不消费 —— 这条不对称是有意的。"""
        hls.insert_segment(RUN, "processed", _frames())
        assert not list(_hls_dir(tmp_storage).glob("*.idx"))

    def test_extinf_matches_frames_over_eff_fps(self, tmp_storage, fake_pipeline):
        hls.insert_segment(RUN, "raw", _frames())
        text = hls.playlist_path(RUN, "raw").read_text(encoding="utf-8")
        assert "#EXTINF:1.000,\nraw_segment_1700000.mp4\n" in text

    def test_sidecar_holds_every_frame_ts(self, tmp_storage, fake_pipeline):
        frames = _frames()
        ref = hls.insert_segment(RUN, "raw", frames)
        stored = _idx.read(hls.sidecar_path(RUN, ref))
        assert list(stored) == [f.timestamp for f in frames]

    def test_second_segment_tfdt_equals_accumulated_extinf(self, tmp_storage, fake_pipeline):
        """tfdt(N) = Σ EXTINF(0..N-1) —— 媒体轴严丝合缝的全部理由。"""
        first = hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        second = hls.insert_segment(RUN, "raw", _frames(start=1800.0))

        assert _read_tfdt(hls.segment_path(RUN, first)) == 0
        assert _read_tfdt(hls.segment_path(RUN, second)) == 90_000  # 1.000s × 90000

    def test_gap_in_wall_clock_leaves_no_gap_on_media_axis(self, tmp_storage, fake_pipeline):
        """墙钟上断流 100s，媒体轴上仍然接着放 —— 空隙只存在于文件名里。"""
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        hls.insert_segment(RUN, "raw", _frames(start=1701.0))
        third = hls.insert_segment(RUN, "raw", _frames(start=1801.0))
        assert _read_tfdt(hls.segment_path(RUN, third)) == 180_000

    def test_init_written_once_per_track(self, tmp_storage, fake_pipeline):
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        init = _layout.init_path(RUN, "raw")
        init.write_bytes(b"first-init-kept")
        hls.insert_segment(RUN, "raw", _frames(start=1701.0))
        assert init.read_bytes() == b"first-init-kept"

    # ── 入参 ────────────────────────────────────────────────────────────────

    def test_empty_frames_raises(self, tmp_storage, fake_pipeline):
        """空段不是"没事发生"，是调用方算错了批次。"""
        with pytest.raises(ValueError):
            hls.insert_segment(RUN, "raw", [])

    def test_unknown_track_raises_before_touching_disk(self, tmp_storage, fake_pipeline):
        with pytest.raises(ValueError):
            hls.insert_segment(RUN, "detection", _frames())
        assert not _hls_dir(tmp_storage).exists()

    # ── 失败即整体作废（W4）────────────────────────────────────────────────

    def test_stage_failure_publishes_nothing(self, tmp_storage, fake_pipeline):
        fake_pipeline.encode_error = OSError("boom")
        with pytest.raises(OSError):
            hls.insert_segment(RUN, "raw", _frames())

        # 域目录可以存在（create 早于编码），但里面一个产物都不能有
        assert list(_hls_dir(tmp_storage).iterdir()) == []

    def test_tfdt_patch_failure_aborts_the_whole_segment(self, tmp_storage, fake_pipeline, monkeypatch):
        """tfdt 没修好的段进了清单 = 静默覆盖前段，宁可整段作废、让它喊出来。"""
        hls.insert_segment(RUN, "raw", _frames(start=1700.0))
        monkeypatch.setattr(_fmp4, "patch_tfdt", lambda fragment, tick: False)

        with pytest.raises(RuntimeError):
            hls.insert_segment(RUN, "raw", _frames(start=1800.0))

        names = sorted(p.name for p in _hls_dir(tmp_storage).iterdir())
        assert "raw_segment_1800000.mp4" not in names
        assert "raw_segment_1800000.idx" not in names   # 作废早于 sidecar 落盘
        text = hls.playlist_path(RUN, "raw").read_text(encoding="utf-8")
        assert text.count("#EXTINF:") == 1                 # 前一段不受影响

    def test_retry_reuses_the_same_stage_key(self, tmp_storage, fake_pipeline):
        """W7：stage 名与产物同键，重试自然复用 —— 每段最多留一份残留。"""
        ref = _layout.SegmentRef("raw", 1_700_000)
        stage = _layout.stage_dir(RUN, ref)
        stage.mkdir(parents=True)
        (stage / "leftover.bin").write_bytes(b"from a crashed run")

        assert hls.insert_segment(RUN, "raw", _frames()) == ref
        assert not stage.exists()

    def test_sidecar_failure_does_not_sink_the_segment(self, tmp_storage, fake_pipeline, monkeypatch):
        """辅助索引写不进去，不该拿整段视频陪葬。"""
        def boom(path, timestamps):
            raise OSError("read-only")

        monkeypatch.setattr(_idx, "write", boom)
        ref = hls.insert_segment(RUN, "raw", _frames())

        assert hls.segment_path(RUN, ref).exists()
        assert not hls.sidecar_path(RUN, ref).exists()
        assert "#EXTINF:" in hls.playlist_path(RUN, "raw").read_text(encoding="utf-8")

    def test_tracks_do_not_collide(self, tmp_storage, fake_pipeline):
        """两轨各写各的清单与段名，同一时刻插两轨互不影响。"""
        raw = hls.insert_segment(RUN, "raw", _frames())
        processed = hls.insert_segment(RUN, "processed", _frames())
        assert raw.ts_ms == processed.ts_ms
        assert hls.segment_path(RUN, raw) != hls.segment_path(RUN, processed)
        for track in ("raw", "processed"):
            assert hls.playlist_path(RUN, track).read_text(encoding="utf-8").count("#EXTINF:") == 1


# ---------------------------------------------------------------------------
# 解码：两级裁剪与轨道契约（seam —— 不起 ffmpeg）
#
# 段级 + 帧级裁剪是纯 searchsorted 数学，把 `_run_ffmpeg` 这个唯一的解码 I/O 边界换成
# 「按 sidecar 合成帧」，就能不依赖 ffmpeg 覆盖全部边界情形。真实解码（ts ↔ 像素是否
# 错配）由下面的 TestDecodeEndToEnd 验，两者互补。
# ---------------------------------------------------------------------------


_DEC_FPS = 15.0
_DEC_PER_SEG = 10
_DEC_N_SEG = 4
_DEC_BASE = 1786731122.204701


def _dec_ts(gid: int) -> float:
    """全局帧号 → ts。与真实链路同款：**非等距**（带确定性抖动）。

    等距 ts 会让「按 ts 找帧号」退化成除法，掩盖 searchsorted 的边界错。
    """
    return _DEC_BASE + gid / _DEC_FPS + 0.004 * np.sin(gid * 1.7)


def _dec_frames(seg_index: int, size=(16, 16)):
    return [
        make_frame(ts=_dec_ts(seg_index * _DEC_PER_SEG + i), shape=(*size, 3))
        for i in range(_DEC_PER_SEG)
    ]


@pytest.fixture
def decodable(tmp_storage, fake_pipeline):
    """4 段真 sidecar（段文件是假 fragment —— 解码边界被 seam 换掉，不碰那些字节）。"""
    for s in range(_DEC_N_SEG):
        hls.insert_segment(RUN, "raw", _dec_frames(s))
    return tmp_storage


@pytest.fixture
def fake_decode(monkeypatch):
    """把解码 I/O 边界换成「按 sidecar 合成帧」—— 真实 `_run_ffmpeg` 的契约就是这个。

    返回调用记录 `(段名, k_start, k_end)`，用来验段级裁剪**确实只碰了该碰的段**：
    只断言产出的 ts 对，漏不掉「多起了几次 ffmpeg」这类只体现在耗时上的错。
    """
    calls = []

    def _fake(run, ref, sidecar, k_start, k_end, width, height):
        calls.append((_layout.segment_name(ref), k_start, k_end))
        for k in range(k_start, k_end + 1):
            yield make_frame(ts=float(sidecar[k]), shape=(height, width, 3))

    monkeypatch.setattr(_decode, "_run_ffmpeg", _fake)
    return calls


def _ts_out(**kwargs):
    return [f.timestamp for f in hls.iter_frames(RUN, width=2, height=2, **kwargs)]


class TestSegmentLevelTrim:
    def test_full_sweep_includes_last_segment(self, decodable, fake_decode):
        """默认区间必须含末段全部帧 —— 段起始数组的末元素是**末段段首**，
        拿它当时间轴末端会把末段砍到只剩第一帧。"""
        assert _ts_out() == [_dec_ts(g) for g in range(_DEC_N_SEG * _DEC_PER_SEG)]

    def test_start_inside_segment_keeps_that_segment(self, decodable, fake_decode):
        """起点落在段中部：包含它的那一段不能被跳过。"""
        g = _DEC_PER_SEG + 4
        assert _ts_out(start_ts=_dec_ts(g), end_ts=_dec_ts(g + 3)) == [
            _dec_ts(k) for k in range(g, g + 4)
        ]

    def test_start_exactly_on_segment_first_frame(self, decodable, fake_decode):
        """起点恰为段首帧：文件名 ts_ms 向下取整 → start*1000 > ts_ms，
        用 side='left' 会连这一段一起跳过。"""
        g = 2 * _DEC_PER_SEG
        assert _ts_out(start_ts=_dec_ts(g), end_ts=_dec_ts(g + 2)) == [
            _dec_ts(k) for k in range(g, g + 3)
        ]

    def test_cross_segment_range_touches_only_needed_segments(self, decodable, fake_decode):
        g0, g1 = _DEC_PER_SEG + 6, 3 * _DEC_PER_SEG + 2
        assert _ts_out(start_ts=_dec_ts(g0), end_ts=_dec_ts(g1)) == [
            _dec_ts(k) for k in range(g0, g1 + 1)
        ]
        assert len(fake_decode) == 3            # 首段不入选，不该为它起解码

    def test_range_entirely_after_last_frame(self, decodable, fake_decode):
        last = _dec_ts(_DEC_N_SEG * _DEC_PER_SEG - 1)
        assert _ts_out(start_ts=last + 50, end_ts=last + 100) == []

    def test_start_before_first_segment_clamps_to_head(self, decodable, fake_decode):
        assert _ts_out(start_ts=_DEC_BASE - 100, end_ts=_dec_ts(2)) == [
            _dec_ts(0), _dec_ts(1), _dec_ts(2)
        ]

    def test_no_segments_yields_nothing(self, tmp_storage, fake_decode):
        assert _ts_out() == []


class TestFrameLevelTrim:
    def _ref(self, seg_index: int) -> _layout.SegmentRef:
        return _layout.SegmentRef("raw", hls.ts_to_ms(_dec_ts(seg_index * _DEC_PER_SEG)))

    def _seg_out(self, seg_index: int, **kwargs):
        frames = hls.read_segment(RUN, self._ref(seg_index), width=2, height=2, **kwargs)
        return [f.timestamp for f in frames]

    def test_range_between_two_frames_is_empty(self, decodable, fake_decode):
        """区间完全落在两帧之间：k_start > k_end，不该"就近"给一帧。"""
        mid = (_dec_ts(3) + _dec_ts(4)) / 2
        lo, hi = mid - 1e-6, mid + 1e-6
        assert self._seg_out(0, start_ts=lo, end_ts=hi) == []

    def test_single_frame_range(self, decodable, fake_decode):
        assert self._seg_out(0, start_ts=_dec_ts(5), end_ts=_dec_ts(5)) == [_dec_ts(5)]

    def test_seam_adjacent_frames_across_segments(self, decodable, fake_decode):
        """跨段接缝的相邻两帧：一帧在前段末、一帧在后段首，都不能丢。"""
        g = _DEC_PER_SEG - 1
        assert _ts_out(start_ts=_dec_ts(g), end_ts=_dec_ts(g + 1)) == [
            _dec_ts(g), _dec_ts(g + 1)
        ]

    def test_missing_sidecar_skips_that_segment_only(self, decodable, fake_decode):
        """缺 .idx 跳过该段、不打断整条迭代 —— 一个辅助索引不该让前后所有段一起读不了。"""
        hls.sidecar_path(RUN, self._ref(1)).unlink()

        got = _ts_out()

        assert got == [
            _dec_ts(g)
            for g in range(_DEC_N_SEG * _DEC_PER_SEG)
            if not (_DEC_PER_SEG <= g < 2 * _DEC_PER_SEG)
        ]
        assert len(fake_decode) == _DEC_N_SEG - 1   # 缺索引的那段根本没起解码


class TestDecodeTrackContract:
    def test_read_segment_rejects_processed(self, decodable, fake_decode):
        """processed 不落 sidecar 是有意的不对称：反查要的是原始帧。

        必须是 **ValueError 而不是静默零帧** —— 「这条路不通」与「这段没数据」是两回事。

        **刻意不 `list()`**：校验要在调用那一行就发生，不能潜伏到循环深处才炸。
        `read_segment` 自己不是生成器（只把 `_run_ffmpeg` 的生成器返回出去）正是为此，
        改成 `def ... yield` 会让这条红。
        """
        ref = _layout.SegmentRef("processed", hls.ts_to_ms(_dec_ts(0)))
        with pytest.raises(ValueError, match="raw"):
            hls.read_segment(RUN, ref, width=2, height=2)

    def test_iter_frames_has_no_track_parameter(self, decodable, fake_decode):
        """解码恒为 raw：给了 track 参数就得回答"processed 传进来怎么办"。"""
        with pytest.raises(TypeError):
            list(hls.iter_frames(RUN, "raw", width=2, height=2))

    @pytest.mark.parametrize("missing", ["width", "height"])
    def test_resolution_has_no_default(self, decodable, fake_decode, missing):
        """规范设计约束 5：涉及正确性的参数不给默认值。漏传静默走 640×480 会在下游
        变成 train-serve skew，那是查不出来的那一档错。"""
        kwargs = {"width": 2, "height": 2}
        kwargs.pop(missing)
        with pytest.raises(TypeError):
            list(hls.iter_frames(RUN, **kwargs))


class TestDecodeCommand:
    def test_keeps_the_frame_index_contract(self, tmp_storage):
        """段内帧号 = sidecar 下标，全靠这条命令的三个特征撑着。

        写错**不报错**：帧号原点一漂，反查回来的是错帧，而位级 ts 比较会把它当
        「没找到」抛 ValueError —— 错因指向完全错误的方向。
        """
        cmd = _decode._build_cmd(RunIdentity(1, 2, 9), _layout.SegmentRef("raw", 42), 3, 7, 64, 48)
        source = cmd[cmd.index("-i") + 1]

        assert "-ss" not in cmd                      # 按时间 seek 会让 n 的原点漂掉
        assert source.startswith("concat:")          # 不拼 init 解不开 fragment
        assert "raw_init.mp4" in source

        vf = cmd[cmd.index("-vf") + 1]
        # select 必须在 scale 之前：反过来会把注定被丢弃的帧也缩放一遍
        assert vf.index("select=") < vf.index("scale=")
        assert "between(n\\,3\\,7)" in vf            # 按帧号选，不是按时间

    def test_uses_the_raw_track_init(self, tmp_storage):
        """两轨各有各的 EXT-X-MAP，拿错 init 解出来的是另一条轨的画面。"""
        run = RunIdentity(1, 2, 9)
        cmd = _decode._build_cmd(run, _layout.SegmentRef("raw", 42), 0, 0, 8, 8)
        source = cmd[cmd.index("-i") + 1]

        assert str(_layout.init_path(run, "raw")) in source
        assert str(_layout.init_path(run, "processed")) not in source
        assert str(hls.segment_path(run, _layout.SegmentRef("raw", 42))) in source


# ---------------------------------------------------------------------------
# 端到端（T4：唯一依赖外部二进制的一档）
# ---------------------------------------------------------------------------


def _external_tools_available() -> bool:
    return Path(settings.ffmpeg_path).exists()


@pytest.mark.skipif(not _external_tools_available(), reason="需要项目自带 ffmpeg")
class TestInsertSegmentEndToEnd:
    """真 ffmpeg 跑两段，断言产物确实是 HLS 能放的东西。"""

    def test_two_real_segments(self, tmp_storage):
        first = hls.insert_segment(RUN, "raw", _frames(start=1700.0, size=(64, 64)))
        second = hls.insert_segment(RUN, "raw", _frames(start=1800.0, size=(64, 64)))

        # 是 fragment（styp + sidx + moof + mdat）不是自带 moov 的整块 mp4 ——
        # 后者喂给 hls.js 会 fragParsingError，这正是要转这一道的理由
        fragment = hls.segment_path(RUN, second)
        head = fragment.read_bytes()
        assert head[4:8] == b"styp" and b"moof" in head
        assert _layout.init_path(RUN, "raw").read_bytes()[4:8] == b"ftyp"

        # 三条时间线对齐：tfdt(1) = EXTINF(0) × 90000，两段各 15 帧 @15fps → 各 1.000s
        playlist = hls.playlist_path(RUN, "raw").read_text(encoding="utf-8")
        assert playlist.count("#EXTINF:1.000,") == 2
        assert _read_tfdt(hls.segment_path(RUN, first)) == 0
        assert _read_tfdt(fragment) == _fmp4.seconds_to_ticks(1.0)

        # sidecar 与帧一一对应
        assert list(_idx.read(hls.sidecar_path(RUN, first))) == [
            f.timestamp for f in _frames(start=1700.0)
        ]
        assert not list(_hls_dir(tmp_storage).glob(".stage_*"))

    def test_missing_ffmpeg_aborts_without_publishing(self, tmp_storage, monkeypatch):
        """D5：外部工具是运行时依赖 —— 缺二进制在写入时才炸，且什么都不留下。"""
        monkeypatch.setattr(settings, "ffmpeg_path", "definitely-not-ffmpeg")
        with pytest.raises((FileNotFoundError, OSError, subprocess.SubprocessError)):
            hls.insert_segment(RUN, "raw", _frames(size=(64, 64)))
        assert list(_hls_dir(tmp_storage).iterdir()) == []


class TestEncodeInputGuard:
    def test_mixed_frame_sizes_rejected_before_spawning(self, tmp_path, monkeypatch):
        """rawvideo 按首帧尺寸切帧：混入异尺寸帧会让整段错位，必须在起 ffmpeg 前拒掉。"""
        monkeypatch.setattr(settings, "ffmpeg_path", "definitely-not-ffmpeg")
        frames = _frames(2, size=(16, 16)) + _frames(1, start=1800.0, size=(8, 8))
        with pytest.raises(ValueError):
            _fmp4.encode(tmp_path, frames, 15.0)


@pytest.mark.skipif(not _external_tools_available(), reason="需要项目自带 ffmpeg")
class TestEncodeStdinEndToEnd:
    def test_non_contiguous_frames_encode(self, tmp_path):
        """渲染/切片产出的帧可能是非连续视图，写 stdin 前要变连续，否则 rawvideo 字节错乱。"""
        base = np.zeros((64, 128, 3), dtype=np.uint8)
        frames = [Frame(timestamp=1700.0 + i / 15.0, frame=base[:, :64]) for i in range(15)]
        fragment, init = _fmp4.encode(tmp_path, frames, 15.0)
        assert fragment.exists() and init.exists()

    def test_ffmpeg_failure_raises_with_stderr_and_does_not_hang(self, tmp_path):
        """奇数宽度 yuv420p 编码失败：ffmpeg 提前退出时写端不能卡住，错误带 stderr 上抛。"""
        frames = _frames(15, size=(64, 63))
        with pytest.raises(subprocess.CalledProcessError) as exc:
            _fmp4.encode(tmp_path, frames, 15.0)
        assert exc.value.stderr

    def test_timeout_kills_ffmpeg(self, tmp_path, monkeypatch):
        """超时必须杀掉 ffmpeg 并上抛，不能卡在写 stdin 上。

        帧数只需让总字节远超管道缓冲（这里 ~2MB ≫ 64KB）即可让写端阻塞。
        """
        monkeypatch.setattr(_fmp4, "_TIMEOUT_S", 0.001)
        with pytest.raises(subprocess.TimeoutExpired):
            _fmp4.encode(tmp_path, _frames(30, size=(240, 320)), 15.0)


@pytest.mark.skipif(not _external_tools_available(), reason="需要项目自带 ffmpeg")
class TestDecodeEndToEnd:
    """真 ffmpeg 编码 + 解码跑一遍 —— **段级往返闭合到内存对象**（规范 §7.8）。

    帧内中心色块编码 frame_id（三通道各 4 bit、每阶 17 阶距，抗两道有损压缩）。
    **这是唯一能抓「ts ↔ 像素错配」的手段**：只比 ts 的话，帧号整体平移一位照样全绿，
    而那正是解码命令写错时的表现。
    """

    SIZE = 64

    def _id_frame(self, gid: int) -> np.ndarray:
        """中心色块 = gid 的 12 bit（BGR 各 4 bit）。块够大、阶距够粗才扛得住压缩。"""
        img = np.zeros((self.SIZE, self.SIZE, 3), dtype=np.uint8)
        q = self.SIZE // 4
        img[q:-q, q:-q] = [
            (gid & 0xF) * 17,
            ((gid >> 4) & 0xF) * 17,
            ((gid >> 8) & 0xF) * 17,
        ]
        return img

    def _read_id(self, frame: np.ndarray) -> int:
        c = self.SIZE // 2
        b, g, r = frame[c - 4 : c + 4, c - 4 : c + 4].reshape(-1, 3).mean(axis=0)
        return (
            (int(round(float(b) / 17)) & 0xF)
            | ((int(round(float(g) / 17)) & 0xF) << 4)
            | ((int(round(float(r) / 17)) & 0xF) << 8)
        )

    def _write_segment(self, seg_index: int):
        frames = [
            Frame(
                timestamp=_dec_ts(seg_index * _DEC_PER_SEG + i),
                frame=self._id_frame(seg_index * _DEC_PER_SEG + i),
            )
            for i in range(_DEC_PER_SEG)
        ]
        return hls.insert_segment(RUN, "raw", frames), frames

    def test_segment_roundtrip_is_frame_exact(self, tmp_storage):
        """`read_segment` 是 `insert_segment` 的逆运算：交出去的帧序列，原样回来。"""
        ref, written = self._write_segment(0)

        got = list(hls.read_segment(RUN, ref, width=self.SIZE, height=self.SIZE))

        # ts **位级**相等（sidecar 存 float64 原值），不是近似 —— 离线反查按 `==` 配帧
        assert [f.timestamp for f in got] == [f.timestamp for f in written]
        # 像素与 ts 没有错位：第 k 帧的画面确实是第 k 帧的画面
        assert [self._read_id(f.frame) for f in got] == list(range(_DEC_PER_SEG))

    def test_iter_frames_spans_segments_in_order(self, tmp_storage):
        for s in range(2):
            self._write_segment(s)

        got = list(hls.iter_frames(RUN, width=self.SIZE, height=self.SIZE))

        assert [self._read_id(f.frame) for f in got] == list(range(2 * _DEC_PER_SEG))
        assert [f.timestamp for f in got] == [_dec_ts(g) for g in range(2 * _DEC_PER_SEG)]

    def test_range_trim_lands_on_the_right_frames(self, tmp_storage):
        """帧级裁剪取的是**那几帧本身**，不是"附近几帧"。"""
        for s in range(2):
            self._write_segment(s)
        lo, hi = _DEC_PER_SEG - 2, _DEC_PER_SEG + 1   # 跨段接缝，两侧各两帧

        got = list(hls.iter_frames(RUN, width=self.SIZE, height=self.SIZE,
            start_ts=_dec_ts(lo), end_ts=_dec_ts(hi),
        ))

        assert [self._read_id(f.frame) for f in got] == list(range(lo, hi + 1))

    def test_returned_frames_are_writable_and_independent(self, tmp_storage):
        """下游要对帧做 cv2 原地操作。`np.frombuffer` 出来的数组本身只读，且复用
        buffer 会就地改写调用方手里的上一帧 —— 两条都靠"逐帧新建 bytearray"兜住。"""
        ref, _ = self._write_segment(0)

        got = list(hls.read_segment(RUN, ref, width=self.SIZE, height=self.SIZE))

        got[0].frame[0, 0, 0] = 255          # 只读的话这里 ValueError
        assert got[1].frame[0, 0, 0] != 255  # 共享 buffer 的话这里也会变成 255

    def test_processed_segment_is_refused_not_silently_empty(self, tmp_storage):
        """processed 真实落盘后照样拒绝 —— 它有段文件、没 sidecar，正是最容易
        被当成"这段没数据"的情形。"""
        ref = hls.insert_segment(RUN, "processed", [
            Frame(timestamp=_dec_ts(i), frame=self._id_frame(i)) for i in range(_DEC_PER_SEG)
        ])
        assert hls.segment_path(RUN, ref).exists()

        with pytest.raises(ValueError, match="raw"):
            hls.read_segment(RUN, ref, width=self.SIZE, height=self.SIZE)
