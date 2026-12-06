import asyncio
from collections.abc import Awaitable, Callable

import structlog
from botocore.exceptions import ClientError
from fastapi import APIRouter, Request, Response
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_shared.settings import Settings
from stakeout_shared.storage import NOT_FOUND_CODES, create_s3_client

CHECK_TIMEOUT_SECONDS = 2

router = APIRouter()
logger = structlog.get_logger()


class BucketMissingError(Exception):
    pass


async def _run(name: str, check: Callable[[], Awaitable[object]]) -> str:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            await check()
    except TimeoutError:
        logger.warning("health.check_failed", check=name, reason="timeout")
        return "timeout"
    except BucketMissingError:
        logger.warning("health.check_failed", check=name, reason="bucket_missing")
        return "bucket_missing"
    except Exception:
        logger.warning("health.check_failed", check=name, reason="unreachable", exc_info=True)
        return "unreachable"
    return "ok"


async def _check_postgres(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def _check_redis(redis: Redis) -> None:
    await redis.ping()


async def _check_storage(settings: Settings) -> None:
    async with create_s3_client(settings.storage) as client:
        try:
            await client.head_bucket(Bucket=settings.storage.bucket)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in NOT_FOUND_CODES:
                raise BucketMissingError from exc
            raise


@router.get("/health")
async def health(request: Request, response: Response) -> dict[str, object]:
    state = request.app.state
    names = ("postgres", "redis", "storage")
    results = await asyncio.gather(
        _run("postgres", lambda: _check_postgres(state.engine)),
        _run("redis", lambda: _check_redis(state.redis)),
        _run("storage", lambda: _check_storage(state.settings)),
    )
    checks = dict(zip(names, results, strict=True))
    healthy = all(result == "ok" for result in results)
    if not healthy:
        response.status_code = 503
    return {"status": "ok" if healthy else "unhealthy", "checks": checks}
