> 更新时间：2026-11-29
> 依据来源：当前路由、回放控制台、媒体配置和测试
> 可信级别：以当前仓库代码、配置和测试为准

# Traceback And Media Service

追溯为一次 run 生成 VOD 清单和带告警的时间轴。`/traceback` 负责 run 选择、查询和签发媒体 URL，`/media` 负责校验签名并交付文件。段和时长由存储层发布，告警由平台库提供。
端点契约见 [追溯 API](../api/traceback.md) 与 [媒体 API](../api/media.md)。

## 一次回放固定一个 run

每个请求只解析一次 `RunIdentity`。指定 `run_id` 时读取该次 run。缺省时读取该步骤最新可见 run。同一步骤重启时，独立请求可能解析到不同 run。
控制台先取时间轴确定 `run_id`，两轨清单均携带这个 ID。清单签发的 init 和 fragment URL 同样绑定这个 run，播放中途换代也不会混入新录像。
[run 解析](../../app/routers/utils/runs.py) · [控制台回放](../../app/static/console/pages/run.js)

新 run 可见可能早于首段录像登记，此时回放可能无段。选择最新 run 的请求不会退回上一次录像。可见性与保留期见 [存储架构](ARCHITECTURE_STORAGE_AND_SCHEMA.md)。

## 两套坐标：墙钟与媒体轴

- 墙钟表示采集时刻，断流有宽度。时间轴的 `duration_ms` 是 raw 与 processed 的并集墙钟跨度。
- 媒体位置按所选轨的 `EXTINF` 累计。进度条、视频播放头和告警标记分别使用该轨的 `media_duration_ms`、`currentTime` 和 `media_offset_ms`。
- 后端通过 `MediaTimeline` 做时间换算。浏览器用各轨清单里的 `PROGRAM-DATE-TIME` 和 `EXTINF` 按段换算，在同一墙钟上同步双轨。
  某轨当时无画面时，同步会将它标为无可用画面。告警跳转则允许吸附到下一段。直接用「首段墙钟 + 播放时长」会在断流后错位。
  [时间轴设计](DESIGN_HLS_TIMELINE.md) · [前端清单换算](../../app/static/console/api/playlist.js)

平台库告警按任务和步骤存储，回放用 run 存续区间 `[run_id, successor)` 过滤，再投影到所选轨。断流时长按该轨相邻段墙钟间隙累计。平台库不可用时仍返回从磁盘得到的时间轴，告警标记为空。
[时间轴路由](../../app/routers/traceback.py) · [告警读取](../../app/db/alarms.py)

## 播放清单是已登记录像的 VOD 快照

清单保留段的 `EXTINF`，通过 `EXT-X-MAP` 绑定同轨 init，并用 `EXT-X-ENDLIST` 封闭这一批已发布的段。没有登记的片段不参与回放。
先检查是否有已发布段，再检查 init 是否可用，分别表达无录像和录像暂不可用。
组装由 [VOD 生成器](../../app/services/utils/vod_playlist.py) 和 [回放路由](../../app/routers/traceback.py) 分工。

**回放清单必须同时注册 GET 与 HEAD。** Safari / AVPlayer 等原生 HLS 播放栈会用 HEAD 探测清单，FastAPI 当前路由需显式注册。漏注册会返回 405，还可能触发网关的扫描计数。
[追溯测试](../../tests/test_traceback_router.py) · [网关说明](SERVICE_GATEWAY_MEDIAMTX.md)

## 媒体访问按签名身份重建路径

带有效期的 HMAC token 绑定 run、文件名和资源类型。媒体路由分别校验 init 与 fragment 的类型，解析标准命名后通过存储层重建路径，避免把 token 中的字符串直接当文件路径。
有效期与密钥由 [Settings](../../app/settings.py) 配置。使用自动生成的进程内密钥时，重启会使旧 token 失效。
[媒体路由](../../app/routers/media.py) · [签发校验](../../app/routers/utils/media_token.py) · [令牌测试](../../tests/test_media_token.py)
