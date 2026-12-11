"""`app.services.recording`：按 run 打包落盘任务 + 取帧顺序 + 取帧锁。

格式怎么落盘不在这里测（那是 `test_storage_hls.py`）。这里只钉**编排**：

1. **按 run 落盘**——每批产物写进提交时 `cq.run` 指向的 run。同 step 重启后旧一代迟到的段
   写进它自己的 run，不丢、不串进新 run。
2. **打包与拒收**——未绑定 run、空批、队列未起 / 满，直接拒收不入队。
3. **取帧锁**——sweeper / 断流 flush / 拆除 flush 三条取帧路径串行，入队序即 ts 序。

主体用例把队列换成同步执行的替身、把 `hls` 换成记录调用的替身，因此不碰线程、不碰
cv2/ffmpeg，全部毫秒级。末尾一条端到端跑真队列 + 真 `storage.hls`，缺外部工具时 skip。
"""

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import factories
from app.storage.hls import Track
from app.types.run import RunIdentity
from app.services.session.topics import DETECTIONS, PROCESSED, RAW
from app.services.recording import service as recording_service_module
from app.services.recording.sweep_worker import SegmentSweeper
from app.services.recording.config import RecordingConfig
from app.services.recording.service import RecordingService
from app.settings import settings


# ---------------------------------------------------------------------------
# 替身
# ---------------------------------------------------------------------------


class _FakeFrameChannel:
    """帧 Fifo 替身：`take(n)` 依次弹出预置的整段，`drain(until_ts)` 按栅栏取残帧。"""

    def __init__(self, cq, track):
        self._cq = cq
        self._track = track

    def take(self, n):
        segs = getattr(self._cq, f"{self._track.value}_segments")
        return segs.pop(0) if segs else None

    def drain(self, until_ts=None):
        attr = f"{self._track.value}_residual"
        left, out = _split_at_fence(getattr(self._cq, attr), until_ts)
        setattr(self._cq, attr, left)
        return out


class _FakeDetectionsChannel:
    def __init__(self, cq):
        self._cq = cq

    def drain(self, until_ts=None):
        out, self._cq.detections = list(self._cq.detections), []
        return out


class FakeCQ:
    """够用的 session 替身：`info.run` 身份 + 按 topic 取段 / drain 残帧。`bound=False` 造未绑定 run 的。

    段长不在替身上：recording 现取 client 配置的段长，要改用 `topic_sizes(ca_segment_len=…)`。
    """

    def __init__(self, task_id=1, step_id=2, name="cq", run_id=1, run=None, bound=True):
        if run is None and bound:
            run = RunIdentity(task_id, step_id, run_id)
        self.run = run
        self.info = SimpleNamespace(run=run)
        self.name = name
        self.raw_segments = []          # RAW.take 依次弹出
        self.processed_segments = []    # PROCESSED.take 依次弹出
        self.raw_residual = []          # RAW.drain 按栅栏取走
        self.processed_residual = []    # PROCESSED.drain 按栅栏取走
        self.detections = []            # DETECTIONS.drain 一次性取走
        self._channels = {
            RAW: _FakeFrameChannel(self, Track.RAW),
            PROCESSED: _FakeFrameChannel(self, Track.PROCESSED),
            DETECTIONS: _FakeDetectionsChannel(self),
        }

    def channel(self, topic):
        return self._channels[topic]

    def __repr__(self):                 # 让失败信息可读
        return f"<FakeCQ {self.name} run={self.run}>"



def _split_at_fence(residual, until_ts):
    """复刻帧队列 drain 的栅栏语义：`None` 全取，否则只取队首前缀。

    返回 `(留下的, 取走的)`。
    """
    if until_ts is None:
        return [], list(residual)
    cut = 0
    while cut < len(residual) and residual[cut].timestamp <= until_ts:
        cut += 1
    return list(residual[cut:]), list(residual[:cut])


class FakeClients:
    """run 注册表（sweeper 从它取活跃 run）。"""

    def __init__(self, registry=None):
        self.registry = dict(registry or {})

    def get(self, task_id):
        return self.registry.get(task_id)

    def snapshot(self):
        return dict(self.registry)


