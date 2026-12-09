# `/lab` — 送标导出（Label Studio）

让操作员在某个 step 的 raw 整段视频上圈选 N 段 `[start_media_ms, end_media_ms]`，后端 ffmpeg 剪出 mp4 并上传到 Label Studio（LS）创建标注任务。

另提供一条**旁路**：`GET /download` 把整个 step 的某一轨 remux 成单个 mp4 直接下载，不经 LS，用于取汇报素材/原片。

另有一条**模型调试读口**：`POST /label-probs` 读某个 step 的离线分割模型逐帧类别概率（控制台回放工作台的概率泳道用）。

- 数据源：任务列表以**磁盘**（有 raw 段的任务）为准，`task_source=db` 时再用平台库（`clean_task` 表）过滤并补字段，库连不上自动退回仅磁盘；裁剪素材来自磁盘 raw 段（复用 traceback 的 `(task_id, step_id, run_id)` 文件约定）。
- submit / download / label-probs 都收可选 `run_id`（缺省 = 该 step 最新可见 run），JSON 响应回显实际读的 `run_id`。规则见 [README › run 定位](README.md#run-定位可选-run_id)。
- 导出清单与 MP4 存于临时任务目录，由统一 TTL 回收；无新表。
- 本组所有端点**均无鉴权、正常返回 200**。除 `GET /download` 返回二进制 mp4 外，其余均为 JSON。
- 静态 UI：控制台 `GET /ui-f3m8/console/` 的回放工作台「送标」面板（`app/static/console`，经 `/ui-f3m8` 统一挂载 `app/static`，`html=True`）。
- 通用约定（Base URL / Gateway / 错误模型 / 枚举）见 [README](README.md)。

> **本组有三套时间口径，逐字段已标注，别混用**：
>
> | 口径 | 出现在 | 含义 |
> |------|--------|------|
> | epoch 毫秒 | `/tasks` 的任务时间 | DB 模式为平台 `clean_task` 列原值，storage 模式取自盘上段的墙钟 |
> | **媒体毫秒** | `/submit` **请求**的 `start_media_ms` / `end_media_ms` | 相对该 step raw 轨媒体轴原点的偏移，= `<video>.currentTime × 1000` |
> | **绝对墙钟毫秒** | `/submit` **响应**的 `start_ms` / `end_ms` | 后端换算出的真实时刻，与 traceback timeline 的 `ts_ms` 同源 |
>
> **请求为什么不收墙钟**：媒体轴是压紧的墙钟——断流那段时间在它上面不存在。浏览器手上只有媒体轴上的量，`首段墙钟 + currentTime` 这个换算只在从没断过流时成立，断过就系统性偏早整个断流时长，裁出来的 clip 里没有操作员标的那个事件，且时长对、能播、**不报错**。换算要清单（段起点 + EXTINF 的逐行表），只有后端有，故换算在后端做、结果随响应带回。

典型流程：

```
① GET /config   ──→ 确认 task_source / LS 已配置
② GET /tasks    ──→ task_id + step_id + raw_steps + run_ids
③ POST /submit  ──→ 裁剪 + 送标（per-clip 结果）
   GET /health  ──→ 送标前探测 LS 是否可达

旁路（不经 LS）：
② GET /tasks    ──→ task_id + step_id + run_ids
   GET /download ──→ 整段 mp4 直接下载（取素材/原片）
```

---

## GET /lab/tasks

**用途**：列出磁盘上「有 raw 段、可送标 / 可回放」的任务，让操作员选 `task_id` + `step_id`。

| `task_source`（`GET /config`） | 列哪些任务 | 字段 |
|------|------|------|
| `db`（默认） | 磁盘上有 raw 段、**且平台库 `clean_task` 里有**的任务 | IP / 状态 / 时间取平台库 |
| `db`，但平台库连不上 | 退回下一行，响应 `source="storage"` | 同下一行 |
| `storage` | 磁盘上有 raw 段的全部任务，不碰平台库 | 平台库字段为 null / `"unknown"` |

**查询参数**：

| 参数 | 类型 | 必填 | 默认 | 范围/说明 |
|------|------|------|------|-----------|
| `q` | string | 否 | null | 子串过滤，**≤64 字符**（超长 → 422），两端空白忽略。`source="db"` 时大小写不敏感匹配 `task_id`/`source_ip`/`status`；`source="storage"` 时只匹配 `str(task_id)` |
| `limit` | int | 否 | 50 | **1–200**，越界 → 422 |
| `offset` | int | 否 | 0 | **≥0**，负数 → 422 |

> 参数越界由 FastAPI 校验，返回 **422**（非业务 400）。

### 响应 `200` `LabTaskListResponse`

```jsonc
{
  "total": 12,                         // 过滤后总数（分页前）
  "source": "db",                      // 本次实际来源："db" | "storage"（含平台库连不上的退回）
  "tasks": [
    {
      "task_id": 123,
      "source_ip": "192.168.1.100",    // storage 模式恒 null
      "current_step": "1",             // storage 模式恒 null
      "step_id": 1,                    // storage 模式恒 null
      "status": "running",             // storage 模式恒 "unknown"
      "updated_time": 1751800000000,   // epoch 毫秒，可 null
      "start_time": 1751799000000,     // epoch 毫秒，可 null
      "end_time": null,                // epoch 毫秒，storage 模式恒 null
      "raw_steps": [1, 2],             // 最新可见 run 有 raw 段的 step 列表
      "run_ids": {"1": 1751798990000, "2": 1751799500000},  // step_id → 该 step 最新可见 run
      "has_raw_segments": true,
      "has_current_step_raw": true,    // storage 模式恒 false
      "offline_steps": [2]             // raw_steps 中有离线推理结果的 step
    }
  ]
}
```

| 字段 | 类型 | 说明（含 null 条件） |
|------|------|---------------------|
| `total` | int | 过滤后、分页前的总数 |
| `source` | string | 本次实际来源。`db`：平台库已过滤并补字段；`storage`：配置为仅磁盘，**或配置为 db 但平台库连不上已退回** |
| `tasks[].task_id` | int | → `POST /submit` 的 `task_id` |
| `tasks[].source_ip` | string \| null | DB 模式取自表（表值本身可为 null）；**storage 模式恒 null** |
| `tasks[].current_step` | string \| null | DB 模式为 `current_step` 字符串；行内为 null 或 **storage 模式恒 null** |
| `tasks[].step_id` | int \| null | `current_step` 解析为 int；无法解析或 **storage 模式恒 null** |
| `tasks[].status` | string \| null | DB 模式取自表；**storage 模式恒 `"unknown"`** |
| `tasks[].updated_time` | int \| null | epoch **毫秒**（两种模式同单位）。DB 模式取表；storage 模式取该 task 所有 raw 段**段尾**（段起点 + 该段 EXTINF 时长）的最大值，无段则 null。取段尾而非段起点：后者恒比实际早一个段长（~10s） |
| `tasks[].start_time` | int \| null | epoch **毫秒**（两种模式同单位）。DB 模式取表；storage 模式取 raw 段起点的最小值，无段则 null |
| `tasks[].end_time` | int \| null | epoch **毫秒**。DB 模式取表；**storage 模式恒 null** |
| `tasks[].raw_steps` | int[] | **最新可见 run** 确有 raw 段的 step_id（升序）。只看最新可见 run：它没有 raw 段（如同 step 刚重启、新 run 首段未出）时该 step 不列出，即便更早的 run 有 |
| `tasks[].run_ids` | object | `raw_steps` 每一项 → 该 step 最新可见 run 的 `run_id`。**JSON 键是字符串**（`"1"`），值是 int。后续 submit / download / label-probs / `/ai/temporal` / traceback 带上它即锁定同一个 run |
| `tasks[].has_raw_segments` | bool | `raw_steps` 非空。storage 模式只收有 raw 段的 task，故恒 true |
| `tasks[].has_current_step_raw` | bool | `step_id ∈ raw_steps`。**storage 模式恒 false** |
| `tasks[].offline_steps` | int[] | `raw_steps` 的子集（升序）：该 step 最新可见 run 有离线分割段（`temporal.jsonl` 里的 segment），或有逐帧类别概率（`label_probs.npz`）。两种模式行为一致；没有则 `[]` |

排序：`updated_time desc, task_id desc`。空结果返回 `{"total":0,"tasks":[]}`，不报错。

> 上表「storage 模式」指响应 `source="storage"`（含退回）：丢失所有平台库才有的字段（IP/状态/当前步），前端须容忍 null / `"unknown"`。

### 错误

| 状态 | 触发条件 | 响应体形态 |
|------|---------|-----------|
| `422` | `q` 超 64 / `limit` 越界 / `offset<0` | FastAPI 校验体（`{"detail":[...]}`） |

> 平台库挂了不报 503：`db` 模式自动退回仅磁盘，响应 `source="storage"`，后端日志 `[Lab] 平台库不可达，任务清单退回仅磁盘`。

### 前端坑点

- 时间是 **epoch 毫秒墙钟**，与 `/submit` 请求的媒体毫秒不同轴，别拿去当区间入参。
- 按响应的 `source`（而不是 `GET /config` 的 `task_source`）决定 UI 展示：配置为 db 时也可能因平台库连不上退回 storage。
- 分页 `total` 是过滤后总数；翻页用 `offset += limit`。

### 静默失败

| 现象 | 后端实际状态 |
|------|------------|
| 列表为空但你确信有任务 | 该 task 各 step 的最新可见 run 都无 raw 段；`source="db"` 时还可能是平台库里没有这个 task；或 `q` 过滤掉了 |
| 某任务字段全是 null/"unknown" | 响应 `source="storage"`（配置为仅磁盘或平台库连不上），非 bug |

---

## POST /lab/submit

**用途**：把圈选的 N 段裁成 mp4 并逐段上传 LS。**整个流程同步**（ffmpeg + 上传都在请求线程池里跑完，段多/段长会明显阻塞）。**单段失败不拖垮整请求**：HTTP 仍 200，逐段在 `clips[]` 里带 `success`/`error_code`。

**请求体** `LabSubmitRequest`：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|------|------|------|------|------|
| `task_id` | int | 是 | — | 运行键 |
| `step_id` | int | 是 | — | 步序号 |
| `run_id` | int \| null | 否 | null | 锁定哪个 run；null = 该 step 最新可见 run。取自 `/tasks` 的 `run_ids[step_id]` |
| `project_id` | int \| null | 否 | null | LS project id；为空/0 时回退 `default_project_id`（见 /config），都没有 → 400 |
| `clips` | array | 是 | — | **≥1 段**（空 → 422），元素见下 |
| `keep_artifacts_on_failure` | bool | 否 | true | 任一段失败时是否返回 `job_dir` 排查路径；不改变 TTL |

`clips[]` 元素 `LabClipRange`：

| 字段 | 类型 | 必填 | 约束 |
|------|------|------|------|
| `start_media_ms` | int | 是 | **≥0**，媒体毫秒（片内偏移，非墙钟），否则 422 |
| `end_media_ms` | int | 是 | **≥1**，否则 422 |

> **不收元数据**：LS 的 `/import` 在文件上传模式下只读 `request.FILES`，同一个 multipart 里的非文件字段一律忽略，随 clip 附带 `label`/`task_id` 之类的字段到不了 `task.data`。LS 上那条 task 唯一的溯源线索是文件名 `clip_{index}_{start_ms}_{end_ms}.mp4` 里的绝对墙钟区间。

### 响应 `200` `LabSubmitResponse`

```jsonc
{
  "task_id": 123,
  "step_id": 1,
  "run_id": 1751798990000,          // 实际裁剪的 run
  "project_id": 5,                     // 实际使用的 project（含 default 回退后的值）
  "job_dir": null,                     // 仅「有段失败 且 keep_artifacts_on_failure=true」时非空
  "total": 2,
  "success_count": 1,
  "failure_count": 1,
  "clips": [
    {
      "start_media_ms": 0, "end_media_ms": 3000,   // 请求原样回显（失败时也有）
      "start_ms": 1758283512400,                  // 后端换算的绝对墙钟；算不出时 null
      "end_ms": 1758283515400,
      "success": true,
      "label_studio_task_id": 9001,    // 成功时 LS 分配的 task id；失败时 null
      "duration_ms": 3000,             // 毫秒；build 成功后才有，range/gap 失败时 null
      "size_bytes": 512000,            // build 成功后才有，否则 null
      "n_source_segments": 2,          // 该 clip 由几段 raw 拼成；build 成功后才有，否则 null
      "error_code": null,              // 见下方全集
      "error": null                    // 人读错误详情
    }
  ]
}
```

| 字段 | 类型 | 说明（含 null 条件） |
|------|------|---------------------|
| `run_id` | int | 实际裁剪的 run（请求缺省时即解析到的最新可见 run） |
| `project_id` | int | 实际用的 project（req 优先，否则 default 回退后的值） |
| `job_dir` | string \| null | 临时产物目录**绝对路径**。**仅当有段失败 且 `keep_artifacts_on_failure=true`** 时非空；否则返回 null；文件仍由统一 TTL 回收，默认在任务结束 30 分钟后过期 |
| `success_count` / `failure_count` | int | 成功/失败段数，和为 `total` |
| `clips[].start_media_ms` / `end_media_ms` | int | 请求原样回显，**任何结果都有**，供前端对号入座 |
| `clips[].start_ms` / `end_ms` | int \| null | 后端换算的**绝对墙钟**毫秒。仅 build 成功（含上传失败）时有；`range_out_of_bounds`/`range_gap`/`ffmpeg_failed` 时 null |
| `clips[].duration_ms` | int \| null | 毫秒。仅 build 成功（含上传失败）时有；`range_out_of_bounds`/`range_gap`/`ffmpeg_failed` 时 null |
| `clips[].size_bytes` | int \| null | 同上 null 条件 |
| `clips[].n_source_segments` | int \| null | 同上 null 条件 |
| `clips[].label_studio_task_id` | int \| null | 仅 `success=true` 时有；LS 建了任务但响应不含 id 时也可能 null 而 success=true（见静默失败） |
| `clips[].error_code` | string \| null | 见下表；`success=true` 时 null |

**per-clip `error_code` 全集**（均在 200 内、逐段）：

| error_code | 触发条件 | 前端处置建议 |
|------------|---------|-------------|
| `range_out_of_bounds` | 选的 `[start_media_ms,end_media_ms)` 整个落在该 step 媒体轴之外 | 提示「所选时间不在可用录像范围内」，引导重新在 timeline 内圈选 |
| `range_gap` | 范围内相邻段之间有真实录制停顿（`下一段起点 − (本段起点 + EXTINF) > 0.5s`，源断流/重连） | 提示「该时段录像中断，请缩小范围避开断点」。错误文案里带确切空洞时长与两个段名 |
| `ffmpeg_failed` | 缺 `{track}_init.mp4` / 清单登记的段文件不在盘上 / ffmpeg 执行失败、超时或产出为空 / 导出目标冲突 | 视为可重试的后端错误，提示重试；持续失败上报运维查 ffmpeg 与落盘产物 |
| `ls_bad_response` | LS 返回非预期（含无 `task_ids`、4xx 非鉴权、解析失败） | 提示「送标失败」，保留 `job_dir` 后可手动重试；查 LS project 是否存在 |
| `ls_unreachable` | 连不上 LS（网络/超时/URLError） | 提示「Label Studio 不可达」，先 `GET /health` 确认连通再重试 |
| `ls_auth` | LS 返回 401/403 | token 失效/无权限，需后端改 env `CLEANSIGHT_LABEL_STUDIO_TOKEN` |

> `error_code` 非仅 `ls_bad_response`——LS 客户端会区分 `ls_unreachable`/`ls_auth`；无 code 时才兜底成 `ls_bad_response`。别把「送标失败」一律当同一种处理。

### 错误

| 状态 | 触发条件 | 响应体形态 |
|------|---------|-----------|
| `400` | 见下「400 全部触发条件」 | `{"error":"...","detail":"...","field":"clips"\|"project_id"}` |
| `404` | 所解析 run 无任何 raw 段（缺省 `run_id` 时含该 step 无可见 run） | `{"error":"...","resource_type":"Segments","resource_id":"task=..,step=..,track=raw"}` |
| `404` | 显式 `run_id` 的目录不存在（写错 / 已被 TTL 回收） | `{"error":"...","resource_type":"Run","resource_id":"task=..,step=..,run=.."}` |
| `422` | 请求体字段级校验失败（`clips` 为空、`start_media_ms<0`、`end_media_ms<1`） | FastAPI 校验体 |
| `503` | LS **url 或 token 未配置** | `{"error":"Label Studio not configured","detail":"url 可在页面填、token 须 env"}`（HTTPException，**body 只有 `detail`，无 `retryable`**） |

**`400` 全部触发条件**（`app/services/lab/service.py` 的 `validate_clips` / `resolve_project_id`，整请求级、任一即拒）：

- `clips` 段数 > Lab 内部数量上限（20），`field=clips`；
- 某段 `end_media_ms ≤ start_media_ms`，`field=clips`；
- 某段时长（`end_media_ms-start_media_ms`）> Lab 内部单段上限（300000 ms = 5 min），`field=clips`；
- 按 `start_media_ms` 排序后相邻段**重叠**（`start_media_ms < 前一段 end_media_ms`），`field=clips`；
- 各段时长之和 > Lab 内部总时长上限（1800000 ms = 30 min），`field=clips`；
- `project_id` 缺失（req 未传且无 default），`field=project_id`。

> 校验顺序：先查 LS 配置（**503**）→ 再算 project_id/校验 clips（**400**）→ 再解析 run、查段存在性（**404**）。故未配置 LS 时即便入参也非法，也先返回 503。
> **503 与 400/404 的 body 形态不一致**：503 是 HTTPException（`{"detail":{...}}`，无 `field`/`retryable`），400/404 是业务异常体（带 `field` 或 `resource_type`）。**判分支只认 status code，别依赖 body 字段**。

导出回收独立配置位于 `persistence_config.yaml` 的 `storage` 段：`enable_export_cleanup`（默认 true）、`export_ttl_seconds`（默认 1800）、`export_cleanup_interval_seconds`（默认 60）。关闭录制清理不关闭导出清理；显式关闭导出清理会保留残留并记录警告。

### 前端坑点

- 单段上限 5 min、总时长 30 min、最多 20 段是默认值，实际取 [`GET /config`](#get-labconfig) 的 `limits`；圈选时前端按它先本地拦一道，减少 400。
- 段重叠是**排序后**判的，`clips` 顺序无所谓，但两段时间区间不能相交。
- `job_dir` 非空 = 有段失败且请求返回排查路径。目录为 `{temp_dir}/{uuid}`，默认根为 `{storage_base_dir}/.lab_exports`。清单与 MP4 共存，任务结束后默认保留 30 分钟，后台每 60 秒扫描；编码、上传、下载期间持锁，不会被回收。`keep_artifacts_on_failure` 不表示永久保留。
- 同步端点，段多时响应慢，前端请给足超时、加 loading。

### 静默失败

| 现象 | 后端实际状态 |
|------|------------|
| HTTP 200 但 `failure_count>0` | 正常——单段失败不影响整请求，逐段看 `error_code` |
| `success=true` 但 `label_studio_task_id=null` | LS 确已建任务但响应未回 id，后端按成功处理，非 bug |
| 全成功却 `job_dir=null` | 正常——只有失败+keep 才回显目录；成功与失败文件均由 TTL 回收 |
| 反复 `ls_unreachable`/`ls_auth` | LS 配置/网络/token 问题，先走 `GET /health` 定位 |

参考实现：控制台 [pages/run-label.js](../../app/static/console/pages/run-label.js) 的 `submit`。

---

## GET /lab/download

**用途**：把某个 `(task_id, step_id)` 某一轨**已落盘的全部段**导出为单个 mp4 直接下载。取汇报素材 / 原片用，不经 LS。

与 `POST /submit` 是两条独立路径，**不是同一接口的两种模式**：

| | `/submit` | `/download` |
|---|---|---|
| 粒度 | ms 精度区间，可多段 | 整个 step 单轨，一次一个文件 |
| 编码 | `libx264` 重编码（`-ss/-to` 精确裁剪必需） | 纯 `-c copy` remux，**不重编码** |
| 轨道 | 仅 `raw` | `raw` / `processed` 均可 |
| 去向 | 上传 Label Studio | HTTP 响应体直接下载 |

之所以能 `-c copy`：段落盘时已由 ffmpeg 转成 H.264/yuv420p/CRF23 的 fMP4 fragment，导出只是换容器——磁盘速度、零 CPU、零二次画质损失。

**查询参数**：

| 参数 | 类型 | 必填 | 默认 | 范围/说明 |
|------|------|------|------|-----------|
| `task_id` | int | **是** | — | 任务 id；缺失 → 422 |
| `step_id` | int | **是** | — | 洗消步骤 id；缺失 → 422 |
| `track` | string | 否 | `processed` | 只接受 `raw` \| `processed`，其它值 → 422。`processed` = 画了检测框，`raw` = 原始画面 |
| `run_id` | int | 否 | 最新可见 run | 锁定导出哪个 run |

### 响应 `200`

响应体是**二进制 mp4**，不是 JSON。

| 响应头 | 值 |
|--------|-----|
| `Content-Type` | `video/mp4` |
| `Content-Disposition` | `attachment; filename="task{task_id}_step{step_id}_{track}.mp4"`（不含 `run_id`：同 step 不同 run 的下载同名） |
| `Content-Length` | 产物字节数（先落临时文件再发，故长度已知、可显示下载进度） |

产物特征（已用真实段核验）：H.264 / yuv420p、分辨率与源一致、`moov` 前置（faststart，可边下边播和拖动 seek）、时长 = 各段 `EXTINF` 之和。

### 错误

| 状态 | 触发条件 | 响应体形态 |
|------|---------|-----------|
| `404` | 所解析 run 的该 `track` 无段（缺省 `run_id` 时含该 step 无可见 run），**或**段全为在途段 | `{"error":"...","resource_type":"Segments","resource_id":"task=..,step=..,track=.."}` |
| `404` | 显式 `run_id` 的目录不存在（写错 / 已被 TTL 回收） | `{"error":"...","resource_type":"Run","resource_id":"task=..,step=..,run=.."}` |
| `422` | 缺 `task_id`/`step_id`，或 `track` 不在枚举内 | FastAPI 校验体（`{"detail":[...]}`） |
| `503` | run 的 `hls/` 目录缺 `{track}_init.mp4`（首段仍在 transcode） | `{"detail":{"error":"HLS init segment missing","detail":"The {track} track's init segment is missing for task .. step ..; ..."}}` |
| `500` | 缺段（清单有条目但文件不在盘上）/ 导出目标冲突 / ffmpeg 失败、超时 / 二进制找不到 | `{"detail":"Export failed: ..."}` |

> 与 `/submit` 一样，**503 的 body 形态和 404 不一致**（HTTPException 只有 `detail`，无 `resource_type`）。判分支只认 status code。
> `503` 与 `GET /traceback/task/{id}/playlist.m3u8` 同码同措辞——同一个根因（fMP4 无 init 段无法解码）。**服务端无法自愈，也没有迁移路径**：旧落盘结构一律不做兼容。若非首段 transcode 途中的瞬时窗口，该 step 就是不可用，前端按「此段录像不可导出」处理即可，不必重试。

### 前端坑点

- **同步端点，长段要等**。响应在 ffmpeg 跑完后才开始传，30 min 的段通常几秒（remux 是磁盘速度，不是重编码），但仍要给足超时。用原生 `<a download>` 让浏览器接管，别 `fetch` 成 blob——大文件会整个进内存。
- **`track` 默认是 `processed`，与 `/submit` 的 raw-only 不同**。要原始画面必须显式传 `track=raw`。
- 某个 step 可能只有一条轨（例如只落了 raw），另一轨取不到会 404——切轨前可先探一次。
- **step 仍在录制时也能下**，拿到的是当前已落盘的部分，这是预期行为而非残缺文件（在途段被过滤掉了）。
- 无鉴权、无限流豁免，与本组其它端点一致。

### 静默失败

| 现象 | 后端实际状态 |
|------|------------|
| 下到的视频比页面显示的时长短 | 末尾若干段仍在途（mp4v 已落、transcode+append 未完成），被有意过滤；等几秒重下即可 |
| 反复下同一 step 每次都要等 | 正常——**不做产物缓存**，每次重新 remux。成本在磁盘 IO 不在 CPU |
| `.lab_exports` 里有残留 `step_*.mp4` | 旧版残留，由后台导出 TTL 扫描回收，不依赖下一次下载 |

---

## POST /lab/label-probs

读取某个 step 的离线分割模型**逐帧类别概率**（每帧对各类的 softmax），给控制台回放工作台画概率泳道。
这是模型调试旁路，不是对外推理结果（正式结果是分割段，见 [`POST /ai/temporal`](ai.md#post-aitemporal)）。
帧时间已换算为该轨**媒体刻度**（= `<video>.currentTime × 1000`）。身份键走 JSON body，约定见 [README](README.md)。

**请求体**（JSON）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `task_id` | int | 是 | 任务 id |
| `step_id` | int | 是 | 洗消步骤 id |
| `run_id` | int | 否 | 锁定哪个 run；缺省 = 该 step 最新可见 run。须与播放器加载的 run 一致 |
| `track` | string | 否 | `raw`（默认）/ `processed`，须与播放器加载的轨一致 |

```jsonc
{"task_id": 42, "step_id": 2, "run_id": 1751798990000, "track": "raw"}
```

### 响应 `200`

```jsonc
{
  "task_id": 42,
  "step_id": 2,
  "run_id": 1751798990000,                        // 实际读的 run
  "track": "raw",
  "media_duration_ms": 612340,                       // 该轨媒体轴总长 = <video>.duration × 1000
  "labels": ["idle", "long_brush_insert", "long_brush_withdraw",
             "short_brush_cleaning", "flush", "air_injection"],
  "media_ms": [0, 67, 133],                          // [T] 逐帧媒体刻度，升序（停顿里的帧会与后一帧同值）
  "probs": [[0.98, 0.97, 0.95], [0.01, 0.02, 0.03]]  // [C][T]：probs[j] 是 labels[j] 这一类的逐帧概率
}
```

| 字段 | 类型 | 说明（含缺省/空条件） |
|------|------|---------------------|
| `labels` | string[] | 类名，顺序即模型输出通道序，含背景类（如 `idle`） |
| `media_ms` | int[] | 逐帧媒体刻度 ms，长度 T |
| `probs` | float[][] | **按类分列**：`probs.length == labels.length`，每行长度 T。3 位小数（盘上 float16，精度约 3 位有效数字） |
| — | — | **没有概率产物时 `labels` / `media_ms` / `probs` 均为 `[]`**：从未跑过离线，或该模型不产逐帧概率（如规则型分段器）。不报错 |

### 错误

| 状态 | 条件 |
|------|------|
| 404 | 所解析 run 的 `track` 轨没有已登记的段（`resource_type: "Segments"`；缺省 `run_id` 时含该 step 无可见 run） |
| 404 | 显式 `run_id` 的目录不存在（`resource_type: "Run"`） |
| 422 | 缺 `task_id` / `step_id`，或 `track` 不是 `raw`/`processed` |

### 前端坑点

- `probs` 是 `[C][T]` 不是 `[T][C]`：一类直接是一条曲线，别再转置。
- 切轨要重取：两轨的媒体刻度不同。
- 10 分钟 step（15fps × 6 类）响应约 400 KB，别放进轮询。

---

## GET /lab/health

**用途**：送标前探测 LS 是否**已配置**、是否**可达**、token 是否有效。**不抛异常**——未配置返回 `configured=false`，探测失败返回 `reachable=false` + `error`，HTTP 恒 200。

### 响应 `200` `LabHealthResponse`

```jsonc
{
  "configured": true,                  // url 与 token 都非空
  "reachable": true,                   // 单次 ping 成功
  "error": null,                       // 未配置或 ping 失败时的原因文本
  "label_studio_url": "http://...",    // 未配置时可能为 null
  "default_project_id": 5
}
```

| 字段 | 类型 | 说明（含 null 条件） |
|------|------|---------------------|
| `configured` | bool | `url` 与 `token` 均非空 |
| `reachable` | bool | 已配置时做一次 ping 的结果；未配置恒 false |
| `error` | string \| null | 未配置 → 提示语；ping 失败 → `"{类型}: {消息}"`；正常 → null |
| `label_studio_url` | string \| null | 生效 url；未配置且 url 为空时 null |
| `default_project_id` | int | 生效默认 project_id（0 表示无默认） |

> 探测超时：单次 ping 固定 **10 秒**（`LabelStudioClient(timeout=10)`）。ping 内任何异常都被吞成 `reachable=false` + `error`，不会 5xx。

### 错误

无（尽力而为，恒 200）。

### 静默失败

| 现象 | 后端实际状态 |
|------|------------|
| `configured=true` 但 `reachable=false` | url/token 已填但 LS 连不上或 token 无效；看 `error` 文本 |
| `configured=false` | url 或 token 缺失；token 只能在后端 env 配 |

---

## GET /lab/config

**用途**：读当前 LS 连接配置，供页面回显。**不做网络探测**（探测走 `/health`），**不返回 token 明文**。

### 响应 `200` `LabConfigResponse`

```jsonc
{
  "label_studio_url": "http://...",    // 生效 url，"" 表示未配置
  "default_project_id": 5,             // 0 表示无默认
  "task_source": "db",                 // "db"（磁盘 + 平台库）| "storage"（仅磁盘），控制 /tasks 数据源
  "token_configured": true,            // env 里是否设了 token（不回明文）
  "source": "file",                    // "file"（PUT 改过、来自持久化文件）| "env"（回退环境变量）
  "limits": {                          // 送标上限，与 POST /submit 的校验同一组值
    "max_clips": 20,
    "max_clip_ms": 300000,
    "max_total_ms": 1800000
  }
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `label_studio_url` | string | 空串 = 未配置（不是 null） |
| `default_project_id` | int | 0 = 无默认 |
| `task_source` | string | `db`（磁盘 + 平台库，库连不上自动退回仅磁盘）\| `storage`（仅磁盘） |
| `token_configured` | bool | env `CLEANSIGHT_LABEL_STUDIO_TOKEN` 是否非空；token 明文不外露 |
| `source` | string | `file`（存在持久化 JSON、以其为准）\| `env`（无文件或读文件失败，回退 settings） |
| `limits.max_clips` | int | 一次 `POST /submit` 最多几段（Lab 内部策略，当前 20） |
| `limits.max_clip_ms` | int | 单段时长上限，媒体 ms（Lab 内部策略，当前 300000） |
| `limits.max_total_ms` | int | 一次提交总时长上限，媒体 ms（Lab 内部策略，当前 1800000） |

> token 永远只来自 env、页面不可改；`token_configured` 是唯一可见信号。

### 错误

无（恒 200）。

### 静默失败

| 现象 | 后端实际状态 |
|------|------------|
| PUT 过 url 但 `source` 仍是 `env` | 持久化文件读取失败被降级回退（看后端日志 `读取 ... 失败`），你的改动可能未生效 |

---

## PUT /lab/config

**用途**：改 LS `url` / `default_project_id` / `task_source` 并**持久化到 JSON 文件**（`{storage_base_dir}/lab_runtime_config.json`），即时生效、跨重启保留。**token 不在此管理**（仅 env）。

**请求体** `LabConfigUpdateRequest`：

| 字段 | 类型 | 必填 | 默认 | 约束 |
|------|------|------|------|------|
| `label_studio_url` | string | 否 | `""` | **空串 = 禁用/未配置**；非空须以 `http://` 或 `https://` 开头（尾部 `/` 会被去掉） |
| `default_project_id` | int | 否 | 0 | **≥0**（0 = 无默认），负数 → 400 |
| `task_source` | string \| null | 否 | null | `db` \| `storage`；**null = 不改**（只想改 url 时别把模式冲掉） |

### 响应 `200`

同 GET 的 `LabConfigResponse`（含 `limits`），其中 `source` 更新后**恒为 `file`**。

### 错误

| 状态 | 触发条件 | 响应体形态 |
|------|---------|-----------|
| `400` | `label_studio_url` 非空且不以 `http(s)://` 开头 / `default_project_id<0` / `task_source` 非 `db`\|`storage` | `{"error":"...","detail":"...","field":"label_studio_url"}` |
| `422` | `default_project_id` 传了非 int | FastAPI 校验体 |

> 三种 400 都被路由统一挂到 `field="label_studio_url"`（即便实际错在 `default_project_id`/`task_source`），别据 `field` 反推是哪个字段错——看 `error`/`detail` 文本。

### 前端坑点

- 想「禁用 LS」就传 `label_studio_url=""`；传别的非法串会 400。
- 只改数据源模式时，`label_studio_url` 必须一并回传当前值，否则会被默认 `""` 冲掉（该字段默认空串，缺省即清空 url）。`task_source` 缺省不改，url/project_id 缺省会覆盖。

### 静默失败

| 现象 | 后端实际状态 |
|------|------------|
| 只想改 `task_source`，结果 url 被清空 | `label_studio_url` 未回传，取默认 `""` 覆盖了旧值——PUT 是整体覆盖 url/project_id，非 patch |
