# 缺 init 的错误文案去掉文件名，路由不再调用 `init_path().name`

> **变更状态**：生效中（2026-12-09）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)（2026-12-12）

## 概述

`/traceback/task/{id}/playlist.m3u8` 与 `/lab/download` 的缺 init 错误文案改为只带 task / step / track，不再出现 `{track}_init.mp4`；回放路由删除 `hls.init_path(...).name` 的调用。状态码、`error` 字段与 body 形态不变。

## 变更背景

- **现状 / 痛点**：[traceback.py](../../app/routers/traceback.py) 的 503 `detail` 用 `hls.init_path(run, track).name` 取文件名拼文案。`_layout.init_name` 已在阶段 3 退出 facade（命名只在域内），这是唯一一处为文案把文件名借回协议层的调用；文件名对客户端没有可操作价值，客户端也无法据此分支。
- **触发来源**：回放资源检查收口的评审讨论——业务层不应认识 init 缺失细节。
- **承接**：本批只做文案与调用清理。把“无段 / 缺 init”的判定整体搬进 `app/storage/hls`（`require_playable`、统一异常族）是下一批；本批不改变检查位置、检查次序与状态码。

## 方案详情

### 全景

```text
traceback 503 detail ── 不取 init_path().name ──→ 只写 track / task / step
export 的 ExportInitMissing ── 同一句文案 ──→ /lab/download 503 直接透传 str(e)
```

| 步骤 / 部件 | 落在哪 | 详见 |
|---|---|---|
| 回放 503 文案 | `app/routers/traceback.py` | §1 |
| 导出领域异常文案 | `app/storage/hls/_export.py` | §1 |
| 契约示例与断言 | `docs/api/lab.md`、三个测试文件 | §2 |

### 决策

| 方案 | 代价 / 影响面 | 结论 |
|---|---|---|
| 继续在文案里写 `{track}_init.mp4` | 客户端无收益；回放与导出各拼一份命名 | 否 |
| **只带 task / step / track（采用）** | 运维少一个文件名，但坐标已能唯一定位 run 目录，文件名可由 track 推出 | 采用 |
| 把文案构造搬进域内 | 属于下一批资源检查收口，本批先不搬 | 暂缓 |

### 1. 文案

```python
# 变更前（回放）
f"{hls.init_path(run, track).name} not found for task {task_id} step {step_id}. ..."

# 变更后（回放与导出同句）
f"The {track} track's init segment is missing for task {task_id} step {step_id}. "
"The first segment is still transcoding; it is not available yet."
```

> `error` 字段仍是 `HLS init segment missing`，body 仍是 `{"detail":{"error":...,"detail":...}}`；`detail` 是给人读的，不承担机器分支。

### 2. 测试与契约

- `tests/test_traceback_router.py`：503 用例改为断言“指认缺 init 的轨与坐标、且不出现 `raw_init.mp4`”。
- `tests/test_hls_export.py`、`tests/test_lab_step_exporter.py`：异常文案的 `match` 同步。
- `docs/api/lab.md`：503 的 `detail` 示例同步。

### 3. 保留项（本批不改动）

- `hls.query_has_init` 的调用与“先段后 init”的次序不变——下一批随 `require_playable` 一并收口。
- `/media/*` 的 404 文案与 token 逻辑不变。

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| 回放 503 `detail` | `raw_init.mp4 not found for task .. step ..` | `The raw track's init segment is missing for task .. step ..` |
| 路由对命名规则的依赖 | `init_path(...).name` | 无 |
| 状态码 / `error` / body 形态 | — | 不变 |

**自测结果**

| 项 | 结果 |
|---|---|
| `python -m pytest tests/test_traceback_router.py tests/test_hls_export.py tests/test_lab_step_exporter.py -q` | 99 passed |
| `python -m pytest tests/ -q` | 1372 passed，1 failed：`test_frame_ring.py::test_spawned_process_reads_frames` 在 DSH Windows 沙箱下创建 named pipe 被拒（`WinError 5`），与本改动无关 |
| 平台 | Windows 11 + 仓内 `.venv`（Python 3.11.9） |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 回放仍自行判断无段 / 缺 init | 本批只去掉了文件名这一个泄漏点 | 下一批提取 `hls.require_playable` 与统一异常族，路由只留 HTTP 映射 |
| 回放与导出的同句文案仍各存一份 | 改措辞要同步两处 | 随下一批搬进 `_source` 后只剩一处 |