class FakeHls:
    Track = Track
    """记录 `insert_segment` 的调用序与写到了哪个 run。"""

    def __init__(self):
        self.calls = []
        self.runs = []

    def ts_to_ms(self, ts):             # `_SegmentJob.label` 用得到
        return int(ts * 1000)

    def insert_segment(self, run, track, frames):
        self.calls.append(("insert", run.task_id, run.step_id, track, len(frames)))
        self.runs.append(run)

    @property
    def inserts(self):
        return [c for c in self.calls if c[0] == "insert"]


class FakeInference:
    """记录 `append_detections` 的调用序与写到了哪个 run（推理域的落盘替身）。"""

    def __init__(self):
        self.calls = []
        self.runs = []

    def append_detections(self, run, detections):
        self.calls.append(("append", run.task_id, run.step_id, len(detections)))
        self.runs.append(run)

    @property
    def appends(self):
        return [c for c in self.calls if c[0] == "append"]


class InlineQueue:
    """同步执行的队列替身：`submit` 当场把任务跑完，测试不必等线程。

    提交序即执行序这一点与真队列一致（都是 FIFO 单线程语义），所以用它测取帧顺序是
    等价的；真队列的线程行为另有一条用例覆盖。
    """

    def __init__(self, accept=True):
        self.accept = accept
        self.labels = []

    def submit(self, fn, *, label, timeout=1.0):
        self.labels.append(label)
        if not self.accept:
            return False
        fn()
        return True


@pytest.fixture
def fake_hls(monkeypatch):
    stub = FakeHls()
    monkeypatch.setattr(recording_service_module, "hls", stub)
    return stub


@pytest.fixture
def fake_inference(monkeypatch):
    stub = FakeInference()
    monkeypatch.setattr(recording_service_module, "inference", stub)
    return stub


@pytest.fixture
def live_service(fast_task_queue):
    """真队列、真线程的服务构造器（sweeper 间隔拉长，不自己跑）。队列轮询已调快，`stop()` 不白等。"""
    def build(clients) -> RecordingService:
        return RecordingService(
            config=RecordingConfig(sweep_interval_seconds=60.0), sessions=clients
        )
    return build


def _service(clients, *, accept=True) -> RecordingService:
    """一个装好两条同步队列的服务（不起线程）。"""
    svc = RecordingService(config=RecordingConfig(), sessions=clients)
    svc._hls_queue = InlineQueue(accept=accept)
    svc._detection_queue = InlineQueue(accept=accept)
    return svc


def _frames(n=3, start=1700.0):
    return [factories.make_frame(ts=start + i / 15.0) for i in range(n)]


# ---------------------------------------------------------------------------
# 按 run 落盘：每批产物写进提交时 cq.run 指向的 run
# ---------------------------------------------------------------------------


class TestRunIsolation:
    def test_segment_goes_to_the_cq_run(self, fake_hls):
        cq = FakeCQ(1, 2, run_id=5)
        svc = _service(FakeClients({1: cq}))

        assert svc.submit_segment(cq, Track.RAW, _frames()) is True

        assert fake_hls.runs == [cq.run]
        assert svc._hls_queue.labels == ["seg:1/2/5/raw@1700000"]

    def test_late_segment_of_the_old_generation_lands_in_its_own_run(self, fake_hls):
        """同 step 重启后，旧一代迟到的段写进旧 run（补全旧录像结尾），不丢、不写进新 run。"""
        old = FakeCQ(1, 2, run_id=5, name="A")
        new = FakeCQ(1, 2, run_id=6, name="B")
        svc = _service(FakeClients({1: new}))

        svc.submit_segment(old, Track.RAW, _frames())
        svc.submit_segment(new, Track.RAW, _frames(start=1800.0))

        assert fake_hls.runs == [old.run, new.run]

    def test_unregistered_cq_still_writes(self, fake_hls):
        """拆除后（run 已出注册表）才执行的残段照常写进自己的 run。"""
        cq = FakeCQ(1, 2)
        svc = _service(FakeClients({}))

        svc.submit_segment(cq, Track.RAW, _frames())

        assert fake_hls.inserts == [("insert", 1, 2, Track.RAW, 3)]


# ---------------------------------------------------------------------------
# 打包与拒收
# ---------------------------------------------------------------------------


