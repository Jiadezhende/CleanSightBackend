# 本地结果库（SQLite）Schema 与约束方案

> 变更状态：待评审
> 知识库：待沉淀
> 范围：只新增 app/db/local/ 能力层与其测试；不迁移写侧/读侧，不回填历史数据。

## 1. 目标与边界

新增一个独立的本地 SQLite 能力层，保存一次离线分析作业（analysis_job）及其两类产物
（action_segment / auto_alarm）。现有后端、CLI、API 的读写路径保持原样；建库与读写只由
测试直接调用，库路径由测试传入（临时目录）。

**按要求不做**：temporal.jsonl / alarms.jsonl 写侧迁移、内存作业状态改造、读侧迁移、历史回填。

## 2. 建表定义（DDL）

```sql
CREATE TABLE analysis_job (
  job_id          INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id         INTEGER NOT NULL,
  step_id         INTEGER NOT NULL,
  run_id          INTEGER NOT NULL,
  status          TEXT    NOT NULL
                  CHECK (status IN ('queued','running','completed',
                                    'skipped','reclaimed','failed','cancelled')),
  alarm_count     INTEGER CHECK (alarm_count IS NULL OR alarm_count >= 0),
  message         TEXT    NOT NULL DEFAULT '',
  submitted_at_ms INTEGER NOT NULL,
  started_at_ms   INTEGER,
  finished_at_ms  INTEGER,
  extended_json   TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX ix_job_run_submitted ON analysis_job (task_id, step_id, run_id, submitted_at_ms);
CREATE INDEX ix_job_submitted     ON analysis_job (submitted_at_ms);

CREATE TABLE action_segment (
  segment_id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id     INTEGER NOT NULL REFERENCES analysis_job(job_id) ON DELETE CASCADE,
  label      TEXT    NOT NULL,
  start_ms   INTEGER NOT NULL,
  end_ms     INTEGER NOT NULL CHECK (end_ms >= start_ms),
  conf       REAL    NOT NULL DEFAULT 1.0 CHECK (conf >= 0.0 AND conf <= 1.0),
  extended_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX ix_seg_job_start ON action_segment (job_id, start_ms);

CREATE TABLE auto_alarm (
  alarm_id        INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id          INTEGER NOT NULL REFERENCES analysis_job(job_id) ON DELETE CASCADE,
  type            TEXT    NOT NULL
                  CHECK (type IN ('presence','duration','count','order','wait')),
  message         TEXT    NOT NULL,
  violation_at_ms INTEGER,
  extended_json   TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX ix_alarm_job_violation ON auto_alarm (job_id, violation_at_ms);
```
## 3. 约束与语义落点

| 约束 | 落在哪 |
|---|---|
| status / type 枚举值 | CHECK 约束，越界写不进库 |
| alarm_count 三态非负 | CHECK `alarm_count IS NULL OR alarm_count >= 0` |
| 段区间合法、conf 值域 | CHECK `end_ms >= start_ms`、`conf BETWEEN 0 AND 1` |
| 结果不得孤立 | 外键 `job_id → analysis_job.job_id`，每条连接执行 `PRAGMA foreign_keys=ON` |
| 删作业连带删结果 | `ON DELETE CASCADE` |
| 时间列与 run_id | Unix epoch 整数毫秒 |
| extended_json | JSON 对象字符串，默认 `'{}'`；查询与排序只用普通列 |
| 动作段数量 | 不落列，读时按 `COUNT(*)` 统计 |
| job_id 自增 | 用 `AUTOINCREMENT`，删除后编号不复用，可当身份长期引用 |
| 依赖方向 | 本层只 import `app.db` / `app.types` / `app.settings`（受分层白名单约束），不碰平台 PostgreSQL 的读路径，也不依赖 services |

## 4. 方法签名（8 个）

```python
# 写
create_job(run, *, model: str | None = None, submitted_at_ms: int | None = None) -> int
update_job_status(job_id, status, message: str | None = None, *, at_ms: int | None = None) -> None
complete_job(job_id, segments, alarms, alarm_count: int | None) -> None
# 读
get_job(job_id)
list_jobs(run=None)
get_latest_completed_job(run)
list_action_segments(job_id)
list_auto_alarms(job_id)
```

`run` 为 `app.types.run.RunIdentity(task_id, step_id, run_id)`。三个身份字段与 Issue 中表结构同名，便于直接透传。

### 4.1 行为细则

- `create_job`：写入 `status='queued'`、`submitted_at_ms`（缺省取当前毫秒）；有模型类名时把
  `{"model": "<类名>"}` 写入 `extended_json`，否则留 `'{}'`；返回新 `job_id`。
- `update_job_status`：`queued → running` 时写 `started_at_ms`；进入任一终态
  （completed / skipped / reclaimed / failed / cancelled）时写 `finished_at_ms`；
  `message` 非空则一并写入。
- `complete_job`：**同一事务**内校验并写入。未核对（`alarm_count` 为 None）时告警必须为空；
  已核对时 `alarm_count` 必须等于告警行数；不符则整体回滚，作业状态不前进。
  允许零动作段。
- `get_job`：按主键查，无记录返回 None。
- `list_jobs`：按 `submitted_at_ms` 倒序；传 `run` 时按三元组过滤，不传则列出全部。
- `get_latest_completed_job`：取 `status='completed'` 中按 `submitted_at_ms` 倒序的第一条；
  没有则返回 None。
- `list_action_segments`：按 `(start_ms, segment_id)` 升序。
- `list_auto_alarms`：按 `violation_at_ms` 升序，整段规则（presence / duration / count）
  的 `violation_at_ms` 为 NULL，用 `ORDER BY violation_at_ms IS NULL, violation_at_ms`
  排到末尾。核对状态从作业的 `alarm_count` 读取。

## 5. 待评审决策点

1. `create_job` 是否增加可选参数 `model: str | None`，用于把模型类名写入 `extended_json.model`
   （Issue 只要求「有模型类名时存入 model」，未规定传入方式）。
2. 8 个方法是实例方法（`db.create_job(run)`），还是模块级函数并显式传 session？
3. `complete_job` 遇到已处于终态的作业：抛 `ConflictError` 拒绝，还是允许覆盖？
4. `get_latest_completed_job` 的「最近」以 `submitted_at_ms` 还是 `finished_at_ms` 判定？
   本方案取 `submitted_at_ms`，与 `list_jobs` 的排序口径保持一致。

## 6. 测试用例清单

| 用例 | 覆盖的验收点 |
|---|---|
| 建库 → 创建作业 → 完成 → 查回两类结果 | 主路径、字段与 JSON 落盘 |
| 同一 run 两次完成 | 新 job_id、两次结果各自可查 |
| 失败作业之后取最近一次成功 | `get_latest_completed_job` 跳过失败 |
| 零动作段 + alarm_count 为 None / 0 | 未核对与「已核对无告警」两态可读回 |
| alarm_count 与告警行数不一致 | 整体回滚，作业状态不前进 |
| 孤立结果 / 删除作业 | 外键拒绝、级联删除 |
| 多段乱序插入、告警含 NULL | 排序正确、NULL 在末尾 |

样例数据沿用 Issue：run `(128, 2, 1795849200000)`，动作段
`long_brush_insert`（1795849210000 → 1795849215000，conf 0.93），order 告警
`violation_at_ms=1795849210000`、`extended_json={"rule_id":"clean.brush.order","lead_s":24.0}`，
保存时 `alarm_count=1`。