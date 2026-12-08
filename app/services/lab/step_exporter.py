"""StepExporter —— 整轨导出的业务侧：输出位置、孤儿回收与异常翻译。

    输入：(run: RunIdentity, track)
    输出：单个 mp4 的路径，内容 = 该 run 该轨此刻已登记的全部段按时序拼接

与 ClipBuilder 的分工：

    ClipBuilder   媒体区间裁剪   → HLS `export_in_range`（重编码）
    StepExporter  整轨导出       → HLS `export`（纯 -c copy remux）

媒体执行全在 `app.storage.hls._export`：源资源检查、临时清单、ffmpeg 命令、超时、产物检查
与失败回收。本类只剩 Lab 自己的三件事：

- **输出位置**：产物落在 `temp_root`，文件名带 nonce；产物归调用方（路由层）删。
- **业务产物回收**：客户端中途断开时 Starlette 的 `BackgroundTask` 不保证跑到，靠
  `_sweep_orphans` 按 TTL 兜底。
- **异常翻译**：HLS 领域异常 → `StepExport*`，路由据此决定 404 / 503 / 500。

为什么不复用区间导出这条路：整轨是纯换容器（段落盘时已是 H.264/yuv420p），零 CPU、零二次
画质损失；区间导出必须 `-ss/-to + libx264` 重编码。两者的成本与产物性质不同，不合并。
"""

from __future__ import annotations

import logging
import secrets
import time
from pathlib import Path
from typing import Optional

from app.types.run import RunIdentity
from app.storage import hls

logger = logging.getLogger(__name__)


# 孤儿产物回收阈值：客户端中途断开时 Starlette 的 BackgroundTask 不保证跑到，
# 需要这层兜底。`.lab_exports` 不在 CleanupWorker（app/daemons/cleanup）的扫描范围内 —— 它只认**两级都是
# 十进制数字**的 `{task}/{step}/` 目录，`.lab_exports` 这个名字直接被跳过。
# ⚠ 这是**显式依赖**：TTL 判据是目录 mtime，谁把这个临时目录
# 改成数字名，它就会在 cleanup_days 后被当成过期 step 整个删掉，而这边不会有任何提示。
_ORPHAN_TTL_SECONDS = 30 * 60


class StepExportError(Exception):
    """StepExporter 通用错误基类。"""


class StepExportNoSegments(StepExportError):
    """该 run 该轨没有可导出的段（无段 / 全是在途段）。"""


class StepExportInitMissing(StepExportError):
    """step 目录缺 `{track}_init.mp4`，fMP4 fragment 无法解码。"""


class StepExporter:
    """整 step 导出器。"""

    def __init__(self, temp_root: Optional[Path] = None):
        """
        Args:
            temp_root: 产物输出根目录；不传则用 {storage_base_dir}/.lab_exports（与 ClipBuilder 同目录）
        """
        from app.settings import settings

        if temp_root is None:
            temp_root = settings.storage_base_dir / ".lab_exports"
        self._temp_root = Path(temp_root)
        self._temp_root.mkdir(parents=True, exist_ok=True)

    # -------- public API --------

    def export(self, run: RunIdentity, track: str) -> Path:
        """导出该 run 的指定轨为单个 mp4，返回产物路径。

        产物归调用方所有——用完须自行删除（路由层挂 BackgroundTask）。

        Raises:
            StepExportNoSegments: 无段 / 段全在途
            StepExportInitMissing: step 目录缺 init.mp4
            StepExportError: 缺段 / ffmpeg 失败 / 超时 / 未找到 / 目标冲突
        """
        self._sweep_orphans()

        task_id, step_id = run.task_id, run.step_id
        output_path = (
            self._temp_root
            / f"step_{task_id}_{step_id}_{track}_{secrets.token_hex(6)}.mp4"
        )

        try:
            size_bytes = hls.export(run, track, output_path=output_path)
        except hls.ExportNoSegments as e:
            raise StepExportNoSegments(str(e)) from e
        except hls.ExportInitMissing as e:
            raise StepExportInitMissing(str(e)) from e
        except hls.ExportError as e:
            raise StepExportError(str(e)) from e

        logger.info(
            "[Lab] step export done: task=%s step=%s track=%s size=%.1fMB",
            task_id, step_id, track, size_bytes / 1024 / 1024,
        )
        return output_path

    # -------- internal --------

    def _sweep_orphans(self) -> None:
        """删除 temp_root 下超过 TTL 的历史产物。失败只打 warning。"""
        cutoff = time.time() - _ORPHAN_TTL_SECONDS
        try:
            candidates = list(self._temp_root.glob("step_*.mp4"))
        except OSError as e:
            logger.warning("[Lab] sweep orphans failed to list %s: %s", self._temp_root, e)
            return
        for p in candidates:
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                    logger.info("[Lab] swept orphan export: %s", p.name)
            except OSError as e:
                logger.warning("[Lab] sweep orphan failed %s: %s", p, e)
