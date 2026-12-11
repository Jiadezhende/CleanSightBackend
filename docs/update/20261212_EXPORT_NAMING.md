# 通用导出目录与配置去除 Lab 命名

> **变更状态**：生效中（2026-12-12）
> **知识库**：已沉淀 → [ARCHITECTURE_STORAGE_AND_SCHEMA](../kb/ARCHITECTURE_STORAGE_AND_SCHEMA.md)、[SERVICE_SETTINGS](../kb/SERVICE_SETTINGS.md)、[SERVICE_CONFIG](../kb/SERVICE_CONFIG.md)（2026-12-12）

## 改动

- `app.storage.exports` 已承担通用任务目录与使用锁，保留模块名 `exports.py`；默认落盘根从 `{storage_base_dir}/.lab_exports` 改为 `{storage_base_dir}/.exports`。
- Settings 字段从 `lab_export_temp_dir` 改为 `export_temp_dir`，环境变量改为 `CLEANSIGHT_EXPORT_TEMP_DIR`，配置移出 Label Studio 分组。
- 清理任务继续通过 `exports.root_path()` 解析同一个根；已有 `enable_export_cleanup`、`export_ttl_seconds`、`export_cleanup_interval_seconds` 均为通用名称，无需改名。锁、TTL、导出媒体处理与 HTTP 契约均不变。
- 同步配置示例、API 中的目录说明、配置字段表、代码注释与测试。历史变更记录保留当时名称。Label Studio 连接配置与 Lab 业务入口仍保留业务名称。

## 部署迁移

- YAML 中将 `lab_export_temp_dir` 替换为 `export_temp_dir`，保留原路径值；旧 YAML 字段会被未知字段检查拒绝。进程环境变量同步替换为 `CLEANSIGHT_EXPORT_TEMP_DIR`，旧环境变量不再生效。
- 默认根切换后，清理器只扫描 `.exports`，不会自动搬迁或扫描旧 `.lab_exports`。如需保留旧产物并继续回收，先将 `export_temp_dir` 显式设为旧根的绝对路径；待旧产物清理完后再移除该覆盖配置并重启，使用新默认根。
- 升级前停止旧进程，避免旧进程继续写旧根。此批仅修改代码和文档，未操作部署产物。

## 验证

全部 Python 命令先激活项目 `.venv`，测试使用隔离路径与替身，不连接真实数据库、告警端点或 Label Studio。

- 导出回收、Lab 服务、任务 API、存储 TTL 与枚举测试：105 passed。
- `python -m pytest tests/ -q`：1362 passed，53.22s。
- `git diff --check`：通过。

## 残余风险

外部部署需按上述步骤迁移字段与环境变量；直接使用新默认根不会回收旧目录里的残留文件。默认目录、自定义目录、显式指定旧目录的分配与回收已在同一参数化用例中验证。
