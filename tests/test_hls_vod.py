"""纯 m3u8 构造：同一段模型、独立编码器与两种 PDT 模式。"""
import pytest

from app.storage.hls import SegmentMeta
from app.storage.hls._m3u8 import PlaylistRenderer


def build(segments, *, init_uri="/data/raw_init.mp4", segment_uri=None, pdt=False):
    renderer = PlaylistRenderer(
        init_uri=init_uri,
        uri_encoder=segment_uri or (lambda start: f"/data/raw_segment_{start}.mp4"),
    )
    return renderer.render(segments, include_program_date_time=pdt)


def test_absolute_path_form():
    assert build([SegmentMeta(0, 1000), SegmentMeta(1, 2000)]) == "\n".join([
        "#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:0",
        '#EXT-X-MAP:URI="/data/raw_init.mp4"',
        "#EXTINF:1.000,", "/data/raw_segment_0.mp4",
        "#EXTINF:2.000,", "/data/raw_segment_1.mp4",
        "#EXT-X-ENDLIST", "",
    ])


def test_pdt_is_explicit_for_all_selected_segments():
    segments = [SegmentMeta(1_792_821_791_800, 1234)]
    text = build(segments, pdt=True)
    assert "#EXT-X-PROGRAM-DATE-TIME:2026-10-24T06:03:11.800Z\n#EXTINF:1.234," in text
    assert "#EXT-X-PROGRAM-DATE-TIME" not in build(segments)


def test_renderer_can_render_independent_segment_sets():
    calls = []

    def segment(start):
        calls.append(start)
        return f"segment_{start}"

    renderer = PlaylistRenderer(init_uri="init", uri_encoder=segment)
    first = renderer.render([SegmentMeta(0, 1000)], include_program_date_time=True)
    second = renderer.render([SegmentMeta(2000, 3000)], include_program_date_time=False)
    assert calls == [0, 2000]
    assert "segment_0\n" in first
    assert "segment_0\n" not in second
    assert "segment_2000\n" in second
    assert "#EXT-X-TARGETDURATION:3" in second
    assert "#EXT-X-PROGRAM-DATE-TIME" not in second


def test_empty_segments_raise():
    with pytest.raises(ValueError):
        build([])


@pytest.mark.parametrize("duration, expected", [(10000, 10), (10400, 11), (10001, 11), (200, 1)])
def test_target_duration_uses_integer_ceil(duration, expected):
    assert f"#EXT-X-TARGETDURATION:{expected}" in build([SegmentMeta(0, duration)])


@pytest.mark.parametrize("bad", ["", "a\nb", "a\rb", "a\x00b", 'a"b'])
@pytest.mark.parametrize("kind", ["init", "segment"])
def test_bad_uri_rejected(bad, kind):
    kwargs = {"init_uri": bad} if kind == "init" else {"segment_uri": lambda *a: bad}
    with pytest.raises(ValueError):
        build([SegmentMeta(0, 1000)], **kwargs)
