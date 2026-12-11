"""
存储 TTL 清理：独立调度过期 step 与导出任务回收（只依赖 `app.storage`）

本 `__init__` 不做 re-export，只有 docstring + lifespan()，消费方走深路径：

    单例  from app.daemons.cleanup.instance import cleanup_worker
    类    from app.daemons.cleanup.worker import CleanupWorker
    配置  from app.daemons.cleanup.config import CleanupConfig, get_cleanup_config
"""

from contextlib import asynccontextmanager

__all__ = ["lifespan"]


@asynccontextmanager
async def lifespan():
    """cleanup 生命周期：录制和导出回收都关闭时不起线程。

    单例 import 写在函数体内（规范 §3）。
    """
    from .config import get_cleanup_config
    from .instance import cleanup_worker

    config = get_cleanup_config()
    if not config.enable_cleanup and not config.enable_export_cleanup:
        import logging
        logging.getLogger(__name__).warning(
            "[CleanupWorker] Export TTL cleanup disabled; export files will accumulate"
        )
        yield
        return

    cleanup_worker.start()
    try:
        yield
    finally:
        cleanup_worker.stop(timeout=5.0)
