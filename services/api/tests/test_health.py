import pytest
from httpx import ASGITransport, AsyncClient

from stakeout_api.app import create_app
from stakeout_shared.settings import RedisSettings, Settings

pytestmark = pytest.mark.integration


async def get_health(settings: Settings) -> tuple[int, dict[str, object]]:
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        response = await client.get("/health")
    return response.status_code, response.json()


@pytest.mark.usefixtures("bucket")
async def test_health_ok_when_all_services_are_up(settings: Settings) -> None:
    status, body = await get_health(settings)
    assert status == 200
    assert body == {"status": "ok", "checks": {"postgres": "ok", "redis": "ok", "storage": "ok"}}


@pytest.mark.usefixtures("bucket")
async def test_health_503_names_redis_when_redis_is_down(settings: Settings) -> None:
    down = settings.model_copy(update={"redis": RedisSettings(url="redis://127.0.0.1:1/0")})
    status, body = await get_health(down)
    checks = body["checks"]
    assert isinstance(checks, dict)
    assert status == 503
    assert body["status"] == "unhealthy"
    assert checks["postgres"] == "ok"
    assert checks["storage"] == "ok"
    assert checks["redis"] == "unreachable"


async def test_health_503_names_storage_when_bucket_is_missing(settings: Settings) -> None:
    status, body = await get_health(settings)
    checks = body["checks"]
    assert isinstance(checks, dict)
    assert status == 503
    assert checks["postgres"] == "ok"
    assert checks["redis"] == "ok"
    assert checks["storage"] == "bucket_missing"
