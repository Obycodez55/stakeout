import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import uvicorn
from redis.asyncio import Redis
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api import events
from stakeout_api.app import create_app
from stakeout_api.timeline import moment_items
from stakeout_contracts import CaptureEnded
from stakeout_contracts import HypePoint as HypeMessage
from stakeout_contracts import Moment as MomentMessage
from stakeout_shared.auth import mint_token
from stakeout_shared.bus import (
    CAPTURE_ENDED,
    UNDERSTANDING_HYPE,
    UNDERSTANDING_MOMENT,
    publish,
)
from stakeout_shared.db import CaptureSession, FuserRun, HypePoint, Moment, Stream, User
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 16, tzinfo=UTC)


class Frames:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.lines = response.aiter_lines()

    async def next(self) -> dict[str, str] | None:
        frame: dict[str, str] = {}
        async with asyncio.timeout(5):
            async for line in self.lines:
                if not line:
                    if frame:
                        return frame
                    continue
                name, _, value = line.partition(":")
                frame[name or "comment"] = value.removeprefix(" ")
        return None

    async def event(self) -> tuple[str, Any, str]:
        while (frame := await self.next()) is not None:
            if "event" in frame:
                return frame["event"], json.loads(frame["data"]), frame["id"]
        raise AssertionError("the stream ended")

    async def ended(self) -> None:
        while await self.next() is not None:
            pass


class Api:
    def __init__(self, url: str, settings: Settings, database: AsyncEngine, redis: Redis) -> None:
        self.url = url
        self.settings = settings
        self.database = database
        self.redis = redis
        self.http = httpx.AsyncClient(base_url=url, timeout=10)

    async def user(self) -> dict[str, str]:
        async with self.database.begin() as conn:
            user_id = await conn.scalar(insert(User).returning(User.id))
        secret = self.settings.auth.jwt_secret
        assert secret is not None and isinstance(user_id, uuid.UUID)
        return {"Authorization": f"Bearer {mint_token(secret, user_id, timedelta(hours=1))}"}

    async def stream(self, stream_id: str, status: str = "live") -> uuid.UUID:
        async with self.database.begin() as conn:
            pk = await conn.scalar(
                insert(Stream)
                .values(
                    stream_id=stream_id,
                    platform="youtube",
                    url="https://x",
                    status=status,
                    broadcast_started_at=NOW,
                )
                .returning(Stream.id)
            )
        assert isinstance(pk, uuid.UUID)
        return pk

    async def moment(self, pk: uuid.UUID, start: float, detail: str = "") -> uuid.UUID:
        capture = f"cap-{uuid.uuid4()}"
        async with self.database.begin() as conn:
            await conn.execute(
                insert(CaptureSession).values(
                    id=capture, stream_id=pk, source="server", ended_at=NOW, ended_reason="x"
                )
            )
            run = await conn.scalar(
                insert(FuserRun)
                .values(stream_id=pk, capture_id=capture, window_last_seq=1)
                .returning(FuserRun.id)
            )
            moment_id = await conn.scalar(
                insert(Moment)
                .values(
                    stream_id=pk,
                    stream_time_start=start,
                    stream_time_end=start + 5,
                    kind="statement",
                    title="Big news",
                    detail=detail,
                    evidence=[],
                    confidence=0.8,
                    fuser_run_id=run,
                )
                .returning(Moment.id)
            )
        assert isinstance(moment_id, uuid.UUID)
        return moment_id

    async def hype_row(self, pk: uuid.UUID, start: int, score: int) -> None:
        async with self.database.begin() as conn:
            await conn.execute(
                insert(HypePoint).values(
                    stream_id=pk,
                    window_start=start,
                    window_end=start + 10,
                    score=score,
                    components={},
                )
            )

    async def publish_moment(self, stream_id: str, moment_id: uuid.UUID) -> str:
        return await publish(
            self.redis,
            UNDERSTANDING_MOMENT,
            "Moment",
            str(moment_id),
            MomentMessage(
                moment_id=str(moment_id),
                stream_id=stream_id,
                stream_time_start=10,
                stream_time_end=15,
                kind="statement",
                title="Big news",
                created_at=NOW,
            ),
            self.settings.bus,
        )

    async def publish_hype(self, stream_id: str, start: int, score: int = 70) -> str:
        return await publish(
            self.redis,
            UNDERSTANDING_HYPE,
            "HypePoint",
            f"{stream_id}:{start}",
            HypeMessage(
                stream_id=stream_id,
                window_start=start,
                window_end=start + 10,
                score=score,
                created_at=NOW,
            ),
            self.settings.bus,
        )

    async def publish_ended(self, stream_id: str) -> str:
        return await publish(
            self.redis,
            CAPTURE_ENDED,
            "CaptureEnded",
            f"{stream_id}:ended",
            CaptureEnded(stream_id=stream_id, capture_id="cap", reason="stream_ended"),
            self.settings.bus,
        )

    @asynccontextmanager
    async def events(
        self, pk: uuid.UUID, headers: dict[str, str], last_event_id: str | None = None
    ) -> AsyncIterator[Frames]:
        if last_event_id is not None:
            headers = {**headers, "Last-Event-ID": last_event_id}
        async with self.http.stream("GET", f"/v1/streams/{pk}/events", headers=headers) as r:
            assert r.status_code == 200, await r.aread()
            yield Frames(r)


