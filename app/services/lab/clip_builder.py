"""ClipBuilder —— 选窗口、算墙钟、定输出位置，把媒体区间交给 HLS 出片。

    spec = ClipSpec(run, start_media_ms, end_media_ms)   # run: RunIdentity
    res  = ClipBuilder().build_one(spec, job_dir)        # res.output_path / res.start_ms

**区间收媒体刻度、产出带回绝对墙钟**：浏览器算不出真墙钟（媒体轴是压紧的），换算在后端做。
理由见 `docs/update/20260919_VIDEO_TIMEBASE_SELECTION.md` §5.3。

本类只做 Lab 的业务编排：

    选窗口       hls.query_timeline(run, raw).select(start, end)；空 = 区间出界
    业务上限     单段时长上限（路由层也校验一次，这里是兜底）
    墙钟元数据   由同一个 window 算出 start_ms / end_ms / duration_ms
    输出位置     job_dir 下的 clip mp4
    异常翻译     HLS 领域异常 → ClipBuildError / ClipRangeOutOfBoundsError / ClipRangeGapError

**媒体执行（临时清单 / FFmpeg / 失败清理）全在 `app.storage.hls.export_in_range`**，本类不持有
ffmpeg 路径、不写清单、不做资源存在性检查——不要再在这里长出第二份实现。

窗口是"墙钟元数据与导出素材一致"的唯一凭据：`start_ms` / `end_ms` 由它算出，再原样交给 HLS，
域内会校验它与清单落点仍一致（窗口选好后清单被追加/回收时直接拒绝，不让两者静默错位）。
"""

from __future__ import annotations

import logging
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from app.types.run import RunIdentity
from app.storage import hls

logger = logging.getLogger(__name__)

# 送标只吃 raw：processed 是渲染结果，标注要的是原始画面。
RAW_TRACK = "raw"


# ---------------------------------------------------------------------------
# 对外数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClipSpec:
    """一个待导出的视频段，区间用媒体刻度表达（理由见模块 docstring）。

    Attributes:
        run: 取哪个 run 的 raw 段
        start_media_ms: 区间起点，相对该 run raw 轨媒体轴原点的毫秒（= `currentTime × 1000`）
        end_media_ms: 区间终点，必须 > `start_media_ms`
    """

    run: RunIdentity
    start_media_ms: int
    end_media_ms: int

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_media_ms - self.start_media_ms)


@dataclass(frozen=True)
class ClipResult:
    """一个 `ClipSpec` 的产出。

    `start_ms` / `end_ms` 是后端由清单换算出的**绝对墙钟**：落库与 LS 元数据要回答的是
    "这段素材是几点拍的"，媒体刻度回答不了。
    """

    spec: ClipSpec
    output_path: Path
    start_ms: int
    end_ms: int
    duration_ms: int
    size_bytes: int
    n_source_segments: int


class ClipBuildError(Exception):
    """ClipBuilder 通用错误基类。"""


class ClipRangeOutOfBoundsError(ClipBuildError):
    """目标媒体区间整个落在该 step 的媒体轴之外，一个段都没选中。"""


class ClipRangeGapError(ClipBuildError):
    """选中的相邻段之间有真实录制停顿；跨越它的区间不产出成片。"""


# ---------------------------------------------------------------------------
# 主类
# ---------------------------------------------------------------------------


