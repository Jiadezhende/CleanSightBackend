"""hls 域 —— `{run}/hls/` 下播放产物的定位、编解码、读写、导出与清单格式。

    from app.storage import hls

    meta = hls.query_track(run, "raw")                  # 轨道快照 + 同源汇总
    text = hls.build_playlist(run, "raw", uri_encoder=encode)   # 回放 VOD 清单
    path = hls.query_segment(run, "raw", meta.segments[0].start_ms)
    result = hls.export_clip(run, "raw", hls.MediaRange(0, 5_000), output_path=out)

`run` 是 `RunIdentity`（来自 `app.storage.runs`），读写口都只收它。

## 对外成员

    ① 模型     Track / SegmentMeta / TrackMeta / MediaRange / UriEncoder
               query_track / build_timeline / MediaTimeline   墙钟↔媒体换算
    ② 写入     insert_segment(run, track, frames) -> SegmentMeta
               SegmentExists                                   重复段拒绝
    ③ 回放     build_playlist(run, track, *, uri_encoder)     只让上游决定 URI
    ④ 交付     query_segment / query_init                     已校验存在的文件路径
    ⑤ 帧读取   iter_frames                                     流式、恒 raw
    ⑥ 导出     export_track / export_clip                      整轨转封装 / 区间重编码
               ExportResult / ClipExportResult                 产物大小、段数与裁剪元数据
               ExportError 及五个子类                          导出专有失败，业务层负责翻译
               InitMissing / NoSegments / SegmentMissing / PlaylistCorrupt
                                                              回放、交付、导出共用源事实

**段身份 = `run + track + start_ms`**：域里没有独立的段身份对象，也不收用户文件名。
`query_track` 是「有哪些段」的查询入口；`query_segment` 才确认文件存在。

**清单只读一次**：`query_track` 返回的快照、`build_playlist` 的渲染输入、导出选段都从同一次
清单读取派生；不另开第二份真源，也不为了展示按墙钟重排。

**命名与解析不出包**：段文件名与 init 文件名的生成/解析只在 `_layout`；外部要路径一律经
`query_segment` / `query_init`，时间戳转段键用 `app.types.media.wall_ms`。

## 落盘结构

    {root}/{task_id}/{step_id}/{run_id}/hls/
      {track}_segment_{ts_ms}.mp4   段（fMP4 fragment）
      {track}_init.mp4              该轨的 init 段，首段产出、整条 playlist 复用
      {track}_playlist.m3u8         LIVE 形态清单，只追加、不写 ENDLIST
      raw_segment_{ts_ms}.idx       raw 轨逐帧 ts sidecar（float64），仅离线反查用
      .stage_{track}_{ts_ms}/       写入事务的暂存目录，commit 后即删

两条轨（`raw` / `processed`）各自独立：各有各的段、init 与清单，互不引用。

## 边界

**进本域**：文件名、目录布局、m3u8 文本、fMP4 字节、`.idx` 二进制、编解码、导出执行，以及
为它们起 ffmpeg。**不进**：切多长一段、失败重试几次、留多久、导出任务队列与 TTL、HTTP 状态。

**并发**：本域不持锁。同一 `(run, track)` 的写必须串行——由调用侧的 `SerialTaskQueue` 构造。
导出只读源素材、各自使用调用方分配的任务目录，不参与这条串行。

## 域内分工

    types.py     对外模型：Track / SegmentMeta / TrackMeta / MediaRange / 导出结果
    _layout.py   域根 / 文件名 / 轨道白名单 / stage 目录（身份 = track + start_ms）
    _encode.py   eff_fps 反推与媒体时长
    _decode.py   段 → 帧序列（ffmpeg），sidecar 对齐，帧级裁剪
    _fmp4.py     帧序列经 stdin → fMP4 fragment + init（ffmpeg），tfdt hex-patch
    _m3u8.py     LIVE 清单文本：严格读、写侧头 / 条目 / 累计
    _idx.py      sidecar 的 float64 布局
    _write.py    写侧对外动作：insert_segment（stage → adjust → commit）
    _read.py     读侧对外动作：query_track / build_playlist / query_segment / query_init
    _timeline.py 媒体轴：MediaTimeline / 换算 / 内部断流判定（不碰盘）
    _export.py   整轨与区间导出：选段、清单、执行、产物检查、结构化结果
    _vod.py      VOD 清单文本（包内唯一格式实现）

本文件是 **facade**（re-export 域的公开面）：调用方分不出 `hls` 是包还是模块。代价是
re-export 会连带加载上面这些实现模块，故它们的**模块级必须保持 stdlib + `app.types`**，
重依赖（cv2）不进本域模块级，`app.settings` 只在执行时于函数体内读，导入预算才守得住。

规范见 `docs/kb/DESIGN_STORAGE_LAYER.md`。
"""

from ._decode import SidecarMissing, iter_frames
from ._export import (
    ExportError,
    ExportExecutionError,
    ExportNoSegments,
    ExportRangeError,
    ExportRangeGapError,
    ExportSegmentMissing,
    export_clip,
    export_track,
)
from ._layout import TRACKS
from ._read import (
    InitMissing,
    NoSegments,
    PlaylistCorrupt,
    SegmentMissing,
    build_playlist,
    query_init,
    query_segment,
    query_track,
)
from ._timeline import EmptyTimelineError, MediaTimeline, build_timeline
from ._write import SegmentExists, insert_segment
from .types import (
    ClipExportResult,
    ExportResult,
    MediaRange,
    SegmentMeta,
    Track,
    TrackMeta,
    UriEncoder,
)

__all__ = [
    "ClipExportResult",
    "EmptyTimelineError",
    "ExportError",
    "ExportExecutionError",
    "ExportNoSegments",
    "ExportRangeError",
    "ExportRangeGapError",
    "ExportResult",
    "ExportSegmentMissing",
    "InitMissing",
    "MediaRange",
    "MediaTimeline",
    "NoSegments",
    "PlaylistCorrupt",
    "SegmentExists",
    "SegmentMeta",
    "SegmentMissing",
    "SidecarMissing",
    "TRACKS",
    "Track",
    "TrackMeta",
    "UriEncoder",
    "build_playlist",
    "build_timeline",
    "export_clip",
    "export_track",
    "insert_segment",
    "iter_frames",
    "query_init",
    "query_segment",
    "query_track",
]
