# 视频领域模型提案

> **变更状态**：已实施（2026-12-11，分 5 批；实现结论见同目录 `20261211_VIDEO_DOMAIN_TRACK_TIMELINE.md`、
> `20261211_VIDEO_PLAYLIST_URI_ENCODER.md`、`20261211_HLS_EXPORT_TEMP_PUBLISH.md`、
> `20261211_HLS_FRAME_SIDECAR_ERROR.md`、`20261211_VIDEO_DOMAIN_CLEANUP.md`）。
> **知识库**：待沉淀（实施结论随实现批次记录沉淀）。

## 目标与边界

视频领域提供指定运行下的媒体能力。调用方确定完整的 `RunIdentity(task_id, step_id, run_id)` 后传入；视频领域不选择最新 run，不分配 run，也不解释任务和步骤的业务关系。

本提案覆盖视频段落盘、轨道查询、回放时间轴、媒体定位与视频导出所需的数据模型，并明确共享类型及技术装配类型的归属，用于后续讨论对外方法。这里的段是编码存储片段，与算法输出的动作段是不同资源。

其中轨道及段元信息是读取已发布媒体后形成的内存快照，不意味着新增数据库表或元数据文件。本文记录模型、职责及公开方法的目标契约；下文已确认的行为作为实施基线，尚未修改实现。

## 模型全景与归属

| 能力 | 使用的数据形状 | 归属与处理 |
| --- | --- | --- |
| 指定运行 | `RunIdentity` | 复用共享身份，外部提供；视频领域不管理 run |
| 视频段落盘 | `Sequence[Frame]` → `SegmentMeta` | 复用共享帧类型；建议成功发布后返回段元信息 |
| 轨道元信息查询 | `TrackMeta`，包含 `SegmentMeta` 集合 | 视频领域的查询快照 |
| 时间轴换算与选段 | `MediaTimeline`、内部的 `PlacedSegment` | 从轨道快照派生的计算模型 |
| 区间导出选择 | `MediaRange` | 明确媒体坐标与半开区间的值对象 |
| 整轨与区间导出结果 | `ExportResult`、`ClipExportResult` | 复用现有产物模型，不管理导出任务生命周期 |
| 原始帧读取 | `Iterator[Frame]` | 复用共享帧，保留原始采集时间精度 |
| init 与段文件定位 | `Path` | 技术资源定位结果，无需另建文件实体 |
| 播放清单渲染 | 上游 `uri_encoder` → `str` | `VodEntry` 仅在领域内部装配 |

这是模型覆盖清单，不等于公开方法清单。内部计算类型无需因此全部公开；也不要求为每个动作增加 Request、Result 包装类。

## 模型结构

轨道元信息包含完整的已发布段列表及同源汇总信息。调用方从 `TrackMeta.segments` 获取待播放段，不再为同一份数据分别查询摘要和段列表。

```python
from dataclasses import dataclass
from typing import Literal


Track = Literal["raw", "processed"]


@dataclass(frozen=True)
class SegmentMeta:
    start_ms: int       # 段起始墙钟，epoch 毫秒；也是轨内段定位键
    duration_ms: int    # 段媒体时长，毫秒


@dataclass(frozen=True)
class TrackMeta:
    track: Track
    segments: tuple[SegmentMeta, ...]  # 已发布段，保持播放顺序
    wall_start_ms: int | None
    wall_end_ms: int | None
    media_duration_ms: int
    gap_total_ms: int
```

`TrackMeta` 不重复携带 `task_id / step_id / run_id`。这些值由调用上下文提供；任务级或跨 run 的聚合响应由上层业务装配，并在其外层保留归属。

`SegmentMeta` 不嵌套 `SegmentRef`，也不重复轨道字段。完整段身份通过外部的 `run`、所属 `TrackMeta.track` 和自身 `start_ms` 组合得到。

## 层级身份

| 资源 | 完整身份 | 本模型携带的局部键 |
| --- | --- | --- |
| 运行 | `task_id + step_id + run_id` | 由外部传入 `RunIdentity` |
| 轨道 | `RunIdentity + track` | `TrackMeta.track` |
| 视频段 | `RunIdentity + track + start_ms` | `SegmentMeta.start_ms` |

