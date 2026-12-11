"""
追溯路由（/traceback/*, /media/*）端到端测试

覆盖：
- /traceback/task/{id}/playlist.m3u8：必填 step_id，动态 VOD 生成
- /traceback/task/{id}/timeline：必填 step_id，仅返回该 step 的事件
- /media/segment/{token}：合法 token 下载，伪造 token 拒绝
- token 只装身份：非法 track → 400；载荷形状错（缺 track / 段缺 ts_ms / init 带 ts_ms）→ 403

落盘约定：{root}/{task_id}/{step_id}/{run_id}/hls/（`app.storage.hls` 域）
"""

import ast
import base64
import hashlib
import hmac
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.storage.hls import Track
from app.db import alarms as db_alarms
from app.types.run import RunIdentity
from app.main import app
from app.routers.utils.media_token import MediaToken
from app.storage import hls
from app.storage.hls import _layout
from app.storage.utils import root as _root
from app.types.exceptions import DatabaseError
from factories import make_run, seed_hls_segments


_SECRET = "test-stable-secret-2026"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _seed_task(task_id: int, step_id: int, ts_ms_list, write_init=True):
    """造一个 step 的双轨同构段 + 清单 + init（最新 run 的 `hls/`），返回域目录。

    run 的开始时刻取首段 ts：timeline 只收 run 存续期内的告警，run 得开在造数的墙钟之前。
    """
    make_run(task_id, step_id, run_id=min(ts_ms_list))
    for track in hls.TRACKS:
        d = seed_hls_segments(task_id, step_id, ts_ms_list, track=track, with_init=write_init)
    return d


def _raw_token(payload: dict) -> str:
    """按给定 payload 直接签名 —— 绕过 `sign` 的形状校验，用于伪造载荷。"""
    payload_bytes = json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False, sort_keys=True
    ).encode("utf-8")
    sig = hmac.new(_SECRET.encode("utf-8"), payload_bytes, hashlib.sha256).digest()

    def _b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    return f"{_b64(payload_bytes)}.{_b64(sig)}"


def _forge_token(
    task_id: int,
    step_id: int,
    kind: str,
    track: str,
    ts_ms: Optional[int] = None,
    ttl: int = 300,
):
    """绕过 `MediaToken.sign` 的形状校验直接签一个 token。

    签发侧已拦非法 track、段缺 ts_ms、init 带 ts_ms，所以这种 token 只可能来自伪造；
    路由必须自己也拦得住（纵深防御：签发与消费是两处独立的把关点）。
    """
    payload = {"t": task_id, "s": step_id, "k": kind, "track": track,
               "e": int(time.time()) + ttl}
    if ts_ms is not None:
        payload["ts_ms"] = ts_ms
    return _raw_token(payload)


@pytest.fixture
def media_root(tmp_storage):
    """存储根指到隔离临时目录（`tmp_storage` 改的是 settings.storage_dir 单一真源）。"""
    return tmp_storage


@pytest.fixture(autouse=True)
def _reset_media_token(monkeypatch):
    """每个测试都用确定的 secret，避免随机化干扰"""
    monkeypatch.setattr("app.settings.settings.media_token_secret", _SECRET)
    MediaToken.reset_default()
    yield
    MediaToken.reset_default()


@pytest_asyncio.fixture
async def client():
    transport = ASGITransport(app=app, client=("127.0.0.1", 9999))
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------------------
# /traceback/task/{id}/playlist.m3u8
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_playlist_vod_generation(client, media_root):
    _seed_task(task_id=1, step_id=1,
               ts_ms_list=[1_000, 11_000, 21_000])

    resp = await client.get("/traceback/task/1/playlist.m3u8?step_id=1&track=processed")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/vnd.apple.mpegurl")

    body = resp.text
    assert body.startswith("#EXTM3U")
    assert "#EXT-X-VERSION:7" in body
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in body
    assert "#EXT-X-ENDLIST" in body

    # fMP4 必备：EXT-X-MAP 指向 /media/init/{token}
    assert "#EXT-X-MAP:URI=" in body
    assert "/media/init/" in body

    # 应包含 3 条 #EXTINF 和 3 条 segment token URL
    assert body.count("#EXTINF:") == 3
    assert body.count("/media/segment/") == 3

    # 每段前带墙钟起点（文件名里的 ts_ms），前端用它对齐两轨
    pdt = [line for line in body.splitlines() if line.startswith("#EXT-X-PROGRAM-DATE-TIME:")]
    assert pdt == [
        "#EXT-X-PROGRAM-DATE-TIME:1970-01-01T00:00:01.000Z",
        "#EXT-X-PROGRAM-DATE-TIME:1970-01-01T00:00:11.000Z",
        "#EXT-X-PROGRAM-DATE-TIME:1970-01-01T00:00:21.000Z",
    ]


