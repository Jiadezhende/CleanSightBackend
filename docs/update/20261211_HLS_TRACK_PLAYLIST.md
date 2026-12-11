# HLS 轨道枚举与统一清单构造

> **变更状态**：生效中（2026-12-11）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)、[DESIGN_HLS_TIMELINE](../kb/DESIGN_HLS_TIMELINE.md)、[DESIGN_SEGMENT_CONCAT](../kb/DESIGN_SEGMENT_CONCAT.md)（2026-12-12）

## 概述

HLS 及录制、Lab、回放调用链统一使用 `Track` 枚举；字符串只在输入输出边界出现。浏览器与导出共用 `_m3u8.render`，init 与 segment 编码器分别必传，移除 `VodEntry` 及重复装配。

## 变更背景

每轨段索引已经统一成 `SegmentMeta` 整数毫秒模型，但回放和导出仍分别构造另一份 VOD 条目。Track 原为 Literal，内部签名仍是 str，路径链反复检查合法值。审查决定用枚举贯穿领域，并让 m3u8 模块完成从已选段到文本的完整纯构造流程。

## 方案详情

```text
HTTP 参数 / token 字符串 → 边界 Track 转换 → 领域读取/定位/导出
录制固定轨道 → Track.RAW / Track.PROCESSED → 领域写入
已选 SegmentMeta → init/segment URI 编码器 → _m3u8.render → VOD 文本
                                                        → 导出调用方写临时文件
```

| 部件 | 实现 | 结果 |
| --- | --- | --- |
| 轨道类型 | `app/storage/hls/types.py` | `Track(str, Enum)`；不提供 `str | Track` 或重复合法性检查 |
| 外部输入 | traceback/lab/admin/ai 请求模型、media 路由 | 请求参数由框架转换；token 在媒体入口转换一次 |
| 内部调用 | recording、lab、router utils、HLS 各模块 | 固定轨道直接用枚举，路径/文件名/错误资源身份取 `.value` |
| 清单构造 | `app/storage/hls/_m3u8.py` | 收已选段，直接编码 URI 并渲染文本；不读盘、不选段、不写文件 |
| 编码契约 | `InitUriEncoder`、`SegmentUriEncoder` | 分别为 `(run, track)` 与 `(run, track, start_ms)`；两者必传 |
| 消费者 | `_read.build_playlist`、`_export._write_manifest` | 浏览器写 PDT，导出不写 PDT；共享构造函数 |

### 清单与接口

`build_playlist` 的关键字参数改为 `init_uri_encoder`、`segment_uri_encoder`。init 不再通过 `start_ms=None` 编码，零段键直接传给 segment 编码器。`_m3u8.render` 直接使用 `SegmentMeta.duration_ms`，整数计算 TARGETDURATION，用 `divmod(ms, 1000)` 输出三位小数 EXTINF。原 `_vod`、`VodEntry`、`UriEncoder` 删除，不保留兼容别名。

边界格式仍为 `raw` / `processed`。HTTP 非法轨道仍为 422，签名合法但轨道非法的媒体 token 仍为 400；token 形状/签名错误仍为 403。枚举进入内部后，路径函数不再重复检查轨道合法性。Pydantic 响应模型序列化枚举值，任务轨道列表、文件名及签名 token 显式使用字符串值。

## 变更效果

- 删除一套 VOD 条目模型和两处段到条目的重复装配；渲染输入与轨道查询保持同一模型。
- 所有领域函数使用 Track，移除 `require_track`；测试调用和合成媒体脚本同步迁移。
- URI 两类资源分别编码，域内无需了解 HTTP token；浏览器与导出保留各自 URI 表示和 PDT 差异。

| 验证 | 结果 |
| --- | --- |
| 相关 HLS/录制/回放回归 | 269 passed |
| Windows `.venv`：`python -m pytest tests/ -q --tb=short` | 1367 passed |
| 最终 HTTP 边界与任务列表回归（含新增枚举入域断言） | 87 passed |
| `python integration_tests/test_hls_export.py` | 15/15 passed；合成素材、隔离临时根，真实 FFmpeg |
| `git diff --check` | 通过 |

全量之后补充的 HTTP 入域断言及任务列表显式 `.value` 序列化由最终 87 项回归覆盖。原域内重复非法字符串校验测试移除，非法输入由 HTTP/token 边界用例验证；其余纯构造测试覆盖两个必填编码器、零段键、播放顺序、PDT、毫秒格式和 URI 错误。未访问部署录像、数据库或告警服务。

## 遗留风险 / 后续任务

- 直接调用 Python 领域 API 的使用者必须传 `Track`，旧字符串调用不再是有效契约；仓库内调用和测试已迁移。
- H03/H06/H08/H09 的逐帧时间戳命名、目录生命周期、编码参数与包内可见性继续在后续批次实施。
