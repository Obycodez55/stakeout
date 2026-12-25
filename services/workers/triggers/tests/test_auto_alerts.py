import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import Alert, HypePoint, Moment
from stakeout_shared.bus import ALERTS, UNDERSTANDING_HYPE, UNDERSTANDING_MOMENT, publish
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import CaptureSession, Follow, FuserRun, Stream, Trigger, User
from stakeout_shared.db import HypePoint as HypeRow
from stakeout_shared.db import Moment as MomentRow
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings, TriggersSettings
from stakeout_triggers import auto
from stakeout_triggers.auto import AutoAlerts, consume_auto_alerts

pytestmark = pytest.mark.integration

STREAM_ID = "yt:abc123def45"


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
def handler(database: AsyncEngine, redis: Redis, settings: Settings) -> AutoAlerts:
    return AutoAlerts(database, TriggersSettings(), redis, settings.bus)


class Seeded:
    def __init__(self, engine: AsyncEngine, stream: uuid.UUID, run: uuid.UUID) -> None:
        self.engine = engine
        self.stream = stream
        self.run = run

    async def follower(self, **values: Any) -> uuid.UUID:
        async with self.engine.begin() as conn:
            user = await conn.scalar(insert(User).values().returning(User.id))
            assert isinstance(user, uuid.UUID)
            await conn.execute(insert(Follow).values(user_id=user, stream_id=self.stream, **values))
        return user

    async def trigger(self, user: uuid.UUID, status: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(Trigger).values(
                    user_id=user,
                    stream_id=self.stream,
                    text="x",
                    compiled={},
                    compiler_version="v",
                    kind="one_shot",
                    status=status,
                )
            )

    async def moment(self, start: float, end: float, title: str = "Big news") -> Moment:
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    insert(MomentRow)
                    .values(
                        stream_id=self.stream,
                        stream_time_start=start,
                        stream_time_end=end,
                        kind="announcement",
                        title=title,
                        detail="They announced it.",
                        evidence=[{"type": "transcript", "quote": "here it is"}],
                        confidence=0.5,
                        fuser_run_id=self.run,
                    )
                    .returning(MomentRow.id, MomentRow.created_at)
                )
            ).one()
        return Moment(
            moment_id=str(row.id),
            stream_id=STREAM_ID,
            stream_time_start=start,
            stream_time_end=end,
            kind="announcement",
            title=title,
            created_at=row.created_at,
        )

    async def extend(self, moment: Moment, end: float) -> Moment:
        async with self.engine.begin() as conn:
            await conn.execute(
                update(MomentRow)
                .where(MomentRow.id == uuid.UUID(moment.moment_id))
                .values(stream_time_end=end)
            )
        return moment.model_copy(update={"stream_time_end": end})

    async def hype(self, since: int, until: int, **peaks: int) -> HypePoint:
        scores = {int(start.removeprefix("at")): score for start, score in peaks.items()}
        for start in range(since, until, 10):
            score = scores.get(start, 20)
            async with self.engine.begin() as conn:
                await conn.execute(
                    insert(HypeRow).values(
                        stream_id=self.stream,
                        window_start=start,
                        window_end=start + 10,
                        score=score,
                        components={},
                    )
                )
        return HypePoint(
            stream_id=STREAM_ID,
            window_start=start,
            window_end=start + 10,
            score=score,
            created_at=datetime.now(UTC),
        )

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

    async def alerts(self) -> list[Any]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(AlertRow)
                .where(AlertRow.kind == "automatic", AlertRow.title != "earlier")
                .order_by(AlertRow.stream_time)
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
        await conn.execute(
            insert(CaptureSession).values(id="cap-1", stream_id=stream, source="server")
        )
        run = await conn.scalar(
            insert(FuserRun)
            .values(stream_id=stream, capture_id="cap-1", window_last_seq=2)
            .returning(FuserRun.id)
        )
    assert isinstance(stream, uuid.UUID)
    assert isinstance(run, uuid.UUID)
    return Seeded(database, stream, run)


async def published(redis: Redis) -> list[Alert]:
    entries: Any = await redis.xrange(ALERTS)
    return [Alert.model_validate_json(fields[b"data"]) for _, fields in entries]


