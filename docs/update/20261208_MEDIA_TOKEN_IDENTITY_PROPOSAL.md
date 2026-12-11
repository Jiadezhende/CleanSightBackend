# 媒体 token 载荷改用领域身份，不再编码文件名

> **变更状态**：生效中（2026-12-08）——三个批次均已落地：批 1 [20261208_MEDIA_TOKEN_IDENTITY.md](20261208_MEDIA_TOKEN_IDENTITY.md)、批 2+3 [20261208_HLS_NAMING_SURFACE.md](20261208_HLS_NAMING_SURFACE.md)
> **知识库**：无需沉淀（提案与批次记录分开；实现结论随批次记录沉淀）

## 概述

把 `/media/*` token 的签名载荷从"产物文件名"换成领域身份（task / step / run + kind + track，段再加 ts_ms），两个媒体路由不再解析文件名。对外 URL、状态码语义与前端请求格式不变。

## 变更背景

现在 token 的 payload 是 `{t, s, f, k, e[, r]}`，`f` 是产物文件名：init 用 `{track}_init.mp4`，段用 `{track}_segment_{ts_ms}.mp4`（[media_token.py:5](../../app/routers/utils/media_token.py#L5)、[`sign`](../../app/routers/utils/media_token.py#L154-L167)）。签发侧 [traceback.py:95-117](../../app/routers/traceback.py#L95-L117) 用 `hls.init_name` / `hls.segment_name` 生成名字；消费侧 [media.py:66](../../app/routers/media.py#L66)、[media.py:94](../../app/routers/media.py#L94) 用 `hls.parse_segment_name` / `hls.parse_init_name` 把名字解析回身份，再由 `segment_path` / `init_path` 重建路径。

现状链路：

```text
traceback  (run, track, SegmentRef)
             └─ hls.init_name / hls.segment_name ──▶ f = "{track}_...mp4"
             └─ MediaToken.sign(f, kind) ──▶ playlist 里内嵌 /media/{kind}/{token}
浏览器      按 playlist 原样 GET（不解析 token）
media      verify(kind) ──▶ hls.parse_*(f) ──▶ track / SegmentRef ──▶ *_path(run, …) ──▶ FileResponse
```

问题按影响排序：

| 编号 | 问题 | 风险 |
|---|---|---|
| #1 | 可签载荷空间 ⊋ 合法能力空间：`init.mp4`、`evil_init.mp4` 都能被签出来（[test_media_token.py:47](../../tests/test_media_token.py#L47)、[test_traceback_router.py:519-531](../../tests/test_traceback_router.py#L519-L531)），消费侧必须再拦一次 | 协议正确性 |
| #2 | token schema 绑死存储命名：换后缀、加编码段、换容器都改变载荷语义，旧 token 的语义只能靠 TTL 兜 | 演化成本 |
| #3 | 身份在协议层被降级再升回：L1/L3 要求定位口收结构化身份（[DESIGN_STORAGE_LAYER.md:30-33](../kb/DESIGN_STORAGE_LAYER.md#L30-L33)），现在多做一次 name→identity 往返 | 设计一致性 |
| #4 | 连带把域内命名函数钉在对外面：`init_name` 在 traceback 有调用、`parse_*` 是媒体路由的唯一入口，facade 文档与实际对外面不一致（[__init__.py:17-39](../../app/storage/hls/__init__.py#L17-L39) 未列命名函数，[`__all__`](../../app/storage/hls/__init__.py#L120-L145) 却导出） | 边界漂移 |

触发来源：2026-12-08 对 `init_name` 外部用途的盘点（结论：5 处外部调用中 3 处是 VOD 装配需要、2 处是错误文案），以及随后对"token 该编码身份还是文件名"的评审。

承接：`filename` 是 L2 改造前的遗留形状。提交 `2cef1dd` 之前，`media.py` 把 `task_dir / filename` 直接拼成路径并用 `relative_to(base)` 事后兜底，那时 `filename` 确实是路由需要的最后一段；L2 把"拼路径"换成"解身份、重建路径"后，payload 形状没有跟着改。

## 方案详情

### 全景：改动版图

```text
① 签发  traceback   (run, track, ref) ──▶ sign(kind, track=…, ts_ms=…)        ← 身份进签名
② 播放  playlist    EXT-X-MAP / 段行 = {base}/media/{init,segment}/{token}    ← URL 形状不变
③ 消费  media       verify(kind) → track ∈ TRACKS → SegmentRef / init_path    ← 不再解析名字
```

硬约束：

- track 必须在**签发时**进签名。消费侧不得从任何未签名字段取轨道（query 参数、路径段都不行）。
- ① ② ③ 同批上线：载荷形状变了，旧 token 在新代码里必然被拒。
- 批次 2（收窄 facade）只能在 `parse_*` 零生产调用之后做。

| 步骤 / 部件 | 落在哪 | 详见 |
|---|---|---|
| 载荷与签名、校验 | `app/routers/utils/media_token.py` | §1 |
| 签发 | `app/routers/traceback.py` | §2 |
| 消费 | `app/routers/media.py` | §3 |
| 命名与解析的可见性 | `app/storage/hls/__init__.py`、`_layout.py` | §4 |
| 契约与说明同步 | `docs/api/media.md` | §5 |

### 决策

采用"载荷装身份元信息"：token 只编码 `task_id / step_id / run_id / kind / track / ts_ms`，文件名不出协议。判据见「变更背景」#1–#3——可签 payload 空间收窄到合法能力空间，协议与存储命名解耦。其他载荷形态不再展开；实现细节见 §1–§4。

### 1. `app/routers/utils/media_token.py` — 载荷装身份（对应全景 ①）

#### 旧

```python
payload = {"t": int(task_id), "s": int(step_id), "f": filename, "k": kind, "e": expiry}
if run_id is not None:
    payload["r"] = int(run_id)

# verify 必填字段
for k in ("t", "s", "f", "k", "e"):
    if k not in payload:
        raise MediaTokenError(f"Missing field: {k}")
...
return MediaTokenPayload(..., filename=str(payload["f"]), ...)
```

#### 新

```python
def sign(self, task_id, step_id, kind, *, track, ts_ms=None,
         ttl=None, now=None, run_id=None) -> str:
    ...
    if kind == "segment" and (not isinstance(ts_ms, int) or ts_ms < 0):
        raise ValueError("segment token requires a non-negative ts_ms")
    if kind == "init" and ts_ms is not None:
        raise ValueError("init token must not carry ts_ms")
    payload = {"t": int(task_id), "s": int(step_id), "k": kind,
               "track": track, "e": expiry}
    if ts_ms is not None:
        payload["ts_ms"] = int(ts_ms)

# verify 必填字段
for k in ("t", "s", "k", "e", "track"):
    if k not in payload:
        raise MediaTokenError(f"Missing field: {k}")
if payload["k"] not in _VALID_KINDS:
    raise MediaTokenError(f"Unknown kind: {payload['k']!r}")
if payload["k"] == "segment":
    ts_ms = payload.get("ts_ms")
    if not isinstance(ts_ms, int) or ts_ms < 0:
        raise MediaTokenError("segment token requires non-negative ts_ms")
elif "ts_ms" in payload:
    raise MediaTokenError("init token must not carry ts_ms")
```

字段对照：

| 字段 | 变更前 | 变更后 | 说明 |
|---|---|---|---|
| `t` / `s` / `e` / `r` | 有 | 不变 | 任务、步骤、过期、锁定的 run |
| `k` | 有 | 不变 | `segment` / `init`，与端点交叉校验 |
| `f` | 必填，产物文件名 | **删除** | 名字不再进协议 |
| `track` | — | **必填** | `raw` / `processed`，域身份的一部分 |
| `ts_ms` | — | **段必填、init 不得有** | 段身份的另一半（首帧墙钟毫秒，向下取整） |

> `ts_ms` 直接取 `SegmentRef.ts_ms`，不做任何换算：它本来就是段名里那个整数（`_layout.ts_to_ms` 的向下取整口径，[`_layout.py:70-76`](../../app/storage/hls/_layout.py#L70-L76)）。协议不为取整引入第二套规则。

`MediaTokenPayload` 同步改为 `task_id / step_id / kind / track / ts_ms / expiry / run_id`，去掉 `filename`。

> `sign` 的参数顺序随之变成 `sign(task_id, step_id, kind, *, track, ts_ms=None, …)`。生产调用点只有 traceback 两处；测试里现有的位置参数（[test_media_token.py:26-31](../../tests/test_media_token.py#L26-L31) 等）同批改。

> ⚠ `sign` 里的文件名分隔符校验（[media_token.py:142-145](../../app/routers/utils/media_token.py#L142-L145)）随 `filename` 一起删除。这不是放松：此后 token 里没有任何字符串会被当作文件名或路径，`evil_init.mp4` 这类名字**在结构上不可能出现**。相应地，媒体路由 `400 Invalid filename` / `400 Invalid path` 两档整类消失。

> `media_token.py` 保持 stdlib only、不 import `app.storage.hls`：它只校验字段形状与 kind/ts_ms 组合；`track` 是否属于本域白名单由消费侧一行判断（§3）。

### 2. `app/routers/traceback.py` — 签发侧只交身份（对应全景 ①）

#### 旧

```python
init_token = signer.sign(
    task_id=task_id, step_id=step_id, filename=hls.init_name(track), kind="init",
    run_id=run.run_id,
)
entries = [
    VodEntry(uri=f"{base_url}/media/segment/" + signer.sign(
        task_id=task_id, filename=hls.segment_name(s.ref), kind="segment",
        run_id=run.run_id,
    ), duration_s=s.duration_s, wall_ms=s.ref.ts_ms)
    for s in segments
]
```

#### 新

```python
init_token = signer.sign(
    task_id, step_id, "init", track=track, run_id=run.run_id,
)
entries = [
    VodEntry(uri=f"{base_url}/media/segment/" + signer.sign(
        task_id, step_id, "segment", track=s.ref.track, ts_ms=s.ref.ts_ms,
        run_id=run.run_id,
    ), duration_s=s.duration_s, wall_ms=s.ref.ts_ms)
    for s in segments
]
```

顺带修同函数里唯一一处命名规则字面量：[traceback.py:85](../../app/routers/traceback.py#L85) 的 `f"{track}_init.mp4"` 改成 `hls.init_path(run, track).name`（该函数已持有 `run` 与 `track`）。此后 traceback 不再调用 `hls.init_name` / `hls.segment_name`——名字只在域内与 VOD 装配处出现。

### 3. `app/routers/media.py` — 消费侧不解析名字（对应全景 ③）

#### 旧

```python
ref = hls.parse_segment_name(payload.filename)
if ref is None:
    raise _reject(..., "Token does not point to a segment")
path = _existing_file(hls.segment_path(resolve_media_run(payload), ref))

track = hls.parse_init_name(payload.filename)
if track is None:
    raise _reject(..., "Token does not point to init segment")
path = _existing_file(hls.init_path(resolve_media_run(payload), track))
```

#### 新

```python
run = resolve_media_run(payload)
if payload.track not in hls.TRACKS:
    raise _reject(payload.task_id, payload.step_id, payload.track,
                  "Token does not point to a valid track")
# ts_ms 非空由 verify 的 kind 组合校验保证（§1）
path = _existing_file(hls.segment_path(run, hls.SegmentRef(payload.track, payload.ts_ms)))

# init 侧同上，只保留白名单校验后
path = _existing_file(hls.init_path(run, payload.track))
```

错误语义：

| 状态 | 变更前触发条件 | 变更后触发条件 |
|---|---|---|
| `403` | token 无效 / 签名不符 / 过期 / kind 不符 / 缺字段 | 不变；**新增**：缺 `track`、段 token 缺 `ts_ms`、init token 带 `ts_ms`（都是 `Missing field` / 形状错） |
| `400` | `filename` 不匹配产物名正则 / 含分隔符 / 路径越界 | 只剩一档：`track` 不在 `TRACKS` 里（签发侧 bug 或伪造） |
| `404` | token 合法但文件不在 / run 已回收 | 不变 |

> 400 仍是"两处独立把关"的一处：签发侧（traceback 的 Query 白名单）与消费侧（`TRACKS`）各自校验，意图与现在一致，但校验对象从"名字长什么样"变成"身份值是否属于本域"。

### 4. `app/storage/hls/` — 命名与解析的可见性（批次 2）

`parse_*` 失去生产调用方之后才能做，故单列一批：

- **删除 `parse_init_name` 与 `_INIT_RE`**（[`_layout.py:48`](../../app/storage/hls/_layout.py#L48)、[`_layout.py:120-129`](../../app/storage/hls/_layout.py#L120-L129)）。改造后全仓无调用方：init 名只写不读，域内也没有任何地方解析它。
- **`parse_segment_name` 从 facade 摘除（re-export 与 `__all__` 一并去掉）**，保留在 `_layout` 内：域内仍需它解清单条目（[_read.py:50](../../app/storage/hls/_read.py#L50)）。`tests/test_storage_hls.py` 的三处段名 codec 用例（[test_storage_hls.py:118](../../tests/test_storage_hls.py#L118)、[test_storage_hls.py:125](../../tests/test_storage_hls.py#L125)、[test_storage_hls.py:167](../../tests/test_storage_hls.py#L167)）改指向 `_layout.parse_segment_name`。
- **`init_name` / `segment_name` 保留对外**，用途收窄为"VOD 装配的 URI"（[step_exporter.py:140](../../app/services/lab/step_exporter.py#L140)、[clip_builder.py:262](../../app/services/lab/clip_builder.py#L262)）；[`__init__.py`](../../app/storage/hls/__init__.py#L17-L39) 的对外成员①补列这两个函数、同时去掉 `parse_*`，并写明"只出名字、不出路径，路径走 `init_path` / `segment_path`"。
- `TestInitNameCodec`（[test_storage_hls.py:196-226](../../tests/test_storage_hls.py#L196-L226)）随解析器一起删除；保留一条 `hls.init_path(RUN, track).name == hls.init_name(track)` 的绑定用例，防止路径与名字分家。媒体侧"被拦下的名字"用例改写为身份轴（§3 的错误表）。

### 5. 文档同步

- [media.md:11](../api/media.md#L11)：payload 字段改为 `task_id / step_id / run_id / kind / track / ts_ms / expiry`，并强调"字段是实现细节，consumer 不得解析"。
- [media.md:51-60](../api/media.md#L51-L60)、[87-95](../api/media.md#L87-L95)：删除已不存在的三档 400（`filename` 不以 `.mp4` / `init.mp4` 结尾、含 `/` `\` 或 `.` `..`、路径 resolve 越界），改为"`track` 非法"一档。这三档在当前实现里**已经**失效（`2cef1dd` 起就是完整匹配正则、无 `relative_to`），本次一并修正。
- [media.md:117-118](../api/media.md#L117-L118)："400 `Invalid path`" 一行删除。
- `media_token.py`、`media.py` 模块 docstring 的 payload 描述与"文件名"措辞同步。
- `docs/update/` 的历史记录不回改（历史事实）；每个实现批次按**最终实现**另写新的变更记录（见「批次划分」），本提案不预写实现结论。`docs/api/` 与代码 docstring 跟随实现。

### 6. 保留项（不改动）

- `/media/*` 的 URL 形状、方法、响应头（`Content-Type` / `Cache-Control` / `Content-Disposition`）、Gateway 绕过档。
- `run_id` 缺省语义：`sign` 仍允许不传，`resolve_media_run` 仍按最新可见 run 解析（只是此后不再有"旧 token"这一现实来源）。
- `kind` 交叉校验、TTL 与 secret 机制、`/media` 的 403/404 分档。
- lab 的 VOD 装配继续用 `init_name` / `segment_name`：那里名字就是输出格式（[`VodEntry.uri`](../../app/services/utils/vod_playlist.py#L38-L49) 明写"由调用方给，可能是裸文件名"）。
- hls 域对 `MediaToken`、HTTP URL 依旧零认知；命名规则仍只由 `_layout` 持有。

### 实现口径

下列取值按本文默认执行，未另行变更即按此落地（前两项在批次 1，后两项在批次 2）：

1. payload 扁平：`track` / `ts_ms` 两个键，不嵌套 `ref` 对象——`kind` 已能判别形状。
2. init 类 token 带 `ts_ms` → `MediaTokenError`（403），不做忽略，保证"kind → 字段集合"唯一。
3. `track` 白名单校验放在 `media.py`：`media_token.py` 保持 stdlib only，不认域值。
4. 批次 2 删除 `parse_init_name`：改造后零调用方。

## 变更效果（提案阶段）

预期达成的差异（实施后回填实测）：

| 维度 | 变更前 | 变更后 |
|---|---|---|
| 可签载荷 | 任意字符串（`init.mp4`、`evil_init.mp4` 均可签） | `track` + kind/ts_ms 组合合法才能在 `sign` 通过 |
| 消费侧校验 | 解析名字正则 + `TRACKS` | 只判断 `TRACKS`（1 行） |
| 外部字符串到路径 | 先解析成身份，再由结构重建 | 协议里没有字符串可拼路径，结构重建不变 |
| token 与存储命名 | 强耦合 | 解耦：改名不影响协议 |
| 对 hls 命名函数的依赖 | traceback 2 处 + media 的 `parse_*` | traceback 0 处；批次 2 后 `parse_*` 出对外面 |
| 对外请求格式 | — | 不变（URL、方法、头、状态码语义）；token 字节变化 |

验收计划（实施后在本机 `.venv` 回填结果）：

| 项 | 内容 |
|---|---|
| 相关单测 | `python -m pytest tests/test_media_token.py tests/test_traceback_router.py -q` |
| 全量 | `python -m pytest tests/ -q` |
| 新增用例 | 缺 `track` → 403；`track` 非白名单 → 400；段 token 缺 `ts_ms` → 403；`ts_ms` 负数 → 403；init token 带 `ts_ms` → 403；payload 里不含 `f` 键；playlist → token → 文件命中（init 与段各一条）；旧格式 token（含 `f`、无 `track`）→ 403 |
| 手动 smoke | 起 dev 服务取一次 `playlist.m3u8`：EXT-X-MAP 与段行仍是 `/media/{init,segment}/{token}`；解 payload 可见 `track` / `ts_ms`；用旧格式 token 请求得 403；重取 playlist 后恢复正常播放 |
| 滚动发布 | 观察 `/media` 的 403 计数在换版后一个 TTL 窗口内回落；确认 playlist 是 `no-store`（[traceback.py:162](../../app/routers/traceback.py#L162)），客户端重取即恢复 |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 换版即失效在途 token | 正在播放的会话会撞 403，需重取 playlist（前端坑点已写明这是预期行为，[media.md:101-105](../api/media.md#L101-L105)） | 写进发布说明；迁移由 TTL 300s + playlist `no-store` 自然完成 |
| 多进程 + 固定 secret 的滚动窗口 | 旧进程签发的 token 在新进程被拒，窗口内 403 持续时间 = 滚动时长 | 单实例/重启无感；多实例按常规滚动窗口接受 |
| 前端若解析过 token | 契约明写 token 不透明（[media.md:11](../api/media.md#L11)），但外部仓库无法在此验证 | 发布说明加一句"token 内容变化，不得解析"；如需可加客户端自检 |
| `resolve_media_run` 的"缺 `run_id` 旧 token 回落" | 改造后不再有旧 token 来源，该分支只剩 sign 侧可选传 | 批次 3：只改注释与用例说明，不删能力 |
| 回滚 | 回滚即恢复 `filename` 载荷；回滚窗口内新签 token 在旧代码因缺 `f` 被拒 | token 不落库、不涉及磁盘与 DB，回滚无数据迁移 |

批次划分：

| 批次 | 内容 | 交付物 |
|---|---|---|
| 1（协议） | §1–§3 + §5 + 测试 | 按最终实现写新变更记录（主题 `MEDIA_TOKEN_IDENTITY`，日期按实现当天） |
| 2（facade） | §4 + 相应测试 | 按最终实现另写一份（依赖批次 1 已上线） |
| 3（清理，可选） | `resolve_media_run` 注释、`media_token` 模块说明 | 并入批次 2 记录，或按实现另立一份 |

> 批次记录一律以最终实现为准：字段名、错误码细节、测试结果以代码与实跑为准。本文是实现前的评审稿，不并入任何批次的变更记录。

## 参考

- 存储层定位与命名规范：[DESIGN_STORAGE_LAYER.md](../kb/DESIGN_STORAGE_LAYER.md#L30-L33)、[§9.1 新增成员判据](../kb/DESIGN_STORAGE_LAYER.md#L97-L106)
- 密钥与 token 生命周期：`app/settings.py`（`media_token_secret` / `media_token_ttl`）、[media_token.py](../../app/routers/utils/media_token.py)
- 播放清单契约：[traceback.md](../api/traceback.md#L23-L61)、[media.md](../api/media.md)
- 命名与解析：[_layout.py](../../app/storage/hls/_layout.py#L79-L129)、[`__all__`](../../app/storage/hls/__init__.py#L120-L145)
