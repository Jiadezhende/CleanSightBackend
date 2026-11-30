> 更新时间：2026-11-29
> 依据来源：当前 Lab 路由、服务、控制台与测试
> 可信级别：以当前仓库代码、配置和测试为准。未实测的影响单独标注

# Lab Service

Lab 负责把录像片段送往 Label Studio、将已落盘的整轨录像导出为 MP4，以及把离线分割概率投影成回放曲线。路由负责请求校验、run 解析和响应，服务负责阻塞式导出与上传，路由通过线程池调用这些操作。
[Lab API](../api/lab.md) · [路由](../../app/routers/lab.py) · [服务入口](../../app/services/lab/service.py)

## 同一个 run 串起列表、回放与分析

- 任务列表只展示各步骤最新可见 run 中已有 raw 段的条目。只创建 run 或已落盘检测结果，都不足以开始回放和送标。平台库模式用 DB 过滤和补充字段，库不可用时本次退回磁盘模式。
- 列表给出的 `run_id` 用于锁定后续回放、送标与下载。逐帧概率来自同一次离线分析产物，按所选轨的媒体轴投影。没有概率产物时曲线为空。
  Lab 读取概率用于展示，合规侧的用法见 [推理服务](SERVICE_INFERENCE.md)。
- 当前任务列表在异步处理函数内同步查库、扫盘，可能占用事件循环。影响程度未实测。
  [列表和概率路由](../../app/routers/lab.py) · [控制台回放工作台](ARCHITECTURE_CONSOLE.md)

## 送标按 raw 媒体轴切片，产物用墙钟溯源

操作员在 raw 轨播放位置上选择区间。裁剪按已登记清单定位相交段，跨真实停顿的区间会拒绝，越过轨尾的请求按实际覆盖范围缩短。片段重新编码以满足精确裁剪，文件名与响应使用墙钟区间供溯源。
服务逐文件上传到 Label Studio，文件名是素材在标注端的墙钟溯源入口。
[裁剪实现](../../app/services/lab/clip_builder.py) · [断流与坐标](DESIGN_HLS_TIMELINE.md#4-墙钟与媒体位置都按轨道清单换算) · [上传客户端](../../app/services/lab/label_studio_client.py)

每个片段独立裁剪和上传，单片失败会体现在该片结果里，工作台可只重提失败片段。请求可保留失败产物，保留下来的目录目前没有自动回收。
[提交逻辑](../../app/services/lab/service.py) · [工作台送标](../../app/static/console/pages/run-label.js)

## 整轨下载直接换容器

整轨导出读取某个 run 所选轨的已发布段并换封装，无需重复编码。录制未结束时，下载得到导出时已登记的部分。完成响应后由路由回收临时产物。客户端断开可能留下残留文件，后续导出会清扫过期的整轨产物。
[整轨导出](../../app/services/lab/step_exporter.py) · [下载路由](../../app/routers/lab.py)

两种导出都用有限的 VOD 清单处理已登记片段，并有 FFmpeg 超时。
当前成功检查仍可能接受静默截短的产物，验收要求与已知缺口见 [分段拼接](DESIGN_SEGMENT_CONCAT.md#5-产物验收与失败模式)。

## 配置与验收入口

Lab 持久化的页面配置可覆盖 Label Studio 地址、项目和任务来源等运行选项。访问凭证由部署 Settings 提供。提交和裁剪限制由服务统一定义，工作台使用服务下发的上限。
[Lab 运行配置](../../app/services/lab/runtime_config.py) · [部署配置](SERVICE_SETTINGS.md) · [限制定义](../../app/services/lab/service.py)

改送标时验证 run 固定、跨断流拒绝、轨尾缩短和单段失败可重试。改下载时验证只取已发布片段、保留选轨和回收临时文件。
[送标路由测试](../../tests/test_lab_router_submit.py) · [Lab 服务测试](../../tests/test_lab_service.py) · [裁剪测试](../../tests/test_lab_clip_builder.py) · [整轨导出测试](../../tests/test_lab_step_exporter.py)
