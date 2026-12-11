"""run 目录：`runs.allocate` / `runs.query`，以及域读写口收 `RunIdentity` 的落位与建目录边界。"""

import dataclasses

import numpy as np
import pytest

from factories import make_frame
from app.storage.hls import Track
from app.types.detection import DetectorOutput, FrameDetection
from app.types.run import RunIdentity
from app.types.temporal import LabelProbs, TemporalSegment
from app.storage import hls, inference, runs
from app.storage.hls import _layout


def _fd(ts):
    return FrameDetection(ts=ts, by_source={"s": DetectorOutput(boxes=[], metadata={}, timestamp=ts)})


def _seg():
    return TemporalSegment(producer="p", label="a", start=0.0, end=1.0)


def _probs():
    return LabelProbs(ts=np.array([1.0]), probs=np.array([[1.0]]), labels=("a",))


# ---------------------------------------------------------------------------
# RunIdentity
# ---------------------------------------------------------------------------


class TestRunIdentity:
    def test_value_equality_and_hashable(self):
        assert RunIdentity(1, 2, 3) == RunIdentity(1, 2, 3)
        assert len({RunIdentity(1, 2, 3), RunIdentity(1, 2, 3)}) == 1
        assert RunIdentity(1, 2, 3) != RunIdentity(1, 2, 4)

    def test_frozen(self):
        with pytest.raises(dataclasses.FrozenInstanceError):
            RunIdentity(1, 2, 3).run_id = 4


# ---------------------------------------------------------------------------
# allocate
# ---------------------------------------------------------------------------


class TestAllocate:
    def test_creates_run_dir_under_step(self, tmp_storage):
        run = runs.allocate(1, 2)
        assert (run.task_id, run.step_id) == (1, 2)
        assert (tmp_storage / "1" / "2" / str(run.run_id)).is_dir()

    def test_run_id_is_epoch_milliseconds_now(self, tmp_storage, monkeypatch):
        monkeypatch.setattr(runs.time, "time_ns", lambda: 1_700_000_000_123_456_789)
        assert runs.allocate(1, 2).run_id == 1_700_000_000_123

    def test_strictly_increasing_even_if_clock_stalls_or_goes_back(self, tmp_storage, monkeypatch):
        clock = iter([5_000_000, 5_000_000, 1_000_000])
        monkeypatch.setattr(runs.time, "time_ns", lambda: next(clock) * 1_000_000)
        ids = [runs.allocate(1, 2).run_id for _ in range(3)]
        assert ids == [5_000_000, 5_000_001, 5_000_002]

    def test_non_numeric_dirs_are_not_run_ids(self, tmp_storage, monkeypatch):
        (tmp_storage / "1" / "2" / "hls").mkdir(parents=True)
        monkeypatch.setattr(runs.time, "time_ns", lambda: 7_000_000)
        assert runs.allocate(1, 2).run_id == 7

    def test_steps_are_independent(self, tmp_storage, monkeypatch):
        monkeypatch.setattr(runs.time, "time_ns", lambda: 7_000_000)
        assert runs.allocate(1, 2).run_id == 7
        assert runs.allocate(1, 3).run_id == 7


# ---------------------------------------------------------------------------
# query
# ---------------------------------------------------------------------------


def _alloc(monkeypatch, task, step, run_id):
    monkeypatch.setattr(runs.time, "time_ns", lambda: run_id * 1_000_000)
    run = runs.allocate(task, step)
    assert run.run_id == run_id
    return run


