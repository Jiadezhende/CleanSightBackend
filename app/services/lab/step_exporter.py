"""整轨导出：把 HLS 的整轨 remux 失败翻成路由可映射的三档，产物位置由调用方定。"""

from __future__ import annotations

from pathlib import Path

from app.storage import hls
from app.types.run import RunIdentity


class StepExportError(Exception):
    """整轨导出失败基类，路由映射 500。"""


class StepExportNoSegments(StepExportError):
    """该 run 该轨没有可导出的段（无段 / 全是在途段），路由映射 404。"""


class StepExportInitMissing(StepExportError):
    """step 目录缺 `{track.value}_init.mp4`，fMP4 fragment 无法解码，路由映射 503。"""


def export_track(run: RunIdentity, track: hls.Track, *, output_path: Path) -> hls.ExportResult:
    """纯 remux 该 run 该轨的全部落盘段；输出位置与产物使用权由调用方负责。

    Raises:
        StepExportNoSegments: 无段 / 段全在途
        StepExportInitMissing: 缺 `{track.value}_init.mp4`
        StepExportError: 缺段 / ffmpeg 失败 / 超时 / 目标已存在
    """
    try:
        return hls.export_track(run, track, output_path=output_path)
    except hls.ExportNoSegments as e:
        raise StepExportNoSegments(str(e)) from e
    except hls.InitMissing as e:
        raise StepExportInitMissing(str(e)) from e
    except hls.ExportError as e:
        raise StepExportError(str(e)) from e
