import base64
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.db import CaptureSession, Feedback, FuserRun, Moment, Stream, User
from stakeout_shared.settings import Settings

pytestmark = pytest.mark.integration


@pytest.fixture
async def client(settings: Settings, database: AsyncEngine) -> AsyncIterator[AsyncClient]:
    assert settings.auth.jwt_secret is not None
    async with database.begin() as conn:
        user = (await conn.execute(insert(User).returning(User.id))).scalar_one()
    token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as c,
    ):
        yield c


def decode_token(header: str) -> uuid.UUID:
    payload = header.split(".")[1]
    return uuid.UUID(json.loads(base64.urlsafe_b64decode(payload + "==="))["sub"])


async def add_stream(
    database: AsyncEngine, stream_id: str, **fields: Any
) -> tuple[uuid.UUID, uuid.UUID]:
    async with database.begin() as conn:
        pk = await conn.scalar(
            insert(Stream)
            .values(
                stream_id=stream_id, platform="youtube", url="https://x", status="live", **fields
            )
            .returning(Stream.id)
        )
        await conn.execute(
            insert(CaptureSession).values(id=f"cap-{stream_id}", stream_id=pk, source="server")
        )
        run = await conn.scalar(
            insert(FuserRun)
            .values(stream_id=pk, capture_id=f"cap-{stream_id}", window_last_seq=2)
            .returning(FuserRun.id)
        )
    assert isinstance(pk, uuid.UUID)
    assert isinstance(run, uuid.UUID)
    return pk, run


async def add_moment(
    database: AsyncEngine, pk: uuid.UUID, run: uuid.UUID, start: float, title: str, **fields: Any
) -> uuid.UUID:
    async with database.begin() as conn:
        moment_id = await conn.scalar(
            insert(Moment)
            .values(
                **{
                    "stream_id": pk,
                    "stream_time_start": start,
                    "stream_time_end": start + 5,
                    "kind": "statement",
                    "title": title,
                    "detail": "",
                    "evidence": [],
                    "confidence": 0.5,
                    "fuser_run_id": run,
                    **fields,
                }
            )
            .returning(Moment.id)
        )
    assert isinstance(moment_id, uuid.UUID)
    return moment_id


async def test_the_timeline_lists_moments_with_evidence_and_a_deep_link(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(
        database, "yt:4t4AQ15yj1M", broadcast_started_at=datetime(2026, 12, 8, tzinfo=UTC)
    )
    evidence = [
        {
            "type": "transcript",
            "capture_id": "cap-yt:4t4AQ15yj1M",
            "seq": 7,
            "stream_time": 35.0,
            "quote": "words 7",
        }
    ]
    moment_id = await add_moment(
        database, pk, run, 125.5, "Big news", detail="Said it.", evidence=evidence, confidence=0.8
    )

    response = await client.get(f"/v1/streams/{pk}/timeline")

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "id": str(moment_id),
                "kind": "statement",
                "title": "Big news",
                "detail": "Said it.",
                "stream_time_start": 125.5,
                "stream_time_end": 130.5,
                "confidence": 0.8,
                "evidence": evidence,
                "deep_link": "https://www.youtube.com/watch?v=4t4AQ15yj1M&t=95s",
                "hype": None,
                "my_rating": None,
            }
        ],
        "next_cursor": None,
    }


