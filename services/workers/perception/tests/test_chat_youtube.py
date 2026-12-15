import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from stakeout_perception.chat.model import ChatEvent, ChatMessage, ChatStatus
from stakeout_perception.chat.youtube import (
    FALLBACK_FAILURES,
    MIN_POLL_SECONDS,
    YouTubeChatSource,
    YouTubeQuota,
    next_pacific_midnight,
)
from stakeout_testing.support import EPOCH, FakeClock

VIDEO = "4t4AQ15yj1M"
CHAT_ID = "chat-1"


def item(
    id: str, text: str = "hello", author: str = "UC1", kind: str = "textMessageEvent"
) -> dict[str, Any]:
    return {
        "id": id,
        "snippet": {
            "type": kind,
            "publishedAt": "2026-12-09T12:00:07.250000+00:00",
            "displayMessage": text,
        },
        "authorDetails": {"channelId": author},
    }


def page(*items: dict[str, Any], token: str = "t", polling_ms: int = 5000) -> dict[str, Any]:
    return {"nextPageToken": token, "pollingIntervalMillis": polling_ms, "items": list(items)}


def error(status: int, reason: str) -> tuple[int, dict[str, Any]]:
    return status, {"error": {"code": status, "errors": [{"reason": reason}]}}


class Chunked(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for i in range(0, len(self.body), 7):
            yield self.body[i : i + 7]


class FakeYouTube:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.chat_id: str | None = CHAT_ID
        self.streams: list[Any] = []
        self.lists: list[Any] = []
        self.requests: list[httpx.Request] = []

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/videos"):
            details = {"activeLiveChatId": self.chat_id} if self.chat_id else {}
            return httpx.Response(200, json={"items": [{"liveStreamingDetails": details}]})
        script = self.streams if path.endswith("/stream") else self.lists
        step = script.pop(0) if script else error(403, "liveChatEnded")
        if callable(step):
            step = step()
        if isinstance(step, tuple):
            return httpx.Response(step[0], json=step[1])
        if script is self.lists:
            return httpx.Response(200, json=step[0])
        body = ("[" + ",\n".join(json.dumps(p) for p in step) + "]").encode()
        return httpx.Response(200, stream=Chunked(body))

    def calls(self, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(suffix)]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def youtube(clock: FakeClock) -> FakeYouTube:
    return FakeYouTube(clock)


def source(
    youtube: FakeYouTube, clock: FakeClock, quota: YouTubeQuota | None = None
) -> YouTubeChatSource:
    return YouTubeChatSource(
        VIDEO, "key", youtube.client(), quota or YouTubeQuota(clock), clock, base_url="https://yt"
    )


async def collect(src: YouTubeChatSource) -> list[ChatEvent]:
    return [event async for event in src.events()]


def ids(events: list[ChatEvent]) -> list[str]:
    return [e.id for e in events if isinstance(e, ChatMessage)]


async def test_stream_messages_become_chat_messages(youtube: FakeYouTube, clock: FakeClock) -> None:
    youtube.streams = [
        [page(item("m1", "gg :_pog: 🔥", "UC9"), item("x", kind="messageDeletedEvent"))]
    ]
    events = await collect(source(youtube, clock))
    [message] = [e for e in events if isinstance(e, ChatMessage)]
    assert message == ChatMessage(
        id="m1",
        sent_at=datetime(2026, 12, 9, 12, 0, 7, 250000, tzinfo=UTC),
        author="UC9",
        text="gg :_pog: 🔥",
        emotes=(":_pog:", "🔥"),
    )


async def test_the_api_key_and_chat_id_are_sent(youtube: FakeYouTube, clock: FakeClock) -> None:
    youtube.streams = [[page(item("m1"))]]
    await collect(source(youtube, clock))
    [lookup] = youtube.calls("/videos")
    assert lookup.url.params["id"] == VIDEO
    assert lookup.url.params["key"] == "key"
    stream = youtube.calls("/stream")[0]
    assert stream.url.params["liveChatId"] == CHAT_ID


async def test_a_closed_connection_reconnects_with_the_last_page_token(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.streams = [[page(item("m1"), token="t1")], [page(item("m2"), token="t2")]]
    events = await collect(source(youtube, clock))
    assert ids(events) == ["m1", "m2"]
    first, second, _ = youtube.calls("/stream")
    assert "pageToken" not in first.url.params
    assert second.url.params["pageToken"] == "t1"


async def test_a_message_repeated_on_reconnect_counts_once(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.streams = [[page(item("m1"), item("m2"))], [page(item("m2"), item("m3"))]]
    assert ids(await collect(source(youtube, clock))) == ["m1", "m2", "m3"]


async def test_three_failures_within_two_minutes_switch_to_polling_and_dedupe_across_it(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.streams = [[page(item("m1"), item("m2"))], error(500, "backendError")]
    youtube.streams += [error(500, "backendError")] * 2
    youtube.lists = [[page(item("m2"), item("m3"))], [page(item("m3"), item("m4"))]]
    with capture_logs() as logs:
        events = await collect(source(youtube, clock))
    assert ids(events) == ["m1", "m2", "m3", "m4"]
    assert len(youtube.calls("/stream")) == 1 + FALLBACK_FAILURES
    assert len(youtube.calls("/messages")) == 3
    assert [log for log in logs if log["event"] == "chat.youtube.fallback"]


async def test_failures_spread_over_more_than_two_minutes_do_not_switch(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    def slow_error() -> tuple[int, dict[str, Any]]:
        clock.advance(100)
        return error(500, "backendError")

    youtube.streams = [slow_error] * 4 + [[page(item("m1"))]]
    events = await collect(source(youtube, clock))
    assert ids(events) == ["m1"]
    assert youtube.calls("/messages") == []


async def test_a_connection_that_closes_at_once_with_nothing_is_a_failure(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.streams = [[]] * FALLBACK_FAILURES
    youtube.lists = [[page(item("m1"))]]
    assert ids(await collect(source(youtube, clock))) == ["m1"]
    assert len(youtube.calls("/stream")) == FALLBACK_FAILURES


async def test_a_failed_connection_marks_chat_unavailable_until_pages_resume(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.streams = [[], [page(item("m1"))]]
    events = await collect(source(youtube, clock))
    assert events[0] == ChatStatus(False, "disconnected")
    assert events[1] == ChatStatus(True)
    assert ids(events) == ["m1"]


async def test_a_long_connection_with_nothing_is_not_a_failure(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    def quiet() -> list[dict[str, Any]]:
        clock.advance(45)
        return [page()]

    youtube.streams = [quiet] * 4 + [[page(item("m1"))]]
    assert ids(await collect(source(youtube, clock))) == ["m1"]
    assert youtube.calls("/messages") == []


@pytest.mark.parametrize(("polling_ms", "wait"), [(5000, MIN_POLL_SECONDS), (20_000, 20)])
async def test_polling_waits_the_longer_of_the_api_interval_and_ten_seconds(
    youtube: FakeYouTube, clock: FakeClock, polling_ms: int, wait: float
) -> None:
    youtube.streams = [error(500, "backendError")] * FALLBACK_FAILURES
    youtube.lists = [[page(item("m1"), polling_ms=polling_ms)]]
    await collect(source(youtube, clock))
    assert wait in clock.sleeps


async def test_polling_continues_from_the_page_token(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.streams = [error(500, "backendError")] * FALLBACK_FAILURES
    youtube.lists = [[page(item("m1"), token="p1")], [page(item("m2"), token="p2")]]
    await collect(source(youtube, clock))
    first, second, _ = youtube.calls("/messages")
    assert "pageToken" not in first.url.params
    assert second.url.params["pageToken"] == "p1"


async def test_every_call_is_logged_with_its_quota_units(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.streams = [[page(item("m1"))]]
    with capture_logs() as logs:
        await collect(source(youtube, clock))
    calls = [(log["call"], log["units"]) for log in logs if log["event"] == "chat.youtube.call"]
    assert calls == [("videos.list", 1), ("streamList", 5), ("streamList", 5)]


async def test_quota_exhaustion_marks_chat_unavailable_until_the_reset_then_resumes(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.streams = [error(403, "quotaExceeded"), [page(item("m1"))]]
    quota = YouTubeQuota(clock)
    with capture_logs() as logs:
        events = await collect(source(youtube, clock, quota))
    assert [e for e in events if isinstance(e, ChatStatus)] == [
        ChatStatus(False, "quota_exhausted"),
        ChatStatus(True),
    ]
    assert events.index(ChatStatus(True)) < events.index(
        next(e for e in events if isinstance(e, ChatMessage))
    )
    assert [log for log in logs if log["event"] == "chat.quota_exhausted"]
    assert clock.now() >= next_pacific_midnight(EPOCH)


async def test_exhausted_quota_stops_every_source_until_the_reset(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    quota = YouTubeQuota(clock)
    quota.exhaust()
    youtube.streams = [[page(item("m1"))]]
    events = await collect(source(youtube, clock, quota))
    assert events[0] == ChatStatus(False, "quota_exhausted")
    assert youtube.requests[0].url.path.endswith("/videos")
    assert clock.now() >= next_pacific_midnight(EPOCH)


async def test_a_stream_without_an_active_chat_is_unavailable_for_good(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    youtube.chat_id = None
    with capture_logs() as logs:
        events = await collect(source(youtube, clock))
    assert events == [ChatStatus(False, "no_active_live_chat")]
    assert [log["reason"] for log in logs if log["event"] == "chat.unavailable"] == [
        "no_active_live_chat"
    ]


@pytest.mark.parametrize("reason", ["liveChatDisabled", "forbidden"])
async def test_disabled_or_restricted_chat_is_unavailable_for_good(
    youtube: FakeYouTube, clock: FakeClock, reason: str
) -> None:
    youtube.streams = [error(403, reason)]
    assert await collect(source(youtube, clock)) == [ChatStatus(False, reason)]
    assert len(youtube.calls("/stream")) == 1


async def test_a_finished_chat_just_ends(youtube: FakeYouTube, clock: FakeClock) -> None:
    youtube.streams = [error(403, "liveChatEnded")]
    assert await collect(source(youtube, clock)) == []


def test_the_quota_resets_at_midnight_pacific() -> None:
    assert next_pacific_midnight(datetime(2026, 12, 9, 12, 0, tzinfo=UTC)) == datetime(
        2026, 12, 10, 8, 0, tzinfo=UTC
    )
    assert next_pacific_midnight(datetime(2026, 7, 9, 12, 0, tzinfo=UTC)) == datetime(
        2026, 7, 10, 7, 0, tzinfo=UTC
    )


async def test_a_persistent_server_error_backs_off_instead_of_burning_quota(
    youtube: FakeYouTube, clock: FakeClock
) -> None:
    failures = 200
    youtube.streams = [error(500, "backendError")] * failures
    youtube.lists = [error(500, "backendError")] * failures
    with capture_logs() as logs:
        await collect(source(youtube, clock))
    elapsed_hours = (clock.now() - EPOCH).total_seconds() / 3600
    calls = len(youtube.calls("/stream")) + len(youtube.calls("/messages"))
    assert calls / elapsed_hours <= 125
    assert clock.sleeps[:5] == [2, 5, 15, 30, 30]
    assert len([log for log in logs if log["event"] == "chat.youtube.stream_failed"]) == calls - 1


async def test_a_good_batch_resets_the_backoff(youtube: FakeYouTube, clock: FakeClock) -> None:
    youtube.streams = [
        error(500, "backendError"),
        error(500, "backendError"),
        [page(item("m1"))],
        error(500, "backendError"),
    ]
    await collect(source(youtube, clock))
    assert clock.sleeps == [2, 5, 2]


async def test_the_dedupe_memory_is_bounded(youtube: FakeYouTube, clock: FakeClock) -> None:
    youtube.streams = [
        [page(item("m1"), item("m2"), item("m3"))],
        [page(item("m3"), item("m2"), item("m1"))],
    ]
    src = YouTubeChatSource(
        VIDEO, "key", youtube.client(), YouTubeQuota(clock), clock, "https://yt", seen_limit=2
    )
    assert ids(await collect(src)) == ["m1", "m2", "m3", "m1"]