class ClipBuilder:
    """从 raw 轨拼出 ms 精度 mp4。"""

    def __init__(
        self,
        temp_root: Optional[Path] = None,
        max_duration_ms: int = 300_000,
    ):
        """
        Args:
            temp_root: 临时输出根目录；不传则用 `{storage_base_dir}/.lab_exports`
            max_duration_ms: 单段时长上限（兜底防御；上层路由也会拒绝）
        """
        from app.settings import settings

        self._max_duration_ms = int(max_duration_ms)

        if temp_root is None:
            temp_root = settings.storage_base_dir / ".lab_exports"
        self._temp_root = Path(temp_root)
        self._temp_root.mkdir(parents=True, exist_ok=True)

    # -------- public API --------

    def new_job_dir(self) -> Path:
        """为本次提交的全部产物建一个 nonce 子目录。"""
        job_dir = self._temp_root / secrets.token_hex(6)
        job_dir.mkdir(parents=True, exist_ok=False)
        return job_dir

    def build_one(self, spec: ClipSpec, job_dir: Path) -> ClipResult:
        """生成单个 clip 的 mp4。

        Raises:
            ClipRangeOutOfBoundsError: 区间与任何段都不相交
            ClipRangeGapError: 区间跨越真实录制停顿
            ClipBuildError: 入参非法 / 缺 init / 缺段 / ffmpeg 失败、超时、未找到
        """
        if spec.end_media_ms <= spec.start_media_ms:
            raise ClipBuildError(
                f"Invalid range: end_media_ms={spec.end_media_ms} "
                f"<= start_media_ms={spec.start_media_ms}"
            )
        if spec.duration_ms > self._max_duration_ms:
            raise ClipBuildError(
                f"Clip duration {spec.duration_ms} ms exceeds max {self._max_duration_ms} ms"
            )

        window = hls.query_timeline(spec.run, RAW_TRACK).select(
            spec.start_media_ms, spec.end_media_ms
        )
        if not window:
            raise ClipRangeOutOfBoundsError(
                f"No {RAW_TRACK} segments overlap media range "
                f"[{spec.start_media_ms}, {spec.end_media_ms}) ms "
                f"for {spec.run}"
            )

        start_ms = window.wall_ms_at(spec.start_media_ms)
        end_ms = window.wall_ms_at(spec.end_media_ms)
        # 区间尾越过轨尾时 `wall_ms_at` 会贴到末段段尾，产物也就只有那么长。`duration_ms`
        # 必须跟着收——否则落库与 LS 元数据里的时长比真实 mp4 长（`end_ms − start_ms`
        # 与 `duration_ms` 对不上）。UI 侧越不过 `<video>.duration`，直调 API 容易踩。
        duration_ms = min(spec.duration_ms, max(0, end_ms - start_ms))

        output_path = job_dir / f"clip_{start_ms}_{end_ms}.mp4"
        size_bytes = self._export(spec, window, output_path)

        return ClipResult(
            spec=spec,
            output_path=output_path,
            start_ms=start_ms,
            end_ms=end_ms,
            duration_ms=duration_ms,
            size_bytes=size_bytes,
            n_source_segments=len(window),
        )

    def build_all(
        self, specs: List[ClipSpec]
    ) -> Tuple[Path, List[Tuple[ClipSpec, Optional[ClipResult], Optional[Exception]]]]:
        """批量构建。单个失败不影响其它。

        Returns:
            `(job_dir, [(spec, result_or_None, exception_or_None)])`
        """
        job_dir = self.new_job_dir()
        outcomes: List[Tuple[ClipSpec, Optional[ClipResult], Optional[Exception]]] = []
        for spec in specs:
            try:
                outcomes.append((spec, self.build_one(spec, job_dir), None))
            except ClipBuildError as e:
                logger.warning(
                    "[Lab] ClipBuilder failed for task=%s step=%s run=%s media[%d,%d]: %s",
                    spec.run.task_id, spec.run.step_id, spec.run.run_id,
                    spec.start_media_ms, spec.end_media_ms, e,
                )
                outcomes.append((spec, None, e))
        return job_dir, outcomes

    def cleanup(self, job_dir: Path) -> None:
        """删掉一个 job_dir 及其全部产物。失败只 warning（清理失败不该让提交结果翻车）。"""
        try:
            if job_dir.exists() and job_dir.is_dir():
                shutil.rmtree(job_dir)
        except OSError as e:
            logger.warning("[Lab] Failed to cleanup job_dir=%s: %s", job_dir, e)

    # -------- internal --------

    def _export(self, spec: ClipSpec, window: hls.MediaTimeline, output_path: Path) -> int:
        """把区间交给 HLS 出片，并把领域异常翻译成送标错误码所依据的异常。

        映射（对外 `error_code` 由 `services.lab.service` 决定）：

            ExportRangeGapError   → ClipRangeGapError        range_gap
            ExportNoSegments      → ClipRangeOutOfBoundsError range_out_of_bounds
            InitMissing           → ClipBuildError            ffmpeg_failed
            其余 ExportError      → ClipBuildError            ffmpeg_failed

        `ExportNoSegments` 走"出界"这一档：区间与任何已登记段都不相交，与空窗口同义。
        """
        try:
            return hls.export_in_range(
                spec.run,
                RAW_TRACK,
                window,
                start_media_ms=spec.start_media_ms,
                end_media_ms=spec.end_media_ms,
                output_path=output_path,
            )
        except hls.ExportRangeGapError as e:
            raise ClipRangeGapError(str(e)) from e
        except hls.ExportNoSegments as e:
            raise ClipRangeOutOfBoundsError(str(e)) from e
        except hls.InitMissing as e:
            raise ClipBuildError(str(e)) from e
        except hls.ExportError as e:
            raise ClipBuildError(str(e)) from e
