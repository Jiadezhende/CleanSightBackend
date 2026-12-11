> 更新时间：2026-12-12
> 依据来源：当前回放与媒体路由、HLS 读侧、控制台及测试
> 可信级别：以当前仓库代码、配置和测试为准

# 回放与媒体服务

追溯为一次 run 生成 VOD 清单和带告警的时间轴。`/traceback` 负责 run 选择、HTTP URI 编码和响应，`/media` 负责验签与文件交付；段集合、时间换算、清单格式和资源存在性由 HLS 领域提供。端点契约见 [追溯 API](../api/traceback.md) 与 [媒体 API](../api/media.md)。

## 一次回放固定一个 run

每个请求只解析一次 `RunIdentity`。指定 `run_id` 时读取该次 run；缺省时读取该步骤最新可见 run。控制台先取时间轴确定 `run_id`，再用它请求两轨清单；清单签发的 init 和 fragment URL 同样绑定该 run，播放中途换代不会混入新录像。
[run 解析](../../app/routers/utils/runs.py) · [控制台回放](../../app/static/console/pages/run.js)

新 run 可见可能早于首段录像登记，此时回放可能无段。选择最新 run 不会回退到更早的录像。可见性与保留期见 [存储架构](ARCHITECTURE_STORAGE_AND_SCHEMA.md)。

## 录像范围看 raw，播放坐标看所选轨

`query_track(run, track)` 一次读取每轨段索引，返回 `TrackMeta`：已发布段、墙钟范围、媒体时长与累计断流来自同一份快照。`build_timeline(meta)` 只在内存中构造 `MediaTimeline`，不再次读盘。
[轨道查询](../../app/storage/hls/_read.py) · [时间换算](../../app/storage/hls/_timeline.py)

- 时间轴的录像起止和 `duration_ms` 只取 raw 的墙钟跨度，包含断流空洞。processed 不扩张该范围；缺 raw 时范围为零，不回退到 processed。
- `media_duration_ms`、告警的 `media_offset_ms` 和 `gap_total_ms` 按请求轨道计算。processed 单独存在时，其播放坐标仍可正常返回；反之，缺所选轨时媒体时长为零。
- 媒体位置按索引中的整数 `duration_ms` 累加。浏览器从生成的清单读取 `EXTINF` 与 `PROGRAM-DATE-TIME`，在同一墙钟上同步两轨；断流中的告警可吸附到下一段，超出轨道范围的落点贴边。
- 断流总量由领域按同轨相邻段的墙钟空隙计算，HTTP 只返回累计量及是否有断流，不返回逐缺口列表。不能用 raw 墙钟跨度减所选轨媒体时长来推导断流。

平台库告警按任务和步骤存储，回放用 run 存续区间 `[run_id, successor)` 过滤，再投影到所选轨，而非按 raw 录像范围截断。所选轨为空时事件偏移为零。数据库不可用时告警列表为空，磁盘时间轴仍可返回。
[时间轴路由](../../app/routers/traceback.py) · [告警读取](../../app/db/alarms.py) · [前端清单换算](../../app/static/console/api/playlist.js)

## 回放清单由领域生成，URI 由 HTTP 层编码

`hls.build_playlist` 读取一次轨道快照，先判有无段，再通过 `query_init` 检查同轨 init。路由提供两个必填编码器：init 收 `(run, track)`，segment 收 `(run, track, start_ms)`，分别生成签名 HTTP URL。路由不组装段条目，也不接触文件命名规则。
[回放路由](../../app/routers/traceback.py) · [清单入口](../../app/storage/hls/_read.py)

包内 `PlaylistRenderer` 先绑定 init URI 和段 URI 编码规则，再渲染选定的 `SegmentMeta` 集合。浏览器清单带 PDT，导出清单使用本地绝对路径且不带 PDT；两者共享 `EXT-X-MAP`、三位小数 `EXTINF`、`TARGETDURATION` 和 `EXT-X-ENDLIST` 的构造。渲染器不读盘、不选段、不保存渲染进度，URI 非法或编码失败时不返回部分清单。
[清单格式](../../app/storage/hls/_m3u8.py) · [渲染测试](../../tests/test_hls_vod.py)

缺段、缺 init 与损坏索引分别表达无录像、资源暂不可用和存储数据异常；HTTP 映射见 API 契约。缺 init 的事实与提示由 `query_init` 统一给出，提示使用任务、步骤和轨道，不要求路由重新计算文件名。

**回放清单同时注册 GET 与 HEAD。** Safari / AVPlayer 等原生 HLS 播放栈会用 HEAD 探测清单，漏注册会得到 405，并可能触发网关扫描计数。
[追溯测试](../../tests/test_traceback_router.py) · [网关说明](SERVICE_GATEWAY_MEDIAMTX.md)

## 媒体访问按签名身份查询已发布资源

HMAC token 携带任务、步骤、可选 run、资源类型和轨道身份；段 token 另带非负段键 `ts_ms`，init token 不带段键。载荷不含文件名，命名规则始终留在 HLS 域内。媒体入口校验签名、期限及资源类型，再把轨道字符串转换为 `Track`。
[签发校验](../../app/routers/utils/media_token.py) · [媒体入口](../../app/routers/media.py)

- fragment 通过 `query_segment` 取得已登记且仍存在的文件；仅在盘上存在的孤儿文件不能凭旧 token 取出。
- init 通过 `query_init` 取得已确认存在的文件；同名目录和悬空链接不算可用 init。
- 正常回放签发的 token 固定 run。签发侧主动省略 run 时，媒体入口仍按最新可见 run 解析；run 被回收后不能继续交付。

路径查询与随后打开文件之间仍可能遇到源录像回收，媒体读取没有源素材租约。有效期与密钥取 [Settings](../../app/settings.py)；未配置稳定密钥时使用进程内随机密钥，重启后旧 token 失效。token 形状、HTTP 错误与缓存约定以 [媒体 API](../api/media.md) 为准。
[媒体令牌测试](../../tests/test_media_token.py)
