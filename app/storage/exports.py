"""导出任务目录与使用锁；保留时长、扫描调度和删除策略由 cleanup daemon 决定。

allocate() 返回已持锁任务，close() 只释放使用权并更新时间，不删除文件。
任务关闭后不可重新使用。源媒体与导出目录分离，根配置在使用时读取。
"""
from __future__ import annotations

import logging
import os
import stat
import time
import uuid
from pathlib import Path
from typing import BinaryIO

logger = logging.getLogger(__name__)


def root_path() -> Path:
    from app.settings import settings

    return (Path(settings.lab_export_temp_dir) if settings.lab_export_temp_dir
            else settings.storage_base_dir / ".lab_exports")


def is_link(path: Path) -> bool:
    """包括 Windows junction；3.11 尚无 Path.is_junction。"""
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def try_lock(stream: BinaryIO) -> bool:
    """尝试独占锁定首字节；文件关闭时操作系统自动释放锁。"""
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


class ExportJob:
    """一次任务的使用权。调用方必须在编码、上传或响应结束的 finally 中关闭。"""

    def __init__(self, path: Path, lease: BinaryIO):
        self.path = path
        self._lease = lease

    @property
    def closed(self) -> bool:
        return self._lease.closed

    def file(self, name: str) -> Path:
        if self.closed:
            raise RuntimeError("Export job is already closed")
        if Path(name).name != name or name in ("", ".", "..", ".lease"):
            raise ValueError("Expected an export filename")
        return self.path / name

    def close(self) -> None:
        if self.closed:
            return
        try:
            now = time.time()
            os.utime(self.path / ".lease", (now, now))
        except OSError:
            logger.warning("[Exports] Failed to update lease | path=%s", self.path, exc_info=True)
        finally:
            self._lease.close()

    def __enter__(self) -> ExportJob:
        if self.closed:
            raise RuntimeError("Export job is already closed")
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def allocate(*, root: Path | None = None) -> ExportJob:
    """创建独立 UUID 目录并持有锁；不重新打开旧任务。"""
    root = Path(root) if root is not None else root_path()
    root.mkdir(parents=True, exist_ok=True)
    path = root / uuid.uuid4().hex
    path.mkdir()
    lease = (path / ".lease").open("x+b")
    try:
        lease.write(b"0")
        lease.flush()
        if not try_lock(lease):
            raise OSError(f"Cannot lock newly allocated export job: {path}")
        return ExportJob(path, lease)
    except BaseException:
        lease.close()
        raise