这些是父子资源的归属关系，不使用继承表达。当前不新增 `TrackIdentity` 或 `SegmentIdentity` 类型；只有完整身份需要在多个模块间独立流转时，再评估是否用组合值对象封装。

局部键不能脱离父级上下文作为全局标识。`start_ms` 在同一 `(run, track)` 内必须唯一；它同时是时间属性和定位键，这是当前存储方案的约定。若未来需要同一轨同一起点的多个媒体版本，再讨论独立段 ID 或版本键。

## 字段语义

| 字段 | 语义与约束 |
| --- | --- |
| `SegmentMeta.start_ms` | 段首帧采集墙钟的 epoch 毫秒，与现有段定位键保持一致；不是媒体轴位置 |
| `SegmentMeta.duration_ms` | 来源于已发布清单中的该段时长；沿用现有逐段 `round(duration_s * 1000)` 的换算口径，不能用相邻段起点差替代 |
| `TrackMeta.track` | 当前为 `raw` 或 `processed`；两轨独立切段和累计媒体时长 |
| `TrackMeta.segments` | 同一次读取获得的已发布段，保持清单播放顺序；不能通过扫描文件目录补入未登记文件 |
| `TrackMeta.wall_start_ms` | 本轨已发布段的最早墙钟起点；空轨为 `None` |
| `TrackMeta.wall_end_ms` | 本轨所有段的 `start_ms + duration_ms` 的最大值；空轨为 `None` |
| `TrackMeta.media_duration_ms` | 本轨所有段 `duration_ms` 的累计值；空轨为 `0` |
| `TrackMeta.gap_total_ms` | 按领域统一断流判据累计的相邻段墙钟缺口；空轨为 `0` |

`segment_count` 由 `len(segments)` 得到，不另存字段。墙钟跨度可以由 `wall_end_ms - wall_start_ms` 得到，但不能用它减媒体时长来替代缺口判定。

墙钟段尾是清单时长对应的覆盖边界，不是末帧的精确采集时间。这里的毫秒段模型也不替代 raw 轨 `.idx` 中用于精确帧反查的原始时间戳。

## 快照与一致性

1. 段列表、墙钟范围、媒体时长与累计缺口必须来自同一次清单读取，汇总计算不能再次读盘取得另一批段。
2. `TrackMeta` 和嵌套段均不可变，`segments` 使用元组；构造方负责保证汇总值与段列表一致。
3. 录制期间查询返回当时已发布内容的快照，不代表录制结束，也不保证后续没有新增段。
4. 保留清单播放顺序，不为了展示而按墙钟重新排序，以免与实际媒体时间轴不一致；异常清单的处理策略在方法契约中讨论。
5. 清单已登记不等于文件永久可用。后续回收或文件损坏仍可能使播放失败；该模型不承诺资源锁定或播放期间保留。
6. `query_track` 对尚无清单或清单内没有已发布段的情况返回空轨，不区分尚未产出、已回收等历史原因，也不定义“过期”状态或要求上层提供过期依据。清单损坏及权限、设备等读取失败必须报错，不能伪装为空轨。清单仍登记某段而文件缺失时，媒体交付和导出按素材缺失处理。

## 路径与媒体访问

本模型以段局部身份和时长描述媒体，不携带本地路径、HTTP URL 或 token。媒体交付时，根据外部传入的 run、轨道和段起点定位文件；播放清单装配层根据完整段身份签发访问 URL。

当前项目已有 `/media/segment/{token}` 和 `/media/init/{token}` 访问链路。token 使用 HMAC 签名校验及有效期约束，不是内容加密。浏览器使用媒体 URL，媒体路由校验后再定位并返回文件。

不在模型中放路径，是为了让查询结果保持领域身份表达，而不是因为技术上不能把文件路径映射为 HTTP 资源。受控调用方通过下文的 `query_segment` 和 `query_init` 定位文件。安全边界来自 token 校验和受控资源定位，不能单靠查询封装保证。