async def test_a_moment_with_a_hype_peak_of_75_alerts_its_follower(
    seeded: Seeded, handler: AutoAlerts, redis: Redis
) -> None:
    user = await seeded.follower()
    moment = await seeded.moment(605, 625)
    await seeded.hype(590, 640, at620=75)

    await handler.on_moment(moment)

    [alert] = await seeded.alerts()
    assert (alert.user_id, str(alert.moment_id), alert.stream_time) == (user, moment.moment_id, 605)
    assert (alert.title, alert.context, alert.quote) == (
        "Big news",
        "They announced it.",
        "here it is",
    )
    assert alert.deep_link == "https://www.youtube.com/watch?v=abc123def45&t=575s"
    assert alert.decision == {"stage": "auto", "peak_hype": 75}
    assert alert.source_created_at == moment.created_at
    [message] = await published(redis)
    assert (message.alert_id, message.kind) == (str(alert.id), "automatic")


@pytest.mark.parametrize(
    "peaks",
    [{"at610": 74}, {"at590": 99, "at630": 99}],
    ids=["below 75", "only outside the moment"],
)
async def test_a_moment_without_a_hype_peak_over_its_range_does_not_alert(
    seeded: Seeded, handler: AutoAlerts, peaks: dict[str, int]
) -> None:
    await seeded.follower()
    moment = await seeded.moment(605, 625)
    await seeded.hype(590, 640, **peaks)

    await handler.on_moment(moment)

    assert await seeded.alerts() == []


async def test_who_receives_automatic_alerts(seeded: Seeded, handler: AutoAlerts) -> None:
    default = await seeded.follower()
    drafting = await seeded.follower()
    await seeded.trigger(drafting, "draft")
    opted_in = await seeded.follower(auto_alerts=True)
    await seeded.trigger(opted_in, "active")
    with_trigger = await seeded.follower()
    await seeded.trigger(with_trigger, "active")
    await seeded.follower(auto_alerts=False)
    moment = await seeded.moment(605, 625)
    await seeded.hype(590, 640, at610=90)

    await handler.on_moment(moment)

    assert {a.user_id for a in await seeded.alerts()} == {default, drafting, opted_in}


async def test_a_moment_is_decided_once_hype_covers_all_of_it(
    seeded: Seeded, handler: AutoAlerts
) -> None:
    await seeded.follower()
    moment = await seeded.moment(605, 625)
    await seeded.hype(590, 620, at610=90)

    await handler.on_moment(moment)
    assert await seeded.alerts() == []

    await handler.on_point(await seeded.hype(620, 630))
    assert len(await seeded.alerts()) == 1


async def test_only_moments_from_the_last_ten_minutes_are_decided(
    seeded: Seeded, handler: AutoAlerts
) -> None:
    await seeded.follower()
    await seeded.moment(100, 119, title="old")
    await seeded.moment(700, 720, title="recent")

    await handler.on_point(await seeded.hype(90, 730, at100=90, at700=90))

    assert [a.title for a in await seeded.alerts()] == ["recent"]


async def test_a_decided_moment_stays_decided(seeded: Seeded, handler: AutoAlerts) -> None:
    user = await seeded.follower(auto_alerts=False)
    moment = await seeded.moment(605, 625)
    point = await seeded.hype(590, 640, at610=90)
    await handler.on_moment(moment)
    async with seeded.engine.begin() as conn:
        await conn.execute(update(Follow).where(Follow.user_id == user).values(auto_alerts=True))

    await handler.on_point(point)

    assert await seeded.alerts() == []


async def test_an_extended_moment_is_decided_again(seeded: Seeded, handler: AutoAlerts) -> None:
    await seeded.follower()
    moment = await seeded.moment(605, 625)
    await seeded.hype(590, 660, at640=90)
    await handler.on_moment(moment)

    await handler.on_moment(await seeded.extend(moment, 645))

    assert len(await seeded.alerts()) == 1


async def test_an_extension_never_sends_a_second_alert_for_the_moment(
    seeded: Seeded, handler: AutoAlerts, redis: Redis
) -> None:
    await seeded.follower()
    moment = await seeded.moment(605, 625)
    await seeded.hype(590, 660, at610=90)
    await handler.on_moment(moment)

    await handler.on_moment(await seeded.extend(moment, 645))

    assert len(await seeded.alerts()) == 1
    assert len({m.alert_id for m in await published(redis)}) == 1


