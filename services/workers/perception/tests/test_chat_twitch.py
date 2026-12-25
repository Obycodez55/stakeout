import asyncio
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from datetime import timedelta
from typing import cast

import httpx
import pytest
from aiohttp import web
from structlog.testing import capture_logs

from stakeout_perception.chat.manager import StreamRef
from stakeout_perception.chat.model import ChatEvent, ChatMessage, ChatStatus
from stakeout_perception.chat.runner import StreamChat
from stakeout_perception.chat.twitch import BACKOFF_SECONDS, TwitchChatSource
from stakeout_perception.chat.windows import ClosedWindow
from stakeout_perception.chat.worker import chat_source_factory
from stakeout_shared.settings import Settings
from stakeout_testing.support import EPOCH, FakeClock, wait_until

CHANNEL = "chan"
DROP = "<drop>"
Script = list[str]


def ts(seconds: float) -> int:
    return int((EPOCH.timestamp() + seconds) * 1000)


def privmsg(
    id: str, text: str = "hello", at: float = 1.0, user: str = "42", emotes: str = ""
) -> str:
    return (
        f"@emotes={emotes};id={id};tmi-sent-ts={ts(at)};user-id={user} "
        f":u!u@u.tmi.twitch.tv PRIVMSG #{CHANNEL} :{text}"
    )


class FakeIrc:
    def __init__(self) -> None:
        self.scripts: list[Script] = []
        self.connections: list[list[str]] = []
        self.url = ""

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        lines: list[str] = []
        self.connections.append(lines)
        index = len(self.connections) - 1
        script = self.scripts[index] if index < len(self.scripts) else []
        playing: asyncio.Task[None] | None = None
        async for frame in ws:
            for line in str(frame.data).split("\r\n"):
                if not line:
                    continue
                lines.append(line)
                if line.startswith("JOIN") and playing is None:
                    await ws.send_str(f":u!u@u.tmi.twitch.tv JOIN #{CHANNEL}\r\n")
                    playing = asyncio.create_task(self.play(ws, script))
        if playing is not None:
            playing.cancel()
        return ws

    @staticmethod
    async def play(ws: web.WebSocketResponse, script: Script) -> None:
        for step in script:
            if step == DROP:
                await ws.close()
                return
            await ws.send_str(step + "\r\n")


