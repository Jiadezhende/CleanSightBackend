# 视频领域模型：URI 编码器回放清单与媒体定位

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)、[ARCHITECTURE_API_SURFACE](../kb/ARCHITECTURE_API_SURFACE.md)（2026-12-12）

## 概述

按 [视频领域模型提案](20261211_VIDEO_DOMAIN_MODEL_PROPOSAL.md) 落地回放与媒体交付面：新增 `build_playlist(run, track, *, uri_encoder)` 与 `query_segment(run, track, start_ms)`；`VodEntry` / `render_vod` 收为包内实现；`/traceback` playlist 不再自行组装清单条目，`/media/segment` 不再自行拼路径。

## 变更背景

- 之前回放路由同时负责段枚举、init 校验、token 签发、`VodEntry` 组装和 m3u8 渲染；视频领域只提供骨架，HTTP 层知道太多领域事实。
- 媒体路由用 `segment_path` + `_existing_file` 自行判断存在性，没有校验段是否仍登记在已发布清单中；孤儿文件可被已签发 token 取到。
- 提案要求上游只提供一个 `uri_encoder`，领域读取一次清单、遍历已发布段、构造条目并渲染全文；init 与段共用同一个回调，`None` 表示 init。

## 主要改动

| 部件 | 改动 |
|---|---|
| `app/storage/hls/_read.py` | 新增 `build_playlist`：一次快照；无段 `NoSegments`；缺 init `InitMissing`；init 用 `uri_encoder(run, track, None)`、段用 `start_ms`；原始 EXTINF 秒值直接进入清单 |
| `app/storage/hls/_read.py` | 新增 `query_segment`：先确认段属于已发布清单，再 `is_file()`；否则 `SegmentMissing` |
| `app/storage/hls/_read.py` | 新增 `NoSegments` / `SegmentMissing` 源事实异常 |
| `app/storage/hls/_vod.py` | 保持包内格式实现；新增 URI 非空、无 CR/LF / 控制字符 / 裸引号校验；`VodEntry` / `render_vod` 不再从 facade 导出 |
| `app/storage/hls/_export.py` | `ExportNoSegments` / `ExportSegmentMissing` 改为继承 `NoSegments` / `SegmentMissing`，保留旧导出异常类别 |
| `app/routers/traceback.py` | playlist 改为 `build_playlist` + 闭包 `uri_encoder`（捕获 base_url、signer、run）；`NoSegments -> 404`、`InitMissing -> 503`、`PlaylistCorrupt -> 500` |
| `app/routers/media.py` | segment 路由改为 `query_segment`；`SegmentMissing -> 404`；init 继续 `query_init` |
| `docs/api/traceback.md` / `docs/api/media.md` | 补 500 损坏清单说明；404 说明包含「未登记 / 文件缺失」 |

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| 回放清单 | 路由组装 `VodEntry` + `render_vod` | 领域 `build_playlist` + 上游 `uri_encoder` |
| token / URI | 路由自己签 token 并拼 URL | 闭包编码器；领域不导入 `MediaToken` |
| 媒体路径 | `segment_path` + 路由自查存在 | `query_segment` 同时校验已发布与文件存在 |
| VOD 类型公开面 | `VodEntry` / `render_vod` | 包内 `_vod` |
| 段 URI 精度 | 路由从段容器取 `duration_s` | 快照原始 EXTINF 秒值直接进入清单 |

## 验证

| 命令 | 结果 |
|---|---|
| `python -m pytest tests/ -q` | **1354 passed** |
| `python integration_tests/test_hls_export.py` | **15/15 passed** |

新增/更新覆盖：init 回调参数为 `None`、段回调为 `start_ms`、`0` 不被当成 init、回调异常、换行 URI、缺 init、空段、EXTINF 精度、PDT、TARGETDURATION；孤儿段 token 404；损坏清单 500；playlist 404/503 优先级不变。

## 残余风险 / 后续

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| `query_segment` 返回路径与随后打开文件之间仍有回收竞争 | 播放期间文件被清理会得到 404 / 读取失败 | 与提案一致；不在本批引入资源锁 |
| 损坏清单返回 500，不再伪装为空轨 | 以前静默跳过的坏行现在会报错 | 属提案目标；先在变更记录观察真实清单质量 |
| 上游 `uri_encoder` 异常原样传播 | 编码失败会让整份清单构建失败 | 符合「不输出部分清单」；调用方负责重试与错误映射 |
| 知识库仍写「媒体路由通过 `segment_path` 重建路径」 | 入口名已过时 | 由人发起沉淀时更新 `SERVICE_TRACEBACK_MEDIA.md` / `ARCHITECTURE_API_SURFACE.md` |