class TestSubmitRejections:
    def test_queue_not_started(self, fake_hls):
        svc = RecordingService(config=RecordingConfig(), sessions=FakeClients({}))
        assert svc.submit_segment(FakeCQ(), Track.RAW, _frames()) is False
        assert fake_hls.calls == []

    def test_empty_frames_never_reach_the_queue(self, fake_hls):
        """空段在 storage 层是 ValueError —— 在入口拦掉，别让它变成队列里的 error log。"""
        svc = _service(FakeClients({}))
        assert svc.submit_segment(FakeCQ(), Track.RAW, []) is False
        assert svc._hls_queue.labels == []

    def test_cq_without_run(self, fake_hls):
        svc = _service(FakeClients({}))
        cq = FakeCQ(bound=False)
        assert svc.submit_segment(cq, Track.RAW, _frames()) is False
        assert svc._hls_queue.labels == []

    def test_full_queue_returns_false_and_writes_nothing(self, fake_hls):
        svc = _service(FakeClients({}), accept=False)
        assert svc.submit_segment(FakeCQ(), Track.RAW, _frames()) is False
        assert fake_hls.calls == []


# ---------------------------------------------------------------------------
# 段队列在途字节预算
# ---------------------------------------------------------------------------


class HoldQueue:
    """收下任务但不执行，`run_all()` 才执行——模拟转码停滞。"""

    def __init__(self):
        self.pending = []

    def submit(self, fn, *, label, timeout=1.0):
        self.pending.append(fn)
        return True

    def run_all(self):
        fns, self.pending = self.pending, []
        for fn in fns:
            fn()


def _big_frames(n, start=1700.0):
    """每帧 384KiB：1MB 预算装得下 2 帧、装不下 3 帧。"""
    return [factories.make_frame(ts=start + i / 15.0, shape=(256, 512, 3)) for i in range(n)]


def _budget_service(queue) -> RecordingService:
    svc = RecordingService(config=RecordingConfig(queue_max_mb=1), sessions=FakeClients({}))
    svc._hls_queue = queue
    svc._detection_queue = InlineQueue()
    return svc


class TestHlsByteBudget:
    def test_segment_over_budget_is_rejected(self, fake_hls):
        svc = _budget_service(InlineQueue())
        assert svc.submit_segment(FakeCQ(), Track.RAW, _big_frames(3)) is False
        assert fake_hls.calls == []
        assert svc._hls_inflight_bytes == 0

    def test_stalled_queue_rejects_once_budget_is_spent_then_recovers(self, fake_hls):
        q = HoldQueue()
        svc = _budget_service(q)
        cq = FakeCQ()

        assert svc.submit_segment(cq, Track.RAW, _big_frames(2)) is True
        assert svc.submit_segment(cq, Track.RAW, _big_frames(1, start=1800.0)) is False   # 预算已占满

        q.run_all()                                   # 转码恢复，写完归还字节
        assert svc._hls_inflight_bytes == 0
        assert svc.submit_segment(cq, Track.RAW, _big_frames(2, start=1900.0)) is True

    def test_bytes_released_when_queue_refuses(self, fake_hls):
        svc = _budget_service(InlineQueue(accept=False))
        assert svc.submit_segment(FakeCQ(), Track.RAW, _big_frames(2)) is False
        assert svc._hls_inflight_bytes == 0

    def test_bytes_released_when_write_fails(self, fake_hls, monkeypatch):
        def boom(*a, **k):
            raise FileNotFoundError("run reclaimed")
        monkeypatch.setattr(fake_hls, "insert_segment", boom)
        q = HoldQueue()
        svc = _budget_service(q)
        svc.submit_segment(FakeCQ(), Track.RAW, _big_frames(2))

        with pytest.raises(FileNotFoundError):
            q.run_all()
        assert svc._hls_inflight_bytes == 0


# ---------------------------------------------------------------------------
# 残段收尾
# ---------------------------------------------------------------------------