async def test_a_stream_without_moments_has_an_empty_timeline(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, _ = await add_stream(database, "yt:4t4AQ15yj1M")
    assert (await client.get(f"/v1/streams/{pk}/timeline")).json() == {
        "items": [],
        "next_cursor": None,
    }


async def test_pages_run_oldest_first_and_follow_the_cursor(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    other, other_run = await add_stream(database, "yt:other")
    await add_moment(database, other, other_run, 0.0, "Not ours")
    for start in (30.0, 10.0, 20.0, 20.0, 40.0):
        await add_moment(database, pk, run, start, f"at {start}")

    first = (await client.get(f"/v1/streams/{pk}/timeline", params={"limit": 2})).json()
    second = (
        await client.get(
            f"/v1/streams/{pk}/timeline", params={"limit": 2, "cursor": first["next_cursor"]}
        )
    ).json()
    last = (
        await client.get(
            f"/v1/streams/{pk}/timeline", params={"limit": 2, "cursor": second["next_cursor"]}
        )
    ).json()

    starts = [[i["stream_time_start"] for i in page["items"]] for page in (first, second, last)]
    assert starts == [[10.0, 20.0], [20.0, 30.0], [40.0]]
    ids = [i["id"] for page in (first, second, last) for i in page["items"]]
    assert len(set(ids)) == 5
    assert last["next_cursor"] is None


async def test_a_page_that_ends_exactly_at_the_last_moment_has_no_next_cursor(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    for start in (1.0, 2.0):
        await add_moment(database, pk, run, start, "x")
    page = (await client.get(f"/v1/streams/{pk}/timeline", params={"limit": 2})).json()
    assert len(page["items"]) == 2
    assert page["next_cursor"] is None


async def test_replay_moments_link_to_their_origin_with_the_start_offset(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(
        database, "replay:clip:run1", origin_stream_id="yt:4t4AQ15yj1M", start_offset=600.0
    )
    synthetic, synthetic_run = await add_stream(database, "replay:synthetic:run1")
    await add_moment(database, pk, run, 30.0, "x")
    await add_moment(database, synthetic, synthetic_run, 30.0, "x")

    [item] = (await client.get(f"/v1/streams/{pk}/timeline")).json()["items"]
    [plain] = (await client.get(f"/v1/streams/{synthetic}/timeline")).json()["items"]

    assert item["deep_link"] == "https://www.youtube.com/watch?v=4t4AQ15yj1M&t=600s"
    assert plain["deep_link"] is None


async def test_moments_of_streams_without_a_known_start_link_without_a_timestamp(
    client: AsyncClient, database: AsyncEngine
) -> None:
    live, live_run = await add_stream(database, "yt:4t4AQ15yj1M")
    replay, replay_run = await add_stream(
        database, "replay:clip:run1", origin_stream_id="yt:4t4AQ15yj1M", start_offset=None
    )
    await add_moment(database, live, live_run, 30.0, "x")
    await add_moment(database, replay, replay_run, 30.0, "x")

    [a] = (await client.get(f"/v1/streams/{live}/timeline")).json()["items"]
    [b] = (await client.get(f"/v1/streams/{replay}/timeline")).json()["items"]

    assert a["deep_link"] == b["deep_link"] == "https://www.youtube.com/watch?v=4t4AQ15yj1M"


@pytest.mark.parametrize("limit", ["0", "101", "abc"])
async def test_a_limit_outside_1_to_100_is_rejected(
    client: AsyncClient, database: AsyncEngine, limit: str
) -> None:
    pk, _ = await add_stream(database, "yt:4t4AQ15yj1M")
    response = await client.get(f"/v1/streams/{pk}/timeline", params={"limit": limit})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REQUEST_INVALID"


async def test_a_malformed_cursor_is_rejected(client: AsyncClient, database: AsyncEngine) -> None:
    pk, _ = await add_stream(database, "yt:4t4AQ15yj1M")
    response = await client.get(f"/v1/streams/{pk}/timeline", params={"cursor": "garbage"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REQUEST_INVALID"


async def test_an_unknown_stream_is_404(client: AsyncClient, database: AsyncEngine) -> None:
    missing = uuid.uuid4()
    response = await client.get(f"/v1/streams/{missing}/timeline")
    assert response.status_code == 404
    assert response.json() == {
        "error": {
            "code": "STREAM_NOT_FOUND",
            "message": "There's no stream with that id.",
            "details": {"id": str(missing)},
        }
    }


async def test_newest_first_pages_follow_the_cursor_downwards(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    for start in (30.0, 10.0, 20.0, 20.0, 40.0):
        await add_moment(database, pk, run, start, f"at {start}")
    url = f"/v1/streams/{pk}/timeline"

    pages = [(await client.get(url, params={"order": "desc", "limit": 2})).json()]
    while cursor := pages[-1]["next_cursor"]:
        params = {"order": "desc", "limit": 2, "cursor": cursor}
        pages.append((await client.get(url, params=params)).json())

    starts = [[i["stream_time_start"] for i in page["items"]] for page in pages]
    assert starts == [[40.0, 30.0], [20.0, 20.0], [10.0]]
    tied = [i["id"] for i in pages[1]["items"]]
    assert tied == sorted(tied, reverse=True)


@pytest.mark.parametrize(("order", "expected"), [("desc", [20.0, 10.0]), ("asc", [20.0, 30.0])])
async def test_a_page_can_start_at_a_stream_time(
    client: AsyncClient, database: AsyncEngine, order: str, expected: list[float]
) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    for start in (10.0, 20.0, 30.0):
        await add_moment(database, pk, run, start, "x")
    url = f"/v1/streams/{pk}/timeline"

    page = (await client.get(url, params={"order": order, "start_at": 20})).json()

    assert [i["stream_time_start"] for i in page["items"]] == expected


@pytest.mark.parametrize("params", [{"order": "newest"}, {"start_at": "-1"}])
async def test_a_bad_order_or_start_is_rejected(
    client: AsyncClient, database: AsyncEngine, params: dict[str, str]
) -> None:
    pk, _ = await add_stream(database, "yt:4t4AQ15yj1M")
    response = await client.get(f"/v1/streams/{pk}/timeline", params=params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REQUEST_INVALID"


async def test_items_carry_only_the_callers_own_vote(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    liked = await add_moment(database, pk, run, 1.0, "liked")
    disliked = await add_moment(database, pk, run, 2.0, "disliked")
    theirs = await add_moment(database, pk, run, 3.0, "theirs")
    caller = decode_token(client.headers["Authorization"])
    async with database.begin() as conn:
        other = await conn.scalar(insert(User).returning(User.id))
        votes = [(caller, liked, 1), (caller, disliked, -1), (other, theirs, 1)]
        for user_id, moment_id, rating in votes:
            await conn.execute(
                insert(Feedback).values(
                    user_id=user_id, moment_id=moment_id, rating=rating, channel="web"
                )
            )

    items = (await client.get(f"/v1/streams/{pk}/timeline")).json()["items"]

    assert [i["my_rating"] for i in items] == [1, -1, None]


async def moment_votes(database: AsyncEngine) -> set[tuple[uuid.UUID | None, uuid.UUID, int, str]]:
    async with database.connect() as conn:
        rows = await conn.execute(
            select(Feedback.moment_id, Feedback.user_id, Feedback.rating, Feedback.channel)
        )
        return {(row[0], row[1], row[2], row[3]) for row in rows}


async def test_a_vote_on_a_moment_is_stored_changed_and_cleared(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    moment_id = await add_moment(database, pk, run, 1.0, "x")
    caller = decode_token(client.headers["Authorization"])

    async def vote(rating: int) -> Any:
        response = await client.post(f"/v1/moments/{moment_id}/feedback", json={"rating": rating})
        assert response.status_code == 200
        [item] = (await client.get(f"/v1/streams/{pk}/timeline")).json()["items"]
        assert response.json() == {"moment_id": str(moment_id), "rating": item["my_rating"]}
        return item["my_rating"]

    assert await vote(1) == 1
    assert await moment_votes(database) == {(moment_id, caller, 1, "web")}
    assert await vote(-1) == -1
    assert await vote(-1) == -1
    assert await moment_votes(database) == {(moment_id, caller, -1, "web")}
    assert await vote(0) is None
    assert await vote(0) is None
    assert await moment_votes(database) == set()


async def test_voting_leaves_other_users_votes_alone(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    moment_id = await add_moment(database, pk, run, 1.0, "x")
    caller = decode_token(client.headers["Authorization"])
    async with database.begin() as conn:
        other = await conn.scalar(insert(User).returning(User.id))
        await conn.execute(
            insert(Feedback).values(user_id=other, moment_id=moment_id, rating=1, channel="web")
        )
    url = f"/v1/moments/{moment_id}/feedback"

    await client.post(url, json={"rating": -1})
    assert await moment_votes(database) == {
        (moment_id, other, 1, "web"),
        (moment_id, caller, -1, "web"),
    }

    await client.post(url, json={"rating": 0})
    assert await moment_votes(database) == {(moment_id, other, 1, "web")}


@pytest.mark.parametrize("rating", [1, 0])
async def test_a_vote_on_an_unknown_moment_is_404(client: AsyncClient, rating: int) -> None:
    missing = uuid.uuid4()
    response = await client.post(f"/v1/moments/{missing}/feedback", json={"rating": rating})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MOMENT_NOT_FOUND"


@pytest.mark.parametrize("body", [{"rating": 2}, {}])
async def test_a_rating_other_than_up_down_or_clear_is_rejected(
    client: AsyncClient, database: AsyncEngine, body: dict[str, int]
) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    moment_id = await add_moment(database, pk, run, 1.0, "x")
    response = await client.post(f"/v1/moments/{moment_id}/feedback", json=body)
    assert response.status_code == 422
    assert await moment_votes(database) == set()


async def test_voting_needs_a_token(client: AsyncClient, database: AsyncEngine) -> None:
    pk, run = await add_stream(database, "yt:4t4AQ15yj1M")
    moment_id = await add_moment(database, pk, run, 1.0, "x")
    del client.headers["Authorization"]
    response = await client.post(f"/v1/moments/{moment_id}/feedback", json={"rating": 1})
    assert response.status_code == 401
