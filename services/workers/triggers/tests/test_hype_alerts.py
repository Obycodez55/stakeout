import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import Alert, HypePoint
from stakeout_shared.bus import ALERTS, UNDERSTANDING_HYPE, publish
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import ChatWindow, Follow, Stream, User
from stakeout_shared.db import HypePoint as HypeRow
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings, TriggersSettings
from stakeout_triggers.hype import HypeAlerts, consume_hype_alerts

pytestmark = pytest.mark.integration

STREAM_ID = "yt:abc123def45"


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
def handler(database: AsyncEngine, redis: Redis, settings: Settings) -> HypeAlerts:
    return HypeAlerts(database, TriggersSettings(), redis, settings.bus)


class Seeded:
    def __init__(self, engine: AsyncEngine, stream: uuid.UUID) -> None:
        self.engine = engine
        self.stream = stream

    async def follower(self, **values: Any) -> uuid.UUID:
        async with self.engine.begin() as conn:
            user = await conn.scalar(insert(User).values().returning(User.id))
            assert isinstance(user, uuid.UUID)
            await conn.execute(insert(Follow).values(user_id=user, stream_id=self.stream, **values))
        return user

    async def point(self, window_start: int, score: int) -> HypePoint:
        async with self.engine.begin() as conn:
            created = await conn.scalar(
                insert(HypeRow)
                .values(
                    stream_id=self.stream,
                    window_start=window_start,
                    window_end=window_start + 10,
                    score=score,
                    components={},
                )
                .returning(HypeRow.created_at)
            )
        assert isinstance(created, datetime)
        return HypePoint(
            stream_id=STREAM_ID,
            window_start=window_start,
            window_end=window_start + 10,
            score=score,
            created_at=created,
        )

    async def quiet(self, until: int, *, since: int | None = None, score: int = 20) -> None:
        for start in range(until - 180 if since is None else since, until, 10):
            await self.point(start, score)

    async def rise(self, at: int, score: int = 90) -> HypePoint:
        await self.quiet(at)
        return await self.point(at, score)

    async def alert(self, user: uuid.UUID, kind: str, stream_time: float) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(AlertRow).values(
                    user_id=user,
                    stream_id=self.stream,
                    kind=kind,
                    stream_time=stream_time,
                    title="earlier",
                    decision={},
                    source_created_at=datetime.now(UTC),
                )
            )

    async def alerts(self, kind: str = "hype") -> list[Any]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(AlertRow).where(AlertRow.kind == kind).order_by(AlertRow.stream_time)
            )
            return list(rows)


@pytest.fixture
async def seeded(database: AsyncEngine) -> Seeded:
    async with database.begin() as conn:
        stream = await conn.scalar(
            insert(Stream)
            .values(
                stream_id=STREAM_ID,
                platform="youtube",
                url="https://x",
                status="live",
                broadcast_started_at=datetime.now(UTC),
            )
            .returning(Stream.id)
        )
    assert isinstance(stream, uuid.UUID)
    return Seeded(database, stream)


async def published(redis: Redis) -> list[Alert]:
    entries: Any = await redis.xrange(ALERTS)
    return [Alert.model_validate_json(fields[b"data"]) for _, fields in entries]


async def test_a_sharp_rise_alerts_every_follower_with_hype_alerts_on(
    database: AsyncEngine, seeded: Seeded, handler: HypeAlerts, redis: Redis
) -> None:
    on = await seeded.follower()
    await seeded.follower(hype_alerts=False)
    point = await seeded.rise(600, 80)
    async with database.begin() as conn:
        await conn.execute(
            insert(ChatWindow).values(
                stream_id=seeded.stream,
                window_start=600,
                window_end=610,
                chat_available=True,
                message_count=30,
                unique_authors=9,
                emote_count=12,
                top_tokens=[{"token": "goal", "count": 9}, {"token": "wow", "count": 4}],
                top_emotes=[{"emote": "KEKW", "count": 12}],
                sample=[],
                source="youtube",
            )
        )

    await handler.on_point(point)

    [alert] = await seeded.alerts()
    assert (alert.user_id, alert.stream_time, alert.hype_window_start) == (on, 600.0, 600)
    assert alert.title == "Should I tune in?"
    assert alert.context == "The hype just jumped. Chat: KEKW, goal, wow"
    assert alert.deep_link == "https://www.youtube.com/watch?v=abc123def45&t=570s"
    assert alert.decision == {"stage": "hype", "score": 80}
    assert alert.source_created_at == point.created_at
    [message] = await published(redis)
    assert (message.alert_id, message.kind) == (str(alert.id), "hype")