class TestFlushResidual:
    def test_slices_by_ca_segment_len(self, fake_hls, topic_sizes):
        topic_sizes(ca_segment_len=2)
        cq = FakeCQ(1, 2)
        cq.raw_residual = _frames(5)
        cq.processed_residual = _frames(3)
        svc = _service(FakeClients({}))

        svc.flush_residual(cq)

        assert fake_hls.inserts == [
            ("insert", 1, 2, Track.RAW, 2),
            ("insert", 1, 2, Track.RAW, 2),
            ("insert", 1, 2, Track.RAW, 1),          # 最后一截不足一段也要落
            ("insert", 1, 2, Track.PROCESSED, 2),
            ("insert", 1, 2, Track.PROCESSED, 1),
        ]

    def test_empty_residual_submits_nothing(self, fake_hls):
        svc = _service(FakeClients({}))
        svc.flush_residual(FakeCQ(1, 2))
        assert svc._hls_queue.labels == []

    def test_cq_without_run_is_skipped(self, fake_hls):
        cq = FakeCQ(bound=False)
        cq.raw_residual = _frames(3)
        svc = _service(FakeClients({}))

        svc.flush_residual(cq)

        assert svc._hls_queue.labels == []

    def test_residual_carries_its_own_run(self, fake_hls, topic_sizes):
        """残段写进**自己那一代**的 run：拆除后注册表已换人也不会串台。"""
        topic_sizes(ca_segment_len=2)
        old = FakeCQ(1, 2, name="A", run_id=5)
        old.raw_residual = _frames(2)
        svc = _service(FakeClients({1: FakeCQ(1, 2, name="B", run_id=6)}))

        svc.flush_residual(old)

        assert fake_hls.runs == [old.run]

    def test_fence_leaves_post_reconnect_frames_in_the_queue(self, fake_hls, topic_sizes):
        """断流 flush 只切栅栏之前的帧。

        全排空的后果是静默的：重连后的帧会跟断流前的帧拼进同一段，该段 `eff_fps` 由首末帧
        跨度反推、跨度里混着整个 gap → 慢放。栅栏取"断流前最后一帧 ts"，正是那个切点。
        """
        topic_sizes(ca_segment_len=10)
        cq = FakeCQ(1, 2)
        before = _frames(3, start=1700.0)            # 断流前
        after = _frames(2, start=1720.0)             # 重连后（gap 20s）
        cq.raw_residual = before + after
        cq.processed_residual = list(before)
        svc = _service(FakeClients({}))

        svc.flush_residual(cq, until_ts=before[-1].timestamp)

        assert fake_hls.inserts == [
            ("insert", 1, 2, Track.RAW, 3),
            ("insert", 1, 2, Track.PROCESSED, 3),
        ]
        assert cq.raw_residual == after, "重连后的帧必须留在队列里，等 sweeper 照常拉整段"


class TestCollectFrom:
    """sweeper 每 tick 的取帧：拉两轨整段，残帧留在缓冲里等攒满。

    这几条原先挂在 `TestSweeper` 上。逻辑从定时器搬回 service 之后，用例跟着搬——断言留在
    定时器那边就等于承认定时器该懂这套顺序。
    """

    def test_pulls_both_tracks_in_order(self, fake_hls):
        cq = FakeCQ(1, 2, name="A")
        cq.raw_segments = [_frames(3), _frames(3)]
        cq.processed_segments = [_frames(2)]
        svc = _service(FakeClients({}))

        svc.collect_from(cq)

        assert fake_hls.inserts == [
            ("insert", 1, 2, Track.RAW, 3),
            ("insert", 1, 2, Track.RAW, 3),
            ("insert", 1, 2, Track.PROCESSED, 2),
        ]

    def test_cq_without_run_keeps_its_frames_buffered(self, fake_hls):
        """定位不到落盘目录就**不取帧** —— 取了只能丢。"""
        cq = FakeCQ(bound=False)
        cq.raw_segments = [_frames(3)]
        svc = _service(FakeClients({}))

        svc.collect_from(cq)

        assert fake_hls.calls == []
        assert len(cq.raw_segments) == 1

    def test_takes_only_full_segments(self, fake_hls):
        cq = FakeCQ(1, 2, name="A")
        cq.raw_segments = [_frames(10)]
        cq.raw_residual = _frames(4)
        svc = _service(FakeClients({}))

        svc.collect_from(cq)

        assert fake_hls.inserts == [("insert", 1, 2, Track.RAW, 10)]
        assert len(cq.raw_residual) == 4, "残帧照旧留在缓冲里等攒满"


class GateQueue:
    """第一次 `submit` 卡在入队前，直到 `release` 置位——模拟 sweeper 取走一段、还没入队时被抢占。

    `labels` 按**入队完成**的先后记录，即真队列的执行序。
    """

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.labels = []
        self._first = True

    def submit(self, fn, *, label, timeout=1.0):
        if self._first:
            self._first = False
            self.entered.set()
            self.release.wait(timeout=5.0)
        self.labels.append(label)
        fn()
        return True


