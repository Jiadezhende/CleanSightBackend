# HLS 逐帧时间戳命名与目录职责收敛

> **变更状态**：生效中（2026-12-11）
> **知识库**：待沉淀

## 概述

保留 CFR 编码，将模糊的 idx/sidecar 命名改为逐帧时间戳；路径函数全部纯化，写侧显式管理目录生命周期。统一包内共享成员命名，并在真实 FFmpeg 验证后移除 stage 中冗余的 temp_file 参数。

## 变更背景

HLS 已使用整数毫秒段模型、每轨 JSONL 索引和 Track 枚举。逐帧原始采集时间仍需独立保存，以便按解码帧序精确匹配检测记录；它与“段索引”是不同数据。原路径 API 隐含创建目录，包内协作又混用了私有命名，需要按已确认审查结果收敛。

## 方案详情

```text
纯路径计算 → 写侧创建 HLS 一级目录与 stage → CFR 编码、tfdt 修补
          → timestamps.f64 / init / fragment 就位 → JSONL 登记
JSONL 选段 → 按帧序解码像素 + float64 原始时间戳 → Frame
```

| 部件 | 实现 | 变化 |
| --- | --- | --- |
| 时间戳文件 | `_frame_timestamps.py`、`_decode.py`、`_write.py` | 文件 `.timestamps.f64`，异常 `FrameTimestampsMissing`；字节布局不变 |
| 路径 | `_layout.py` | 删除 create 开关、旧文件名解析；所有函数只返回路径/名称 |
| 目录生命周期 | `_write.py` | 使用现有 `fs.ensure_dir` 只创建 HLS 一级，不创建 run 父目录；持有 stage 创建和清理 |
| FFmpeg | `_fmp4.py` | fragment 名字由模板及首序号推导，删除 `-hls_flags temp_file` |
| 包内协作 | `_read.select_segments`、`MediaTimeline.placed/select/media_offset_ms` | 按实际共享范围命名，不新增转发层 |
| 开发规范 | `DEVELOPMENT.md` | facade 导出、包内共享、模块私有的命名约定 |
| 旧数据工具 | `scripts/migrate_hls_index.py` | 接受明确的清单或 idx 文件列表，保留源文件、拒绝覆盖 |

### 文件与精度

`raw_segment_{start_ms}.idx` 改为 `raw_segment_{start_ms}.timestamps.f64`，路径入口改为 `frame_timestamps_path`。内容仍是按原生字节序保存的 float64 秒值，一帧一个值，不转换成段模型的整数毫秒。缺文件或空文件解码时抛 `FrameTimestampsMissing`，不静默跳段。

### 目录与可见性

`domain_dir`、`segment_path` 等路径函数没有文件系统副作用。写入流程自己准备域目录和 stage；父 run 不存在时失败，不重建已回收 run。段索引仍是发布点。

内部模块使用 `_xxx.py`，兄弟模块需要的函数无前导下划线；本模块私有函数使用 `_`（如 `_decode._read_segment`）。媒体轴包内成员按同样规则命名，它们不成为新的 facade 独立入口。旧 `parse_segment_start` 已无生产调用，删除；旧文件名解析只留在离线迁移工具。

### 编码参数

保留 HLS muxer、单段输出、固定 90,000 timescale 和 stage 工作目录。移除 `temp_file`：stage 已隔离未发布产物，编码完成后才提交最终文件。30 帧合成样本对比中，有无该参数的 init（806 字节）与 fragment（1587 字节）逐字节一致；输出文件名也一致。

保留 `-start_number`（明确首序号并与模板推导共享）、`-hls_time`（单段输出）、`-hls_list_size`（完整临时清单）、`-an`（明确仅视频）等参数，不通过删参数改变编码路线。

### 旧录像迁移

先停止目标轨录制，显式指定文件：

```powershell
. .\.venv\Scripts\Activate.ps1
python scripts/migrate_hls_index.py 'E:\path\hls\raw_playlist.m3u8' 'E:\path\hls\raw_segment_1700000000000.idx'
```

清单转换生成 `{track}_segments.jsonl`；每个 idx 逐字节复制为同名 `.timestamps.f64`。可在同一命令传多个 idx 路径，或先转换清单再单独转换时间戳。已完成索引转换的录像只需传 idx 路径。源文件保留，已有目标拒绝覆盖；工具不自动扫描目录，不连接服务。本批没有操作部署录像。

## 变更效果

| 验证 | 结果 |
| --- | --- |
| 最终存储、导出、时间轴、迁移回归 | 193 passed |
| Windows `.venv` 全量 `python -m pytest tests/ -q --tb=short` | 1360 passed |
| `python integration_tests/test_hls_export.py` | 15/15 passed |
| `python integration_tests/test_hls_frame_roundtrip.py` | 9/9 passed，1800 帧原始 ts 与像素帧号匹配 |
| FFmpeg temp_file 对比 | init 与 fragment 字节一致 |

全量之后完成模块私有读段入口的改名和脚本输出整理，最终 193 项回归与 9/9 往返复跑通过。

新增验证包括迁移后字节保真、保留源文件、拒绝覆盖、路径计算不建目录、缺 run 不重建。删除了仅服务旧段名解析的测试。逐帧往返脚本默认改用隔离临时存储根，DB/告警配置为 `.invalid`，`--keep` 只保留本次临时目录。

## 遗留风险 / 后续任务

旧录像若需供新版离线解帧使用，除段索引外还需显式转换逐帧时间戳文件；没有运行时旧格式兼容层。KB 中历史业务描述按项目规则留待人工发起沉淀，本次仅修正已删除源码的引用路径。HLS 审查的九项实施工作已完成。
