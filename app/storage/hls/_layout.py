"""hls 域的定位与命名 —— 域内每条路径都从这里出来。

    {root}/{task_id}/{step_id}/{run_id}/hls/
      {track}_segment_{ts_ms}.mp4   段（fMP4 fragment）      {track}_init.mp4   该轨 init
      {track}_playlist.m3u8         LIVE 清单               raw_segment_{ts_ms}.idx  逐帧 ts
      .stage_{track}_{ts_ms}/       写入暂存

路径函数的第一个参数是 `run: RunIdentity`（由调用方经 `runs.query` / `runs.allocate` 取得）。

**段身份是 `track + start_ms` 的组合**：清单里的段名先 `parse_segment_start` 解出
`start_ms`（同时校验轨道），路径由 `track + start_ms` 重建，绝不进字符串拼接。没有外部
字符串入口：HTTP token 装的是身份（track / ts_ms），名字只在域内生成与读回，不接外面
传来的文件名。域里不另建 `SegmentRef` / `SegmentIdentity`。

`ts_ms` 是**向下取整**到毫秒（按 ts 的精确值，不是 `int(ts * 1000)`）不是四舍五入：读侧
段级定位建立在「段名 ts ≤ 段内首帧 ts」之上，进位会让它落到前一段。共享换算在
`app.types.media.wall_ms`。

**本模块不枚举目录**——「有哪些段」只由清单回答（`_read._read_snapshot`）。

依赖上界：stdlib + `app.types`。规范见 `docs/kb/DESIGN_STORAGE_LAYER.md` §3。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Tuple

from app.storage.utils import root as _root
from app.types.media import wall_ms
from app.types.run import RunIdentity

# 本域的域名 —— 全文件只出现这一次。
_DOMAIN = "hls"

# 合法轨道。两条轨各有各的 playlist 与 init，互不相干。
TRACKS: Tuple[str, ...] = ("raw", "processed")

# 产物文件名 —— 内容归本域自己持有，`_root` 对其零知识。
_SEGMENT_SUFFIX = ".mp4"
_SIDECAR_SUFFIX = ".idx"

# 段名格式，同时是 `parse_segment_start` 的校验器：斜杠、`..`、绝对路径、非法 track、非数字 ts
# 一律匹配不上。解析方向只服务域内读回清单条目，不接外部字符串。
_SEGMENT_RE = re.compile(r"^(?P<track>raw|processed)_segment_(?P<ts_ms>\d+)\.mp4$")


def domain_dir(run: RunIdentity, *, create: bool = False) -> Path:
    """本域在该 run 下的根目录 —— 域内所有路径函数都经它。`create` 语义见 `_root.domain_dir`。

    无前导下划线是因为同包兄弟模块与 `runs` 要用它：**包内**公开，仍不出包。
    """
    return _root.domain_dir(run, _DOMAIN, create=create)


def require_track(track: str) -> str:
    """校验轨道名，返回原值；非法抛 `ValueError`。**包内公开、不出包**（facade 的 `__all__`
    不含它）。

    不给默认轨道：写错轨会静默写进另一条 playlist（两轨都合法），产物齐全、无一端报错，
    只是回放时 raw 里混进了渲染画面。
    """
    if track not in TRACKS:
        raise ValueError(f"Invalid track: {track!r}, expected one of {TRACKS}")
    return track


def ts_to_ms(ts: float) -> int:
    """墙钟秒 → 文件名里的 `ts_ms`。**向下取整**不是四舍五入，理由见模块 docstring。

    实现委托 `app.types.media.wall_ms`：HLS 与 recording 的队列标签共用同一个舍入规则。
    """
    return wall_ms(ts)


def segment_name(track: str, start_ms: int) -> str:
    """`(track, start_ms)` → 段文件名（域内 `parse_segment_start` 的逆运算）。

    **包内公开、不出包**：写侧落盘、读侧解析与域内导出都用它；域外装配清单不需要名字
    （回放给签名 URL、导出给素材绝对路径），定位一律走 `query_segment`。
    """
    return f"{require_track(track)}_segment_{int(start_ms)}{_SEGMENT_SUFFIX}"


def parse_segment_start(name: str, track: str) -> Optional[int]:
    """段文件名 → `start_ms`；不是合法段名或不属于 `track` 返回 `None`。

    只服务域内读回自己写的清单条目，不出包：外部没有拿名字换身份的需求。不抛——清单里
    有非法条目时由 `_read` 判定为 `PlaylistCorrupt`，本函数只回答"这一个名字解不解得出"。
    """
    require_track(track)
    m = _SEGMENT_RE.match(name)
    if m is None or m.group("track") != track:
        return None
    return int(m.group("ts_ms"))


def segment_path(
    run: RunIdentity, track: str, start_ms: int, *, create: bool = False,
) -> Path:
    """段文件路径。`create=True` 时确保 `hls/` 目录存在（写任何产物前用它）。"""
    return domain_dir(run, create=create) / segment_name(track, start_ms)


def sidecar_path(run: RunIdentity, track: str, start_ms: int) -> Path:
    """段的逐帧 ts sidecar 路径（同名换后缀）。

    **只有 raw 轨会产出它**，但本函数对任何轨道都给得出路径——"该不该写"是写侧的事。
    """
    return segment_path(run, track, start_ms).with_suffix(_SIDECAR_SUFFIX)


def init_path(run: RunIdentity, track: str) -> Path:
    """该轨的 fMP4 init 段路径。**按 track 分开**——两轨各有各的 EXT-X-MAP，共用一个文件名
    会让后写的那条轨指向别人的 init。
    """
    return domain_dir(run) / init_name(track)


def init_name(track: str) -> str:
    """init 段的**文件名**——LIVE playlist 的 `EXT-X-MAP:URI` 写的是它，不是绝对路径。

    **包内公开、不出包**：写侧清单头、读侧解析与域内导出用它；域内导出清单外置到临时目录，
    `EXT-X-MAP` 写的是 `init_path` 的绝对路径。定位一律走 `init_path` / `query_init`。
    """
    return f"{require_track(track)}_init.mp4"


def playlist_path(run: RunIdentity, track: str) -> Path:
    """该轨的 LIVE playlist 路径。"""
    return domain_dir(run) / f"{require_track(track)}_playlist.m3u8"


def stage_dir(run: RunIdentity, track: str, start_ms: int) -> Path:
    """该段写入事务的暂存目录。

    **与目标同卷**（就在 `hls/` 里面），`os.replace` 才是原子换名而不是跨卷复制；目录名
    **与产物同键**（不是随机 nonce），故每段最多留一份残留、重试自然复用。它匹配不上
    `_SEGMENT_RE`，读侧枚举天然跳过。
    """
    return (
        domain_dir(run)
        / f".stage_{require_track(track)}_{int(start_ms)}"
    )
