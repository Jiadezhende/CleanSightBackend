"""hls 域 —— `{run}/hls/` 下那一整套播放产物的定位、编解码、读写、导出与清单格式。

    from app.storage import hls

    ref = hls.insert_segment(run, "raw", frames)                # 交帧，拿身份键
    hls.read_segment(run, ref, width=W, height=H)               # 交身份键，拿帧（逆运算）
    hls.segment_path(run, ref)                                  # 要路径时再问
    n = hls.export(run, "raw", output_path=out)                 # 整轨导出（-c copy）
    n = hls.export_in_range(run, "raw", window,                 # 区间导出（重编码裁剪）
                            start_media_ms=a, end_media_ms=b, output_path=out)

`run` 是 `RunIdentity`（来自 `app.storage.runs`），读写口都只收它。

对外**两个写读动作 + 一个导出面 + 一组定位/枚举/格式函数**。调用方交出内存里的 `Frame`
序列，拿回这段的身份键；ffmpeg 编码 fMP4、tfdt 修补、sidecar、init、playlist 五件事全在域内，
一件都不出现在签名上。`read_segment` / `iter_frames` 是读向的对称件：给身份键或墙钟区间，
拿回带原始 ts 的 `Frame`，**只服务 raw 轨**（processed 不落 sidecar）。

## 对外成员

    ① 段容器   SegmentRef / Segment
               list_segments            **段枚举的唯一入口**：段 + EXTINF 真时长
               list_segments_in_range   其中落在某墙钟区间里的那些（同源、同返回类型）
               segment_path / init_path / sidecar_path / playlist_path     定位（给路径）
               segment_name / init_name / ts_to_ms                         命名与时间码
    ② Frame    read_segment / iter_frames
    ③ 写       insert_segment
    ④ 媒体轴   MediaTimeline / PlacedSegment
               query_timeline           一条轨展开成媒体轴，墙钟↔媒体换算（`_timeline`）
               GAP_THRESHOLD_MS / gaps / first_gap / total_gap_ms
                                        断流判定（阈值 + 真实停顿），导出与回放时间轴共用
    ⑤ 查询     HlsSpan / query_span     若干轨的段在墙钟上的并集跨度
               query_has_segments / query_has_init
    ⑥ 导出     export / export_in_range 整轨转封装 / 区间精确裁剪（`_export`）
               ExportError 及六个子类    领域异常，业务层负责翻译
    ⑦ VOD 格式 VodEntry / render_vod    **唯一的 VOD 清单文本实现**（`_vod`）
               条目 URI 由调用方给：域内导出写源素材绝对路径，回放写签名 HTTP URL

**名字只给装配，路径归定位。** `segment_name` / `init_name` 输出裸文件名，域外消费者是 VOD
清单装配（回放要拼 `EXT-X-MAP` 与段行）；域内导出直接写绝对路径，不走命名。`ts_to_ms` 供
调用方把帧 ts 对齐到段键（recording 的队列标签）。解析方向不给域外：`parse_segment_name` 与
`_SEGMENT_RE` 留在包内（`_read` 用它读回清单条目），`parse_init_name` 已删除——媒体 token 改
身份载荷后，外部没有"拿名字换身份"的需求了。

**「有哪些段」只由清单回答。** 文件系统枚举（`iterdir` + 文件名正则）曾是并行的第二个入口，
已整个从域里删除（2026-09-19）——留着就是第二个真源，而 `__all__` 拦不住包内误用。盘上有文件
但清单没条目 = 不是段：那可能是在途段，也可能是登记失败的段，两种喂给下游都是缓冲洞或
ffmpeg 静默截短。收口后**「可播」不再是限定词**，故容器叫 `Segment`、枚举叫 `list_segments`
——域里不存在"不可播的段"这一类。

**第三种产出要进来先问一句：它是段的元数据，还是给别人消费的装配产物？** VOD 清单是后者，
但它与 LIVE 清单共享同一份格式真源，故整体在域内（`_vod`）——**只出文本，不碰 token、
HTTP URL 与文件系统**，URI 由调用方定好了再交进来。写侧落盘的 `{track}_playlist.m3u8` 也是
本域产物，读它得出的逐段 EXTINF 由 `list_segments` 出口，解析器 `_m3u8.entries` 保持包内私有。

## 落盘结构

    {root}/{task_id}/{step_id}/{run_id}/hls/
      {track}_segment_{ts_ms}.mp4   段（fMP4 fragment）
      {track}_init.mp4              该轨的 init 段，首段产出、整条 playlist 复用
      {track}_playlist.m3u8         LIVE 形态清单，只追加、不写 ENDLIST
      raw_segment_{ts_ms}.idx       raw 轨逐帧 ts sidecar（float64），仅离线反查用
      .stage_{track}_{ts_ms}/       写入事务的暂存目录，commit 后即删

两条轨（`raw` / `processed`）**各自独立**：各有各的段、init 与清单，互不引用。
detection 不在本域落盘——它由 `inference` 域按帧 ts 单源写入。

**导出清单不落在这里**：每次导出在自己的临时目录里写一份 VOD 清单（条目是素材绝对路径），
结束即回收。素材目录只读也能导出，同一素材的并发导出互不干扰。

## 三条时间线，一个 `eff_fps`

段的编码帧率由帧 ts 反推（`(N-1)/span`），它同时决定三个值，**必须同源**：

    编码帧率   ffmpeg -framerate 按它编 N 帧 → 媒体时长 = N/fps
    EXTINF     清单里声明的段时长，= N/fps
    tfdt       该段在媒体轴上的落点，= 此前所有 EXTINF 之和 × 90000

写岔任何一个都**不报错**，表现是 hls.js 段尾停摆、总时长缩水或画面丢一截。完整推导见
`docs/update/20260908_EXTINF_TFDT_CONTRACT.md`。

## 边界

**进本域**：文件名、目录布局、m3u8 文本、fMP4 字节、`.idx` 二进制、编解码、导出执行，以及
为它们起 ffmpeg。**不进**：切多长一段、失败重试几次、留多久、谁来调、并发几个；产物保留与
权限是调用方的事（成功产物归调用方，输出位置由调用方决定——本域只拒绝覆盖已有目标）。

**并发**：本域不持锁。同一 `(run, track)` 的写必须串行——由调用侧的 `SerialTaskQueue` 构造，
失效表现见 `_write` 的「并发」一节。导出只读源素材、各自用自己的临时目录，不参与这条串行。

**调用点已全部迁入本域**（2026-09-16）：routers 四处、`lab` 的 clip/export 两处都经本域读写。
`read_segment` / `iter_frames` 目前无生产调用方，为离线 ROI 视觉特征预留。

## 域内分工

    types.py     本域的资源容器：SegmentRef / Segment / HlsSpan
                 （stdlib only、不 import 同包任何模块 —— 它是子包的底）
    _layout.py   域根 / 文件名 / 轨道白名单 / stage 目录（域名在此只出现一次；不枚举目录）
    _encode.py   eff_fps 反推与媒体时长
    _decode.py   段 → 帧序列（ffmpeg），帧号 ↔ sidecar 下标对齐，帧级裁剪
    _fmp4.py     帧序列经 stdin → fMP4 fragment + init（ffmpeg），tfdt hex-patch
    _m3u8.py     LIVE 清单文本：写侧（头 / 条目 / 累计）+ 读侧（逐段 EXTINF）
    _idx.py      sidecar 的 float64 布局
    _write.py    写侧对外动作：insert_segment（stage → adjust → commit）
    _read.py     读侧对外动作：list_segments / list_segments_in_range / query_*
    _timeline.py 媒体轴：MediaTimeline / PlacedSegment / 断流判定（不碰盘）
    _export.py   整轨与区间导出：源检查、临时清单、执行、产物检查、失败收尾
    _vod.py      VOD 清单文本（唯一的格式实现）

本文件是 **facade**（re-export 域的公开面）：调用方分不出 `hls` 是包还是模块。代价是
re-export 会连带加载上面这些实现模块，故它们的**模块级必须保持 stdlib + `app.types`**，
重依赖（cv2）不进本域模块级，`app.settings` 只在执行时于函数体内读，导入预算才守得住。

规范见 `docs/kb/DESIGN_STORAGE_LAYER.md`。
"""