HLS 播放还依赖同轨 init。init 的获取方式在方法契约中定义，不把 init 当作具有墙钟起点和播放时长的普通视频段混入 `segments`。

## 落盘与帧读取模型

复用现有 [Frame](../../app/types/frame.py)，不再定义 `VideoFrame` 或将像素装进 `SegmentMeta`：

```python
# 已有共享类型，展示其数据形状，不在视频领域重复定义。
@dataclass
class Frame:
    timestamp: float  # 采集墙钟，Unix 秒；保留原始精度
    frame: np.ndarray # 帧像素
```

落盘输入由外部 `run`、`track` 和一批有序帧组成。以已发布的 `SegmentMeta` 作为成功结果，调用方已有 run 和 track，无需结果再次携带完整身份。成功意味着段及必要依赖完成发布、清单登记成功，不能把暂存文件写入成功当成发布成功。同一 `(run, track, start_ms)` 重复提交直接拒绝，不覆盖、不在未校验内容一致性时返回幂等成功。

当前实现返回 `SegmentRef`，改为 `SegmentMeta` 是提案建议，尚未实施。帧批次无需专门建 `SegmentInput`；切段策略、重试与同轨写入串行调度仍由调用方负责。

原始帧读取复用 `Iterator[Frame]`，不把整轨帧放入 `TrackMeta`。当前只有 raw 轨保存逐帧时间戳 sidecar，processed 轨不承诺可还原原始采集时间。帧时间戳不能先转换为整数毫秒再还原。

## 时间范围与时间轴模型

区间导出使用媒体轴，建议用一个值对象明确单位和边界：

```python
@dataclass(frozen=True)
class MediaRange:
    start_ms: int  # 相对整条轨媒体原点
    end_ms: int    # 不包含此端点
```

约束为 `0 <= start_ms < end_ms`。是否超出轨道时长、是否跨断流，要结合选定轨道快照校验，不能只靠值对象判断。这里只定义媒体范围，不将墙钟与媒体坐标放进同一个含糊的 `TimeRange`。帧读取当前使用墙钟秒闭区间，不能随模型补全悄悄改为此契约。

`MediaTimeline` 是由 `TrackMeta.segments` 构造的派生计算模型，不是另一份独立查询真源。建议内部继续采用现有 `PlacedSegment` 的组合形式：

```python
@dataclass(frozen=True)
class PlacedSegment:
    segment: SegmentMeta
    media_start_ms: int

    @property
    def media_end_ms(self) -> int:
        return self.media_start_ms + self.segment.duration_ms
```

这里的组合用于内部计算，不改变对外 `SegmentMeta` 的扁平结构。第一个段媒体起点为 0，后续起点按前面各段时长累计；截取子集后仍保留整轨坐标。时间轴负责墙钟与媒体轴换算、区间选段和缺口计算；缺口被压缩在媒体轴上，不能以“首段墙钟 + 媒体位置”替代换算。

时间轴按下文 `build_timeline` 及坐标换算方法暴露，不额外公开逐个缺口或内部定位条目。`gap_total_ms` 与时间轴必须使用同一快照及同一断流判据。

## 视频导出产物模型

沿用当前 [导出结果类型](../../app/storage/hls/types.py)，完整列入领域模型：

```python
from pathlib import Path


@dataclass(frozen=True)
class ExportResult:
    output_path: Path
    size_bytes: int
    n_source_segments: int


@dataclass(frozen=True)
class ClipExportResult(ExportResult):
    start_wall_ms: int
    end_wall_ms: int
    duration_ms: int
```

- `output_path` 是产物本地路径，不是下载 URL；输出位置由调用方提供。
- `size_bytes` 是导出完成后文件的实际字节数。
- `n_source_segments` 是本次导出所用素材快照的段数，区间导出包括只使用部分内容的边界段。
- `start_wall_ms / end_wall_ms` 是所选裁剪边界对应的墙钟，来自同一次素材选择及时间轴换算，不是任务起止时间，也不是逐帧探测得到的首末帧时间。
- `duration_ms` 是选定裁剪区间的媒体时长；不是对成品重新探测得到的精确容器时长。两种口径若都需要，后续应使用不同字段。

