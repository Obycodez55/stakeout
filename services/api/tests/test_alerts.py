import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.db import Alert, Feedback, Stream, User
from stakeout_shared.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]


async def new_user(database: AsyncEngine) -> uuid.UUID:
    async with database.begin() as conn:
        return (await conn.execute(insert(User).returning(User.id))).scalar_one()


async def new_stream(database: AsyncEngine, stream_id: str) -> uuid.UUID:
    async with database.begin() as conn:
        statement = insert(Stream).values(
            stream_id=stream_id, platform="youtube", url="https://x", status="live"
        )
        return (await conn.execute(statement.returning(Stream.id))).scalar_one()


async def new_alert(
    database: AsyncEngine, user: uuid.UUID, stream: uuid.UUID, title: str
) -> uuid.UUID:
    async with database.begin() as conn:
        statement = insert(Alert).values(
            user_id=user,
            stream_id=stream,
            kind="trigger",
            stream_time=12.5,
            title=title,
            context="because",
            quote="said",
            deep_link="https://x",
            decision={"stage": "verifier", "confidence": 0.9},
            source_created_at=datetime.now(UTC),
        )
        return (await conn.execute(statement.returning(Alert.id))).scalar_one()


@pytest.fixture
async def user(database: AsyncEngine) -> uuid.UUID:
    return await new_user(database)


@pytest.fixture
async def client(settings: Settings, user: uuid.UUID) -> AsyncIterator[AsyncClient]:
    app = create_app(settings)
    assert settings.auth.jwt_secret is not None
    token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as c,
    ):
        yield c


async def test_a_user_lists_only_their_alerts_newest_first_in_pages(
    client: AsyncClient, database: AsyncEngine, user: uuid.UUID
) -> None:
    stream = await new_stream(database, "yt:one")
    first = await new_alert(database, user, stream, "first")
    second = await new_alert(database, user, stream, "second")
    third = await new_alert(database, user, stream, "third")
    await new_alert(database, await new_user(database), stream, "someone else's")

    page = (await client.get("/v1/alerts", params={"limit": 2})).json()

    assert [a["id"] for a in page["items"]] == [str(third), str(second)]
    item = page["items"][0]
    assert {k: item[k] for k in ("stream_id", "kind", "stream_time", "title", "context")} == {
        "stream_id": str(stream),
        "kind": "trigger",
        "stream_time": 12.5,
        "title": "third",
        "context": "because",
    }
    assert (item["quote"], item["deep_link"]) == ("said", "https://x")
    assert item["decision"] == {"stage": "verifier", "confidence": 0.9}
    assert item["source_created_at"] and item["created_at"]

    rest = (await client.get("/v1/alerts", params={"cursor": page["next_cursor"]})).json()
    assert ([a["id"] for a in rest["items"]], rest["next_cursor"]) == ([str(first)], None)


async def test_a_quiet_alert_is_listed_and_marked(
    client: AsyncClient, database: AsyncEngine, user: uuid.UUID
) -> None:
    stream = await new_stream(database, "yt:one")
    loud = await new_alert(database, user, stream, "loud")
    quiet = await new_alert(database, user, stream, "quiet")
    async with database.begin() as conn:
        await conn.execute(update(Alert).where(Alert.id == quiet).values(quiet=True))

    items = (await client.get("/v1/alerts")).json()["items"]

    assert {a["id"]: a["quiet"] for a in items} == {str(quiet): True, str(loud): False}


async def test_alerts_filter_by_stream(
    client: AsyncClient, database: AsyncEngine, user: uuid.UUID
) -> None:
    one = await new_stream(database, "yt:one")
    two = await new_stream(database, "yt:two")
    await new_alert(database, user, one, "one")
    wanted = await new_alert(database, user, two, "two")

    response = await client.get("/v1/alerts", params={"stream_id": str(two)})

    assert [a["id"] for a in response.json()["items"]] == [str(wanted)]


async def test_a_bad_cursor_is_refused(client: AsyncClient) -> None:
    response = await client.get("/v1/alerts", params={"cursor": "nonsense"})

    assert (response.status_code, response.json()["error"]["code"]) == (422, "REQUEST_INVALID")


async def test_listing_alerts_needs_a_token(client: AsyncClient) -> None:
    response = await client.get("/v1/alerts", headers={"Authorization": ""})

    assert response.status_code == 401


async def votes(database: AsyncEngine) -> list[tuple[object, ...]]:
    async with database.connect() as conn:
        rows = await conn.execute(
            select(Feedback.user_id, Feedback.alert_id, Feedback.rating, Feedback.channel)
        )
        return [tuple(row) for row in rows]


async def test_changing_a_vote_updates_the_one_feedback_row(
    client: AsyncClient, database: AsyncEngine, user: uuid.UUID
) -> None:
    stream = await new_stream(database, "yt:one")
    alert = await new_alert(database, user, stream, "one")

    up = await client.post(f"/v1/alerts/{alert}/feedback", json={"rating": 1})
    assert (up.status_code, up.json()) == (200, {"alert_id": str(alert), "rating": 1})
    assert await votes(database) == [(user, alert, 1, "telegram")]

    down = await client.post(f"/v1/alerts/{alert}/feedback", json={"rating": -1})
    assert down.json()["rating"] == -1
    assert await votes(database) == [(user, alert, -1, "telegram")]


async def test_only_the_alerts_owner_can_vote(client: AsyncClient, database: AsyncEngine) -> None:
    stream = await new_stream(database, "yt:one")
    theirs = await new_alert(database, await new_user(database), stream, "theirs")

    for alert in (theirs, uuid.uuid4()):
        response = await client.post(f"/v1/alerts/{alert}/feedback", json={"rating": 1})
        assert (response.status_code, response.json()["error"]["code"]) == (404, "ALERT_NOT_FOUND")
    assert await votes(database) == []


async def test_a_vote_records_the_channel_it_came_from(
    client: AsyncClient, database: AsyncEngine, user: uuid.UUID
) -> None:
    stream = await new_stream(database, "yt:one")
    alert = await new_alert(database, user, stream, "one")
    path = f"/v1/alerts/{alert}/feedback"

    await client.post(path, json={"rating": 1, "channel": "web"})
    assert await votes(database) == [(user, alert, 1, "web")]

    await client.post(path, json={"rating": 1})
    assert await votes(database) == [(user, alert, 1, "telegram")]

    refused = await client.post(path, json={"rating": 1, "channel": "carrier-pigeon"})
    assert refused.status_code == 422


@pytest.mark.parametrize("rating", [0, 2, "up"])
async def test_a_rating_is_one_or_minus_one(client: AsyncClient, rating: object) -> None:
    response = await client.post(f"/v1/alerts/{uuid.uuid4()}/feedback", json={"rating": rating})

    assert response.status_code == 422
