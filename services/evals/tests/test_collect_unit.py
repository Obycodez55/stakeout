import json
from typing import Any

import httpx
import pytest

from stakeout_evals.collect import (
    NotReadyError,
    check_health,
    fetch_hype,
    fetch_moments,
    hype_complete,
)
from stakeout_shared.settings import HypeSettings

HYPE = HypeSettings()

TOKEN = "eval-token"
STREAM = "0197f7a0-0000-7000-8000-000000000001"


def client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://api")


def moment(n: int) -> dict[str, Any]:
    return {
        "id": f"m{n}",
        "kind": "scene",
        "title": f"T{n}",
        "detail": f"D{n}",
        "stream_time_start": float(n),
        "stream_time_end": n + 1.0,
        "confidence": 0.9,
        "evidence": [
            {"type": "transcript", "capture_id": "c", "seq": n, "stream_time": 0, "quote": f"Q{n}"}
        ],
        "deep_link": None,
    }


async def test_moments_are_collected_across_pages() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        seen.append(str(request.url.params.get("cursor")))
        if request.url.params.get("cursor") is None:
            return httpx.Response(200, json={"items": [moment(1), moment(2)], "next_cursor": "c2"})
        return httpx.Response(200, json={"items": [moment(3)], "next_cursor": None})

    async with client(handler) as http:
        moments = await fetch_moments(http, STREAM, TOKEN)

    assert [m.id for m in moments] == ["m1", "m2", "m3"]
    assert moments[0].quotes == ["Q1"]
    assert moments[0].title == "T1"
    assert seen == ["None", "c2"]


def point(n: int, score: int = 10) -> dict[str, Any]:
    return {"window_start": n * 10, "window_end": n * 10 + 10, "score": score}


async def test_hype_points_are_fetched() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/streams/{STREAM}/hype"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        return httpx.Response(200, json={"items": [point(0), point(1, 80)]})

    async with client(handler) as http:
        hype = await fetch_hype(http, STREAM, TOKEN)

    assert hype.available
    assert [p.score for p in hype.points] == [10, 80]


async def test_a_missing_hype_route_is_reported_not_raised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"error": {"code": "NOT_FOUND", "message": "Not Found.", "details": {}}}
        )

    async with client(handler) as http:
        hype = await fetch_hype(http, STREAM, TOKEN)

    assert not hype.available
    assert hype.reason is not None and "/hype" in hype.reason


async def test_a_missing_stream_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"error": {"code": "STREAM_NOT_FOUND", "message": "x", "details": {}}}
        )

    async with client(handler) as http:
        with pytest.raises(httpx.HTTPStatusError):
            await fetch_hype(http, STREAM, TOKEN)


def test_hype_is_complete_once_the_last_full_window_has_a_point() -> None:
    def points(last_end: float | None) -> list[Any]:
        from stakeout_evals.report import HypeRecord

        return (
            []
            if last_end is None
            else [HypeRecord(window_start=last_end - 10, window_end=last_end, score=5)]
        )

    assert hype_complete(available=True, duration_s=300.0, points=points(None), hype=HYPE) is False
    assert hype_complete(available=True, duration_s=300.0, points=points(290.0), hype=HYPE) is False
    assert hype_complete(available=True, duration_s=300.0, points=points(300.0), hype=HYPE) is True
    assert hype_complete(available=True, duration_s=305.0, points=points(300.0), hype=HYPE) is True
    assert hype_complete(available=False, duration_s=300.0, points=[], hype=HYPE) is True


def test_a_set_shorter_than_the_warm_up_expects_no_hype_points() -> None:
    assert hype_complete(available=True, duration_s=60.0, points=[], hype=HYPE) is True


def test_the_warm_up_comes_from_the_hype_settings() -> None:
    short = HypeSettings(warmup_windows=3)
    assert hype_complete(available=True, duration_s=60.0, points=[], hype=short) is False
    assert hype_complete(available=True, duration_s=25.0, points=[], hype=short) is True


async def test_health_refuses_when_the_api_is_down_or_unhealthy() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    def sick(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503, json={"status": "unhealthy", "checks": {"redis": "unreachable", "postgres": "ok"}}
        )

    async with client(down) as http:
        with pytest.raises(NotReadyError, match="just dev"):
            await check_health(http)
    async with client(sick) as http:
        with pytest.raises(NotReadyError, match="redis: unreachable"):
            await check_health(http)

    def fine(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({"status": "ok", "checks": {}}))

    async with client(fine) as http:
        await check_health(http)