@pytest.mark.asyncio
async def test_playlist_503_when_init_missing(client, media_root):
    """缺 `{track.value}_init.mp4` 时 playlist 端点应 503——fMP4 无 init 段无法解码，
    （首段仍在编码）。"""
    _seed_task(task_id=42, step_id=1,
               ts_ms_list=[1_000], write_init=False)

    resp = await client.get("/traceback/task/42/playlist.m3u8?step_id=1&track=raw")
    assert resp.status_code == 503
    detail = resp.json().get("detail", {})
    assert isinstance(detail, dict)
    assert "init" in detail.get("error", "").lower()
    # 文案指认缺 init 的轨与原因，但不点名具体文件：文件名是落盘实现细节，
    # 对调用方没有可操作价值（见 `_build_vod_playlist` 的注释）。
    assert "raw track's init segment is missing" in detail.get("detail", "")
    assert "task 42 step 1" in detail.get("detail", "")
    assert "raw_init.mp4" not in detail.get("detail", "")


@pytest.mark.asyncio
async def test_playlist_step_id_required(client, media_root):
    """缺失 step_id query 参数应返回 422。"""
    resp = await client.get("/traceback/task/1/playlist.m3u8")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_playlist_404_keeps_the_structured_body(client, media_root):
    """404 的 body 必须是结构化的（带 resource_type / resource_id），不是只有 detail。

    同时与 503 用例一起钉住两档检查的**先后**：段检查在 init 检查之前，
    不存在的资源不能先撞上"缺 init"而得到 503（"请重试"语义）。
    """
    resp = await client.get("/traceback/task/999/playlist.m3u8?step_id=1")
    assert resp.status_code == 404
    body = resp.json()
    assert body["resource_type"] == "Segments"
    assert "task=999" in body["resource_id"]


@pytest.mark.asyncio
async def test_playlist_500_when_playlist_is_corrupt(client, media_root):
    """损坏清单不能伪装成空轨 / 404；返回 500，且不把本地路径回显给客户端。"""
    run = make_run(task_id=44, step_id=1, run_id=1_700_000_000_000)
    playlist = _layout.segment_index_path(run, Track.RAW)
    playlist.parent.mkdir(parents=True, exist_ok=True)
    playlist.write_text("#EXTM3U\n#EXTINF:nan-ish,\n", encoding="utf-8")

    resp = await client.get(
        f"/traceback/task/44/playlist.m3u8?step_id=1&track=raw&run_id={run.run_id}"
    )

    assert resp.status_code == 500
    detail = resp.json()["detail"]
    assert detail == {"error": "HLS playlist is corrupt"}


@pytest.mark.asyncio
async def test_playlist_step_isolation(client, media_root):
    """请求 step=2 时不能返回 step=1 的段。"""
    _seed_task(task_id=5, step_id=1, ts_ms_list=[1_000])
    _seed_task(task_id=5, step_id=2, ts_ms_list=[100_000, 110_000])

    resp = await client.get("/traceback/task/5/playlist.m3u8?step_id=2&track=processed")
    assert resp.status_code == 200
    assert resp.text.count("#EXTINF:") == 2  # 仅 step 2 的两段


@pytest.mark.asyncio
async def test_playlist_raw_track(client, media_root):
    _seed_task(task_id=2, step_id=1, ts_ms_list=[1_000, 11_000])
    resp = await client.get("/traceback/task/2/playlist.m3u8?step_id=1&track=raw")
    assert resp.status_code == 200
    assert resp.text.count("#EXTINF:") == 2


