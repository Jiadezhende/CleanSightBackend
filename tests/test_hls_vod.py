"""VOD 清单文本（`app.storage.hls._vod`）：域内唯一格式实现。

包内纯函数，无落盘、无 fixture。三类断言：

1. **全文逐字节**（绝对路径形态）：骨架、EXTINF 格式、ENDLIST 与末尾换行一次钉死；
   段 URI 照渲染不问——"长什么样"是调用方的判断（域内导出给绝对路径，回放给签名 URL）。
2. **硬格式约束**：`init_uri` 必填（漏传该是 TypeError，不是运行时才炸）、
   `TARGETDURATION` 用 ceil（round 会违反 RFC 8216）。
3. **URI 注入防护**：空 URI / CR/LF / 控制字符 / 裸引号拒绝。

`docs/api` 的回放契约（签名 URL 形态）由 `tests/test_traceback_router.py` 覆盖。
"""

import pytest

from app.storage.hls._vod import VodEntry, render_vod


class TestRenderVod:
    def test_absolute_path_form(self):
        """喂域内导出的形态：条目是素材绝对路径，清单落在独立临时目录。"""
        entries = [
            VodEntry("/data/run/hls/raw_segment_0.mp4", 1.0),
            VodEntry("/data/run/hls/raw_segment_1.mp4", 2.0),
        ]
        assert render_vod(entries, init_uri="/data/run/hls/raw_init.mp4") == "".join(
            f"{line}\n"
            for line in [
                "#EXTM3U",
                "#EXT-X-VERSION:7",
                "#EXT-X-PLAYLIST-TYPE:VOD",
                "#EXT-X-TARGETDURATION:2",
                "#EXT-X-MEDIA-SEQUENCE:0",
                '#EXT-X-MAP:URI="/data/run/hls/raw_init.mp4"',
                "#EXTINF:1.000,",
                "/data/run/hls/raw_segment_0.mp4",
                "#EXTINF:2.000,",
                "/data/run/hls/raw_segment_1.mp4",
                "#EXT-X-ENDLIST",
            ]
        )

    def test_wall_ms_writes_program_date_time_before_its_segment(self):
        """浏览器清单逐段带墙钟起点（UTC、毫秒）；没给 wall_ms 的段不写（喂 ffmpeg 的清单）。"""
        entries = [
            VodEntry("a.mp4", 1.0, wall_ms=1_792_821_791_800),
            VodEntry("b.mp4", 1.0),
        ]
        body = render_vod(entries, init_uri="raw_init.mp4").splitlines()
        i = body.index("a.mp4")
        assert body[i - 2:i] == [
            "#EXT-X-PROGRAM-DATE-TIME:2026-10-24T06:03:11.800Z", "#EXTINF:1.000,",
        ]
        assert sum(line.startswith("#EXT-X-PROGRAM-DATE-TIME") for line in body) == 1

    def test_empty_entries_raises(self):
        with pytest.raises(ValueError):
            render_vod([], init_uri="raw_init.mp4")

    def test_init_uri_is_required_keyword(self):
        """漏传该是 TypeError：fMP4 没有 EXT-X-MAP 解不出 codec init，而那是运行时才炸。"""
        with pytest.raises(TypeError):
            render_vod([VodEntry("a.mp4", 1.0)])

    @pytest.mark.parametrize(
        "longest, expected",
        [
            (10.0, 10),     # 整秒不进位
            (10.4, 11),     # ← round 会写出 10 而违反 RFC 8216（EXTINF 必须 ≤ TARGETDURATION）
            (10.001, 11),
            (0.2, 1),       # 下界
        ],
    )
    def test_target_duration_is_ceil_with_floor_one(self, longest, expected):
        entries = [VodEntry("a.mp4", 0.5), VodEntry("b.mp4", longest)]
        assert f"#EXT-X-TARGETDURATION:{expected}" in render_vod(entries, init_uri="raw_init.mp4")


class TestUriInjectionGuard:
    @pytest.mark.parametrize("bad", ["", "a\nb", "a\rb", "a\x00b", 'a"b'])
    def test_rejects_bad_segment_uri(self, bad):
        with pytest.raises(ValueError):
            render_vod([VodEntry(bad, 1.0)], init_uri="raw_init.mp4")

    @pytest.mark.parametrize("bad", ["", "a\nb", 'a"b'])
    def test_rejects_bad_init_uri(self, bad):
        with pytest.raises(ValueError):
            render_vod([VodEntry("a.mp4", 1.0)], init_uri=bad)
