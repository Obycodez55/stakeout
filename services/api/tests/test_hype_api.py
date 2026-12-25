import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.db import CaptureSession, FuserRun, HypePoint, Moment, Stream, User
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


async def add_stream(database: AsyncEngine, stream_id: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with database.begin() as conn:
        pk = await conn.scalar(
            insert(Stream)
            .values(stream_id=stream_id, platform="youtube", url="https://x", status="live")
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


async def add_points(database: AsyncEngine, pk: uuid.UUID, scores: dict[int, int]) -> None:
    async with database.begin() as conn:
        await conn.execute(
            insert(HypePoint),
            [
                {
                    "stream_id": pk,
                    "window_start": start,
                    "window_end": start + 10,
                    "score": score,
                    "components": {"chat_rate": {"raw": 1.0, "z": 1.0, "weight": 1.0}},
                }
                for start, score in scores.items()
            ],
        )


async def add_moment(
    database: AsyncEngine, pk: uuid.UUID, run: uuid.UUID, start: float, end: float
) -> uuid.UUID:
    async with database.begin() as conn:
        moment_id = await conn.scalar(
            insert(Moment)
            .values(
                stream_id=pk,
                stream_time_start=start,
                stream_time_end=end,
                kind="statement",
                title=f"at {start}",
                detail="",
                evidence=[],
                confidence=0.5,
                fuser_run_id=run,
            )
            .returning(Moment.id)
        )
    assert isinstance(moment_id, uuid.UUID)
    return moment_id


async def test_hype_lists_points_ascending_with_only_the_public_fields(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, _ = await add_stream(database, "yt:a")
    other, _ = await add_stream(database, "yt:b")
    await add_points(database, pk, {20: 80, 0: 10, 10: 40})
    await add_points(database, other, {0: 99})

    response = await client.get(f"/v1/streams/{pk}/hype")

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {"window_start": 0, "window_end": 10, "score": 10},
            {"window_start": 10, "window_end": 20, "score": 40},
            {"window_start": 20, "window_end": 30, "score": 80},
        ]
    }


async def test_hype_for_a_stream_without_points_is_empty(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, _ = await add_stream(database, "yt:a")
    assert (await client.get(f"/v1/streams/{pk}/hype")).json() == {"items": []}


async def test_hype_range_keeps_the_windows_that_overlap_it(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, _ = await add_stream(database, "yt:a")
    await add_points(database, pk, {i * 10: i for i in range(10)})

    response = await client.get(f"/v1/streams/{pk}/hype", params={"from": 25, "to": 50})
    assert [i["window_start"] for i in response.json()["items"]] == [20, 30, 40]

    response = await client.get(f"/v1/streams/{pk}/hype", params={"from": 60})
    assert [i["window_start"] for i in response.json()["items"]] == [60, 70, 80, 90]

    response = await client.get(f"/v1/streams/{pk}/hype", params={"to": 20})
    assert [i["window_start"] for i in response.json()["items"]] == [0, 10]


async def test_hype_for_an_unknown_stream_is_a_404(client: AsyncClient) -> None:
    response = await client.get(f"/v1/streams/{uuid.uuid4()}/hype")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "STREAM_NOT_FOUND"


async def test_hype_refuses_more_than_two_thousand_points(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, _ = await add_stream(database, "yt:a")
    await add_points(database, pk, {i * 10: i % 100 for i in range(2001)})

    refused = await client.get(f"/v1/streams/{pk}/hype")
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "REQUEST_INVALID"

    ok = await client.get(f"/v1/streams/{pk}/hype", params={"to": 20000})
    assert ok.status_code == 200
    assert len(ok.json()["items"]) == 2000


async def test_hype_rejects_a_bad_range(client: AsyncClient, database: AsyncEngine) -> None:
    pk, _ = await add_stream(database, "yt:a")
    response = await client.get(f"/v1/streams/{pk}/hype", params={"from": "x"})
    assert response.status_code == 422


async def test_timeline_items_carry_the_highest_hype_over_their_range(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:a")
    await add_points(database, pk, {0: 20, 10: 90, 20: 55, 30: 30})
    inside = await add_moment(database, pk, run, 12.0, 14.0)
    spanning = await add_moment(database, pk, run, 5.0, 25.0)
    after_end = await add_moment(database, pk, run, 31.0, 33.0)
    uncovered = await add_moment(database, pk, run, 100.0, 105.0)

    items = (await client.get(f"/v1/streams/{pk}/timeline")).json()["items"]

    hype = {item["id"]: item["hype"] for item in items}
    assert hype == {
        str(inside): 90,
        str(spanning): 90,
        str(after_end): 30,
        str(uncovered): None,
    }


async def test_timeline_hype_is_null_without_any_points(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:a")
    await add_moment(database, pk, run, 1.0, 2.0)
    items = (await client.get(f"/v1/streams/{pk}/timeline")).json()["items"]
    assert items[0]["hype"] is None


async def test_a_moment_touching_a_window_edge_only_gets_the_window_it_is_in(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, run = await add_stream(database, "yt:a")
    await add_points(database, pk, {0: 20, 10: 90})
    moment = await add_moment(database, pk, run, 4.0, 10.0)
    items: Any = (await client.get(f"/v1/streams/{pk}/timeline")).json()["items"]
    assert {i["id"]: i["hype"] for i in items} == {str(moment): 20}


async def test_hype_buckets_carry_the_highest_score_and_the_bucket_bounds(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, _ = await add_stream(database, "yt:a")
    await add_points(database, pk, {0: 10, 10: 90, 20: 40, 30: 5, 70: 60})

    response = await client.get(f"/v1/streams/{pk}/hype", params={"bucket": 30})

    assert response.json() == {
        "items": [
            {"window_start": 0, "window_end": 30, "score": 90},
            {"window_start": 30, "window_end": 60, "score": 5},
            {"window_start": 60, "window_end": 90, "score": 60},
        ]
    }


async def test_a_twelve_hour_stream_fits_in_one_bucketed_request(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, _ = await add_stream(database, "yt:a")
    await add_points(database, pk, {i * 10: i % 100 for i in range(12 * 360)})

    response = await client.get(f"/v1/streams/{pk}/hype", params={"bucket": 50})

    assert response.status_code == 200
    assert len(response.json()["items"]) == 864


@pytest.mark.parametrize("bucket", [0, 5, 15, 610])
async def test_hype_refuses_a_bucket_that_is_not_a_step_of_ten_up_to_ten_minutes(
    client: AsyncClient, database: AsyncEngine, bucket: int
) -> None:
    pk, _ = await add_stream(database, "yt:a")
    response = await client.get(f"/v1/streams/{pk}/hype", params={"bucket": bucket})
    assert response.status_code == 422


async def test_a_stream_says_where_its_hype_ends(
    client: AsyncClient, database: AsyncEngine
) -> None:
    pk, _ = await add_stream(database, "yt:a")
    assert (await client.get(f"/v1/streams/{pk}")).json()["hype_end"] is None

    await add_points(database, pk, {0: 10, 500: 20})

    assert (await client.get(f"/v1/streams/{pk}")).json()["hype_end"] == 510