@pytest.mark.asyncio
async def test_playlist_invalid_track(client, media_root):
    resp = await client.get("/traceback/task/1/playlist.m3u8?step_id=1&track=bogus")
    # FastAPI regex 校验 → 422
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# /traceback/task/{id}/timeline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeline_returns_alarm_events(client, media_root, monkeypatch):
    _seed_task(task_id=3, step_id=1,
               ts_ms_list=[1_000, 11_000, 21_000])

    base_ms = 1_700_000_000_000
    rows = [
        SimpleNamespace(
            alarm_id=1, alarm_type="bubble", severity="high",
            message="b", step_id=1, step_name="s1", detected_at=base_ms + 12_000,
        ),
        SimpleNamespace(
            alarm_id=2, alarm_type="bend", severity="med",
            message="bend", step_id=1, step_name="s1", detected_at=base_ms + 2_000,
        ),
    ]
    calls = _install_alarms(monkeypatch, rows)

    resp = await client.get("/traceback/task/3/timeline?step_id=1")
    assert resp.status_code == 200, resp.text
    assert calls == [(3, 1)]
    body = resp.json()
    assert body["task_id"] == 3
    assert body["step_id"] == 1
    assert body["start_ms"] == 1_000  # 1s（首段起点 ts_ms=1_000）
    # end_ms = 末段起点 + EXTINF。_seed_task 给每段 EXTINF=10s，末段 ts=21s → end=31s。
    # 不能用「最大 ts_ms」当 end，否则漏算最后一段自身长度，跟 hls.js 实播总时长对不上。
    assert body["end_ms"] == 31_000   # 21s + 10s EXTINF
    assert body["duration_ms"] == 30_000

    assert len(body["events"]) == 2
    # 应按 ts_ms 升序
    assert body["events"][0]["ts_ms"] == base_ms + 2_000
    assert body["events"][0]["alarm_id"] == 2
    assert body["events"][1]["ts_ms"] == base_ms + 12_000


_TS0_MS = 1_700_000_000_000            # 段起点，真实 epoch 毫秒


def _install_alarms(monkeypatch, rows):
    """替换 `db_alarms.query_step_alarms`；记下每次调用的 (task_id, step_id)。"""
    calls = []

    def _fake(task_id, step_id):
        calls.append((task_id, step_id))
        return list(rows)

    monkeypatch.setattr(db_alarms, "query_step_alarms", _fake)
    return calls


def _alarm(alarm_id, detected_at):
    return SimpleNamespace(
        alarm_id=alarm_id, alarm_type="bubble", severity="high",
        message="b", step_id=1, step_name="s1", detected_at=detected_at,
    )


@pytest.mark.asyncio
async def test_timeline_degrades_to_no_events_when_db_is_down(client, media_root, monkeypatch):
    """DB 不可用 → 200、段时长照给、events 为空（不 503）。"""
    _seed_task(task_id=3, step_id=1, ts_ms_list=[_TS0_MS])

    def _boom(task_id, step_id):
        raise DatabaseError("Failed to fetch alarms for task 3", retryable=True)

    monkeypatch.setattr(db_alarms, "query_step_alarms", _boom)
    resp = await client.get("/traceback/task/3/timeline?step_id=1")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["events"] == []
    assert body["duration_ms"] == 10_000