class TestCollectLock:
    @pytest.mark.parametrize("until_ts", [None, 1720.0], ids=["teardown", "disconnect-fence"])
    def test_flush_cannot_enqueue_ahead_of_a_taken_segment(self, fake_hls, topic_sizes, until_ts):
        """sweeper 已取走整段、尚未入队时，拆除 / 断流 flush 不得抢先入队残段（否则 tfdt 倒序）。"""
        topic_sizes(ca_segment_len=10)
        cq = FakeCQ(1, 2)
        cq.raw_segments = [_frames(10, start=1700.0)]
        cq.raw_residual = _frames(3, start=1710.0)
        svc = _service(FakeClients({1: cq}))
        q = GateQueue()
        svc._hls_queue = q

        sweeper = threading.Thread(target=svc.collect_from, args=(cq,))
        sweeper.start()
        assert q.entered.wait(timeout=5.0)
        teardown = threading.Thread(target=svc.flush_residual, args=(cq, until_ts))
        teardown.start()
        teardown.join(timeout=0.2)          # 给 flush 线程抢跑的机会
        q.release.set()
        sweeper.join(timeout=5.0)
        teardown.join(timeout=5.0)

        assert q.labels == ["seg:1/2/1/raw@1700000", "seg:1/2/1/raw@1710000"]


# ---------------------------------------------------------------------------
# sweeper
# ---------------------------------------------------------------------------


class RecordingSpy:
    """够用的 RecordingService：只记录 `collect_from` 收到了哪些 CQ。

    sweeper 现在只调这一个方法——**取什么、按什么顺序取全在 service**，所以这个替身不必
    （也不该）复刻那套逻辑。取帧与顺序的断言在 `TestCollectFrom`。
    """

    def __init__(self):
        self.collected = []

    def collect_from(self, cq):
        self.collected.append(cq.name)


class TestSweeper:
    """定时器只剩两件事：扫全量活跃 CQ、逐个交给 `collect_from`。"""

    def test_hands_every_active_cq_to_the_service(self):
        a, b = FakeCQ(1, 2, name="A"), FakeCQ(9, 2, name="B")
        spy = RecordingSpy()

        SegmentSweeper(sessions=FakeClients({1: a, 9: b}), service=spy)._sweep()

        assert sorted(spy.collected) == ["A", "B"]

    def test_empty_registry_is_a_no_op(self):
        spy = RecordingSpy()

        SegmentSweeper(sessions=FakeClients({}), service=spy)._sweep()

        assert spy.collected == []


# ---------------------------------------------------------------------------
# 检测结果落盘：另一条队列，其余与段写同构
# ---------------------------------------------------------------------------


def _dets(n=2, start=1700.0):
    return [factories.make_frame_detection(ts=start + i / 15.0) for i in range(n)]


class TestSubmitDetections:
    def test_lands_through_its_own_queue(self, fake_inference):
        cq = FakeCQ(1, 2)
        svc = _service(FakeClients({1: cq}))

        assert svc.submit_detections(cq, _dets()) is True
        assert fake_inference.appends == [("append", 1, 2, 2)]
        assert svc._detection_queue.labels == ["det:1/2/1×2"]

    def test_does_not_touch_the_hls_queue(self, fake_hls, fake_inference):
        cq = FakeCQ(1, 2)
        svc = _service(FakeClients({1: cq}))

        svc.submit_detections(cq, _dets())

        assert svc._hls_queue.labels == []
        assert fake_hls.calls == []

    def test_queue_not_started(self, fake_inference):
        svc = RecordingService(config=RecordingConfig(), sessions=FakeClients({}))
        assert svc.submit_detections(FakeCQ(), _dets()) is False
        assert fake_inference.calls == []

    def test_empty_batch_never_reaches_the_queue(self, fake_inference):
        cq = FakeCQ(1, 2)
        svc = _service(FakeClients({1: cq}))
        assert svc.submit_detections(cq, []) is False
        assert svc._detection_queue.labels == []

    def test_cq_without_run(self, fake_inference):
        cq = FakeCQ(bound=False)
        svc = _service(FakeClients({}))
        assert svc.submit_detections(cq, _dets()) is False
        assert svc._detection_queue.labels == []


class TestDetectionRunIsolation:
    def test_late_batch_of_the_old_generation_lands_in_its_own_run(self, fake_inference):
        old = FakeCQ(1, 2, name="A", run_id=5)
        new = FakeCQ(1, 2, name="B", run_id=6)
        svc = _service(FakeClients({1: new}))

        svc.submit_detections(old, _dets())

        assert fake_inference.runs == [old.run]


