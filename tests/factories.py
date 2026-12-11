"""测试数据构造的单一真源：领域对象 + 运行态 session + 推理消息。

纯函数、**无 pytest 依赖** —— 可被 tests/ 直接 `from factories import ...`（pytest prepend
模式把 tests/ 目录插进 sys.path），也可被 integration_tests/ 复用。

设计约定：
- 每个 builder 带"最常见良性态"默认值，用例只写它关心的偏差（关键字 override）。
- 契约一变（如 SessionInfo 字段、FrameDetection 加字段），只改这一处，不再扫散点。
- MagicMock 化的 session / DB 会话属于"单文件专用替身"，不在此集中（集中无收益）。
"""

import time
from typing import Dict, List, Optional

import numpy as np

from app.storage.hls import Track
from app.types.alarm import Alarm
from app.types.detection import DetBox, DetectorOutput, FrameDetection
from app.types.frame import Frame
from app.types.run import RunIdentity
from app.services.session.core import Session, SessionInfo

__all__ = [
    "make_det_box",
    "make_detector_output",
    "make_frame_detection",
    "make_frame",
    "make_session",
    "open_session",
    "make_alarm",
    "seed_hls_segments",
]


def make_det_box(
    *, bbox: Optional[List[int]] = None, confidence: float = 0.9,
    class_id: int = 0, class_name: str = "bubble", **over,
) -> DetBox:
    """单个检测框。bbox 值对大多数断言无关紧要，默认 [0,0,1,1]。"""
    return DetBox(
        bbox=list(bbox) if bbox is not None else [0, 0, 1, 1],
        confidence=confidence,
        class_id=class_id,
        class_name=class_name,
        **over,
    )


def make_detector_output(
    *, n: int = 1, class_name: str = "bubble", ts: float = 1.0,
    metadata: Optional[Dict] = None, **over,
) -> DetectorOutput:
    """一个检测器一帧的输出（n 个同类框）。n=0 表示该帧无检测。"""
    return DetectorOutput(
        boxes=[make_det_box(class_name=class_name) for _ in range(n)],
        metadata=metadata if metadata is not None else {},
        timestamp=ts,
        **over,
    )


def make_frame_detection(
    *, ts: float = 1.0, by_source: Optional[Dict[str, DetectorOutput]] = None,
    source: str = "bubble", n: int = 1, class_name: str = "bubble",
    metadata: Optional[Dict] = None,
    frame_width: Optional[int] = None, frame_height: Optional[int] = None,
    sess: Optional[Session] = None,
) -> FrameDetection:
    """一帧多流对齐的检测结果。by_source 缺省单流 {source: <n 个框>}。

    frame_width/frame_height 为帧级分辨率，缺省 None（消费方走默认兜底）。
    sess 缺省 None（留存态）；写回句柄 fence 类测试传 sess=<句柄> 模拟 collector 刚组装的帧。
    """
    if by_source is None:
        by_source = {
            source: make_detector_output(n=n, class_name=class_name, ts=ts, metadata=metadata)
        }
    return FrameDetection(
        ts=ts, by_source=by_source, frame_width=frame_width, frame_height=frame_height, sess=sess,
    )


def make_frame(*, ts: float = 1.0, shape=(4, 4, 3)) -> Frame:
    """全零 numpy 帧（内容对断言无关，只用 timestamp）。"""
    return Frame(timestamp=ts, frame=np.zeros(shape, dtype=np.uint8))


def _session_info(
    task_id: int, step_id: Optional[int], run_id: int, run: Optional[RunIdentity],
    source_ip: str, stage: str, started_at: Optional[float],
) -> SessionInfo:
    if run is None and step_id is not None:
        run = RunIdentity(task_id, step_id, run_id)
    return SessionInfo(
        run=run, source_ip=source_ip, stage=stage,
        started_at=time.time() if started_at is None else started_at,
    )