@pytest.mark.asyncio
async def test_timeline_skips_null_detected_at_and_rejects_non_positive(
    client, media_root, monkeypatch
):
    """detected_at 为 NULL 的告警跳过；<=0 的非法值走 ValidationError → 400。"""
    _seed_task(task_id=3, step_id=1, ts_ms_list=[_TS0_MS])
    _install_alarms(monkeypatch, [_alarm(1, None), _alarm(2, _TS0_MS + 1_000)])
    assert _alarm_ids(await client.get("/traceback/task/3/timeline?step_id=1")) == [2]

    _install_alarms(monkeypatch, [_alarm(1, -5)])
    resp = await client.get("/traceback/task/3/timeline?step_id=1")
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_timeline_gives_media_coordinates_for_the_progress_bar(
    client, media_root, monkeypatch
):
    """进度条要的是媒体坐标：全长 = Σ EXTINF，告警落点 = 它在媒体轴上的位置。

    墙钟那几个字段照旧给（审计/显示用），但**不能拿去配 `<video>.currentTime`** ——
    两者不同尺，混用就是断流后指针走不满、标记与画面错位。
    """
    # 三段各 10s，首尾相接、无空洞。ts 用真实 epoch —— `db_alarms.detected_at_ms` 把 <10^11 的
    # detected_at 当秒级处理，小数值会被乘 1000，对不上段的墙钟。
    _seed_task(task_id=3, step_id=1,
               ts_ms_list=[_TS0_MS, _TS0_MS + 10_000, _TS0_MS + 20_000])
    _install_alarms(monkeypatch, [_alarm(1, _TS0_MS + 12_000)])

    body = (await client.get("/traceback/task/3/timeline?step_id=1")).json()

    assert body["track"] == Track.RAW                            # 默认轨
    assert body["media_duration_ms"] == 30_000               # Σ EXTINF
    assert body["duration_ms"] == 30_000                     # 无空洞时两者相等
    assert body["events"][0]["ts_ms"] == _TS0_MS + 12_000    # 墙钟原值不动
    assert body["events"][0]["media_offset_ms"] == 12_000    # 减去首段起点


@pytest.mark.asyncio
async def test_timeline_media_offset_skips_the_gap(client, media_root, monkeypatch):
    """断流之后的告警：墙钟晚了一个空洞，媒体坐标没有。

    这是缺陷 #2 的修复点——旧前端按「(ts_ms − start_ms) / duration_ms」摆标记、按
    currentTime 摆播放头，断流后两者差整整一个空洞。
    """
    # 两段各 10s，起点相隔 30s → 中间 20s 空洞；媒体轴上第二段紧接第一段（10s 处）
    _seed_task(task_id=4, step_id=1, ts_ms_list=[_TS0_MS, _TS0_MS + 30_000])
    _install_alarms(monkeypatch, [_alarm(1, _TS0_MS + 32_000)])   # 第二段内 2s 处

    body = (await client.get("/traceback/task/4/timeline?step_id=1")).json()

    assert body["duration_ms"] == 40_000                     # 墙钟跨度，含空洞
    assert body["media_duration_ms"] == 20_000               # 媒体轴是压紧的
    assert body["events"][0]["media_offset_ms"] == 12_000    # 10s + 段内 2s，不是 32s


@pytest.mark.asyncio
async def test_timeline_track_param_switches_the_media_axis(
    client, media_root, monkeypatch
):
    """两轨各自独立切段 → 媒体轴不同尺，故 `track` 是必要入参（前端切轨要重取）。"""
    _seed_task(task_id=5, step_id=1, ts_ms_list=[_TS0_MS, _TS0_MS + 10_000])
    # _seed_task 双轨同构，这里再给 processed 追一段，把两轨拉开
    seed_hls_segments(5, 1, [_TS0_MS + 20_000], track=Track.PROCESSED)
    _install_alarms(monkeypatch, [])

    raw = (await client.get("/traceback/task/5/timeline?step_id=1&track=raw")).json()
    proc = (await client.get("/traceback/task/5/timeline?step_id=1&track=processed")).json()

    assert raw["media_duration_ms"] == 20_000
    assert proc["media_duration_ms"] == 30_000
    # 墙钟范围恒取 raw，processed 追加的尾段不扩张范围。
    assert raw["duration_ms"] == proc["duration_ms"] == 20_000