class TestCollectAndFlushDetections:
    def test_collect_pulls_the_detection_buffer(self, fake_hls, fake_inference):
        cq = FakeCQ(1, 2)
        cq.detections = _dets(n=3)
        svc = _service(FakeClients({1: cq}))

        svc.collect_from(cq)

        assert fake_inference.appends == [("append", 1, 2, 3)]
        assert cq.detections == []                      # 取走即清

    def test_collect_with_empty_buffer_submits_nothing(self, fake_hls, fake_inference):
        cq = FakeCQ(1, 2)
        svc = _service(FakeClients({1: cq}))

        svc.collect_from(cq)

        assert svc._detection_queue.labels == []

    def test_teardown_flush_hands_over_the_tail(self, fake_hls, fake_inference):
        """拆除期 flush_residual 必须把缓冲里剩下的交出去，否则每个 step 尾部稳定少一截。"""
        cq = FakeCQ(1, 2)
        cq.detections = _dets(n=2)
        svc = _service(FakeClients({1: cq}))

        svc.flush_residual(cq)

        assert fake_inference.appends == [("append", 1, 2, 2)]

# ---------------------------------------------------------------------------
# 生命周期（真队列，真线程）
# ---------------------------------------------------------------------------


class TestLifecycle:
    def test_stop_drains_what_was_submitted(self, fake_hls, live_service):
        """已提交的段代表已经从 session 弹出去的帧，停机必须把它们写完再退。"""
        cq = FakeCQ(1, 2)
        svc = live_service(FakeClients({1: cq}))
        svc.start()
        try:
            assert svc.submit_segment(cq, Track.RAW, _frames()) is True
        finally:
            svc.stop(timeout=5.0)

        assert fake_hls.inserts == [("insert", 1, 2, Track.RAW, 3)]


class TestDetectionEndToEnd:
    """真队列 + 真 `storage.inference`（纯 stdlib，不需要外部工具）。"""

    def test_detections_land_in_the_inference_domain_dir(self, tmp_storage, live_service):
        from app.storage import inference, runs

        cq = FakeCQ(run=runs.allocate(1, 2))
        svc = live_service(FakeClients({1: cq}))
        svc.start()
        try:
            assert svc.submit_detections(cq, _dets(n=3, start=1700.0)) is True
        finally:
            svc.stop(timeout=5.0)

        run_dir = tmp_storage / "1" / "2" / str(cq.run.run_id)
        assert (run_dir / "inference" / "detections.jsonl").exists()
        assert [round(ff.ts, 4) for ff in inference.read_detections(cq.run)] == [
            round(1700.0 + i / 15.0, 4) for i in range(3)
        ]


# ---------------------------------------------------------------------------
# 端到端（真队列 + 真 storage.hls；缺外部工具时 skip）
# ---------------------------------------------------------------------------


def _external_tools_available() -> bool:
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False
    return Path(settings.ffmpeg_path).exists()


@pytest.mark.skipif(not _external_tools_available(), reason="需要 cv2 与项目自带 ffmpeg")
class TestEndToEnd:
    def test_two_segments_land_in_the_hls_domain_dir(self, tmp_storage, live_service):
        from app.storage import runs
        from app.storage.hls import _layout

        cq = FakeCQ(run=runs.allocate(1, 2))
        svc = live_service(FakeClients({1: cq}))
        big = [factories.make_frame(ts=1700.0 + i / 15.0, shape=(64, 64, 3)) for i in range(15)]
        later = [factories.make_frame(ts=1800.0 + i / 15.0, shape=(64, 64, 3)) for i in range(15)]

        svc.start()
        try:
            svc.submit_segment(cq, Track.RAW, big)
            svc.submit_segment(cq, Track.RAW, later)
        finally:
            svc.stop(timeout=30.0)

        hls_dir = tmp_storage / "1" / "2" / str(cq.run.run_id) / "hls"
        assert sorted(p.name for p in hls_dir.glob("*.mp4")) == [
            "raw_init.mp4",
            "raw_segment_1700000.mp4",
            "raw_segment_1800000.mp4",
        ]
        playlist = _layout.segment_index_path(cq.run, Track.RAW).read_text(encoding="utf-8")
        assert playlist.count("duration_ms") == 2