@pytest.fixture
async def api(settings: Settings, database: AsyncEngine) -> AsyncIterator[Api]:
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings),
            host="127.0.0.1",
            port=0,
            log_config=None,
            timeout_graceful_shutdown=1,
        )
    )
    serving = asyncio.create_task(server.serve())
    async with asyncio.timeout(10):
        while not server.started:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    redis = create_redis(settings.redis)
    client = Api(f"http://127.0.0.1:{port}", settings, database, redis)
    try:
        yield client
    finally:
        await client.http.aclose()
        await redis.aclose()
        server.should_exit = True
        await serving


async def test_a_moment_reaches_every_connection_on_its_stream_and_no_other(api: Api) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")
    other = await api.stream("yt:other")
    moment_id = await api.moment(pk, 125.5)
    await api.hype_row(pk, 120, 88)
    user = await api.user()

    async with (
        api.events(pk, user) as first,
        api.events(pk, await api.user()) as second,
        api.events(other, user) as elsewhere,
    ):
        entry = await api.publish_moment("yt:4t4AQ15yj1M", moment_id)
        received = [await first.event(), await second.event()]
        await api.publish_hype("yt:other", 0)
        unrelated = await elsewhere.event()

    timeline = await api.http.get(f"/v1/streams/{pk}/timeline", headers=user)
    [item] = timeline.json()["items"]
    # Everyone watching gets the same event, so it can't carry one viewer's vote.
    assert item.pop("my_rating") is None
    assert item["hype"] == 88
    assert received == [("moment", item, entry)] * 2
    assert unrelated[0] == "hype"


async def test_hype_and_status_events(api: Api) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M", status="ended")
    user = await api.user()

    async with api.events(pk, user) as frames:
        await api.publish_hype("yt:4t4AQ15yj1M", 30, score=64)
        hype = await frames.event()
        await api.publish_ended("yt:4t4AQ15yj1M")
        status = await frames.event()

    assert hype[:2] == ("hype", {"window_start": 30, "window_end": 40, "score": 64})
    stream = (await api.http.get(f"/v1/streams/{pk}", headers=user)).json()
    assert status[:2] == ("status", stream)
    assert stream["status"] == "ended"


