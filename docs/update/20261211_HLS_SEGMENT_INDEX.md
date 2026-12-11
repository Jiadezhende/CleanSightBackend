# HLS 段索引与整数毫秒模型

> **变更状态**：生效中（2026-12-11）
> **知识库**：待沉淀

## 概述

每轨改用追加式 JSONL 段索引，`SegmentMeta` 是唯一段模型。`timing` 一次返回 fps 和整数毫秒时长，媒体轴、索引与 tfdt 共用毫秒累计。动态 VOD 及 HTTP 响应保持原有格式。

## 变更背景

原实现同时保存 `_SegmentRow` 秒值与 `SegmentMeta` 毫秒值，再以 `_TrackSnapshot` 包装两份段列表。落盘 m3u8 实际承担内部段目录，需要解析 EXTINF 和文件名才能重新得到段身份。审查决定统一 ms 并改用每轨追加式段索引。

## 方案详情

```text
frames → timing(fps, duration_ms) → 编码与修补累计 tfdt
       → raw 时间戳文件 / init / fragment 就位 → 追加 segments.jsonl
segments.jsonl → TrackMeta.segments → 时间轴 / 解帧 / VOD / 导出
```

| 部件 | 实现 | 行为 |
| --- | --- | --- |
| 时间计算 | `_encode.timing` | fps 从帧跨度反推；`round(N * 1000 / fps)` 只执行一次 |
| 索引 | `_segment_index`、`_layout.segment_index_path` | 每轨 `{track}_segments.jsonl`，每行只含 `start_ms`、`duration_ms` |
| 发布 | `_write.insert_segment` | 同轨串行；索引追加仍是发布点；tfdt 为此前段时长总和 × 90 |
| 读取 | `_read.query_track` | 一次读取返回唯一 `TrackMeta`，保留索引顺序，不扫描媒体目录 |
| 消费 | `_decode`、`_export` | 直接消费 `SegmentMeta`；VOD 边界把 ms 转成秒 |
| 迁移 | `scripts/migrate_hls_index.py` | 显式转换一个旧轨清单，保留源文件，不覆盖新索引 |

### 精度与错误语义

段时长、媒体轴与累计偏移均使用整数毫秒。固定媒体时间基为 90,000 tick/s，每毫秒对应 90 tick。逐帧 `.idx` 仍保存原始 float64 秒值，以便与检测数据精确对应，不受段时长单位调整影响。

缺少新索引表示空轨；坏记录、重复段键抛 `SegmentIndexCorrupt`，不能按空轨继续。回放接口仍将它映射为 HTTP 500，并保留现有 `HLS playlist is corrupt` wire 错误文本。段文件交付、init 缺失与导出错误的状态语义未改变。

### 旧录像迁移

运行时只读新索引，不双读或双写。升级前停止该轨录制，对需要保留的旧录像显式执行：

```powershell
. .\.venv\Scripts\Activate.ps1
python scripts/migrate_hls_index.py 'E:\path\to\hls\raw_playlist.m3u8'
```

工具不读取部署配置、不连接数据库、不扫描存储根。它先完整解析指定清单，按原顺序生成同目录 `raw_segments.jsonl`；processed 同理。旧清单及媒体不删除，既有目标拒绝覆盖。旧格式超过三位小数的时长按十进制 half-even 舍入到 ms；正常旧写入本来就是三位小数。未转换的旧媒体不会被新版运行时枚举。

## 变更效果

删除重复段模型、快照包装和运行时 LIVE m3u8 编解码。公共轨道查询仍返回 `TrackMeta`；run 可见性、导出和录制测试夹具改用同一 JSONL 索引。新增覆盖索引往返、坏记录、旧清单转换保留源文件，以及 20 段非整毫秒时长的累计 tfdt。

| 验证 | 结果 |
| --- | --- |
| Windows `.venv`：`python -m pytest tests/ -q --tb=short` | 1376 passed |
| `python integration_tests/test_hls_export.py` | 15/15 passed，合成素材与隔离临时根 |
| `test_hls_frame_roundtrip.py`，由 `TemporaryDirectory` 显式设置 `settings.storage_dir` 后执行 | 9/9 passed，1800 帧时间戳位级一致且像素帧号匹配 |

测试环境的 DB/告警配置均钉为 `.invalid`；没有访问部署数据库、告警端点或录像根。

## 遗留风险 / 后续任务

- 需要保留的部署旧录像必须停写后显式转换；本次没有操作部署数据。
- 毫秒声明与实际编码 sample duration 可有亚毫秒量化差异；累计 tfdt 与输出清单口径一致。
- H03/H04/H05/H06/H08/H09 的命名、清单构造、枚举及职责整理继续按审查决策分批实施。
