"""
用于清洗任务控制
包括初始化、终止任务等功能
"""

import logging
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException, Query

from app.db import alarms as db_alarms
from app.db import tasks as db_tasks
from app.services.session.instance import session_service
from app.services.inference.online.temporal import alarm_sink
from app.services.inference.online.topics import DETECTION_WINDOW, SIGNALS_WINDOW_SEC
from app.storage import runs
from app.storage import tasks as step_tasks

from .utils.runs import query_wall_span

router = APIRouter(prefix="/task", tags=["task"])
logger = logging.getLogger(__name__)

# 历史清单条数（大屏静态展示「最近 N 个」，无翻页语义故不做查询参数）
_HISTORY_LIMIT = 10
# 深扫上限：粗筛序里最多试这么多个 task 就收手，防存储目录病态（大量空 task 目录）
# 时把整个存储扫穿。正常情况下前 _HISTORY_LIMIT 个就收满了。
_HISTORY_SCAN_CAP = 30


@router.get("/{task_id}/alarms")
async def get_task_alarms(task_id: int):
    """
    获取指定任务的所有告警记录（始终查 DB）。

    告警由 AlarmWorker 实时异步写入 clean_alarm 表，活跃任务查 DB 与内存一致（秒级延迟）。

    Raises:
        DatabaseError: 数据库查询失败（由边界层 3 转换为 503）
    """
    alarms = [
        {
            "alarm_id": r.alarm_id,
            "task_id": r.task_id,
            "step_id": r.step_id,
            "step_name": r.step_name,
            "alarm_type": r.alarm_type,
            "severity": r.severity,
            "message": r.message,
            "resolved": bool(r.resolved) if r.resolved is not None else False,
            "resolved_by": r.resolved_by,
            "detected_at": int(r.detected_at) if r.detected_at is not None else None,  # type: ignore[arg-type]
            "resolved_at": int(r.resolved_at) if r.resolved_at is not None else None,  # type: ignore[arg-type]
        }
        for r in db_alarms.query_task_alarms(task_id)  # create_time 降序
    ]
    return {"task_id": task_id, "total": len(alarms), "alarms": alarms}


def _summarize_window(window: List[Any]) -> Dict[str, Dict[str, Any]]:
    """帧窗最近 10s 内每条流的检测汇总：{stream_name: {active, hit_count, max_conf}}。

    帧窗可能保留更长的感受野，这里固定按最新一帧往前 10s 裁。只按流名聚合，metric 映射见下。
    """
    if not window:
        return {}
    acc: Dict[str, Dict[str, float]] = {}
    cutoff = window[-1].ts - SIGNALS_WINDOW_SEC
    for feat in window:
        if feat.ts < cutoff:
            continue
        for src, fd in feat.by_source.items():
            if fd is None:
                continue
            a = acc.setdefault(src, {"hit": 0.0, "max_conf": 0.0})
            if fd.boxes:
                a["hit"] += 1
                a["max_conf"] = max(a["max_conf"], max(d.confidence for d in fd.boxes))
    return {
        src: {
            "active": a["hit"] > 0,
            "hit_count": int(a["hit"]),
            "max_conf": round(float(a["max_conf"]), 4),
        }
        for src, a in acc.items()
    }


def _build_signals_10s(stream_summary: dict) -> dict:
    """把帧窗的按流名汇总（{stream_name: {active,hit_count,max_conf}}）映射为
    前端 signals_10s（按 metric.value 键组织，含全量空模板）。

    metric 映射是 inference 展示知识，收敛在 router 装配层。
    """
    from app.services.inference.online.naming import get_task_metric_map

    metric_map = get_task_metric_map()
    _empty = {"active": False, "hit_count": 0, "max_conf": 0.0}
    out = {m.value: dict(_empty) for m in metric_map.values()}  # 空模板
    for stream_name, summ in stream_summary.items():             # 实时覆盖
        metric = metric_map.get(stream_name)
        if metric is not None:
            out[metric.value] = summ
    return out


def _empty_alarm_payload(task_id: int) -> dict:
    return {
        "task_id": task_id,
        "max_seq": 0,
        "signals_10s": _build_signals_10s({}),
        "alarms": [],
    }