async def test_a_crash_before_publishing_is_repaired_by_the_redelivery(
    seeded: Seeded, handler: AutoAlerts, redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seeded.follower()
    moment = await seeded.moment(605, 625)
    await seeded.hype(590, 640, at610=90)

    async def crash(*args: Any) -> None:
        raise ConnectionError

    with monkeypatch.context() as patched:
        patched.setattr(auto, "publish_alert", crash)
        with pytest.raises(ConnectionError):
            await handler.on_moment(moment)
    await handler.on_moment(moment)

    [alert] = await seeded.alerts()
    assert [m.alert_id for m in await published(redis)] == [str(alert.id)]


async def test_two_handlers_racing_send_one_alert(seeded: Seeded, handler: AutoAlerts) -> None:
    await seeded.follower()
    moment = await seeded.moment(605, 625)
    point = await seeded.hype(590, 640, at610=90)

    await asyncio.gather(handler.on_moment(moment), handler.on_point(point))

    assert len(await seeded.alerts()) == 1


@pytest.mark.parametrize(("later", "expected"), [(599, 1), (600, 2)])
async def test_at_most_one_automatic_alert_per_ten_minutes(
    seeded: Seeded, handler: AutoAlerts, later: int, expected: int
) -> None:
    await seeded.follower()
    first = await seeded.moment(605, 625)
    await seeded.hype(590, 640, at610=90)
    await handler.on_moment(first)

    second = await seeded.moment(605 + later, 625 + later)
    await seeded.hype(640, 1240, at1210=90)
    await handler.on_moment(second)

    assert len(await seeded.alerts()) == expected


@pytest.mark.parametrize(
    ("earlier", "expected"),
    [
        ([("hype", 2880)], 0),
        ([("hype", 2879)], 1),
        ([("hype", 900), ("hype", 1800), ("hype", 2700)], 1),
        ([("hype", 100), ("hype", 900), ("hype", 1800), ("hype", 2700)], 0),
        ([("trigger", 2000), ("trigger", 2100), ("trigger", 2200), ("trigger", 2300)], 1),
    ],
    ids=["double-up", "after the gap", "under the cap", "hourly cap", "trigger alerts"],
)
async def test_automatic_alerts_share_the_flood_caps(
    seeded: Seeded, handler: AutoAlerts, earlier: list[tuple[str, int]], expected: int
) -> None:
    user = await seeded.follower()
    for kind, stream_time in earlier:
        await seeded.alert(user, kind, stream_time)
    moment = await seeded.moment(3000, 3020)
    await seeded.hype(2990, 3030, at3000=90)

    await handler.on_moment(moment)

    assert len(await seeded.alerts()) == expected


@pytest.mark.parametrize(("at", "sent"), [(481, False), (745, False), (479, True), (746, True)])
async def test_a_trigger_alert_near_the_moment_replaces_the_automatic_one(
    seeded: Seeded, handler: AutoAlerts, at: float, sent: bool
) -> None:
    user = await seeded.follower()
    await seeded.alert(user, "trigger", at)
    moment = await seeded.moment(600, 625)
    await seeded.hype(590, 640, at620=90)

    await handler.on_moment(moment)

    assert bool(await seeded.alerts()) is sent


async def test_the_consume_loops_alert_from_the_bus(
    seeded: Seeded, handler: AutoAlerts, redis: Redis, settings: Settings
) -> None:
    await seeded.follower()
    moment = await seeded.moment(605, 625)
    stop = asyncio.Event()
    loop = asyncio.create_task(consume_auto_alerts(redis, handler, settings, stop, "test"))

    await publish(
        redis, UNDERSTANDING_MOMENT, "Moment", f"{moment.moment_id}:4", moment, settings.bus
    )
    point = await seeded.hype(590, 640, at610=90)
    await publish(
        redis, UNDERSTANDING_HYPE, "HypePoint", f"{STREAM_ID}:hype:630", point, settings.bus
    )

    async with asyncio.timeout(5):
        while not await published(redis):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    stop.set()
    await loop