@pytest.fixture
async def irc() -> AsyncIterator[FakeIrc]:
    fake = FakeIrc()
    app = web.Application()
    app.router.add_get("/", fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.url = f"ws://127.0.0.1:{runner.addresses[0][1]}/"
    yield fake
    await runner.cleanup()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def source(url: str, clock: FakeClock, **kwargs: int) -> TwitchChatSource:
    return TwitchChatSource(CHANNEL, clock, url=url, **kwargs)


async def take(src: TwitchChatSource, count: int) -> list[ChatEvent]:
    events: list[ChatEvent] = []
    async with (
        asyncio.timeout(10),
        aclosing(cast(AsyncGenerator[ChatEvent], src.events())) as stream,
    ):
        async for event in stream:
            events.append(event)
            if len(events) == count:
                break
    return events


def ids(events: list[ChatEvent]) -> list[str]:
    return [e.id for e in events if isinstance(e, ChatMessage)]


async def test_it_joins_anonymously_asks_for_tags_and_answers_ping(
    irc: FakeIrc, clock: FakeClock
) -> None:
    irc.scripts = [["PING :tmi.twitch.tv", privmsg("m1", "gg", user="7")]]
    [message] = await take(source(irc.url, clock), 1)
    assert isinstance(message, ChatMessage)
    assert (message.id, message.text, message.author) == ("m1", "gg", "7")
    assert message.sent_at == EPOCH + timedelta(seconds=1)
    [lines] = irc.connections
    assert lines[0] == "CAP REQ :twitch.tv/tags"
    assert re.fullmatch(r"NICK justinfan\d+", lines[1])
    assert lines[2] == f"JOIN #{CHANNEL}"
    await wait_until(lambda: "PONG :tmi.twitch.tv" in lines)


async def test_emotes_come_from_the_tags(irc: FakeIrc, clock: FakeClock) -> None:
    irc.scripts = [[privmsg("m1", "Kappa hi Kappa", emotes="25:0-4,9-13")]]
    [message] = await take(source(irc.url, clock), 1)
    assert isinstance(message, ChatMessage)
    assert message.emotes == ("Kappa", "Kappa")


async def test_several_lines_in_one_frame_are_all_read(irc: FakeIrc, clock: FakeClock) -> None:
    irc.scripts = [[privmsg("m1") + "\r\n" + privmsg("m2")]]
    assert ids(await take(source(irc.url, clock), 2)) == ["m1", "m2"]


async def test_a_dropped_connection_reconnects_after_two_seconds_and_marks_the_gap(
    irc: FakeIrc, clock: FakeClock
) -> None:
    irc.scripts = [[privmsg("m1"), DROP], [privmsg("m2")]]
    events = await take(source(irc.url, clock), 4)
    assert [type(e) for e in events] == [ChatMessage, ChatStatus, ChatStatus, ChatMessage]
    assert events[1] == ChatStatus(False, "disconnected")
    assert events[2] == ChatStatus(True)
    assert ids(events) == ["m1", "m2"]
    assert clock.sleeps == [2.0]
    assert len(irc.connections) == 2


async def test_a_server_that_refuses_connections_is_retried_with_capped_backoff(
    clock: FakeClock,
) -> None:
    src = source("ws://127.0.0.1:1/", clock)
    events: list[ChatEvent] = []

    async def run() -> None:
        async for event in src.events():
            events.append(event)

    task = asyncio.create_task(run())
    await wait_until(lambda: len(clock.sleeps) >= 6)
    task.cancel()
    assert clock.sleeps[:6] == [*BACKOFF_SECONDS, BACKOFF_SECONDS[-1], BACKOFF_SECONDS[-1]]
    assert BACKOFF_SECONDS == (2.0, 5.0, 15.0, 30.0)
    assert len(events) == 1
    assert isinstance(events[0], ChatStatus)
    assert events[0].available is False


async def test_backoff_resets_after_a_connection_delivers(irc: FakeIrc, clock: FakeClock) -> None:
    irc.scripts = [[DROP], [DROP], [privmsg("m1"), DROP], [DROP]]
    src = source(irc.url, clock)
    events: list[ChatEvent] = []

    async def run() -> None:
        async for event in src.events():
            events.append(event)

    task = asyncio.create_task(run())
    await wait_until(lambda: len(clock.sleeps) >= 4)
    task.cancel()
    assert clock.sleeps[:4] == [2.0, 5.0, 2.0, 5.0]


async def test_the_reconnect_command_reconnects_at_once_and_marks_the_gap(
    irc: FakeIrc, clock: FakeClock
) -> None:
    irc.scripts = [[":tmi.twitch.tv RECONNECT"], [privmsg("m1")]]
    events = await take(source(irc.url, clock), 3)
    assert events == [ChatStatus(False, "reconnect"), ChatStatus(True), events[2]]
    assert ids(events) == ["m1"]
    assert clock.sleeps == []
    assert len(irc.connections) == 2


async def test_a_message_repeated_by_id_counts_once(irc: FakeIrc, clock: FakeClock) -> None:
    irc.scripts = [[privmsg("m1"), privmsg("m1", "again"), privmsg("m2")]]
    assert ids(await take(source(irc.url, clock), 2)) == ["m1", "m2"]


async def test_a_message_repeated_across_a_reconnect_counts_once(
    irc: FakeIrc, clock: FakeClock
) -> None:
    irc.scripts = [[privmsg("m1"), DROP], [privmsg("m1"), privmsg("m2")]]
    assert ids(await take(source(irc.url, clock), 4)) == ["m1", "m2"]


async def test_the_dedupe_memory_is_bounded(irc: FakeIrc, clock: FakeClock) -> None:
    irc.scripts = [[privmsg(f"m{i}") for i in range(1, 5)] + [privmsg("m1")]]
    assert ids(await take(source(irc.url, clock, seen_limit=3), 5)) == [
        "m1",
        "m2",
        "m3",
        "m4",
        "m1",
    ]


async def test_unknown_commands_are_logged_and_skipped(irc: FakeIrc, clock: FakeClock) -> None:
    irc.scripts = [[":tmi.twitch.tv WEIRD #chan :x", ":tmi.twitch.tv NOTICE * :hi", privmsg("m1")]]
    with capture_logs() as logs:
        events = await take(source(irc.url, clock), 1)
    assert ids(events) == ["m1"]
    unknown = [entry for entry in logs if entry["event"] == "bus.unknown_value"]
    assert [(e["field"], e["value"]) for e in unknown] == [("twitch.command", "WEIRD")]


class RecordingSink:
    def __init__(self) -> None:
        self.windows: list[ClosedWindow] = []

    async def write(
        self, stream_pk: object, stream_id: str, source: str, window: ClosedWindow
    ) -> None:
        self.windows.append(window)


class RecordingRaw:
    def __init__(self) -> None:
        self.added: list[str] = []

    async def add(self, stream_time: float, message: ChatMessage) -> None:
        self.added.append(message.id)

    async def flush(self) -> None:
        return None


async def test_messages_become_windows_and_a_disconnect_marks_its_window_unavailable(
    irc: FakeIrc, clock: FakeClock
) -> None:
    irc.scripts = [
        [privmsg("m1", at=3), privmsg("m2", "gg", at=4, user="8"), DROP],
        [privmsg("m3", at=25)],
    ]
    sink, raw = RecordingSink(), RecordingRaw()
    run = StreamChat(
        stream_pk="pk",
        stream_id=f"twitch:{CHANNEL}/1",
        source=source(irc.url, clock),
        sink=sink,
        raw=raw,
        clock=clock,
        anchor=EPOCH,
        last_closed_end=None,
    )
    run.start()
    task = asyncio.create_task(run.consume())
    await wait_until(lambda: len(raw.added) == 3)
    clock.advance(60)
    await run.tick()
    task.cancel()
    assert [
        (w.window_start, w.stats.message_count, w.chat_available) for w in sink.windows[:3]
    ] == [
        (0, 2, False),
        (10, 0, True),
        (20, 1, True),
    ]
    assert sink.windows[0].stats.unique_authors == 2


async def test_the_factory_hands_a_twitch_stream_to_this_source(clock: FakeClock) -> None:
    make = chat_source_factory(cast(Settings, None), cast(httpx.AsyncClient, None), clock)
    ref = StreamRef(pk=uuid.uuid4(), stream_id="twitch:shroud/99", platform="twitch")
    built = make(ref)
    assert isinstance(built, TwitchChatSource)
    assert built.channel == "shroud"
