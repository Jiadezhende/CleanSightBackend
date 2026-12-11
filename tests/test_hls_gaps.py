"""断流判定：`_timeline.GAP_THRESHOLD_MS` / `TrackMeta.gap_total_ms` / 内部 `first_gap`。

判据归 `app/storage/hls/_timeline.py`：区间导出靠它拒绝跨真实断流的区间，轨道快照靠它报
`gap_total_ms`——同一份判定，两条消费路径。逐缺口不对外公开，故这里直接测试包内 primitives。

媒体轴本身的用例在同目录的 `tests/test_storage_hls.py`；这里只钉阈值这一条判断。
"""

import pytest

from app.storage.hls import Track
from app.storage import hls
from app.storage.hls import _timeline
from factories import make_run, seed_hls_segments

TASK_ID = 1
STEP_ID = 1
TS0 = 1_700_000_000_000            # 首段墙钟起点（epoch ms）
GAP_THRESHOLD_MS = _timeline.GAP_THRESHOLD_MS


def _seed(items, **kw):
    return seed_hls_segments(TASK_ID, STEP_ID, items, **kw)


def _load(track=Track.RAW):
    return hls.query_track(make_run(TASK_ID, STEP_ID), track)


def _timeline_for(meta=None):
    return hls.build_timeline(meta or _load())


def _contiguous(n: int, extinf_s: float = 10.0):
    """n 个首尾相接的段（墙钟间隔 = EXTINF，即无空洞）。"""
    step_ms = int(extinf_s * 1000)
    return [(TS0 + i * step_ms, extinf_s) for i in range(n)]


def _with_gap(gap_s: float, extinf_s: float = 10.0):
    """两段，中间隔着 `gap_s` 秒的空洞。"""
    second = TS0 + int((extinf_s + gap_s) * 1000)
    return [(TS0, extinf_s), (second, extinf_s)]


class TestGaps:
    """`gap = 下一段起点 − (本段起点 + EXTINF)`，阈值 `GAP_THRESHOLD_MS`。"""

    def test_systematic_fps_drift_has_no_gap(self, tmp_storage):
        """每段墙钟跨度都 >10s（真实 fps < raw_fps 的系统漂移）→ EXTINF 同步变长 → 无空洞。"""
        items, ts = [], TS0
        for extinf in (10.6, 10.83, 10.7, 10.9):
            items.append((ts, extinf))
            ts += int(extinf * 1000)
        _seed(items)

        assert _timeline.first_gap(_timeline_for()) is None
        assert _load().gap_total_ms == 0

    @pytest.mark.parametrize("gap_ms", [0, 100, GAP_THRESHOLD_MS])
    def test_at_or_below_threshold_passes(self, tmp_storage, gap_ms):
        _seed(_with_gap(gap_ms / 1000))
        assert _timeline.first_gap(_timeline_for()) is None
        assert _load().gap_total_ms == 0

    def test_just_over_threshold_is_a_gap(self, tmp_storage):
        """钉住边界，免得阈值被悄悄放大。"""
        _seed(_with_gap((GAP_THRESHOLD_MS + 100) / 1000))

        gap = _timeline.first_gap(_timeline_for())

        assert gap is not None and gap[2] == GAP_THRESHOLD_MS + 100
        assert _load().gap_total_ms == GAP_THRESHOLD_MS + 100

    def test_reports_the_exact_gap_and_the_two_segments(self, tmp_storage):
        _seed(_with_gap(20.0))

        cur, nxt, gap_ms = _timeline.first_gap(_timeline_for())

        assert gap_ms == 20_000
        assert cur.segment.start_ms == TS0
        assert nxt.segment.start_ms == TS0 + 30_000

    def test_total_gap_sums_every_hole(self, tmp_storage):
        _seed([
            (TS0, 10.0),
            (TS0 + 30_000, 10.0),        # 空洞 20s
            (TS0 + 45_000, 10.0),        # 空洞 5s
        ])

        assert _load().gap_total_ms == 25_000

    def test_total_gap_is_zero_when_contiguous(self, tmp_storage):
        """零断流必须算出 0 —— 不能用「墙钟跨度 − Σ EXTINF」凑。"""
        _seed(_contiguous(4))
        assert _load().gap_total_ms == 0
        assert _timeline.first_gap(_timeline_for()) is None

    def test_total_gap_ignores_sub_threshold_jitter(self, tmp_storage):
        _seed(_with_gap(0.3))
        assert _load().gap_total_ms == 0

    def test_only_looks_inside_the_window(self, tmp_storage):
        """窗口之外的断流与这段区间的内容无关，不该牵连它。"""
        _seed([
            (TS0, 10.0),
            (TS0 + 10_000, 10.0),
            (TS0 + 40_000, 10.0),        # ← 与上一段之间有 20s 空洞
            (TS0 + 50_000, 10.0),
        ])
        tl = _timeline_for()

        assert _timeline.first_gap(tl._select(0, 20_000)) is None
        assert _timeline.first_gap(tl._select(20_000, 40_000)) is None
        assert _timeline.first_gap(tl._select(0, 40_000)) is not None

    def test_gap_total_matches_internal_first_gap_on_the_same_snapshot(self, tmp_storage):
        """`TrackMeta.gap_total_ms` 与内部 first_gap 必须同源。"""
        _seed(_with_gap(20.0))
        meta = _load()
        gap = _timeline.first_gap(_timeline_for(meta))
        assert gap is not None
        assert meta.gap_total_ms == gap[2]
