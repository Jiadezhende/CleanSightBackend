# hls 域对外面：名字留给装配，解析收回包内

> **变更状态**：生效中（2026-12-08）
> **知识库**：已沉淀 → [DESIGN_STORAGE_LAYER](../kb/DESIGN_STORAGE_LAYER.md)、[ARCHITECTURE_PACKAGE_LAYERS](../kb/ARCHITECTURE_PACKAGE_LAYERS.md)（2026-12-12）

## 概述

hls facade 收窄命名与解析面：删除 `parse_init_name` 与 `_INIT_RE`，`parse_segment_name` 退出对外面、留包内；`init_name` / `segment_name` 保留并明确"只给 VOD 装配用"。并清理旧 token 措辞。对外成员 24 → 22。

## 变更背景

上一批 [20261208_MEDIA_TOKEN_IDENTITY.md](20261208_MEDIA_TOKEN_IDENTITY.md) 把媒体 token 的载荷换成领域身份后，`parse_init_name` 与 `parse_segment_name` 在媒体路由上都不再有调用方：

- 域外真正需要的只是**名字**——VOD 清单的 `EXT-X-MAP` 与段行都是裸文件名（[VodEntry.uri](../../app/services/utils/vod_playlist.py#L38-L49) 的契约就是"由调用方给，可能是裸文件名"）。
- **解析**只服务域内：`_read.list_segments` 用它把自己写进清单的段名读回 `SegmentRef`。
- facade 文档的对外成员清单与实际 `__all__` 不一致：文档列 `parse_*`，却没列 `init_name` / `segment_name` / `ts_to_ms`——对外面比契约宽。

触发来源：提案 [20261208_MEDIA_TOKEN_IDENTITY_PROPOSAL.md](20261208_MEDIA_TOKEN_IDENTITY_PROPOSAL.md) §4（批次 2）；`_layout.py` 里对应位置的临时 TODO 注释已随实现删除。

## 方案详情

### 全景

```text
域外要"名字"  → hls.segment_name / hls.init_name   → 拼 VOD 清单（render_vod）
域外要"路径"  → hls.segment_path / hls.init_path   → 定位产物
域内要"解析"  → _layout.parse_segment_name         → _read.list_segments 读回清单条目
```

| 改动点 | 落在哪 | 详见 |
|---|---|---|
| 删解析器、收窄命名 docstring | `app/storage/hls/_layout.py` | §1 |
| facade 的 import / `__all__` / 对外成员文档 | `app/storage/hls/__init__.py` | §2 |
| 测试改指包内函数 | `tests/test_storage_hls.py` | §3 |

### 决策

**名字留、解析收。** 名字是域外装配的输出格式（VOD 清单条目与 `EXT-X-MAP` 就是裸文件名），必须由域提供同一个真源；解析方向没有域外需求，留着就是"能拿名字换回身份"的第二条入口。`init_name` 的逆运算更是只服务已被删除的媒体 token 回解。

### 1. `app/storage/hls/_layout.py`

#### 旧

```python
_SEGMENT_RE = re.compile(r"^(?P<track>raw|processed)_segment_(?P<ts_ms>\d+)\.mp4$")
_INIT_RE = re.compile(r"^(?P<track>raw|processed)_init\.mp4$")

def parse_init_name(name: str) -> Optional[str]:
    """init 文件名 → track；不是合法 init 名返回 `None`（`init_name` 的逆运算）。"""
    m = _INIT_RE.match(name)
    ...
```

#### 新

```python
_SEGMENT_RE = re.compile(r"^(?P<track>raw|processed)_segment_(?P<ts_ms>\d+)\.mp4$")
# parse_init_name / _INIT_RE 已删除：外部没有"拿名字换身份"的需求
```

同时收窄三处 docstring：`segment_name` / `init_name` 写明域外用途是 VOD 装配、定位走路径；`parse_segment_name` 标明"只服务域内读回清单条目，不出包"；`require_track` 标明"包内公开、不出包"（facade 的 `__all__` 不含它）。

> `init_name` 本身保留：lab 的导出与裁剪要把它写进 `EXT-X-MAP`（[step_exporter.py:140](../../app/services/lab/step_exporter.py#L140)、[clip_builder.py:262](../../app/services/lab/clip_builder.py#L262)），域内写自己的清单头也用它。

### 2. `app/storage/hls/__init__.py`

- 对外成员①由 `… / playlist_path / parse_*` 改为两组：**定位（给路径）** `segment_path / init_path / sidecar_path / playlist_path`，**命名与时间码** `segment_name / init_name / ts_to_ms`。
- 增加一段"名字只给装配，路径归定位"，说明 `parse_*` 为何不出域（`parse_segment_name` 留包内、`parse_init_name` 已删）。
- 从 `_layout` 的 import 与 `__all__` 去掉 `parse_init_name`、`parse_segment_name`（对外成员 24 → 22）。

#### 旧

```python
from ._layout import (…, init_name, init_path, parse_init_name,
                      parse_segment_name, playlist_path, …)
```

#### 新

```python
from ._layout import (…, init_name, init_path, playlist_path, …)
```

### 3. `tests/test_storage_hls.py`

- 段名 codec 的三处调用改指 `_layout.parse_segment_name`（[:118](../../tests/test_storage_hls.py#L118)、[:125](../../tests/test_storage_hls.py#L125)、[:167](../../tests/test_storage_hls.py#L167)）——解析已是包内能力，测试随之走包内路径。
- 删除 `TestInitNameCodec`（13 例：往返 + 10 个非法名 + 路径重建）。解析器已不存在，这些断言没有对象。
- 新增 `TestInitNameBoundToPath`（6 例）：`init_path(RUN, track).name == init_name(track)` 固定"名字 ↔ 路径"同键，以及非法 track 抛 `ValueError`。

### 4. 批次 3（清理）：旧 token 措辞

换版后旧载荷的 token 已不可能通过校验，`run_id` 缺省只剩"签发侧主动不锁定"一种来源。两处过时措辞同步改掉，不改变行为：

- [runs.py](../../app/routers/utils/runs.py#L59-L67) 的 `resolve_media_run` docstring：不再写"缺 `run_id` 的旧 token"。
- [media.py](../../app/routers/media.py#L18-L19) 模块说明：改为"token 不带它时按最新可见 run 解析"。

`sign` 允许不传 `run_id` 的能力保留（`test_token_without_run_id_resolves_the_latest_visible_run` 钉住）。

### 5. 保留项（不改动）

- `_read.list_segments` 继续用 `_layout.parse_segment_name` 解清单条目。
- 定位函数（`segment_path` / `init_path` / `sidecar_path` / `playlist_path`）与 `ts_to_ms` 的对外面不变。
- hls 域对 `MediaToken`、HTTP URL 仍零认知；`_SEGMENT_RE` 仍是域内解析的校验器。

## 变更效果

| 维度 | 变更前 | 变更后 |
|---|---|---|
| `hls.__all__` 成员数 | 24 | 22 |
| 域外能否用名字换身份 | 能（`parse_init_name` / `parse_segment_name`） | 不能（前者删除、后者留包内） |
| 命名函数定位 | `__all__` 有、文档没列 | 文档与 `__all__` 一致，写明"只给装配" |
| init 名解析器 | 存在但零调用方 | 删除 |

**自测结果**

| 项 | 结果 |
|---|---|
| `python -m pytest tests/test_storage_hls.py tests/test_media_token.py tests/test_traceback_router.py -q` | 235 passed |
| `python -m pytest tests/ -q` | 1319 passed，0 failed |
| 用例数变化 | 上批全量 1326 项；本批删 13 个 init codec 用例、新增 6 个绑定用例，净 −7 |
| 批次 3 | 只改 docstring，用例数不变 |
| 上批记录的 `test_frame_ring` 失败 | 本次未复现（当前执行环境允许命名管道），全量已无 failed |

## 遗留风险 / 后续任务

| 风险 / 待办 | 影响 | 处理计划 |
|---|---|---|
| 外部仍有 `hls.parse_init_name` / `hls.parse_segment_name` 的 import | 当场 `ImportError` / `AttributeError`，而不是静默拿到旧行为 | 有意如此（与 2cef1dd 收口 `services.traceback.__all__` 同一判据）；全仓已无该引用 |
| `docs/update/` 历史记录提到 `parse_init_name` | 属历史事实 | 不回改；本文记录现状 |
| 回滚 | 恢复两处 import、`parse_init_name` 与 `_INIT_RE` 即可 | 无数据、无盘上产物影响 |

## 参考

- 上一批（token 载荷换身份）：[20261208_MEDIA_TOKEN_IDENTITY.md](20261208_MEDIA_TOKEN_IDENTITY.md)
- 提案（批次 2 范围）：[20261208_MEDIA_TOKEN_IDENTITY_PROPOSAL.md](20261208_MEDIA_TOKEN_IDENTITY_PROPOSAL.md)
- 存储层规范：[DESIGN_STORAGE_LAYER.md](../kb/DESIGN_STORAGE_LAYER.md#L26-L36)、[§9.1 新增成员判据](../kb/DESIGN_STORAGE_LAYER.md#L97-L106)
- 代码：[_layout.py](../../app/storage/hls/_layout.py)、[__init__.py](../../app/storage/hls/__init__.py)、[_read.py](../../app/storage/hls/_read.py#L44-L54)
