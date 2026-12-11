"""
Lab 视频段导出与 Label Studio 提交。

模块：
- service: 入口，无活体的模块函数——送标流程（校验 → 剪片 → 上传 → 释放使用权）、整轨导出的任务归属与 LS 探活
- types: 送标流程的入参出参形状（ClipRange / ClipOutcome / SubmitOutcome）
- label_studio_client: Label Studio HTTP API 极简客户端（multipart 上传 mp4）
- runtime_config: 送标页面可改的 Label Studio 运行时状态（持久化到 JSON）

被路由层 app/routers/lab.py 使用。本 `__init__` 不做 re-export，调用方走深路径：

    from app.services.lab import service as lab_service
    from app.services.lab.types import ClipRange
    from app.services.lab import runtime_config
"""