@pytest.mark.asyncio
async def test_timeline_gap_total_is_zero_without_a_gap(client, media_root, monkeypatch):
    """零断流的 step 必须报 0 —— 且**两轨都要**，哪怕两轨起止差很多。

    这条钉的是一个真误报：前端曾用「`duration_ms − media_duration_ms`」推断断流总量，
    而前者是 raw 墙钟跨度、后者是所选轨 Σ EXTINF，两者不同尺。推理起步晚于取流时
    processed 首段晚于 raw 首段，于是零断流的 step 也会亮出"缺失 N 秒"。夹具刻意造成这个
    形状：两轨各自内部首尾相接（真的零空洞），但 processed 比 raw 晚起 15s。
    """
    seed_hls_segments(8, 1, [_TS0_MS, _TS0_MS + 10_000], track=Track.RAW)
    seed_hls_segments(
        8, 1, [_TS0_MS + 15_000, _TS0_MS + 25_000], track=Track.PROCESSED
    )
    _install_alarms(monkeypatch, [])

    for track in (Track.RAW, Track.PROCESSED):
        body = (await client.get(f"/traceback/task/8/timeline?step_id=1&track={track.value}")).json()
        assert body["gap_total_ms"] == 0, f"{track.value} 轨零断流却报了空洞"
        assert body["has_gap"] is False
        assert "gaps" not in body
        assert body["media_duration_ms"] == 20_000
        assert body["start_ms"] == _TS0_MS
        assert body["end_ms"] == _TS0_MS + 20_000
        assert body["duration_ms"] == 20_000


@pytest.mark.asyncio
async def test_raw_range_does_not_change_processed_offsets_or_gaps(client, media_root, monkeypatch):
    make_run(9, 1, run_id=_TS0_MS)
    seed_hls_segments(9, 1, [_TS0_MS + 5_000, _TS0_MS + 15_000], track=Track.RAW)
    seed_hls_segments(9, 1, [_TS0_MS, _TS0_MS + 30_000], track=Track.PROCESSED)
    _install_alarms(monkeypatch, [_alarm(1, _TS0_MS + 32_000)])

    raw = (await client.get("/traceback/task/9/timeline?step_id=1&track=raw")).json()
    processed = (await client.get("/traceback/task/9/timeline?step_id=1&track=processed")).json()

    for body in (raw, processed):
        assert (body["start_ms"], body["end_ms"], body["duration_ms"]) == (
            _TS0_MS + 5_000, _TS0_MS + 25_000, 20_000,
        )
        assert body["media_duration_ms"] == 20_000
        assert body["events"][0]["ts_ms"] == _TS0_MS + 32_000
    assert (raw["gap_total_ms"], raw["has_gap"]) == (0, False)
    assert (processed["gap_total_ms"], processed["has_gap"]) == (20_000, True)
    assert raw["events"][0]["media_offset_ms"] == 20_000
    assert processed["events"][0]["media_offset_ms"] == 12_000


@pytest.mark.asyncio
@pytest.mark.parametrize("track,media_duration", [("raw", 0), ("processed", 10_000)])
async def test_processed_only_has_zero_raw_range(
    client, media_root, monkeypatch, track, media_duration
):
    run = make_run(10, 1, run_id=_TS0_MS)
    seed_hls_segments(10, 1, [_TS0_MS], track=Track.PROCESSED)
    _install_alarms(monkeypatch, [_alarm(1, _TS0_MS + 2_000)])

    response = await client.get(f"/traceback/task/10/timeline?step_id=1&track={track}")
    assert response.status_code == 200
    body = response.json()
    assert body["run_id"] == run.run_id
    assert (body["start_ms"], body["end_ms"], body["duration_ms"]) == (0, 0, 0)
    assert body["media_duration_ms"] == media_duration
    assert body["gap_total_ms"] == 0
    assert body["events"][0]["media_offset_ms"] == (2000 if track == "processed" else 0)


@pytest.mark.asyncio
async def test_raw_only_keeps_range_when_processed_is_requested(client, media_root, monkeypatch):
    seed_hls_segments(11, 1, [_TS0_MS], track=Track.RAW)
    _install_alarms(monkeypatch, [])

    body = (await client.get("/traceback/task/11/timeline?step_id=1&track=processed")).json()

    assert (body["start_ms"], body["end_ms"], body["duration_ms"]) == (
        _TS0_MS, _TS0_MS + 10_000, 10_000,
    )
    assert body["media_duration_ms"] == 0
    assert (body["gap_total_ms"], body["has_gap"]) == (0, False)