async def test_the_response_opens_with_a_retry_and_sends_keep_alives(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(events, "KEEPALIVE_SECONDS", 0.1)
    pk = await api.stream("yt:4t4AQ15yj1M")

    async with api.events(pk, await api.user()) as frames:
        headers = frames.response.headers
        assert headers["content-type"].startswith("text/event-stream")
        assert headers["cache-control"] == "no-cache"
        assert headers["x-accel-buffering"] == "no"
        assert await frames.next() == {"retry": "3000"}
        assert await frames.next() == {"comment": "keep-alive"}


async def test_connecting_needs_a_token_and_a_known_stream(api: Api) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")

    anonymous = await api.http.get(f"/v1/streams/{pk}/events")
    missing = await api.http.get(f"/v1/streams/{uuid.uuid4()}/events", headers=await api.user())

    assert anonymous.status_code == 401
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "STREAM_NOT_FOUND"


async def test_a_reconnect_receives_what_it_missed_on_its_stream(api: Api) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")
    await api.stream("yt:other")
    moment_id = await api.moment(pk, 10.0)
    user = await api.user()
    async with api.events(pk, user) as frames:
        await api.publish_hype("yt:4t4AQ15yj1M", 0)
        _, _, last_seen = await frames.event()

    missed_moment = await api.publish_moment("yt:4t4AQ15yj1M", moment_id)
    await api.publish_hype("yt:other", 10)
    missed_hype = await api.publish_hype("yt:4t4AQ15yj1M", 10)
    missed_status = await api.publish_ended("yt:4t4AQ15yj1M")

    async with api.events(pk, user, last_event_id=last_seen) as frames:
        replayed = [await frames.event() for _ in range(4)]
        live = await api.publish_hype("yt:4t4AQ15yj1M", 20)
        # What the hub reads after the reconnect can arrive live as well as replayed.
        repeats = []
        while (entry := (await frames.event())[2]) != live:
            repeats.append(entry)

    # The 5 s overlap replays the event already seen.
    assert {(name, entry) for name, _, entry in replayed} == {
        ("hype", last_seen),
        ("moment", missed_moment),
        ("hype", missed_hype),
        ("status", missed_status),
    }
    # Entries on different bus streams have no order within one millisecond.
    times = [int(entry.partition("-")[0]) for _, _, entry in replayed]
    assert times == sorted(times)
    assert set(repeats) <= {missed_moment, missed_hype, missed_status}


@pytest.mark.parametrize("last_event_id", ["eleven-minutes-old", "nonsense"])
async def test_an_id_too_old_or_malformed_gets_reset_then_live_events(
    api: Api, last_event_id: str
) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")
    await api.publish_hype("yt:4t4AQ15yj1M", 0)
    if last_event_id == "eleven-minutes-old":
        now = await api.redis.time()
        last_event_id = f"{(now[0] - 11 * 60) * 1000}-0"

    async with api.events(pk, await api.user(), last_event_id=last_event_id) as frames:
        reset = await frames.event()
        await api.publish_hype("yt:4t4AQ15yj1M", 10)
        live = await frames.event()

    assert reset[:2] == ("reset", {})
    assert live[1]["window_start"] == 10


async def test_an_eleventh_connection_closes_the_users_oldest(api: Api) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")
    user = await api.user()
    stack: list[Any] = []

    async def open_one(headers: dict[str, str]) -> Frames:
        context = api.events(pk, headers)
        stack.append(context)
        return await context.__aenter__()

    mine = [await open_one(user) for _ in range(10)]
    theirs = await open_one(await api.user())
    mine.append(await open_one(user))

    # Told why, so it doesn't reconnect at once and close the next one.
    assert await mine[0].next() == {"retry": "3000"}
    assert await mine[0].next() == {"event": "evicted", "data": "{}"}
    await mine[0].ended()
    await api.publish_hype("yt:4t4AQ15yj1M", 0)
    for frames in [*mine[1:], theirs]:
        assert (await frames.event())[0] == "hype"
    for context in reversed(stack):
        await context.__aexit__(None, None, None)


async def test_a_connection_the_client_closed_no_longer_counts(api: Api) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")
    user = await api.user()

    async with api.events(pk, user) as oldest:
        for _ in range(12):
            async with api.events(pk, user):
                pass
            await asyncio.sleep(0.05)
        await api.publish_hype("yt:4t4AQ15yj1M", 0)

        assert (await oldest.event())[0] == "hype"


async def test_a_connection_is_closed_after_its_lifetime(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert events.LIFETIME_SECONDS == 15 * 60
    monkeypatch.setattr(events, "LIFETIME_SECONDS", 0.2)
    pk = await api.stream("yt:4t4AQ15yj1M")

    async with api.events(pk, await api.user()) as frames:
        await frames.ended()


async def test_a_client_too_slow_to_keep_up_is_closed(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert events.QUEUE_SIZE == 256
    monkeypatch.setattr(events, "QUEUE_SIZE", 2)
    pk = await api.stream("yt:4t4AQ15yj1M")
    moment_id = await api.moment(pk, 10.0, detail="x" * 500_000)

    async with api.events(pk, await api.user()) as frames:
        for _ in range(60):
            await api.publish_moment("yt:4t4AQ15yj1M", moment_id)
        await asyncio.sleep(2)
        received = 0
        with pytest.raises(AssertionError, match="ended"):
            while True:
                try:
                    await frames.event()
                except httpx.RemoteProtocolError as exc:
                    raise AssertionError("the stream ended") from exc
                received += 1

    assert received < 60


async def test_a_bad_message_does_not_stop_the_reader(api: Api) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")

    async with api.events(pk, await api.user()) as frames:
        await api.redis.xadd(UNDERSTANDING_HYPE, {"data": "not json"})
        await api.redis.xadd(UNDERSTANDING_HYPE, {"data": '{"stream_id": "yt:4t4AQ15yj1M"}'})
        await api.publish_moment("yt:4t4AQ15yj1M", uuid.uuid4())
        await api.publish_hype("yt:4t4AQ15yj1M", 10)
        name, data, _ = await frames.event()

    assert (name, data["window_start"]) == ("hype", 10)


async def test_a_message_that_cannot_be_rendered_is_skipped_on_resume(api: Api) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")
    user = await api.user()
    moment_id = await api.moment(pk, 10.0)
    first = await api.publish_moment("yt:4t4AQ15yj1M", moment_id)
    entries: Any = await api.redis.xrange(UNDERSTANDING_MOMENT)
    fields: dict[bytes, bytes] = entries[0][1]
    broken: Any = {
        key: value.replace(str(moment_id).encode(), b"not-a-uuid") for key, value in fields.items()
    }
    await api.redis.xadd(UNDERSTANDING_MOMENT, broken)
    later = await api.publish_hype("yt:4t4AQ15yj1M", 10)

    async with api.events(pk, user, last_event_id=first) as frames:
        replayed = [await frames.event() for _ in range(2)]

    assert [(name, entry) for name, _, entry in replayed] == [("moment", first), ("hype", later)]


async def test_the_reader_carries_on_after_an_error(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    pk = await api.stream("yt:4t4AQ15yj1M")
    moment_id = await api.moment(pk, 10.0)
    real: Callable[..., Awaitable[Any]] = moment_items
    calls = 0

    async def flaky(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("database gone")
        return await real(*args)

    monkeypatch.setattr(events, "moment_items", flaky)

    async with api.events(pk, await api.user()) as frames:
        entry = await api.publish_moment("yt:4t4AQ15yj1M", moment_id)
        name, _, received = await frames.event()

    assert (name, received) == ("moment", entry)


async def test_the_event_models_are_in_the_openapi_schema(api: Api) -> None:
    schema = (await api.http.get("/openapi.json")).json()
    response = schema["paths"]["/v1/streams/{id}/events"]["get"]["responses"]["200"]
    refs = json.dumps(response["content"]["text/event-stream"]["schema"])

    for name in ("MomentOut", "HypePointOut", "StreamOut"):
        assert f"#/components/schemas/{name}" in refs
        assert name in schema["components"]["schemas"]
    assert list(response["content"]) == ["text/event-stream"]
