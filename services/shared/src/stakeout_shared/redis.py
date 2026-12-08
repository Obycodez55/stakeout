from redis.asyncio import Redis

from stakeout_shared.settings import RedisSettings


def create_redis(settings: RedisSettings) -> Redis:
    return Redis.from_url(settings.url.get_secret_value())