@pytest.mark.asyncio
async def test_timeline_gap_total_counts_a_real_gap(client, media_root, monkeypatch):
    _seed_task(task_id=7, step_id=1, ts_ms_list=[_TS0_MS, _TS0_MS + 30_000])
    _install_alarms(monkeypatch, [])

    body = (await client.get("/traceback/task/7/timeline?step_id=1&track=raw")).json()

    assert body["gap_total_ms"] == 20_000
    assert body["has_gap"] is True
    assert "gaps" not in body


@pytest.mark.asyncio
async def test_timeline_rejects_unknown_track(client, media_root):
    resp = await client.get("/traceback/task/1/timeline?step_id=1&track=detection")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_timeline_step_id_required(client, media_root):
    resp = await client.get("/traceback/task/999/timeline")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_timeline_empty_for_unknown_task(client, media_root, monkeypatch):
    """目录不存在时返回零时长 + 空事件，不再 404。"""
    _install_alarms(monkeypatch, [])

    resp = await client.get("/traceback/task/999/timeline?step_id=1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["events"] == []
    assert body["duration_ms"] == 0


# ---------------------------------------------------------------------------
# /media/segment/{token}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_media_segment_with_valid_token(client, media_root):
    d = _seed_task(task_id=10, step_id=1, ts_ms_list=[1_000])
    expected = (d / "processed_segment_1000.mp4").read_bytes()

    token = MediaToken.default().sign(
        task_id=10, step_id=1, kind="segment", track=Track.PROCESSED, ts_ms=1_000,
    )
    resp = await client.get(f"/media/segment/{token}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "video/mp4"
    assert resp.content == expected


@pytest.mark.asyncio
async def test_media_segment_invalid_token_rejected(client, media_root):
    resp = await client.get("/media/segment/totally-bogus-token")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_media_segment_kind_mismatch_rejected(client, media_root):
    _seed_task(task_id=10, step_id=1, ts_ms_list=[1_000])
    # 用 init kind 签发，但访问 segment 路由
    token = MediaToken.default().sign(10, 1, "init", track=Track.RAW)
    resp = await client.get(f"/media/segment/{token}")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_media_segment_missing_file_returns_404(client, media_root):
    # 签发指向不存在文件的 token
    token = MediaToken.default().sign(
        999, 1, "segment", track=Track.PROCESSED, ts_ms=1
    )
    resp = await client.get(f"/media/segment/{token}")
    assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "track",
    ["../../etc/passwd", "RAW", "", "processed "],
)
async def test_media_segment_rejects_unknown_track(client, media_root, track):
    """track 不在白名单 → 400，**不是 404**。

    token 里的 track 只是身份值，路径由 `hls.query_segment` 按结构重建；非法值在白名单
    那一步就被判死，连"文件不存在"都到不了。400 而非 404 也更诚实：请求本身非法，
    不是资源缺失。
    """
    token = _forge_token(10, 1, "segment", track, ts_ms=1_000)
    resp = await client.get(f"/media/segment/{token}")
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# /media/init/{token}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_media_init_with_valid_token(client, media_root):
    d = _seed_task(task_id=10, step_id=1, ts_ms_list=[1_000])
    expected = (d / "raw_init.mp4").read_bytes()

    token = MediaToken.default().sign(
        task_id=10, step_id=1, kind="init", track=Track.RAW,
    )
    resp = await client.get(f"/media/init/{token}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "video/mp4"
    assert resp.content == expected


@pytest.mark.asyncio
async def test_media_init_kind_mismatch_rejected(client, media_root):
    """segment kind 的 token 不能从 /media/init 拿数据。"""
    _seed_task(task_id=10, step_id=1, ts_ms_list=[1_000])
    token = MediaToken.default().sign(
        10, 1, "segment", track=Track.RAW, ts_ms=1_000,
    )
    resp = await client.get(f"/media/init/{token}")
    assert resp.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "track",
    ["evil_init.mp4", "init.mp4", "", "RAW"],
)
async def test_media_init_rejects_unknown_track(client, media_root, track):
    """track 不是白名单值 → 400。

    以前这里拦的是"长得像 init 的名字"（`evil_init.mp4` / 裸 `init.mp4`）；现在名字根本
    不进协议，拦的是身份值本身——它指不出任何一条轨。
    """
    hls_dir = _seed_task(task_id=11, step_id=1, ts_ms_list=[1_000])
    (hls_dir / "evil_init.mp4").write_bytes(b"pwned")

    token = _forge_token(11, 1, "init", track)
    resp = await client.get(f"/media/init/{token}")
    assert resp.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path_kind,payload",
    [
        # 段 token 缺 ts_ms
        ("segment", {"k": "segment", "track": Track.RAW.value}),
        # 段 token 的 ts_ms 为负
        ("segment", {"k": "segment", "track": Track.RAW.value, "ts_ms": -5}),
        # init token 多带 ts_ms
        ("init", {"k": "init", "track": Track.RAW.value, "ts_ms": 1_000}),
        # 旧版载荷形态：带 filename、无 track（换版后在途 token）
        ("init", {"k": "init", "f": "raw_init.mp4"}),
    ],
)
async def test_media_malformed_payload_rejected(client, media_root, path_kind, payload):
    """签名有效但载荷形状非法 → 403（token 本身不可信，不是资源缺失）。"""
    _seed_task(task_id=12, step_id=1, ts_ms_list=[1_000])
    body = {"t": 12, "s": 1, "e": int(time.time()) + 300}
    body.update(payload)
    token = _raw_token(body)
    resp = await client.get(f"/media/{path_kind}/{token}")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_media_init_missing_file_returns_404(client, media_root):
    """名字合法但盘上没有 → 404（区别于名字非法的 400）。"""
    _seed_task(
        task_id=11, step_id=1,
        ts_ms_list=[1_000], write_init=False,
    )
    token = MediaToken.default().sign(
        11, 1, "init", track=Track.RAW,
    )
    resp = await client.get(f"/media/init/{token}")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# run 锁定：点名 run_id / timeline 告警按 run 存续期 / 清单 token 锁 run
