"""录制服务 —— 落盘编排：把各 run 的 session 里攒好的东西变成盘上的产物（HLS 段 + 检测结果）。

    start() / stop()                          生命周期
    collect_from(sess)                          取走该 run 此刻该落盘的一切（sweeper 每 tick 调）
    submit_segment(sess, track, frames) -> bool 打包 + 入 hls 队列
    submit_detections(sess, frames) -> bool     打包 + 入 detections 队列
    flush_residual(sess, until_ts=None)         把残帧切完落盘（拆除期 RunControlService、断流期 health_monitor 调）

落盘格式全在 `app.storage.hls` / `app.storage.inference`；本模块只管何时拉、按什么顺序写。
产物写进 `sess.info.run` 指向的 run 目录：每次 run 一个目录，换代隔离不归本模块。

**两条队列，不是一条**：段写里有 ffmpeg 编码，detections 排在它后面会跟着
一起被背压丢，而丢一次就是十几帧检测结果、静默。两条队列互不阻塞。

**两条不变式，破了都不报错、只是数据静默损坏**（推导见
`docs/update/20260919_VIDEO_TIMEBASE_SELECTION.md` §5.1）：

1. **队列不能加 worker**（两条都是）：同一 run 内 tfdt 按执行顺序累计，并发会碰撞。配置里因此
   没有 `workers`。
2. **取帧必须持 `_collect_lock`，且覆盖「取走 + 入队」**：sweeper、断流 flush、拆除 flush 三条
   路径都从 RAW / PROCESSED 队头取帧，锁让先取的先入队、段的 tfdt 与 ts 同序。

依赖：`app.storage.hls` / `app.storage.inference` + `app.services.utils.task_queue` + session 注册表，
不依赖别的 service。
"""

from __future__ import annotations

import logging
import threading
from typing import List, NamedTuple, Optional, Sequence

from app.types.detection import FrameDetection
from app.types.frame import Frame
from app.types.media import wall_ms
from app.types.run import RunIdentity
from app.storage import hls, inference
from app.services.session.topics import DETECTIONS, PROCESSED, RAW
from app.services.utils.task_queue import SerialTaskQueue
from app.services.utils.metrics import frame_drop_total

from .sweep_worker import SegmentSweeper
from .config import RecordingConfig, get_recording_config

logger = logging.getLogger(__name__)


def _segment_len() -> int:
    """HLS 段长（帧）= ca_segment_seconds × raw_fps，按调用现取（同 RAW / PROCESSED 容量的口径）。"""
    from app.services.session.config import get_client_config

    return get_client_config().ca_segment_len

# 队列名（出现在线程名与所有队列日志里）。
_HLS_QUEUE_NAME = "recording"
_DETECTION_QUEUE_NAME = "recording-detections"


class _SegmentJob(NamedTuple):
    """一个待落盘的段。**打包形状，不是对外契约**——外面交 `sess` + 帧，拿不到也用不着它。"""

    run: RunIdentity
    track: hls.Track
    frames: List[Frame]

    @property
    def label(self) -> str:
        r = self.run
        return f"seg:{r.task_id}/{r.step_id}/{r.run_id}/{self.track.value}@{wall_ms(self.frames[0].timestamp)}"


class _DetectionJob(NamedTuple):
    """一批待落盘的帧检测结果。**打包形状，不是对外契约**（同 `_SegmentJob`）。

    没有 track，也没有"攒满一段"的概念——detections 每帧一行、行间无依赖，sweeper 每 tick
    把缓冲里有多少交多少。
    """

    run: RunIdentity
    frames: List[FrameDetection]

    @property
    def label(self) -> str:
        r = self.run
        return f"det:{r.task_id}/{r.step_id}/{r.run_id}×{len(self.frames)}"