from ._decode import iter_frames, read_segment
from ._export import (
    ExportError,
    ExportExecutionError,
    ExportInitMissing,
    ExportNoSegments,
    ExportRangeError,
    ExportRangeGapError,
    ExportSegmentMissing,
    export,
    export_in_range,
)
from ._layout import (
    TRACKS,
    init_name,
    init_path,
    playlist_path,
    segment_name,
    segment_path,
    sidecar_path,
    ts_to_ms,
)
from ._read import (
    list_segments,
    list_segments_in_range,
    query_has_init,
    query_has_segments,
    query_span,
    query_timeline,
)
from ._timeline import (
    GAP_THRESHOLD_MS,
    MediaTimeline,
    PlacedSegment,
    first_gap,
    gaps,
    total_gap_ms,
)
from ._vod import VodEntry, render_vod
from ._write import insert_segment
from .types import HlsSpan, Segment, SegmentRef

__all__ = [
    "GAP_THRESHOLD_MS",
    "HlsSpan",
    "ExportError",
    "ExportExecutionError",
    "ExportInitMissing",
    "ExportNoSegments",
    "ExportRangeError",
    "ExportRangeGapError",
    "ExportSegmentMissing",
    "MediaTimeline",
    "PlacedSegment",
    "Segment",
    "SegmentRef",
    "TRACKS",
    "VodEntry",
    "export",
    "export_in_range",
    "first_gap",
    "gaps",
    "init_name",
    "init_path",
    "insert_segment",
    "iter_frames",
    "list_segments",
    "list_segments_in_range",
    "playlist_path",
    "query_has_init",
    "query_has_segments",
    "query_span",
    "query_timeline",
    "read_segment",
    "render_vod",
    "segment_name",
    "segment_path",
    "sidecar_path",
    "total_gap_ms",
    "ts_to_ms",
]