@pytest.mark.parametrize(
    ("score", "loudest_before"),
    [(79, 20), (95, 50)],
    ids=["not high enough", "not quiet before"],
)
async def test_only_a_sharp_rise_alerts(
    seeded: Seeded, handler: HypeAlerts, score: int, loudest_before: int
) -> None:
    await seeded.follower()
    await seeded.point(420, loudest_before)
    await seeded.quiet(600, since=430)

    await handler.on_point(await seeded.point(600, score))

    assert await seeded.alerts() == []


async def test_a_loud_point_older_than_three_minutes_does_not_count(
    seeded: Seeded, handler: HypeAlerts
) -> None:
    await seeded.follower()
    await seeded.point(410, 99)

    await handler.on_point(await seeded.rise(600))

    assert len(await seeded.alerts()) == 1


async def test_nothing_alerts_before_there_are_three_minutes_of_points(
    seeded: Seeded, handler: HypeAlerts
) -> None:
    await seeded.follower()
    await seeded.quiet(170, since=0)

    await handler.on_point(await seeded.point(170, 95))
    assert await seeded.alerts() == []

    await handler.on_point(await seeded.point(180, 20))
    assert await seeded.alerts() == []


async def test_a_redelivered_point_republishes_the_same_alert(
    seeded: Seeded, handler: HypeAlerts, redis: Redis
) -> None:
    await seeded.follower()
    point = await seeded.rise(600)

    await handler.on_point(point)
    await handler.on_point(point)

    assert len(await seeded.alerts()) == 1
    assert len({m.alert_id for m in await published(redis)}) == 1
    assert len(await published(redis)) == 2


@pytest.mark.parametrize(("later", "expected"), [(890, 1), (900, 2)])
async def test_at_most_one_hype_alert_per_fifteen_minutes(
    seeded: Seeded, handler: HypeAlerts, later: int, expected: int
) -> None:
    await seeded.follower()
    await handler.on_point(await seeded.rise(600))

    await handler.on_point(await seeded.rise(600 + later))

    assert len(await seeded.alerts()) == expected


@pytest.mark.parametrize(("offset", "expected"), [(-120, 0), (120, 0), (-121, 1), (121, 1)])
async def test_a_hype_alert_is_dropped_within_two_minutes_of_an_automatic_one(
    seeded: Seeded, handler: HypeAlerts, offset: int, expected: int
) -> None:
    user = await seeded.follower()
    await seeded.alert(user, "automatic", 3000 + offset)

    await handler.on_point(await seeded.rise(3000))

    assert len(await seeded.alerts()) == expected


@pytest.mark.parametrize(
    ("earlier", "expected"),
    [
        ([500, 1200, 1900, 2600], 0),
        ([500, 1200, 1900], 1),
        ([0, 1200, 1900, 2600], 1),
        # Automatic alerts land late, so some stored ones are ahead of the point.
        ([2600, 3200, 3900, 4600], 0),
    ],
)
async def test_at_most_four_hype_and_automatic_alerts_per_stream_hour(
    seeded: Seeded, handler: HypeAlerts, earlier: list[int], expected: int
) -> None:
    user = await seeded.follower()
    for stream_time in earlier:
        await seeded.alert(user, "automatic", stream_time)

    await handler.on_point(await seeded.rise(3600))

    assert len(await seeded.alerts()) == expected


async def test_trigger_alerts_and_other_users_alerts_do_not_count(
    seeded: Seeded, handler: HypeAlerts
) -> None:
    user = await seeded.follower()
    other = await seeded.follower(hype_alerts=False)
    for stream_time in (500, 1200, 1900, 2600, 2990):
        await seeded.alert(user, "trigger", stream_time)
        await seeded.alert(other, "automatic", stream_time)

    await handler.on_point(await seeded.rise(3000))

    assert [a.user_id for a in await seeded.alerts()] == [user]


async def test_the_consume_loop_alerts_from_the_bus(
    database: AsyncEngine,
    seeded: Seeded,
    handler: HypeAlerts,
    redis: Redis,
    settings: Settings,
) -> None:
    await seeded.follower()
    point = await seeded.rise(600)
    stop = asyncio.Event()
    loop = asyncio.create_task(consume_hype_alerts(redis, handler, settings, stop, "test"))

    await publish(
        redis,
        UNDERSTANDING_HYPE,
        "HypePoint",
        f"{STREAM_ID}:hype:600",
        point,
        settings.bus,
    )

    async with asyncio.timeout(5):
        while not await published(redis):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    stop.set()
    await loop
