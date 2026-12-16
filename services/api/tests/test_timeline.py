import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.db import CaptureSession, FuserRun, Moment, Stream, User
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