# ---------------------------------------------------------------------------


_RUN_B_MS = _TS0_MS + 100_000       # B 比 A 晚 100s 分配


def _seed_two_runs(task_id: int, step_id: int = 1):
    """同 step 两个 run：A 开在 `_TS0_MS`、B 开在 `_RUN_B_MS`，各有一段双轨录像。"""
    a = RunIdentity(task_id, step_id, _TS0_MS)
    b = RunIdentity(task_id, step_id, _RUN_B_MS)
    for run in (a, b):   # 先建 run 目录再铺段：seed 落在「当前最新的 run」里
        _root.run_path(run).mkdir(parents=True)
        for track in hls.TRACKS:
            seed_hls_segments(task_id, step_id, [run.run_id], track=track)
    return a, b


def _alarm_ids(resp):
    return [e["alarm_id"] for e in resp.json()["events"]]


@pytest.mark.asyncio
async def test_timeline_events_are_limited_to_the_run_lifespan(client, media_root, monkeypatch):
    """区间 = [本 run 的 run_id 时刻, 下一个 run 的 run_id 时刻)，最新 run 无上界。"""
    a, b = _seed_two_runs(7)
    _install_alarms(monkeypatch, [
        _alarm(1, _TS0_MS - 1_000),               # A 分配之前
        _alarm(2, _TS0_MS + 5_000),               # A 存续期（含停止时的结算告警）
        _alarm(3, _RUN_B_MS + 5_000),             # B 存续期
    ])

    resp_a = await client.get(f"/traceback/task/7/timeline?step_id=1&run_id={a.run_id}")
    assert resp_a.json()["run_id"] == a.run_id
    assert _alarm_ids(resp_a) == [2]

    resp_latest = await client.get("/traceback/task/7/timeline?step_id=1")
    assert resp_latest.json()["run_id"] == b.run_id
    assert _alarm_ids(resp_latest) == [3]