class RecordingService:
    """落盘编排者：拉产物 → 打包 → 按序落盘（HLS 段一条队列，检测结果一条）。"""

    def __init__(
        self,
        config: Optional[RecordingConfig] = None,
        *,
        sessions=None,
    ) -> None:
        """
        Args:
            config: 不传则用全局单例配置。
            sessions: run 快照来源（sweeper 用，提供 `snapshot()`），不传则用 `session_service`。
                **只注入这一个协作者**：单测直接塞一个假的注册表。
        """
        self.config = config if config is not None else get_recording_config()
        if sessions is None:
            from app.services.session.instance import session_service

            sessions = session_service
        self._sessions = sessions

        # 落盘队列。**在 start() 里建**：SerialTaskQueue 是一次性的（stop() 之后不能再
        # start()），放构造函数会让单例在 start/stop 两轮之后炸。
        #
        # **两条而不是一条**：段写里有 ffmpeg 编码，detections 排在它后面会
        # 跟着一起被背压丢。两条各自单消费线程，"提交序 = 执行序"在各自内部成立。
        self._hls_queue: Optional[SerialTaskQueue] = None
        self._detection_queue: Optional[SerialTaskQueue] = None
        self._sweep_worker: Optional[SegmentSweeper] = None

        # HLS 段队列的在途字节（已入队、未写完）。段是像素帧，只按段数限长挡不住内存：
        # 编码一停滞，100 段 × 285MB 就先把内存吃满才轮到丢段。提交线程（sweeper / 断流 / 拆除路径）
        # 加、队列线程减，故带锁。
        self._hls_inflight_bytes = 0
        self._hls_inflight_lock = threading.Lock()

        # 取帧锁：`collect_from` / `flush_residual` 全程持有，「取走 + 入队」对所有取帧路径串行。
        # 只护取走原子不够：入队在 session 锁外，后取的段可能先入队 → tfdt 倒序、画面丢一截。
        # 锁序：本锁（L1）→ session 锁 / `_hls_inflight_lock`（L2）；生产方（decoder / 写回 / viz）不取本锁。
        self._collect_lock = threading.Lock()

    # ── 生命周期 ────────────────────────────────────────────────────────────────

    def start(self) -> None:
        """起两条队列与 sweeper。"""
        with self._hls_inflight_lock:
            self._hls_inflight_bytes = 0
        self._hls_queue = SerialTaskQueue(_HLS_QUEUE_NAME, maxsize=self.config.queue_size)
        self._hls_queue.start()
        self._detection_queue = SerialTaskQueue(
            _DETECTION_QUEUE_NAME, maxsize=self.config.queue_size
        )
        self._detection_queue.start()
        self._sweep_worker = SegmentSweeper(
            sessions=self._sessions,
            service=self,
            interval_seconds=self.config.sweep_interval_seconds,
        )
        self._sweep_worker.start()
        logger.info("[recording] 已启动")

    def stop(self, timeout: float = 10.0) -> None:
        """停 sweeper 与两条队列。

        **顺序不能反**：先停 sweeper 不再拉新产物，再停队列让它们把已入队的排空。反过来
        会在队列停机后继续拉，那些产物提交被拒、数据已经从 session 弹出去了 —— 真丢。
        两条队列之间没有顺序要求（写的是不同域的不同文件）。
        """
        if self._sweep_worker is not None:
            self._sweep_worker.stop(timeout=5.0)
            self._sweep_worker = None
        if self._hls_queue is not None:
            self._hls_queue.stop(timeout=timeout)
            self._hls_queue = None
        if self._detection_queue is not None:
            self._detection_queue.stop(timeout=timeout)
            self._detection_queue = None
        logger.info("[recording] 已停止")

    # ── 对外 ────────────────────────────────────────────────────────────────────

    def submit_segment(self, sess, track: hls.Track, frames: Sequence[Frame]) -> bool:
        """把一段帧打包成落盘任务交给队列。

        Args:
            sess: 这段帧属于哪一次 run（`sess.info.run`）。
            track: `"raw"` 或 `"processed"`。
            frames: 该段的帧，按时间升序。

        Returns:
            是否入队成功。**False 意味着这段不会被写**（队列满、在途字节超
            `queue_max_mb`、队列还没起、或入参不合法）。

        入队成功不等于写成功：真正的落盘在队列线程上异步发生（见 `_write`）。要结果的调用方
        说明它本就不该异步。
        """
        if self._hls_queue is None:
            logger.warning("[recording] 队列未启动，丢弃段: track=%s", track)
            return False

        run = sess.info.run
        if run is None:
            # 未绑定 run 定位不到落盘目录。不抛：它是运行期的常态之一。
            logger.warning("[recording] session 未绑定 run，丢弃段: track=%s", track)
            return False
        if not frames:
            # 空段在 storage 层是 ValueError（调用方算错了批次）。在这里拦掉，别让它变成
            # 队列里一条需要人去看的 error log。
            return False

        job = _SegmentJob(run=run, track=track, frames=list(frames))
        nbytes = sum(f.frame.nbytes for f in job.frames)
        if not self._reserve_hls_bytes(nbytes):
            frame_drop_total.labels(reason="recording_budget").inc(len(job.frames))
            logger.warning(
                "[recording] 段队列在途字节超预算，丢弃段: %s | %.0fMB in flight, budget %dMB",
                job.label, self._hls_inflight_bytes / 2**20, self.config.queue_max_mb,
            )
            return False
        ok = self._hls_queue.submit(lambda: self._write(job, nbytes), label=job.label)
        if not ok:
            self._release_hls_bytes(nbytes)
        return ok

    def _reserve_hls_bytes(self, nbytes: int) -> bool:
        """在途字节记账：未超预算则计入并返回 True。"""
        budget = self.config.queue_max_mb * 2**20
        with self._hls_inflight_lock:
            if self._hls_inflight_bytes + nbytes > budget:
                return False
            self._hls_inflight_bytes += nbytes
            return True

    def _release_hls_bytes(self, nbytes: int) -> None:
        with self._hls_inflight_lock:
            self._hls_inflight_bytes -= nbytes

    def submit_detections(self, sess, frames: Sequence[FrameDetection]) -> bool:
        """把一批帧检测结果打包成落盘任务交给 detections 队列。

        Args:
            sess: 这批检测结果属于哪一次 run（`sess.info.run`）。
            frames: 帧级 `FrameDetection`，按时间升序（= 写回顺序）。

        Returns:
            是否入队成功。False 意味着这批不会被写（队列满、队列还没起、或入参不合法）。

        入队成功不等于写成功：真正的落盘在队列线程上异步发生（见 `_write_detections`）。
        """
        if self._detection_queue is None:
            logger.warning("[recording] detections 队列未启动，丢弃 %d 帧检测结果", len(frames))
            return False

        run = sess.info.run
        if run is None:
            # 同 submit_segment：未绑定 run 定位不到落盘目录，不抛。
            logger.warning("[recording] session 未绑定 run，丢弃 %d 帧检测结果", len(frames))
            return False
        if not frames:
            # 空批在 storage 层是 no-op，但排一个什么都不干的任务只会占队列。
            return False

        job = _DetectionJob(run=run, frames=list(frames))
        return self._detection_queue.submit(
            lambda: self._write_detections(job), label=job.label
        )

    def flush_residual(self, sess, until_ts: Optional[float] = None) -> None:
        """落盘 run 残余产物：drain raw/processed 切段入队，再把剩下的 detections 一并交出。

        Args:
            sess: 要收尾的 run。
            until_ts: 时间戳栅栏。`None`（拆除期）= 全排空；给值（断流期）= 只切这一刻之前
                的帧，重连后的新帧留在队列里等 sweeper 照常拉整段。
                **栅栏只作用于段**：detections 无论哪条路径都是全排空，它没有"横跨 gap"的问题。

        拆除期须在 session close 释放帧之前调（RunControlService 保证）。切段口径与 sweeper 一致，
        差别只是它拉的是"攒满的整段"、这里拉的是"剩下不足一段的那点"。任意线程可直接调：
        与 sweeper 的先后由取帧锁串行（模块不变式 2）。
        """
        if sess.info.run is None:
            logger.warning("[recording] flush_residual: session 未绑定 run，跳过")
            return

        with self._collect_lock:
            seg_len = _segment_len()
            for track, frames in (
                (hls.Track.RAW, sess.channel(RAW).drain(until_ts)),
                (hls.Track.PROCESSED, sess.channel(PROCESSED).drain(until_ts)),
            ):
                for i in range(0, len(frames), seg_len):
                    self.submit_segment(sess, track, frames[i : i + seg_len])

            self.submit_detections(sess, sess.channel(DETECTIONS).drain())

    def collect_from(self, sess) -> None:
        """把这个 run 此刻攒满的整段与检测结果取走并入队。**由 sweeper 线程周期调用。**

            ① 拉 raw 整段   ② 拉 processed 整段   ③ 拉 detections

        ③ 与 ①② 之间没有顺序约束：detections 走另一条队列、写另一个域的另一个文件，与段的
        媒体轴无关。放最后只是因为它最不紧急。

        **这套顺序属于本服务，不属于定时器**：`sweep_worker` 只负责"每隔 1 秒对每个活跃 run 调
        一次本方法"。
        """
        if sess.info.run is None:
            # 未绑定 run：定位不到落盘目录。**不取帧**——取了就只能丢。
            return

        with self._collect_lock:
            seg_len = _segment_len()
            while (seg := sess.channel(RAW).take(seg_len)) is not None:
                self.submit_segment(sess, hls.Track.RAW, seg)
            while (seg := sess.channel(PROCESSED).take(seg_len)) is not None:
                self.submit_segment(sess, hls.Track.PROCESSED, seg)

            self.submit_detections(sess, sess.channel(DETECTIONS).drain())

    # ── 队列任务体 ─────────────────────────────────────────────────────────────

    def _write(self, job: _SegmentJob, nbytes: int = 0) -> None:
        """在队列线程上把一段写进它所属 run 的 `hls/`；无论成败都归还在途字节 `nbytes`。

        旧一代迟到的段写进它自己的 run 目录，新一代读不到；run 目录已被回收时
        `insert_segment` 抛 `FileNotFoundError`，这段丢弃。

        **失败不重试。** 异常由 `SerialTaskQueue._execute` 统一记 error 后吞掉，本模块
        刻意不包重试：`insert_segment` 把清单条目排在最后登记，重试若落在
        「条目已追加、统计写失败」之后，会往 playlist 里写出**重复条目**，毁掉整个 run
        的回放；而现在会抛的失败（ffmpeg 缺失/换代、盘满）基本都是非瞬时的，重试也修不好。
        丢一段 ≈ 丢 10 秒录像，比毁一整段回放便宜。
        """
        try:
            hls.insert_segment(job.run, job.track, job.frames)
        finally:
            self._release_hls_bytes(nbytes)

    def _write_detections(self, job: _DetectionJob) -> None:
        """在 detections 队列线程上把一批检测结果追加进它所属 run 的 `inference/`。

        **失败不重试**：`append_detections` 是纯追加，重试会写出重复帧；而能让它抛的
        （盘满、权限、run 已回收）都不是瞬时故障。丢一批 ≈ 丢一个 sweep tick 的检测结果。
        """
        inference.append_detections(job.run, job.frames)
