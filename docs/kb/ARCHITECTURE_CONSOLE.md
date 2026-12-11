> 更新时间：2026-12-12
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准；旧 docs 仅作待核验参考

# 控制台把实时监控、回放、分析与送标连到同一个 run

控制台入口为 `/ui-f3m8/console/`，FastAPI 单一静态挂载提供 `app/static/console/` 与本地前端库。Vue 3 与 hls.js 随静态资源发布。浏览器使用 hash 路由，API 同源调用。页面通过 `api/endpoints.js` 取后端数据，`api/adapters.js` 转换展示用结构；阶段名称和能力取自 `/admin/stages`。

| 页面 | 运行职责 |
| --- | --- |
| 总览 `#/tasks` | 用 Lab 任务清单列出有 raw 录像的任务与步骤，按 `run_id` 进入工作台。平台库模式在磁盘候选上过滤补充，DB 查询失败时响应降级为磁盘模式 |
| 实时 `#/live` | 列出活跃任务，只为聚焦的一路连接视频 WS 并轮询信号与告警；标记画面停滞，可携告警墙钟跳转回放 |
| 回放 `#/run/<task>/<step>/<run>` | 固定 run 选择 raw、processed 或双轨，查看断流、平台告警、离线分段、概率与疑似违规；可导出录像、裁剪 raw 并送标、按能力提交离线作业 |
| 分析 `#/offline` | 汇总离线作业和终态，链接到对应 run。全站共用队列轮询，运行完成后刷新当前结果 |
| 运维 `#/system` | 检查健康与 MediaMTX 状态、查看在线队列和指标，管理 Label Studio 与任务清单来源 |

## 工作台以 raw 轨为主，双轨按墙钟对时

- 先由 raw timeline 锁定 `run_id`，再加载两轨清单及该 run 的离线产物。processed 清单缺失时仍可回放 raw。录像范围以 raw 为基准，播放时长和告警落点取请求轨道；双轨通过清单的 `PROGRAM-DATE-TIME` 与段时长建立墙钟对应关系。告警、跳转和裁剪使用所选时间轴上的媒体坐标；实时页传来的墙钟 `at` 在工作台对齐。见 [回放路由](../../app/routers/traceback.py) 与 [前端坐标换算](../../app/static/console/api/playlist.js)。
- 后端只提供累计断流，不下发逐缺口列表。[工作台](../../app/static/console/pages/run.js) 将 `gaps` 保持为空，因此逐断点标记与按断点拆分不提供有效数据；跨断流裁剪仍由后端拒绝，不能依赖前端提前拦截。
- 回放事件面板区分平台告警和离线违规。后者从 admin 的 run 级读取口取得，带时间位置的可跳转，整段判定作为清单项展示。分段与逐帧概率由 AI / Lab 路由提供。
- 送标区间在 raw 轴上拖选、校验并保存本地草稿，后端提供提交上限和逐段结果；失败段可重提。[Lab 服务](SERVICE_LAB.md) 编排业务校验与上传，媒体裁剪与时钟换算由 HLS 领域完成。

## 代码来源

- `app/main.py`、`app/static/console/{index.html,app.js}`、`app/static/console/core/router.js`
- `app/static/console/api/{http,endpoints,catalog,adapters,jobs,playlist}.js`、`app/static/console/pages/`
- `app/static/console/components/{dual-player,timeline}.js`
- `app/routers/{admin,ai,lab,health,task,traceback}.py`、`tests/test_static_mount.py`