@pytest.mark.asyncio
async def test_timeline_without_any_run_keeps_the_all_zero_shape(client, media_root, monkeypatch):
    """不带 run_id 且该 step 没有可见 run：维持老契约（坐标全 0、告警不按 run 过滤）。"""
    _install_alarms(monkeypatch, [_alarm(1, _TS0_MS)])
    body = (await client.get("/traceback/task/77/timeline?step_id=1")).json()
    assert (body["start_ms"], body["media_duration_ms"], body["run_id"]) == (0, 0, None)
    assert [e["alarm_id"] for e in body["events"]] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/traceback/task/7/timeline?step_id=1&run_id=123",
    "/traceback/task/7/playlist.m3u8?step_id=1&track=raw&run_id=123",
])
async def test_unknown_run_id_is_404(client, media_root, monkeypatch, path):
    _seed_two_runs(7)
    _install_alarms(monkeypatch, [])
    resp = await client.get(path)
    assert resp.status_code == 404
    assert resp.json()["resource_type"] == "Run"


@pytest.mark.asyncio
async def test_playlist_tokens_lock_the_run(client, media_root):
    """清单里的 token 带着签发时解析的 run：换代后照样取旧 run 的段；旧 run 被回收后 404。"""
    a, _ = _seed_two_runs(8)
    body = (await client.get(
        f"/traceback/task/8/playlist.m3u8?step_id=1&track=raw&run_id={a.run_id}"
    )).text
    url = next(line for line in body.splitlines() if "/media/segment/" in line)
    token = url.rsplit("/", 1)[1]

    payload = MediaToken.default().verify(token, kind="segment")
    assert payload.run_id == a.run_id
    assert (payload.track, payload.ts_ms) == (Track.RAW, a.run_id)
    assert (await client.get(f"/media/segment/{token}")).status_code == 200

    shutil.rmtree(_root.run_path(a))
    assert (await client.get(f"/media/segment/{token}")).status_code == 404


@pytest.mark.asyncio
async def test_token_without_run_id_resolves_the_latest_visible_run(client, media_root):
    """token 可以不带 run_id：按最新可见 run 解析，不因缺该字段校验失败。"""
    _, b = _seed_two_runs(9)
    token = MediaToken.default().sign(
        9, 1, "segment", track=Track.RAW, ts_ms=b.run_id,
    )
    assert MediaToken.default().verify(token, kind="segment").run_id is None
    assert (await client.get(f"/media/segment/{token}")).status_code == 200


# ---------------------------------------------------------------------------
# 结构门禁：回放路由不再自行判断 init 是否可用
# ---------------------------------------------------------------------------


class TestTracebackHoldsNoInitChecks:
    """`init` 的存在性归 `hls.build_playlist`；路由只做 HTTP 映射。

    AST 断言补的是“迁移只改了一半、路由又去拼 init 路径 / 用布尔查询问在不在”这类
    看不见的回归。
    """

    ROUTER = Path(__file__).resolve().parents[1] / "app" / "routers" / "traceback.py"
    FORBIDDEN = {"init_path", "query_has_init", "init_name", "query_has_segments"}

    def _hls_attrs(self):
        tree = ast.parse(self.ROUTER.read_text(encoding="utf-8"), filename=str(self.ROUTER))
        return {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "hls"
        }

    def test_no_path_or_boolean_init_checks(self):
        assert not self._hls_attrs() & self.FORBIDDEN

    def test_uses_playlist_builder(self):
        assert "build_playlist" in self._hls_attrs()


@pytest.mark.asyncio
async def test_playlist_http_boundary_passes_enum_to_domain(client, media_root, monkeypatch):
    _seed_task(701, 1, [1_700_000_000_000])
    calls = []
    build = hls.build_playlist
    def capture(run, track, *, init_uri_encoder, segment_uri_encoder):
        assert isinstance(track, Track)
        calls.append(track)
        return build(run, track, init_uri_encoder=init_uri_encoder,
                     segment_uri_encoder=segment_uri_encoder)
    monkeypatch.setattr(hls, "build_playlist", capture)
    response = await client.get("/traceback/task/701/playlist.m3u8?step_id=1&track=raw")
    assert response.status_code == 200
    assert calls == [Track.RAW]
    assert "Track.RAW" not in response.text
