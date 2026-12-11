# HLS 导出与统一 TTL 回收

> 变更状态：生效中
> **知识库**：已沉淀 → [ARCHITECTURE_STORAGE_AND_SCHEMA](../kb/ARCHITECTURE_STORAGE_AND_SCHEMA.md)、[SERVICE_LAB](../kb/SERVICE_LAB.md)、[SERVICE_CONFIG](../kb/SERVICE_CONFIG.md)（2026-12-12）

## 本批改动

- HLS 导出入口改为 `export_track` / `export_clip`，返回不可变 `ExportResult` / `ClipExportResult`。区间入口只接收 run、track、媒体起止和输出路径；一次读取时间轴，选段与墙钟元数据同源，轨尾按实际可用媒体时长截断。
- `_export.py` 不再分配临时目录或删除文件。清单独占创建在 MP4 同目录的同名 `.m3u8`，FFmpeg 使用 `-n -nostdin` 拒绝覆盖。缺素材、非法区间、断流及执行失败仍按领域异常交给 Lab 翻译。区间完全出界使用 `ExportNoSegments`，映射仍为 `range_out_of_bounds`。
- `app/storage/exports.py` 归口导出根、UUID 任务目录与使用锁。默认根仍为 `.lab_exports`，自定义根仍读取 `lab_export_temp_dir`。任务关闭只刷新 `.lease` 时间并释放文件锁，不删除。关闭后的任务不可重新打开，重试需分配新任务。
- 批量送标按序号区分片段；ClipBuilder 只保留业务上限、异常翻译和返回值装配。上传时使用包含序号及墙钟起止的文件名，保留 Label Studio 文件名溯源能力。
- 整轨下载返回路径与任务句柄，响应 `finally` 释放使用权，覆盖发送失败、断开和取消；禁用提前交出路径的 ASGI `pathsend` 优化，确保锁覆盖完整传输。上传期间同样持锁。
- 删除调用链中的主动删除与按导出触发的孤儿扫描。成功、失败和中断残留都由后台统一回收。`keep_artifacts_on_failure` 仍兼容原请求字段，只控制失败时是否回显排查目录，不再承诺无限期保留。

## 回收与配置

`persistence_config.yaml` 的 `storage` 新增独立导出配置：

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| `enable_export_cleanup` | true | 独立于录制清理开关 |
| `export_ttl_seconds` | 1800 | 正常任务结束后保留 30 分钟 |
| `export_cleanup_interval_seconds` | 60 | 每分钟扫描导出根 |

录制扫描周期与保留期不变。任一清理开关开启即启动 worker；关闭导出回收会记录残留累积警告。Windows 使用 `msvcrt`、POSIX 使用 `fcntl` 非阻塞独占锁；扫描者取得锁后重读时间戳，避免把刚结束的任务当成过期任务。进程崩溃由 OS 释放锁，按遗留时间戳判断过期。

导出回收区位于导出根下的 `.trash`，保证自定义根也可同卷移动。跳过链接、Windows junction 及未知条目。兼容根下旧 `step_*.mp4` 和十二位十六进制任务目录，按 mtime 清理，不迁移旧文件。UUID 目录在创建 lease 前崩溃的残留也可按目录 mtime 回收。

## 验证

全部 Python 命令先激活项目 `.venv`，未连接真实数据库或告警端点。

| 验证 | 结果 |
| --- | --- |
| HLS 导出单测 | 42 passed |
| 导出、Lab、回收、存储 facade 与导入门禁相关测试 | 425 passed |
| 补充响应完成/发送错误/断开/取消、上传异常与 TTL 测试及相关用例 | 68 passed |
| `python -m pytest tests/ -q` | **1397 passed，37.02s** |
| `python integration_tests/test_hls_export.py`，设置 `PYTHONIOENCODING=utf-8` | **15/15 passed**，真实 FFmpeg 合成素材，验证时长、首尾画面、轨尾截断、并发及特殊字符路径 |
| `git diff --check` | 通过 |

TTL 用可控时钟验证边界；跨进程用真实子进程持锁并终止，验证 OS 释放与后续回收。首次沙箱内异步测试阻塞在 Windows `socket.socketpair()` / `accept()`，在获准的沙箱外环境复跑后通过；没有修改应用事件循环规避环境限制。

## 部署与残余风险

- **停止旧进程后再启动新版**。旧布局没有使用锁，不支持与旧导出进程并行运行清理任务。
- 导出文件正常结束后默认驻留 30 分钟，在下一次扫描时删除；关闭回收或删除失败会延长驻留。已有请求字段不变，但排查目录现在会过期，API 文档已同步。
- 产物检查仍只验证存在且非空，没有引入 ffprobe 流或时长校验；损坏素材导致的非空空壳、静默截短仍属后续增强。
- 本次在 Windows 验证；POSIX 文件锁分支未在当前环境执行。录制源目录的既有 TTL 与导出源读取之间仍无源素材租约，本批仅保护导出任务文件。
- 知识库正文未改动；后续由人发起沉淀导出与回收的新边界。
