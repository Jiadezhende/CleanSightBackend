"""
存储 TTL 清理 Worker（单例见 `instance.py`，启停见包 `lifespan()`）

录制扫描职责（保持原有周期）：
- 清空回收区 `{db_dir}/.trash/`（上一轮 rmtree 没删掉的残留）
- 删除**目录自身 mtime** 超过 cleanup_days 天的 step 目录（2026-05 起 step 为最小粒度），
  删除走 `app.storage.utils.fs.remove`（先 rename 进回收区，原子）
- 顺手清空被全部 step 抽走后留下的空 task_id 目录（只认数字目录名）

导出扫描独立运行：按任务 lease 时间戳与文件锁回收 .lab_exports，默认每分钟扫描。
判据为什么是 step 目录自身的 mtime，见 `_scan_and_clean` 的 docstring。
"""

import logging
import re
import threading
import time
from pathlib import Path

from app.storage.utils import fs as _fs
from app.storage import exports

logger = logging.getLogger(__name__)


class CleanupWorker:
    """后台 TTL 清理 Worker"""

    def __init__(
        self,
        db_dir: Path,
        cleanup_days: int,
        interval_seconds: int = 3600,
        *,
        enable_cleanup: bool = True,
        enable_export_cleanup: bool = True,
        export_ttl_seconds: int = 1800,
        export_cleanup_interval_seconds: int = 60,
        export_root: Path | None = None,
    ):
        self.enable_cleanup = enable_cleanup
        self.enable_export_cleanup = enable_export_cleanup
        self.export_ttl_seconds = export_ttl_seconds
        self.export_interval = export_cleanup_interval_seconds
        self.export_root = export_root
        if min(interval_seconds, export_cleanup_interval_seconds, export_ttl_seconds) <= 0:
            raise ValueError("Cleanup intervals and export TTL must be positive")
        self.db_dir = db_dir
        self.cleanup_days = cleanup_days
        self.interval_seconds = interval_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="CleanupWorker"
        )
        self._thread.start()
        logger.info(
            "[CleanupWorker] Started, interval=%ds, retention=%dd",
            self.interval_seconds,
            self.cleanup_days,
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        if not self.enable_export_cleanup:
            logger.warning("[CleanupWorker] Export TTL cleanup disabled; export files will accumulate")
        now = time.monotonic()
        step_due = now + self.interval_seconds
        export_due = now + self.export_interval
        while self.enable_cleanup or self.enable_export_cleanup:
            due = min(step_due if self.enable_cleanup else float("inf"),
                      export_due if self.enable_export_cleanup else float("inf"))
            if self._stop_event.wait(max(0, due - time.monotonic())):
                return
            now = time.monotonic()
            if self.enable_cleanup and now >= step_due:
                self._safe_scan(self._scan_and_clean)
                step_due = time.monotonic() + self.interval_seconds
            if self.enable_export_cleanup and now >= export_due:
                self._safe_scan(self._scan_exports)
                export_due = time.monotonic() + self.export_interval

    @staticmethod
    def _safe_scan(scan) -> None:
        try:
            scan()
        except Exception:
            logger.exception("[CleanupWorker] Scan failed; will retry next interval")

    def _scan_exports(self) -> int:
        """Only expired, unlocked export jobs; use the export root's own trash."""
        root = self.export_root if self.export_root is not None else exports.root_path()
        if not root.exists() or exports.is_link(root):
            return 0
        trash = root / _fs.TRASH_NAME
        if trash.exists() and exports.is_link(trash):
            logger.warning("[CleanupWorker] Skip linked export trash | path=%s", trash)
            return 0
        # Avoid following links/junctions even in a leftover trash entry.
        _fs.purge_trash(root=root, skip_links=True)
        cutoff = time.time() - self.export_ttl_seconds
        deleted = 0
        for path in self._iterdir(root):
            try:
                if exports.is_link(path):
                    continue
                modern = bool(re.fullmatch(r"[0-9a-f]{32}", path.name)) and path.is_dir()
                legacy = (bool(re.fullmatch(r"[0-9a-f]{12}", path.name)) and path.is_dir()
                          or path.is_file() and path.match("step_*.mp4"))
                if not (modern or legacy):
                    continue
                lease = path / ".lease" if modern else None
                if lease is not None and lease.exists():
                    if exports.is_link(lease):
                        continue
                    with lease.open("r+b") as stream:
                        if not exports.try_lock(stream):
                            continue
                        # Re-read after locking: release may have renewed the TTL.
                        if lease.stat().st_mtime > cutoff:
                            continue
                elif path.stat().st_mtime > cutoff:
                    continue
                # Released jobs are never reopened. Windows requires closing the lock
                # handle before moving the directory; other sweepers may win the race.
                if _fs.remove(path, root=root) is _fs.Removed.REMOVED:
                    deleted += 1
                    logger.info("[CleanupWorker] Deleted export | path=%s", path)
            except OSError:
                logger.warning("[CleanupWorker] Export cleanup failed | path=%s", path, exc_info=True)
        return deleted

    def _scan_and_clean(self) -> int:
        """扫描并删除过期 step 目录 + 清空 task_id 父目录，返回删除的 step 数量。

        **判据 = `{task}/{step}/` 目录自身的 `st_mtime`，不下钻**，超过 `cleanup_days` 天即删，
        整个 step（含其下所有 run）一起删，不区分 run。

        `{step}/` 的直接子项只有 run 目录，目录 mtime 只在增删直接子项时变，所以它就是最近一次
        `runs.allocate` 的时刻：TTL 从该 step 最后一次开跑算起。段与检测结果落在
        `{step}/{run_id}/{domain}/`，写入不刷新它。

        ⚠ **活跃 step 不免疫**：一个连续跑满 `cleanup_days` 的 run 会被删掉自己正在写的目录（写者
        随即 `FileNotFoundError`）。任务超时远短于 `cleanup_days`，触发不到；调小 `cleanup_days`
        或引入长跑任务时要重新评估。
        """
        _fs.purge_trash(root=self.db_dir)

        cutoff = time.time() - self.cleanup_days * 86400
        deleted = 0

        for step_dir in self._iter_step_dirs():
            try:
                mtime = step_dir.stat().st_mtime
            except OSError as e:
                # 扫描期间被删 / 不可读：等同于没扫到
                logger.debug("[CleanupWorker] Skip unreadable step dir %s: %s", step_dir, e)
                continue

            if mtime >= cutoff:
                continue

            # FAILED 时 `_fs.remove` 已记 warning，盘上原样不动，下一轮再试
            if _fs.remove(step_dir, root=self.db_dir) is _fs.Removed.REMOVED:
                deleted += 1
                logger.info("[CleanupWorker] Deleted step dir: %s", step_dir)

        # 顺手清理被掏空的 task_id 父目录（仅删空目录，rmdir 对非空目录会安全失败）。
        # 只认数字目录名：`.trash/`、`.lab_exports/` 空着也不归这里删
        empty_tasks = 0
        for task_dir in self._iterdir(self.db_dir):
            if not task_dir.is_dir() or not task_dir.name.isdigit():
                continue
            try:
                next(task_dir.iterdir())
            except StopIteration:
                try:
                    task_dir.rmdir()
                    empty_tasks += 1
                    logger.info("[CleanupWorker] Removed empty task dir: %s", task_dir)
                except OSError as e:
                    logger.debug("[CleanupWorker] Skip non-removable empty task dir %s: %s", task_dir, e)
            except OSError as e:
                logger.debug("[CleanupWorker] Skip unreadable task dir %s: %s", task_dir, e)

        if deleted or empty_tasks:
            logger.info(
                "[CleanupWorker] Scan complete: deleted %d step(s), %d empty task dir(s)",
                deleted, empty_tasks,
            )

        return deleted

    def _iter_step_dirs(self):
        """`{db_dir}/{task_id}/{step_id}/` 全体，**两级都只认十进制数字目录名**。

        数字过滤使 `.lab_exports/`（导出任务，独立扫描）与 `.trash/`（回收区）不进入
        step 扫描。判据只看目录 mtime，不由这里显式挡，一个 15 天没动过的
        导出临时目录就会被当成过期 step 删掉。

        **不复用 `app.storage.tasks.list_step_ids`**：本 worker 扫的是注入的 `self.db_dir`，
        而 `tasks`/`_root` 的路径一律从 `settings` 解析——两者在生产同源，但让删除动作认一个
        它自己没扫过的根，是不必要的错位风险。
        """
        for task_dir in self._iterdir(self.db_dir):
            if not task_dir.is_dir() or not task_dir.name.isdigit():
                continue
            for step_dir in self._iterdir(task_dir):
                if step_dir.is_dir() and step_dir.name.isdigit():
                    yield step_dir

    @staticmethod
    def _iterdir(directory: Path):
        """遍历目录；不存在 / 不可读时产出空序列。"""
        try:
            yield from directory.iterdir()
        except OSError as e:
            logger.debug("[CleanupWorker] Skip unreadable dir %s: %s", directory, e)