此处继承表达“区间导出结果也是导出结果”，与前述父子资源身份关系不同，可以保留。导出结果不重复 run 和 track；跨任务汇总由调用方保留归属。

导出模型允许路径，是因为它描述已生成的文件产物；轨道查询模型省略路径，是因为它描述可按身份定位的媒体元信息，两者用途不同。下载 token、下载 URL、TTL、导出任务 ID、排队与进度由应用层组织，不加入此结果。

## init 与播放清单模型

init 由 `(run, track)` 定位，不具有普通视频段的 `start_ms` 和 `duration_ms`。当前不新增只有一个路径字段的 `InitMeta`，技术定位结果沿用 `Path`；是否缺失以及何时校验由方法契约说明。

清单渲染在领域内部保留现有 [VodEntry](../../app/storage/hls/_vod.py) 的装配形状，目标公开面不再导出该类型和接收它的低层 `render_vod`：

```python
class VodEntry(NamedTuple):
    uri: str
    duration_s: float
    wall_ms: int | None = None
```

`uri` 由使用方确定，可为回放签名 URL 或导出素材路径；`duration_s` 来自同一段的清单时长，`wall_ms` 用于回放墙钟对齐。渲染结果为清单文本 `str`，不额外创建 `Playback` 实体。HLS 渲染应保留原始 EXTINF 精度，不能假定将查询模型的整数毫秒除以 1000 就能无损恢复原值；内部清单数据可以保留原始秒值，查询模型与渲染输入从同次读取分别派生。

`VodEntry` 是技术装配类型，不能替代 `SegmentMeta`，也不能将 token 或 URI 反向存入轨道快照。

上游提供单个 URI 编码函数 `uri_encoder`，视频领域负责读取一次清单、遍历已发布段、构造 `VodEntry` 并渲染全文。上游不再搬运时长或组装条目。段与 init 复用同一个函数：

```python
UriEncoder = Callable[[RunIdentity, Track, int | None], str]

init_uri = uri_encoder(run, track, None)
segment_uri = uri_encoder(run, track, segment.start_ms)
```

第三个参数是 `start_ms`：`None` 表示 init，整数表示视频段；必须使用 `is None` 区分，`0` 仍是合法段起点。领域传入本次确定的身份；上游闭包捕获域名、签名器与有效期配置，按资源类型选择 token 的 kind 和媒体路由，签发 token 后返回完整 URI。这里的“编码”是将资源身份转换为 URI，不表示 token 加密。领域不导入 `MediaToken`，不解释 token、不决定 HTTP 路由，也不自行解析 run。回调异常使本次清单构建失败，不输出部分清单或回退到裸文件路径。

init 和所有段 URI 必须使用同一个 run 与 track。构建前校验非空轨及 init 存在；清单生成不是素材保留承诺，后续文件读取仍可能失败。清单文本中的 URI 应做符合 HLS 格式的校验或转义，不能允许换行等字符注入新条目。

导出直接在领域内部使用本地素材路径生成清单，不要求上游提供 URI 函数，也不经过 token 链路。它只选择已有 fMP4 段，通过 FFmpeg 输入偏移裁剪并重编码为最终 MP4，不生成一套裁剪后的中间 fMP4 段。

## 导出目录与临时资源职责

| 事项 | 应用层 | 视频领域 |
| --- | --- | --- |
| 导出任务目录及最终路径 | 创建隔离目录，传入 `output_path` | 校验目标，拒绝覆盖已有成品 |
| 临时工作目录与清单 | 无需了解命名及格式 | 在任务目录内创建每次调用独立的临时子目录，管理其内容 |
| 成功处理 | 保留、下载交付、按 TTL 回收成品 | 返回结果前清理本次临时资源 |
| 失败处理 | 管理任务失败状态及重试 | 清理本次临时资源与本次产生的未完成成品 |
| 异常退出残留 | 负责崩溃后的目录回收兜底 | 正常异常路径执行清理 |

