# 媒体 token 载荷改用领域身份（协议 + 两个路由）

> **变更状态**：生效中（2026-12-08）
> **知识库**：已沉淀 → [SERVICE_TRACEBACK_MEDIA](../kb/SERVICE_TRACEBACK_MEDIA.md)、[ARCHITECTURE_API_SURFACE](../kb/ARCHITECTURE_API_SURFACE.md)（2026-12-12）

## 概述

`/media/*` token 的签名载荷从"产物文件名"换成领域身份（`track` + 段的 `ts_ms`）；签发侧只交身份，消费侧按白名单校验后由 hls 域重建路径。对外 URL、状态码语义与前端请求格式不变。

## 变更背景

现状是 token 的 payload 为 `{t, s, f, k, e[, r]}`，`f` 是产物文件名：init 用 `{track}_init.mp4`，段用 `{track}_segment_{ts_ms}.mp4`。签发侧 [traceback.py](../../app/routers/traceback.py) 用 `hls.init_name` / `hls.segment_name` 生成名字，消费侧 [media.py](../../app/routers/media.py) 用 `hls.parse_segment_name` / `hls.parse_init_name` 把名字解析回身份。

三个问题：

1. **可签载荷空间大于合法能力空间**：`init.mp4`、`evil_init.mp4` 都能签出签名有效的 token，必须在消费侧再拦一次（测试里手工构造过这两类）。
2. **协议 schema 绑死存储命名**：换后缀、加编码段都改变载荷语义，旧 token 只能靠 TTL 兜。
3. **身份在协议层被降级再升回**：L1/L3 要求定位口收结构化身份（[DESIGN_STORAGE_LAYER.md](../kb/DESIGN_STORAGE_LAYER.md#L30-L33)），现状多做一次 name→identity 往返。

`filename` 是 L2 改造前的遗留形状：提交 `2cef1dd` 之前，`media.py` 直接把 `task_dir / filename` 拼成路径并用 `relative_to` 兜底，那时文件名确实是路由需要的最后一段；改成"解身份、重建路径"后，payload 形状没有跟着改。

改动范围与取舍见提案 [20261208_MEDIA_TOKEN_IDENTITY_PROPOSAL.md](20261208_MEDIA_TOKEN_IDENTITY_PROPOSAL.md)；本文只记录最终实现。

## 方案详情

### 全景

```text
① 签发  traceback   (run, track, SegmentRef) ──▶ sign(kind, track=…, ts_ms=…)
② 播放  playlist    EXT-X-MAP / 段行 = {base}/media/{init,segment}/{token}
③ 消费  media       verify(kind) → track ∈ TRACKS → hls.{segment,init}_path(run, …)
```

硬约束：

- `track` 必须在**签发时**进签名。消费侧不得从任何未签名字段取轨道。
- ① ② ③ 同批上线：载荷形状变了，旧 token 在新代码里必然被拒（缺 `track`）。
- URL 形状与响应头一字不动，前端零改动。

| 步骤 / 部件 | 落在哪 | 详见 |
|---|---|---|
| 载荷、签名与形状校验 | `app/routers/utils/media_token.py` | §1 |
| 签发 | `app/routers/traceback.py` | §2 |
| 消费 | `app/routers/media.py` | §3 |
| 契约文档 | `docs/api/media.md` | §4 |

### 决策

载荷只装领域身份，不装文件名。判据是上面三条：可签空间收窄到合法能力空间、协议与存储命名解耦、定位口直接收结构化身份。

### 1. `app/routers/utils/media_token.py` — 载荷装身份

#### 旧

```python
payload = {"t": …, "s": …, "f": filename, "k": kind, "e": expiry}
...
for k in ("t", "s", "f", "k", "e"):
    if k not in payload:
        raise MediaTokenError(f"Missing field: {k}")
```

#### 新

```python
def sign(self, task_id, step_id, kind, *, track, ts_ms=None,
         ttl=None, now=None, run_id=None) -> str:
    if kind == "segment":
        if not isinstance(ts_ms, int) or ts_ms < 0:
            raise ValueError("segment token requires a non-negative ts_ms")
    elif ts_ms is not None:
        raise ValueError("init token must not carry ts_ms")
    payload = {"t": int(task_id), "s": int(step_id), "k": kind,
               "track": track, "e": expiry}
    if ts_ms is not None:
        payload["ts_ms"] = int(ts_ms)
```

`verify` 的必填字段改为 `("t", "s", "k", "e", "track")`，并补三步形状校验（顺序在过期检查之后）：`k` 必须是已知 kind、kind 不匹配即拒、`kind=segment` 必须带非负 `ts_ms` 且 `kind=init` 不得携带。

字段变化：

| 字段 | 变更前 | 变更后 |
|---|---|---|
| `t` / `s` / `e` / `r` | 有 | 不变 |
| `k` | 有 | 不变（与端点交叉校验） |
| `f` | 必填，产物文件名 | **删除** |
| `track` | — | **必填**（`raw` / `processed`） |
| `ts_ms` | — | 段必填、init 不得有；直接取 `SegmentRef.ts_ms`，不引入新的取整口径 |

签名参数顺序变为 `sign(task_id, step_id, kind, *, track, ts_ms=None, …)`。`sign` 里原有的文件名字符串校验随 `f` 一起删除：现在 token 里没有任何字符串会被当作文件名或路径。

> `media_token.py` 保持 stdlib only，不 import `app.storage.hls`：它只校验形状与 kind/ts_ms 组合；`track` 是否属于本域由消费侧一行白名单判断。

### 2. `app/routers/traceback.py` — 签发侧只交身份

#### 旧

```python
init_token = signer.sign(…, filename=hls.init_name(track), kind="init", run_id=run.run_id)
… filename=hls.segment_name(s.ref), kind="segment" …
```

#### 新

```python
init_token = signer.sign(task_id, step_id, "init", track=track, run_id=run.run_id)
… signer.sign(task_id, step_id, "segment", track=s.ref.track,
              ts_ms=s.ref.ts_ms, run_id=run.run_id) …
```

同函数里唯一一处命名规则字面量（原 `f"{track}_init.mp4"` 的 503 文案）改为 `hls.init_path(run, track).name`，文案跟着被检查的那个路径走。此后 traceback 不再调用 `hls.init_name` / `hls.segment_name`。

### 3. `app/routers/media.py` — 消费侧不解析名字

#### 旧

```python
ref = hls.parse_segment_name(payload.filename)
if ref is None:
    raise _reject(…, "Token does not point to a segment")
path = _existing_file(hls.segment_path(resolve_media_run(payload), ref))
```

#### 新

```python
if payload.track not in hls.TRACKS:
    raise _reject(…, "Token does not point to a valid track")
ref = hls.SegmentRef(track=payload.track, ts_ms=payload.ts_ms)
path = _existing_file(hls.segment_path(resolve_media_run(payload), ref))
```

init 侧同形：白名单校验后直接 `hls.init_path(run, payload.track)`。`_reject` 的日志字段从 `filename` 改为 `track`。

错误语义：

| 状态 | 变更前 | 变更后 |
|---|---|---|
| `400` | 文件名不匹配产物名正则 / 含分隔符 / 路径越界 | 只剩一档：`track` 不在 `TRACKS` |
| `403` | 无效 / 签名不符 / 过期 / kind 不符 / 缺字段 | 不变；新增缺 `track`、段缺 `ts_ms`、`ts_ms` 为负、init 带 `ts_ms` |
| `404` | 文件不在 / run 已回收 | 不变 |

> 签发侧（traceback 的 Query 模式）与消费侧（`TRACKS`）仍是两处独立把关，但校验对象从"名字长什么样"变成"身份值是否属于本域"。

### 4. 文档

[docs/api/media.md](../api/media.md) 的 token 说明与两个端点的参数/错误表同步为身份载荷：删除三档已失效的 400（文件名后缀、含分隔符、路径越界——`2cef1dd` 起就不再成立），400 统一为"`track` 非法"。

### 5. 保留项（不改动）

- `/media/*` 的 URL 形状、方法、响应头、Gateway 绕过档。
- `run_id` 缺省语义：`sign` 仍允许不传，`resolve_media_run` 按最新可见 run 解析。
- `kind` 交叉校验、TTL 与 secret 机制。
- lab 的 VOD 装配继续用 `init_name` / `segment_name`（名字是那边的输出格式）。
- hls 域对 `MediaToken`、HTTP URL 仍零认知；`parse_*` 暂未收口（批次 2）。

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| 可签载荷 | 任意字符串 | `track` + kind/ts_ms 组合合法才能签出 |
| 消费侧校验 | 解析名字正则 + `TRACKS` | 只判断 `TRACKS`（1 行） |
| 外部字符串到路径 | 先解析成身份，再由结构重建 | 协议里没有字符串可拼路径；结构重建不变 |
| token 与存储命名 | 强耦合 | 解耦：改名不影响协议 |
| 对 hls 命名函数的依赖 | traceback 2 处 + media 两处 parse | traceback 0 处；media 不再 parse |
| 对外请求格式 | — | 不变（URL、方法、头、状态码语义）；token 字节变化 |

**自测结果**

| 项 | 结果 |
|---|---|
| `python -m pytest tests/test_media_token.py tests/test_traceback_router.py -q` | 67 passed |
| `python -m pytest tests/ -q` | 1325 passed, 1 failed |
| 失败项 | `tests/test_frame_ring.py::test_spawned_process_reads_frames`：`_winapi.CreateNamedPipe` WinError 5，本机执行环境禁命名管道，与本改动无关（同一现象已记录在 [20261128_CHILD_REAP_UNIFY.md](20261128_CHILD_REAP_UNIFY.md#L76)，需在无该限制的环境复跑） |
| 未跑 | 起 dev 服务的手动 smoke（playlist → /media 全链路已由 ASGI 端到端用例覆盖）；多进程滚动发布未在本机复现 |

新增用例覆盖：载荷不含 `f`；缺 `track`；旧版载荷（带 `f` 无 `track`）；未知 kind；段缺 `ts_ms` / `ts_ms` 为负；init 带 `ts_ms`；非法 `track` → 400；段/init token 的 kind 互斥；无 `run_id` token 仍按最新可见 run 解析。

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 换版即失效在途 token | 正在播放的会话撞一次 403，需重取 playlist（playlist 是 `no-store`，重取即恢复） | 发布说明写明；不做兼容层，TTL 300s + `no-store` 自然过渡 |
| 多进程 + 固定 secret 的滚动窗口 | 旧进程签的 token 在新进程被拒，窗口内 403 持续到滚动结束 | 单实例/重启无感；多实例按常规滚动窗口接受 |
| 前端若解析过 token | 契约明写 token 不透明，但外部仓库无法在此验证 | 发布说明加一句"token 内容变化，不得解析" |
| `parse_*` 已零生产调用方 | 对外面比实际需要宽 | 批次 2：从 facade 摘除 `parse_segment_name`、删除 `parse_init_name` 与 `_INIT_RE`，并按最终实现另写变更记录 |
| `resolve_media_run` 的"缺 `run_id` 旧 token"措辞 | 旧 token 已不可能通过校验，该分支只剩 sign 侧可选传 | 批次 3：只改注释与用例说明 |
| 回滚 | 回滚即恢复 `filename` 载荷；回滚窗口内新签 token 在旧代码因缺 `f` 被拒，重取 playlist 恢复 | token 不落库、不涉及磁盘与 DB，无数据迁移 |

## 参考

- 提案与取舍：[20261208_MEDIA_TOKEN_IDENTITY_PROPOSAL.md](20261208_MEDIA_TOKEN_IDENTITY_PROPOSAL.md)
- 对外契约：[media.md](../api/media.md)、[traceback.md](../api/traceback.md#L23-L61)
- 存储层规范：[DESIGN_STORAGE_LAYER.md](../kb/DESIGN_STORAGE_LAYER.md)
- 代码：[media_token.py](../../app/routers/utils/media_token.py)、[traceback.py](../../app/routers/traceback.py)、[media.py](../../app/routers/media.py)
