"""inference 域 —— `{run}/inference/` 下推理链路产物的编解码与读写。

    from app.storage import inference

    inference.append_detections(run, [frame, ...])     # 在线写回，追加
    inference.read_detections(run)                     # 离线回读，ts 升序
    facts = inference.read_temporal(run)               # 读 → 合并 → 写
    inference.write_temporal(run, merged)              # 整体替换

`run` 是 `RunIdentity`（来自 `app.storage.runs`），读写口都只收它。

产物按**产出层**分模块：`_detection` 管目标检测产物（L1），`_temporal` 管时序分析产物
（L3）+ 离线逐帧类别概率，`_alarm` 管离线规则层的告警（L4）。共用 `_layout`（域根与文件名）和 `_jsonl`（行框定与原子写）。

## 对外成员

    detections.jsonl      append_detections / read_detections        路线 B（追加）
    temporal.jsonl      read_temporal / write_temporal         路线 C（原子整体替换）
    label_probs.npz     read_label_probs / write_label_probs   路线 C（原子整体替换）
    cache_{name}.npz    read_offline_cache / write_offline_cache   路线 C；离线策略的中间产物，内容归策略
    alarms.jsonl        read_alarms / write_alarms             路线 C；离线规则层的告警
    查询                query_has_offline_results              有分段事实或有逐帧概率

货币是 `app.types` 的跨服务契约：`FrameDetection`（`app.types.detection`）与
`TemporalEvent` / `TemporalSegment` / `LabelProbs`（`app.types.temporal`）与 `Alarm`（`app.types.alarm`）。本域不出自己的类型——没有「从文件名
解出来的身份」这种形状（对照 `hls` 的段身份由 `track + start_ms` 组合表达），故没有 `types.py`。

## 两条调用方必须知道的约束

- **`write_temporal` 是整体替换，不是追加。** `temporal.jsonl` 里分段与 `TemporalEvent` 共居，盲写会
  吃掉既有的全部事实。正确姿势：`read_temporal` → 按调用方语义挑出要保留的 → `write_temporal(合并结果)`
  （离线 Runner 丢全部旧分段、留 `TemporalEvent`）。保留哪些是调用方语义，不是格式事实，故留在调用方。
- **`read_detections` 按 ts 升序是契约；`read_temporal` 不排序。** 后者两型没有共同时间键
  （`TemporalEvent.ts` 对 `TemporalSegment.start`），层没有依据替调用方选。

## 刻意没有的成员

    append_temporal     `TemporalEvent` 今天零生产者；在线打点落地时再加，那时它才有 owner
    iter_detections     离线要的是全序列，流式口没有消费方
    detections_path 等  层外没有取用载荷字节的位置，不出路径

## 落盘结构

    {root}/{task_id}/{step_id}/{run_id}/inference/
      detections.jsonl      每帧一行：ts + {流名: [检测框]} + 帧分辨率
      temporal.jsonl      每条一行：`type` 判别 event / segment
      label_probs.npz     离线分割逐帧类别概率：ts [T] + probs [T,C] + labels [C]
      cache_{name}.npz    离线策略中间产物缓存（如 mstcn2-role-embed 的手部嵌入），随 run 目录 TTL 回收
      alarms.jsonl        离线规则层告警，每条一行；缺失（读出 None）= 没核对过，空 = 核对过、无告警
      .{name}.tmp         路线 C 的暂存，换名后即消失

## 边界

**不管**：批缓冲、run 生命周期（谁该 supersede、何时 flush）、失败要不要重试、事实该保留
谁——全在调用方。**本域不持锁**：同一 run 的写由调用侧串行（规范 §6）。IO 失败一律 `OSError` 原样抛，包成什么由调用方定。
"""

from ._alarm import read_alarms, write_alarms
from ._cache import read_offline_cache, write_offline_cache
from ._detection import append_detections, read_detections
from ._temporal import (
    query_has_offline_results,
    read_label_probs,
    read_temporal,
    write_label_probs,
    write_temporal,
)

__all__ = [
    "append_detections",
    "query_has_offline_results",
    "read_alarms",
    "read_detections",
    "read_label_probs",
    "read_offline_cache",
    "read_temporal",
    "write_alarms",
    "write_label_probs",
    "write_offline_cache",
    "write_temporal",
]