默认只传 `output_path`，不新增 `temp_dir` 参数。临时盘与成品盘分离等具体需求出现后，再评估注入工作根目录。领域不得删除调用方预先存在的文件、任务目录或其他并发调用的产物；清理范围只能覆盖本次创建且仍由本次调用拥有的资源。

建议先将成品写入本次独立工作目录，成功校验后以不覆盖已有目标的方式发布到 `output_path`，再返回结果；并发目标冲突必须失败，不能采用“先检查不存在、随后无条件覆盖”的发布方式。清理异常不得遮蔽原始导出失败；残留需记录并交给上层回收机制兜底。

当前实现将同名 `.m3u8` 写在输出文件旁，成功与失败残留均由调用方管理。上述临时子目录、领域内清理及成品发布规则属于本提案的目标行为，尚未修改代码。任务队列、并发额度、重试、下载鉴权与成品保留策略仍属于应用层。

## 与当前实现的关系

当前 [HLS 类型](../../app/storage/hls/types.py) 使用 `SegmentRef(track, ts_ms)` 和 `Segment(ref, duration_s)`，本提案使用扁平的 `SegmentMeta(start_ms, duration_ms)`，并由 `TrackMeta` 承载轨道上下文和段集合。是否调整内部类型、如何兼容现有调用方，需要在实施时另定迁移方案。

当前 [HLS 入口](../../app/storage/hls/__init__.py) 已公开段枚举及时间轴等能力。目标模型中，外部通过轨道元信息取得段列表，不再把同一列表的独立查询作为必需的公开能力；内部仍可保留读取段列表的函数。现有接口尚未删除或改变。

时间含义与播放顺序以当前 [媒体时间轴实现](../../app/storage/hls/_timeline.py) 为依据。旧 [HlsSpan](../../app/storage/hls/types.py) 可表达多轨并集，本提案的 `TrackMeta` 只汇总自身轨道，不混入其他轨的起止范围。

## 对外方法建议

以下为目标 Python 领域接口，不是 HTTP 端点。示意签名使用前文类型以及 `collections.abc` 的 `Callable / Sequence / Iterator`。

```python
# 1. 发布一个视频段：编码、init、sidecar（raw）、清单登记在域内完成。
def insert_segment(
    run: RunIdentity, track: Track, frames: Sequence[Frame],
) -> SegmentMeta: ...

# 2. 单轨元信息与完整已发布段列表，同次读取生成。
def query_track(run: RunIdentity, track: Track) -> TrackMeta: ...

# 3. 浏览器回放清单：只让上游决定 URI。
def build_playlist(
    run: RunIdentity, track: Track, *,
    uri_encoder: UriEncoder,
) -> str: ...

# 4、5. 媒体路由验签后，按身份取得已校验存在的文件路径。
def query_segment(run: RunIdentity, track: Track, start_ms: int) -> Path: ...
def query_init(run: RunIdentity, track: Track) -> Path: ...

# 6、7. 整轨导出及媒体区间裁剪导出。
def export_track(
    run: RunIdentity, track: Track, *, output_path: Path,
) -> ExportResult: ...

def export_clip(
    run: RunIdentity, track: Track, media_range: MediaRange, *,
    output_path: Path,
) -> ClipExportResult: ...
```

### 核心方法的契约边界

| 方法 | 关键约束 |
| --- | --- |
| `insert_segment` | 非空有序帧；成功结果对应已发布段；同 `(run, track)` 写入由上游串行调度；拒绝重复段身份，不覆盖、不默认幂等成功 |
| `query_track` | 不选择 run；完整段集合与汇总同源；查询不代表录制结束，也不逐个探测所有段文件 |
| `build_playlist` | 内部一次读取形成快照并渲染；段时长保留清单来源精度；raw/processed 分别构建；当前目标是已发布内容的 VOD 快照 |
| `query_segment` | 按受控身份定位，同时确认段属于已发布清单且文件存在；不接收用户文件路径，不替代上游鉴权；与随后打开文件之间仍有回收竞争 |
| `query_init` | 按轨道定位并确认 init 存在，缺失抛领域错误；init 不作为普通段 |
| `export_track` | 一次素材快照；转封装成 MP4；保留当前整轨导出行为，不新增区间裁剪的跨断流拒绝规则 |
| `export_clip` | 媒体半开区间；结束超过轨尾时截断，完全无交集失败；跨领域判据认定的断流失败；重编码成 MP4；返回元数据与选段同源 |