def _build_task_alarm_message(sess, since_seq: int) -> dict:
    """装配前端实时告警消息：原子取告警增量 + 滑窗汇总，序列化域对象。"""
    alarms, max_seq = alarm_sink.ledger_for(sess).snapshot(since_seq)  # 原子 (增量, max_seq)
    return {
        "task_id": sess.info.run.task_id,
        "max_seq": max_seq,
        "signals_10s": _build_signals_10s(
            _summarize_window(sess.channel(DETECTION_WINDOW).snapshot())
        ),
        "alarms": [
            {
                "seq": a.seq,
                "mode": a.mode,
                "metric": a.metric,
                "level": a.alarm_level,
                "message": a.alarm_message,
                "ts": int(a.timestamp),
            }
            for a in alarms
        ],
    }


@router.get("/message/{task_id}")
async def get_client_frontend_message(
    task_id: int,
    since_seq: int = Query(default=0),
):
    """
    获取指定 task 的前端实时告警消息（按 seq 增量）

    包含：当前状态、时序事件、各任务检测结果、最近5条内存告警。
    适合前端轮询（建议 1~2 Hz），用于告警提示等实时展示场景。

    与 GET /task/{task_id}/alarms 的区别：
    - 本接口：实时内存增量数据，按 task_id 查询
    - alarms 接口：持久化数据库历史记录
    """
    if since_seq < 0:
        raise HTTPException(status_code=400, detail="since_seq must be >= 0")

    sess = session_service.get(task_id)  # 键即 task_id，O(1) 直取
    if sess is None:
        return _empty_alarm_payload(task_id)

    return _build_task_alarm_message(sess, since_seq)


# ---------------------------------------------------------------------------
# 大屏清单：在线任务 / 历史任务
#
# 两张清单都**只出参数、不出 URL**——前端拿参数自己拼播放地址：
#   /task/live    → task_id | source_ip → `WS /ai/video?task_id=` | `?client_id=`
#   /task/history → (task_id, step_id, track) → `GET /traceback/task/{task_id}/playlist.m3u8`
# ---------------------------------------------------------------------------


@router.get("/live")
def list_live_tasks():
    """在线任务清单（大屏用）。纯内存，零 DB、零磁盘。

    返回的字段即实时画面入参：
    - `task_id`   → `WS /ai/video?task_id={task_id}`：锁定**这一次 run**，run 结束即止
    - `source_ip` → `WS /ai/video?client_id={source_ip}`：跟随该**点位**当前 run，换任务自动跟

    `step_id` 仅供展示当前洗消阶段，不参与画面路由。`run_id` 是这次 run 的身份，回放 / 时间轴
    带上它即锁定这一次 run。

    注：本接口是 admin 页 `/admin/clients` 的大屏版——同一份注册表快照，
    去掉队列深度等运维字段。
    """
    # 注册表是 COW 不可变 dict：原子读引用后迭代无需加锁
    tasks = [
        {
            "task_id": s.info.run.task_id,
            "source_ip": s.info.source_ip,
            "step_id": s.info.run.step_id,
            "run_id": s.info.run.run_id,
        }
        for s in session_service.snapshot().values()
    ]
    tasks.sort(key=lambda t: t["task_id"])
    return {"total": len(tasks), "tasks": tasks}


def _summarise_steps(task_id: int) -> List[dict]:
    """该 task 下**有段**的 step 摘要，按 step_id 升序。每个 step 取最新可见 run（`run_id` 随之给出）。

    时间戳取**双轨并集**（与 timeline 的 start_ms/end_ms 同口径）：两轨段边界不一定对齐，
    实测有过 20+ 秒的差，故它表达的是「该 step 有画面的时间跨度」，不等于任一单轨的播放范围。
    `last_segment_ms` 是最后一段的**起点**，不是结束时刻。

    ⚠ 「两轨都没段就丢弃」（`query_wall_span` 返回 None）必须在这里补：`query_latest_by_step`
    只看 run 可见，不看有无段；目录建了但没写成段（起流即失败）的 step 点开是黑屏。
    """
    steps: List[dict] = []
    for run in runs.query_latest_by_step(task_id):
        span = query_wall_span(run)
        if span is None:
            continue
        steps.append(
            {
                "step_id": run.step_id,
                "run_id": run.run_id,
                "tracks": [track.value for track in span.tracks],
                "start_ms": span.start_ms,
                "last_segment_ms": span.last_start_ms,
            }
        )
    return steps


def _sort_key(task: dict) -> tuple:
    """历史清单排序键：列出的 run 里最大的 run_id，同值 task_id 大者优先。"""
    return max(s["run_id"] for s in task["steps"]), task["task_id"]