class TestQuery:
    def test_named_existing_run(self, tmp_storage, monkeypatch):
        run = _alloc(monkeypatch, 1, 2, 10)
        # 点名要的就是它：空 run 也返回，不做可见判断
        assert runs.query(1, 2, 10) == run

    def test_named_missing_run_is_none(self, tmp_storage, monkeypatch):
        _alloc(monkeypatch, 1, 2, 10)
        assert runs.query(1, 2, 11) is None
        assert runs.query(9, 9, 10) is None

    def test_default_is_latest_visible(self, tmp_storage, monkeypatch):
        old = _alloc(monkeypatch, 1, 2, 10)
        inference.append_detections(old, [_fd(1.0)])
        mid = _alloc(monkeypatch, 1, 2, 20)
        inference.append_detections(mid, [_fd(2.0)])
        _alloc(monkeypatch, 1, 2, 30)   # 最新但还没产物：不可见

        assert runs.query(1, 2) == mid

    @pytest.mark.parametrize("track", [Track.RAW, Track.PROCESSED])
    def test_registered_segment_makes_a_run_visible(self, tmp_storage, monkeypatch, track):
        run = _alloc(monkeypatch, 1, 2, 10)
        hls_dir = _layout.init_path(run, track).parent
        hls_dir.mkdir()
        playlist = _layout.segment_index_path(run, track)
        playlist.write_text("")
        assert runs.query(1, 2) is None           # 只有清单头、没有条目不算
        playlist.write_text('{"start_ms":1700000000000,"duration_ms":10000}\n')
        assert runs.query(1, 2) == run

    def test_no_visible_run_is_none(self, tmp_storage, monkeypatch):
        assert runs.query(1, 2) is None
        _alloc(monkeypatch, 1, 2, 10)
        assert runs.query(1, 2) is None


# ---------------------------------------------------------------------------
# 域读写口收 RunIdentity：落位 + 写者不建 run 目录
# ---------------------------------------------------------------------------


class TestRunKeyedPorts:
    def test_inference_products_land_in_run_dir(self, tmp_storage, monkeypatch):
        run = _alloc(monkeypatch, 1, 2, 10)
        inference.append_detections(run, [_fd(1.0)])
        inference.write_temporal(run, [_seg()])
        inference.write_label_probs(run, _probs())

        d = tmp_storage / "1" / "2" / "10" / "inference"
        assert sorted(p.name for p in d.iterdir()) == ["detections.jsonl", "label_probs.npz", "temporal.jsonl"]
        assert [f.ts for f in inference.read_detections(run)] == [1.0]
        assert [f.label for f in inference.read_temporal(run)] == ["a"]
        assert inference.read_label_probs(run).labels == ("a",)

    def test_runs_do_not_see_each_other(self, tmp_storage, monkeypatch):
        a = _alloc(monkeypatch, 1, 2, 10)
        b = _alloc(monkeypatch, 1, 2, 20)
        inference.append_detections(a, [_fd(1.0)])
        assert inference.read_detections(b) == []

    def test_hls_paths_land_in_run_dir(self, tmp_storage):
        run = RunIdentity(1, 2, 10)
        base = tmp_storage / "1" / "2" / "10" / "hls"
        assert _layout.segment_path(run, Track.RAW, 5).parent == base
        assert _layout.init_path(run, Track.RAW).parent == base
        assert _layout.segment_index_path(run, Track.RAW).parent == base
        assert hls.query_track(run, Track.RAW).segments == ()

    @pytest.mark.parametrize("write", [
        lambda run: inference.append_detections(run, [_fd(1.0)]),
        lambda run: inference.write_temporal(run, [_seg()]),
        lambda run: inference.write_label_probs(run, _probs()),
        lambda run: hls.insert_segment(run, Track.RAW, [make_frame(ts=1.0), make_frame(ts=1.1)]),
    ], ids=["append_detections", "write_temporal", "write_label_probs", "insert_segment"])
    def test_write_to_missing_run_dir_fails_and_creates_nothing(self, tmp_storage, write):
        """run 已被回收（或从没分配过）：写入在文件系统层失败，不重建出僵尸目录。"""
        with pytest.raises(FileNotFoundError):
            write(RunIdentity(1, 2, 10))
        assert list(tmp_storage.iterdir()) == []

    def test_write_after_run_dir_removed_fails(self, tmp_storage, monkeypatch):
        from app.storage.utils import fs as _fs

        run = _alloc(monkeypatch, 1, 2, 10)
        inference.append_detections(run, [_fd(1.0)])
        assert _fs.remove(tmp_storage / "1" / "2") is _fs.Removed.REMOVED

        with pytest.raises(FileNotFoundError):
            inference.append_detections(run, [_fd(2.0)])
        assert not (tmp_storage / "1" / "2").exists()


