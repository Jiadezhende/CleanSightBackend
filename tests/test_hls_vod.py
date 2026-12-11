"""纯 m3u8 构造：同一段模型、独立编码器与两种 PDT 模式。"""
import pytest

from app.storage.hls import SegmentMeta, Track
from app.storage.hls._m3u8 import render
from app.types.run import RunIdentity

RUN = RunIdentity(1, 2, 3)


def build(segments, *, init_uri="/data/raw_init.mp4", segment_uri=None, pdt=False):
    return render(
        RUN, Track.RAW, segments,
        init_uri_encoder=lambda run, track: init_uri,
        segment_uri_encoder=segment_uri or (lambda run, track, start: f"/data/raw_segment_{start}.mp4"),
        include_program_date_time=pdt,
    )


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


def test_callbacks_get_distinct_resource_shapes_and_preserve_order():
    calls = []
    def init(run, track):
        calls.append((run, track))
        return "init"
    def segment(run, track, start):
        calls.append((run, track, start))
        return str(start)
    render(RUN, Track.PROCESSED, [SegmentMeta(10, 1), SegmentMeta(0, 1)],
           init_uri_encoder=init, segment_uri_encoder=segment, include_program_date_time=False)
    assert calls == [(RUN, Track.PROCESSED), (RUN, Track.PROCESSED, 10), (RUN, Track.PROCESSED, 0)]


@pytest.mark.parametrize("missing", ["init_uri_encoder", "segment_uri_encoder"])
def test_encoders_are_required(missing):
    kwargs = dict(init_uri_encoder=lambda *a: "init", segment_uri_encoder=lambda *a: "segment",
                  include_program_date_time=False)
    del kwargs[missing]
    with pytest.raises(TypeError):
        render(RUN, Track.RAW, [SegmentMeta(0, 1000)], **kwargs)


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