任务下多个 run 或多个 step 的轨道聚合由应用层完成。单 run 的多轨查询先由上层分别调用 `query_track`，不承诺跨轨原子快照；出现明确批量性能需求后再增加批量入口。`build_playlist` 与此前独立调用的 `query_track` 是两个快照，不承诺录制期间结果完全一致；需要绑定同一快照时应另行设计快照复用契约，不能靠再次读盘假装一致。

### 时间轴计算与原始帧读取

已有回放告警定位需要墙钟到媒体轴的换算，建议保留领域计算能力，但不再增加第二个读盘查询入口：

```python
def build_timeline(meta: TrackMeta) -> MediaTimeline: ...

# MediaTimeline 的对外计算面
def wall_ms_at(self, media_ms: int) -> int: ...
def media_ms_at(self, wall_ms: int) -> int: ...
```

时间轴从传入快照纯计算生成，`PlacedSegment`、选段及断流工具保持内部。建议沿用现有非空轨换算策略：越界吸附边界，墙钟落入缺口吸附下一段媒体起点；空轨换算明确失败，不伪造 0 时间。上述换算服务回放定位，不替代导出的范围和断流校验。

原始帧读取为已有离线分析能力，建议保留一个按墙钟区间流式读取的入口，当前无生产调用方，不列为回放与导出的前置依赖：

```python
def iter_frames(
    run: RunIdentity, *, width: int, height: int,
    start_ts: float | None = None, end_ts: float | None = None,
) -> Iterator[Frame]: ...
```

固定 raw 轨，沿用墙钟秒闭区间与原始 float 时间戳语义。单段解码 `read_segment` 作为内部实现即可；若后续出现按段读取的独立调用方，再评估公开。缺失 sidecar 默认报错，禁止静默跳过造成分析结果缺帧；当前实现的跳过行为需在实施时调整。本次不增加容错跳过模式。

### 接口收敛与实施分工

- `list_segments`、`list_segments_in_range`：由 `TrackMeta.segments` 与内部选段计算覆盖，不再作为公开查询入口。
- `VodEntry`、`render_vod`：清单构建和导出内部复用，上游只提供 `uri_encoder`。
- `PlacedSegment`、`gaps / first_gap / total_gap_ms`：计算细节，避免上游组装选段及重复断流判断。
- `playlist_path`、`sidecar_path`、文件命名与解析函数：内部存储布局。
- `query_has_segments`、`query_span`：目标公开面由轨道元信息表达；性能需求另行验证，不为同一事实维持并行真源。
- 时间戳转段键：业务层保留统一转换入口，供落盘前计算段键；不作为视频领域公开方法。转换规则必须与实际落盘键一致，沿用 epoch 秒向下取整为毫秒的现有约定。共享转换实现的具体放置由实施者决定，不能在两层维护不同舍入规则。

以上是收敛目标。现有调用方与测试的迁移方案、兼容方式及 HTTP 映射由实施者自行决策，不再作为提案待决项；实施者需完成相关验证，并同步涉及的 API 契约与行为变更记录。异常类型的具体命名由实施者决定，但必须遵守空轨、清单损坏、I/O 失败、重复段及素材缺失等已确定的行为区分；不新增过期状态。导出失败类别沿用当前区间非法、无素材、跨断流、缺 init、缺段和执行失败的区分。

录制生命周期与导出作业由上层编排管理，本提案不新增其状态实体。编码参数属于写入配置；是否需要独立配置类型随方法参数讨论。媒体不可用等失败语义必须在方法契约中明确，不能通过本提案尚未定义错误类型而省略错误处理。
