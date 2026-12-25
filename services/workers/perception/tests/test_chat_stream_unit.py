import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from stakeout_perception.chat.model import ChatEvent, ChatMessage, ChatStatus
from stakeout_perception.chat.runner import StreamChat
from stakeout_perception.chat.windows import ClosedWindow
from stakeout_testing.support import EPOCH, FakeClock

STREAM_PK = "pk"


class ScriptedSource:
    name = "youtube"

    def __init__(self, *events: ChatEvent | Exception, hang: bool = True) -> None:
        self.script = list(events)
        self.hang = hang

    async def events(self) -> AsyncIterator[ChatEvent]:
        for event in self.script:
            if isinstance(event, Exception):
                raise event
            yield event
        if self.hang:
            await asyncio.Event().wait()


class RecordingSink:
    def __init__(self) -> None:
        self.windows: list[ClosedWindow] = []
        self.sources: set[str] = set()
        self.failing = False

    async def write(
        self, stream_pk: Any, stream_id: str, source: str, window: ClosedWindow
    ) -> None:
        if self.failing:
            raise ConnectionError("db down")
        self.windows.append(window)
        self.sources.add(source)


class RecordingRaw:
    def __init__(self) -> None:
        self.added: list[tuple[float, str]] = []
        self.flushes = 0

    async def add(self, stream_time: float, message: ChatMessage) -> None:
        self.added.append((stream_time, message.id))

    async def flush(self) -> None:
        self.flushes += 1


def message(id: str, stream_time: float, text: str = "lol", author: str = "a") -> ChatMessage:
    return ChatMessage(id, EPOCH + timedelta(seconds=stream_time), author, text)


def chat(
    source: ScriptedSource,
    clock: FakeClock,
    sink: RecordingSink,
    raw: RecordingRaw,
    last_closed_end: int | None = None,
) -> StreamChat:
    return StreamChat(
        stream_pk=STREAM_PK,
        stream_id="yt:x",
        source=source,
        sink=sink,
        raw=raw,
        clock=clock,
        anchor=EPOCH,
        last_closed_end=last_closed_end,
    )


async def feed(run: StreamChat) -> asyncio.Task[None]:
    task = asyncio.create_task(run.consume())
    for _ in range(10):
        await asyncio.sleep(0)
    return task


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


async def test_messages_become_stats_in_their_window_once_it_closes(clock: FakeClock) -> None:
    sink, raw = RecordingSink(), RecordingRaw()
    run = chat(
        ScriptedSource(message("a", 3), message("b", 4, "wow lol", "b"), message("c", 12)),
        clock,
        sink,
        raw,
    )
    run.start()
    task = await feed(run)
    await run.tick()
    assert sink.windows == []
    clock.advance(25)
    await run.tick()
    assert [
        (w.window_start, w.stats.message_count, w.stats.unique_authors) for w in sink.windows
    ] == [(0, 2, 2)]
    assert sink.sources == {"youtube"}
    clock.advance(10)
    await run.tick()
    assert [w.window_start for w in sink.windows] == [0, 10]
    assert [m for _, m in raw.added] == ["a", "b", "c"]
    assert raw.flushes >= 1
    task.cancel()


async def test_stream_time_is_the_send_time_minus_the_anchor(clock: FakeClock) -> None:
    sink, raw = RecordingSink(), RecordingRaw()
    run = chat(ScriptedSource(message("a", 61.5)), clock, sink, raw)
    clock.advance(61.5)
    run.start()
    task = await feed(run)
    assert raw.added == [(61.5, "a")]
    task.cancel()


async def test_an_unavailable_status_marks_the_windows_after_it(clock: FakeClock) -> None:
    sink, raw = RecordingSink(), RecordingRaw()
    run = chat(
        ScriptedSource(message("a", 3), ChatStatus(False, "quota_exhausted")), clock, sink, raw
    )
    run.start()
    clock.advance(12)
    task = await feed(run)
    clock.advance(40)
    await run.tick()
    assert [(w.window_start, w.chat_available) for w in sink.windows] == [
        (0, True),
        (10, False),
        (20, False),
    ]
    task.cancel()


async def test_a_source_that_ends_leaves_the_stream_unavailable(clock: FakeClock) -> None:
    sink, raw = RecordingSink(), RecordingRaw()
    run = chat(ScriptedSource(hang=False), clock, sink, raw)
    run.start()
    await run.consume()
    clock.advance(35)
    await run.tick()
    assert [w.chat_available for w in sink.windows] == [False, False]


async def test_a_crashing_source_marks_unavailable_and_does_not_raise(clock: FakeClock) -> None:
    sink, raw = RecordingSink(), RecordingRaw()
    run = chat(ScriptedSource(RuntimeError("boom"), hang=False), clock, sink, raw)
    run.start()
    await run.consume()
    clock.advance(35)
    await run.tick()
    assert [w.chat_available for w in sink.windows] == [False, False]


async def test_a_restart_marks_the_gap_unavailable(clock: FakeClock) -> None:
    sink, raw = RecordingSink(), RecordingRaw()
    clock.advance(47)
    run = chat(ScriptedSource(message("a", 55)), clock, sink, raw, last_closed_end=20)
    run.start()
    task = await feed(run)
    clock.advance(40)
    await run.tick()
    assert [(w.window_start, w.chat_available) for w in sink.windows] == [
        (20, False),
        (30, False),
        (40, False),
        (50, True),
        (60, True),
    ]
    task.cancel()


async def test_a_failed_write_is_retried_on_the_next_tick(clock: FakeClock) -> None:
    sink, raw = RecordingSink(), RecordingRaw()
    run = chat(ScriptedSource(message("a", 3)), clock, sink, raw)
    run.start()
    task = await feed(run)
    clock.advance(25)
    sink.failing = True
    await run.tick()
    assert sink.windows == []
    sink.failing = False
    await run.tick()
    assert [w.window_start for w in sink.windows] == [0]
    await run.tick()
    assert [w.window_start for w in sink.windows] == [0]
    task.cancel()


async def test_late_messages_are_counted_in_a_log_line(clock: FakeClock) -> None:
    from structlog.testing import capture_logs

    sink, raw = RecordingSink(), RecordingRaw()
    run = chat(ScriptedSource(message("a", 3)), clock, sink, raw)
    run.start()
    clock.advance(30)
    await run.tick()
    task = await feed(run)
    clock.advance(31)
    with capture_logs() as logs:
        await run.tick()
    late = [log for log in logs if log["event"] == "chat.late_messages"]
    assert [log["count"] for log in late] == [1]
    task.cancel()