# ---------------------------------------------------------------------------
# 读写口只收 RunIdentity
# ---------------------------------------------------------------------------


class TestPortsOnlyTakeRunIdentity:
    @pytest.mark.parametrize("call", [
        lambda: inference.read_detections(1, 2),
        lambda: inference.append_detections(1, 2, [_fd(1.0)]),
        lambda: inference.write_temporal(1, 2, [_seg()]),
        lambda: hls.query_track(1, 2, Track.RAW),
        lambda: hls.insert_segment(1, 2, Track.RAW, [make_frame(ts=1.0)]),
    ], ids=["read_detections", "append_detections", "write_temporal", "query_track", "insert_segment"])
    def test_task_step_pair_is_rejected(self, tmp_storage, call):
        with pytest.raises(TypeError):
            call()
        assert list(tmp_storage.iterdir()) == []


class TestSuccessor:
    def test_next_allocated_run_regardless_of_visibility(self, tmp_storage, monkeypatch):
        a = _alloc(monkeypatch, 1, 2, 10)
        b = _alloc(monkeypatch, 1, 2, 20)
        _alloc(monkeypatch, 1, 2, 30)
        _alloc(monkeypatch, 1, 3, 15)            # 别的 step 不算
        assert runs.successor(a) == 20
        assert runs.successor(b) == 30

    def test_latest_run_has_no_successor(self, tmp_storage, monkeypatch):
        assert runs.successor(_alloc(monkeypatch, 1, 2, 10)) is None


# ---------------------------------------------------------------------------
# query_latest_by_step / query_lifespan_ms
# ---------------------------------------------------------------------------


class TestQueryLatestByStep:
    def test_latest_visible_run_per_step_in_step_order(self, tmp_storage, monkeypatch):
        s3 = _alloc(monkeypatch, 1, 3, 10)
        inference.append_detections(s3, [_fd(1.0)])
        s1_old = _alloc(monkeypatch, 1, 1, 20)
        inference.append_detections(s1_old, [_fd(1.0)])
        s1_new = _alloc(monkeypatch, 1, 1, 30)
        inference.append_detections(s1_new, [_fd(2.0)])
        _alloc(monkeypatch, 1, 1, 40)                  # 最新但不可见：跳过它，不跳过这个 step

        assert runs.query_latest_by_step(1) == [s1_new, s3]

    def test_step_without_visible_run_is_left_out(self, tmp_storage, monkeypatch):
        _alloc(monkeypatch, 1, 1, 10)                  # 只有空 run
        s2 = _alloc(monkeypatch, 1, 2, 20)
        inference.append_detections(s2, [_fd(1.0)])

        assert runs.query_latest_by_step(1) == [s2]

    def test_other_tasks_do_not_leak_in(self, tmp_storage, monkeypatch):
        other = _alloc(monkeypatch, 2, 1, 10)
        inference.append_detections(other, [_fd(1.0)])
        assert runs.query_latest_by_step(1) == []

    def test_unknown_task_is_empty(self, tmp_storage):
        assert runs.query_latest_by_step(99) == []


class TestQueryLifespan:
    def test_bounded_by_the_next_allocated_run(self, tmp_storage, monkeypatch):
        a = _alloc(monkeypatch, 1, 2, 1_700_000_000_000)
        _alloc(monkeypatch, 1, 2, 1_700_000_060_000)
        assert runs.query_lifespan_ms(a) == (1_700_000_000_000, 1_700_000_060_000)

    def test_latest_run_is_open_ended(self, tmp_storage, monkeypatch):
        a = _alloc(monkeypatch, 1, 2, 1_700_000_000_000)
        assert runs.query_lifespan_ms(a) == (1_700_000_000_000, None)