def make_session(
    *, task_id: int = 1, step_id: Optional[int] = 1, run_id: int = 1,
    run: Optional[RunIdentity] = None,
    source_ip: str = "c1", stage: str = "1", started_at: Optional[float] = None,
) -> Session:
    """一次 run 的 session（**不入注册表**）。

    给了 `run` 就用它（要真落盘时传 `runs.allocate` 的结果）；否则按 task/step/run_id 现拼，
    `step_id=None` 得到未绑定 run 的 session。`started_at` 缺省取当前时刻，传 0 关掉启动埋点。
    """
    return Session(_session_info(task_id, step_id, run_id, run, source_ip, stage, started_at))


def open_session(
    *, task_id: int = 1, step_id: int = 1, run_id: int = 1,
    run: Optional[RunIdentity] = None,
    source_ip: str = "c1", stage: str = "1", started_at: Optional[float] = None,
) -> Session:
    """同 `make_session`，但注册进全局 `session_service`（pytest 下每个用例的注册表是空的）。"""
    from app.services.session.instance import session_service

    return session_service.open(_session_info(task_id, step_id, run_id, run, source_ip, stage, started_at))


def make_alarm(
    *, alarm_type="流程违规", alarm_level: str = "high",
    alarm_message: str = "test alarm", metric="BUBBLE",
    mode: str = "REALTIME", stage: str = "LEAK", **over,
) -> Alarm:
    """告警记录。默认实时 BUBBLE；枚举型 alarm_type/metric 可按需 override。"""
    return Alarm(
        alarm_type=alarm_type,
        alarm_level=alarm_level,
        alarm_message=alarm_message,
        metric=metric,
        mode=mode,
        stage=stage,
        **over,
    )


def make_run(task_id: int, step_id: int, run_id: Optional[int] = None) -> RunIdentity:
    """该 step 盘上最新的 run（没有就建一个）——造数用，多次调用落同一个 run。

    没有 run 时：给了 `run_id` 就按它建（造数的墙钟早于「现在」时，让 run 的开始时刻落在
    首帧之前，timeline 的告警区间才对得上）；否则 `runs.allocate`。

    调用前须让 `settings.storage_dir` 指到临时目录。只建 run 目录，**不保证可见**：
    `runs.query` 缺省只认清单里有段或有 `inference/detections.jsonl` 的 run。
    """
    from app.storage import runs
    from app.storage.utils import root as _root

    step_dir = _root.path(task_id, step_id)
    ids = sorted(int(p.name) for p in step_dir.iterdir() if p.name.isdigit()) if step_dir.is_dir() else []
    if ids:
        return RunIdentity(task_id, step_id, ids[-1])
    if run_id is None:
        return runs.allocate(task_id, step_id)
    run = RunIdentity(task_id, step_id, run_id)
    _root.run_path(run).mkdir(parents=True)
    return run


def seed_hls_segments(
    task_id: int,
    step_id: int,
    items,
    *,
    track: Track = Track.RAW,
    with_init: bool = True,
    default_extinf_s: float = 10.0,
):
    """在该 step 最新的 run（`make_run`）的 `hls/` 下铺段文件 + init，**并登记进清单**；
    返回域目录。有段登记即对 `runs.query` 可见。

    `items` 收 `[ts_ms]` 或 `[(ts_ms, extinf_s)]`（ts_ms 是段名里的 epoch 毫秒）。

    **登记那一步不能省**：「有哪些段」只由清单回答，光有段文件 = 没有段（在途，或
    `_segment_index.append` 失败留下的孤儿）。不走 `hls.insert_segment` 只是为了免拉 cv2/ffmpeg，
    落盘形态与它一致。

    调用前须让 `settings.storage_dir` 指到临时目录（conftest 的 `tmp_storage` fixture）。
    """
    from app.storage import runs
    from app.storage.hls import _layout, _segment_index, SegmentMeta

    run = make_run(task_id, step_id)
    normalised = [it if isinstance(it, tuple) else (it, default_extinf_s) for it in items]
    domain_dir = _layout.domain_dir(run)
    domain_dir.mkdir(exist_ok=True)

    for ts_ms, extinf_s in normalised:
        path = _layout.segment_path(run, track, ts_ms)
        path.write_bytes(b"fake-fmp4")
        _segment_index.append(
            _layout.segment_index_path(run, track),
            SegmentMeta(ts_ms, round(extinf_s * 1000)),
        )
    if with_init:
        _layout.init_path(run, track).write_bytes(b"fake-init")
    return domain_dir
