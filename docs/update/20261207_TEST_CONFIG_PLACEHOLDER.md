# 单测在 conftest 中钉死六个必填配置项，脱离部署 settings.yaml 运行

> **变更状态**：生效中（2026-12-07）
> **知识库**：待沉淀

## 概述

`tests/conftest.py` 在导入任何 `app.*` 之前，把六个无默认值的必填配置项覆盖为 RFC 2606 的 `.invalid` 占位值。干净 clone 上没有 `config/settings.yaml` 也能跑 `pytest tests/`；单测不会连到部署配置指向的真实库。新增一条配置契约用例，并在开发规范测试章节补一条说明。

## 变更背景

- **现状**：`Settings` 的 `db_host` / `db_port` / `db_name` / `db_user` / `db_password` / `alarm_report_url` 无默认值。测试进程在 `tests/conftest.py` 取 `settings` 单例时构造 `Settings()`，缺字段直接抛 pydantic `ValidationError`，pytest 在**收集阶段**就失败，单个文件也跑不了。
- **不止 conftest**：`app/db/database.py` 在模块导入期就用 `settings.database_url` 建 engine；6 个测试模块在模块级 `from app.settings import settings`；任何 import 应用模块的用例都会经这条链触发。所以只在 conftest 里改一行不够，必须在任何 `app.*` import 之前注入。
- **触发来源**：核对“测试库与服务启动库是否分离”时确认，本仓库 checkout 没有 `config/settings.yaml`，而 `.env*` 自 2026-11-20 起不再自动加载。旧机制里由 `.env.dev` 占位文件（地址全指向 `.invalid`）满足构造，该文件随环境路由一起移除后，测试可运行性就绑到了本机部署配置上。
- **承接**：不改生产侧的 fail-fast 与单一配置源策略，只在测试进程入口补齐占位值。

## 方案详情

### 1. conftest 顶部覆盖六个必填项

```python
os.environ.update({
    "CLEANSIGHT_DB_HOST": "db.invalid",
    "CLEANSIGHT_DB_PORT": "5432",
    "CLEANSIGHT_DB_NAME": "test",
    "CLEANSIGHT_DB_USER": "test",
    "CLEANSIGHT_DB_PASSWORD": "test",
    "CLEANSIGHT_ALARM_REPORT_URL": "http://alarm.invalid/report",
})
```

- **用 `update` 而非 `setdefault`**：单测读到真实 DSN 没有意义，只会掩盖漏写的替身；强制指向 `.invalid` 后，误发的查询会立刻失败在 DNS 解析上，而不是静默读写开发 / 生产库。
- **位置必须在 `import factories` / `from app.settings import settings` 之前**：`settings` 是懒加载单例，首次取属性即定型（`get_settings`），之后改 `os.environ` 不会生效。
- **只钉这六项**：`storage_dir` / `ffmpeg_path` / `gateway_*` / `lab_export_temp_dir` 等仍按部署配置读取，由用例按需 `monkeypatch.setattr(settings, ...)`，现有 17 处写法不变。
- **有意的副作用**：`test_import_hygiene` 的 `_import_in_subprocess` 继承 `os.environ`，干净 clone 上 import `app.db.*` 不再因缺配置失败；直接构造 `Settings()` 的用例（如 `test_mediamtx_daemon`）由占位值补齐必填项。

### 2. 配置契约用例

`tests/test_runtime_environment.py` 新增 `test_unit_tests_use_unreachable_configuration_placeholders`，断言单测进程拿到的 `db_host` / `alarm_report_url` 是 `.invalid`、`db_name` 为 `test`，防止占位块被无声删除。

### 3. 文档

`DEVELOPMENT.md` 测试选择章节补一条「单测配置自包含」：`pytest tests/` 不需要 `config/settings.yaml`，集成测试仍按部署配置连库。

## 变更效果

**自测结果**（均在本机不设任何 `CLEANSIGHT_*`、且无 `config/settings.yaml` 的条件下）

| 项 | 结果 |
| --- | --- |
| 改前 `pytest tests/test_db_queries.py -q` | conftest 导入失败，`ValidationError: 6 validation errors for Settings`，exit 1 |
| 改后 `pytest tests/test_runtime_environment.py tests/test_db_queries.py tests/test_gateway.py tests/test_mediamtx_daemon.py -q` | 94 passed |
| 改后全量 `pytest tests/` | 1311 passed in 49.71s |

| 维度 | 变更前 | 变更后 |
| --- | --- | --- |
| 干净 clone 跑单测 | 收集阶段失败 | 直接可跑 |
| 单测拿到的库地址 | 部署配置值（可能可连） | 恒为 `.invalid`，不可解析 |
| 单测对部署配置的依赖 | 六个必填项必须齐备 | 仅非必填项（存储、ffmpeg 等） |
| 集成测试 | 按部署配置连库、会写库 | 不变 |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
| --- | --- | --- |
| 非必填字段（`ffmpeg_path`、端口等）仍取部署配置或代码默认值 | 干净 clone 与部署机的取值可能不同 | 依赖现场差异的用例继续用 monkeypatch 固定；真出现分歧再评估测试专用配置 profile |
| 强制覆盖只管单测 | 手工跑 `integration_tests/` 仍会写部署配置指向的库 | 需要时给集成入口加 `db_name` guard，属独立批次，需先决策 |
| 单测不验证 PostgreSQL 方言 | SQLite 与 PG 的排序 / 类型差异仍只能由集成测试覆盖 | 维持现状 |