@router.get("/history")
def list_history_tasks():
    """历史任务清单（大屏用）：最近 10 个**已完成且能回放**的任务。无查询参数。

    「已完成」= 磁盘上有段（能播） **且** 不在活跃注册表里（跑完了）。「有段」看的是各 step
    **最新可见 run**：它没段（首段出来前就停了、只写出了检测结果）时整个 step 不进清单，即使
    更早的 run 有录像。刻意**不看**
    `clean_task.status`——该字段由平台业务侧写入，取值集合后端无从校验，拿它过滤
    等于把清单挂在一个未知字面量上，写错就静默变空。上述两个条件后端都是权威。

    返回的字段即历史画面入参（带上 `run_id`，之后该 step 再开跑也仍指向清单里这一次）：
        GET /traceback/task/{task_id}/playlist.m3u8?step_id={step_id}&track={track}&run_id={run_id}
        GET /traceback/task/{task_id}/timeline?step_id={step_id}&run_id={run_id}

    `track` **必须从 `steps[].tracks` 里挑**：playlist 的 track 默认 processed，
    而只落了 raw 的 step 照默认打过去就是 404。

    时间字段的粒度刻意压在 **step** 上——回放本身是一个 step 的一个 run（每个 step 只列
    最新可见 run，跨 step / 跨 run 聚合不支持），且两个 step 之间可以隔任意长时间，任务级
    「min(start) ~ max(last)」会跨过中间空档，既不是任务时长也不对应任何可播放
    的东西。任务级只留 `latest_ms`（= max(steps[].last_segment_ms)）作「最近一次有画面」的
    展示值，不成对给 start，免得被读成连续区间。

    **排序键 = max(steps[].run_id)**：清单里实际列出的那些 run 中最晚开跑的时刻，降序，同值
    task_id 大者优先。同一 (task, step) 下没被列出的其他代（更早的、或更新但没段的）不参与。

    `last_segment_ms` 是最后一段的**起点**，不是结束时刻（差一个段长）；精确时长
    取 timeline 的 `duration_ms`（按 playlist EXTINF 算）。

    实现是两阶段，避免每次请求全盘扫段：按 `tasks.latest_run_id`（所有 run 目录的最大 run_id，
    不看产物）粗排 → 逐个深扫。粗排键是排序键的**上界**，故收满 10 条后，下一个候选的上界已
    低于第 10 名的排序键即可停——剩下的不可能再挤进来。粗筛与深扫之间任务可能刚起/刚停，
    清单可能短暂含一个刚起的 run 或漏一个刚停的——大屏下一轮轮询自愈，不加锁。
    """
    active_ids = set(session_service.snapshot().keys())

    tasks: List[dict] = []
    scanned = 0
    for task_id in step_tasks.list_task_ids(order="recent"):
        if scanned >= _HISTORY_SCAN_CAP:
            break
        if task_id in active_ids:  # 还在跑 → 不算历史
            continue
        if len(tasks) >= _HISTORY_LIMIT:
            tenth = sorted((_sort_key(t) for t in tasks), reverse=True)[_HISTORY_LIMIT - 1]
            if step_tasks.latest_run_id(task_id) < tenth[0]:  # 上界都挤不进前 10，后面更不可能
                break

        scanned += 1
        steps = _summarise_steps(task_id)
        if not steps:  # 目录在但没段（起流即失败）→ 点开是黑屏，不进清单
            continue

        tasks.append(
            {
                "task_id": task_id,
                "source_ip": None,  # 下方按页补
                "latest_ms": max(s["last_segment_ms"] for s in steps),
                "steps": steps,
            }
        )

    tasks.sort(key=_sort_key, reverse=True)
    tasks = tasks[:_HISTORY_LIMIT]

    # DB 只给大屏补点位显示，存在性判定全在磁盘：DB 任何故障（含建连失败）都降级为
    # source_ip=null 照常返回，不 503——与 /traceback timeline 的降级策略一致
    try:
        source_ips = db_tasks.query_source_ips([t["task_id"] for t in tasks])
    except Exception as exc:  # noqa: BLE001 —— 降级路径，不区分故障类型
        logger.warning("[TaskList] DB 不可用，历史清单降级为无 source_ip: %s", exc)
        source_ips = {}
    for t in tasks:
        t["source_ip"] = source_ips.get(t["task_id"])

    return {"tasks": tasks}
