from datetime import UTC, datetime
from typing import Any

import pytest

from stakeout_capture.pipeline import wav_bytes
from stakeout_capture.record import (
    ChunkAudio,
    RecordError,
    SessionInfo,
    audio_info,
    check_segments,
    choose_session,
    provenance,
    read_wav,
    relative_frames,
    session_segments,
    split_s3_uri,
)
from stakeout_contracts import Audio, Frame, MediaSegment
from stakeout_shared.segments import segment_message_id

STREAM = "yt:abc"
FULL = 80_000


def session(
    id: str = "c1",
    last_seq: int | None = None,
    ended: bool = True,
    tool_versions: dict[str, str] | None = None,
) -> SessionInfo:
    return SessionInfo(id=id, last_seq=last_seq, ended=ended, tool_versions=tool_versions)


def segment(
    seq: int,
    capture_id: str = "c1",
    offset: float = 1000.0,
    frames: list[float] | None = None,
    stream_id: str = STREAM,
) -> MediaSegment:
    return MediaSegment(
        stream_id=stream_id,
        source="server",
        capture_id=capture_id,
        seq=seq,
        stream_time=offset + seq * 5.0,
        wall_time=datetime(2026, 12, 8, tzinfo=UTC),
        audio=Audio(uri=f"s3://b/a/{seq}.wav", codec="pcm_s16le", sample_rate=16000, duration=5),
        frames=[Frame(uri=f"s3://b/f/{t}.jpg", stream_time=t, reason="scheduled") for t in frames]
        if frames
        else None,
    )


def entry(seg: MediaSegment) -> dict[bytes, bytes]:
    msg_id = segment_message_id(seg.stream_id, seg.capture_id, seg.seq)
    return {
        b"type": b"MediaSegment",
        b"id": msg_id.encode(),
        b"data": seg.model_dump_json().encode(),
    }


def test_the_longest_session_is_the_default() -> None:
    sessions = [session("a", 10), session("b", 50), session("c", None), session("d", 20)]
    assert choose_session(sessions, None).id == "b"


def test_a_named_session_is_used_even_if_shorter() -> None:
    assert choose_session([session("a", 10), session("b", 50)], "a").id == "a"


def test_a_session_from_another_stream_is_refused() -> None:
    with pytest.raises(RecordError, match="doesn't belong"):
        choose_session([session("a", 10)], "zzz")


def test_a_stream_without_sessions_is_refused() -> None:
    with pytest.raises(RecordError, match="no capture sessions"):
        choose_session([], None)


def test_only_the_sessions_segments_are_kept_in_seq_order() -> None:
    entries: list[Any] = [
        entry(segment(1)),
        entry(segment(0, capture_id="c2")),
        entry(segment(0)),
        entry(segment(0, stream_id="yt:other")),
        {b"type": b"Other", b"id": b"x", b"data": b"{}"},
        entry(segment(2)),
        entry(segment(1)),
    ]
    kept = session_segments(entries, STREAM, "c1")
    assert [(s.capture_id, s.seq) for s in kept] == [("c1", 0), ("c1", 1), ("c1", 2)]


def test_a_capture_id_sharing_a_prefix_is_not_mixed_in() -> None:
    entries: list[Any] = [entry(segment(0)), entry(segment(0, capture_id="c10"))]
    assert [s.capture_id for s in session_segments(entries, STREAM, "c1")] == ["c1"]


def test_an_unparseable_entry_with_a_matching_id_is_skipped() -> None:
    bad = {b"id": segment_message_id(STREAM, "c1", 0).encode(), b"data": b"{not json"}
    assert session_segments([bad, entry(segment(1))], STREAM, "c1")[0].seq == 1


def test_contiguous_segments_pass() -> None:
    check_segments([segment(n) for n in range(4)], session(last_seq=3))


def test_no_segments_means_outside_bus_retention() -> None:
    with pytest.raises(RecordError, match="bus retention"):
        check_segments([], session())


def test_a_trimmed_start_is_reported() -> None:
    with pytest.raises(RecordError, match=r"segments 0-2 .*\(trimmed"):
        check_segments([segment(n) for n in range(3, 6)], session())


def test_a_gap_is_reported() -> None:
    with pytest.raises(RecordError, match=r"missing 2 segments .*seq 2"):
        check_segments([segment(0), segment(1), segment(4)], session())


def test_an_ended_session_missing_its_tail_is_reported() -> None:
    with pytest.raises(RecordError, match="ended at seq 9"):
        check_segments([segment(n) for n in range(5)], session(last_seq=9))


def test_an_open_session_records_what_is_there() -> None:
    check_segments([segment(n) for n in range(5)], session(last_seq=9, ended=False))


def test_segments_off_the_five_second_grid_are_refused() -> None:
    segments = [segment(0), segment(1)]
    segments[1].stream_time += 0.5
    with pytest.raises(RecordError, match="aren't contiguous"):
        check_segments(segments, session())


def test_audio_info_sums_full_chunks_and_a_short_last_one() -> None:
    chunks = [ChunkAudio(16000, FULL)] * 3 + [ChunkAudio(16000, 1234)]
    audio = audio_info(chunks)
    assert audio.chunk_count == 4
    assert audio.total_samples == 3 * FULL + 1234


def test_a_short_chunk_before_the_last_is_refused() -> None:
    with pytest.raises(RecordError, match="chunk 1 has 100 samples"):
        audio_info([ChunkAudio(16000, FULL), ChunkAudio(16000, 100), ChunkAudio(16000, FULL)])


def test_a_mixed_sample_rate_is_refused() -> None:
    with pytest.raises(RecordError, match="48000 Hz"):
        audio_info([ChunkAudio(16000, FULL), ChunkAudio(48000, 240_000)])


def test_read_wav_reads_the_capture_format() -> None:
    assert read_wav(wav_bytes(b"\0\0" * 500)) == ChunkAudio(16000, 500)


def test_frames_are_made_relative_to_the_first_segment() -> None:
    offset = 3_021_626.9
    segments = [segment(0, offset=offset, frames=[offset + 0.04]), segment(4, offset=offset)]
    segments.append(segment(5, offset=offset, frames=[offset + 26.123]))
    assert relative_frames(segments) == [
        (40, "scheduled", f"s3://b/f/{offset + 0.04}.jpg"),
        (26123, "scheduled", f"s3://b/f/{offset + 26.123}.jpg"),
    ]


def test_provenance_records_origin_offset_and_tool_versions() -> None:
    versions = {"ffmpeg": "7.1", "yt-dlp": "2026.12.6", "streamlink": "8.6.3"}
    p = provenance("https://x/live", STREAM, 1000.0, 1800.0, session(tool_versions=versions))
    assert (p.origin, p.origin_stream_id, p.start_offset, p.end_offset) == (
        "https://x/live",
        STREAM,
        1000.0,
        2800.0,
    )
    assert (p.ffmpeg_version, p.yt_dlp_version, p.streamlink_version) == (
        "7.1",
        "2026.12.6",
        "8.6.3",
    )


def test_s3_uris_split_into_bucket_and_key() -> None:
    assert split_s3_uri("s3://stakeout/live/a/b/0.wav") == ("stakeout", "live/a/b/0.wav")
    with pytest.raises(RecordError):
        split_s3_uri("https://x/y")
