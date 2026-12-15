import json
from pathlib import Path

import pytest

from stakeout_capture.chat import (
    ChatLine,
    ReplayWindows,
    parse_raw_lines,
    read_chat,
    shift_chat,
    write_chat,
)
from stakeout_capture.synth import SYNTH_PATTERNS, synth_chat
from stakeout_shared.replays import sha256_file


def line(stream_time: float, id: str = "m") -> ChatLine:
    return ChatLine(id=id, stream_time=stream_time, author_hash="a", text="hi")


def test_shifting_starts_the_chat_at_zero_and_drops_what_is_outside_the_span() -> None:
    lines = [
        line(99.9, "before"),
        line(100.0, "first"),
        line(104.5, "mid"),
        line(109.99, "last"),
        line(110.0, "after"),
    ]
    shifted = shift_chat(lines, start=100.0, duration=10.0)
    assert [(m.id, m.stream_time) for m in shifted] == [
        ("first", 0.0),
        ("mid", 4.5),
        ("last", 9.99),
    ]


def test_shifting_orders_by_time_then_id() -> None:
    lines = [line(5.0, "b"), line(2.0, "z"), line(5.0, "a")]
    assert [m.id for m in shift_chat(lines, start=0.0, duration=10.0)] == ["z", "a", "b"]


def test_raw_lines_parse_into_chat_lines() -> None:
    raw = json.dumps(
        {
            "id": "m1",
            "stream_time": 12.5,
            "sent_at": "2026-12-01T00:00:12+00:00",
            "author_hash": "abc",
            "text": "hello",
            "emotes": [":wave:"],
        }
    )
    assert (
        parse_raw_lines(f"{raw}\n\n{raw}\n")
        == [
            ChatLine(
                id="m1",
                stream_time=12.5,
                sent_at="2026-12-01T00:00:12+00:00",
                author_hash="abc",
                text="hello",
                emotes=[":wave:"],
            )
        ]
        * 2
    )


def test_a_window_is_ready_once_playback_reaches_its_end() -> None:
    windows = ReplayWindows([line(1.0, "a"), line(9.99, "b"), line(10.0, "c")], duration=40.0)
    assert windows.ready(9.99) == []
    (first,) = windows.ready(10.0)
    assert (first.window_start, first.window_end) == (0, 10)
    assert [m.id for m in first.messages] == ["a", "b"]
    assert windows.ready(10.0) == []
    (second,) = windows.ready(20.0)
    assert (second.window_start, second.window_end) == (10, 20)
    assert [m.id for m in second.messages] == ["c"]


def test_windows_skipped_over_come_out_in_order_with_empty_ones_included() -> None:
    windows = ReplayWindows([line(35.0)], duration=40.0)
    ready = windows.ready(40.0)
    assert [(w.window_start, len(w.messages)) for w in ready] == [(0, 0), (10, 0), (20, 0), (30, 1)]


def test_a_partial_last_window_is_never_published() -> None:
    windows = ReplayWindows([line(24.0)], duration=25.0)
    assert [w.window_start for w in windows.ready(1000.0)] == [0, 10]


def test_without_chat_every_window_is_unavailable() -> None:
    windows = ReplayWindows(None, duration=20.0)
    ready = windows.ready(20.0)
    assert [(w.window_start, w.chat_available, w.messages) for w in ready] == [
        (0, False, []),
        (10, False, []),
    ]


def test_chat_written_to_a_set_reads_back_with_its_hash(tmp_path: Path) -> None:
    lines = [line(1.0, "a"), line(2.5, "b")]
    info = write_chat(tmp_path, "youtube", lines)
    assert (info.platform, info.message_count) == ("youtube", 2)
    assert info.sha256 == sha256_file(tmp_path / "media" / "chat.jsonl")
    assert read_chat(tmp_path) == lines


def test_reading_a_set_without_chat_gives_none(tmp_path: Path) -> None:
    assert read_chat(tmp_path) is None


def test_the_synthetic_chat_is_deterministic_and_bursts_at_the_scene_cuts() -> None:
    first = synth_chat()
    assert first == synth_chat()
    assert len({m.id for m in first}) == len(first)
    assert [m.stream_time for m in first] == sorted(m.stream_time for m in first)
    total = sum(seconds for _, seconds in SYNTH_PATTERNS)
    assert first[-1].stream_time < total

    def span(start: float) -> int:
        return sum(start <= m.stream_time < start + 10 for m in first)

    cuts = [sum(s for _, s in SYNTH_PATTERNS[: i + 1]) for i in range(len(SYNTH_PATTERNS) - 1)]
    assert cuts == [19, 45]
    quiet = max(span(0), span(30))
    assert quiet <= 3
    assert all(span(cut) >= 5 * quiet for cut in cuts)


@pytest.mark.parametrize("bad", ["{not json", '{"id": "x"}'])
def test_an_unreadable_raw_line_is_an_error(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_raw_lines(bad)
