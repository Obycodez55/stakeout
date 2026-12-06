from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from stakeout_shared.settings import DatabaseSettings


class Base(DeclarativeBase):
    pass


def async_database_url(url: str) -> str:
    return url.replace("postgresql://", "postgresql+asyncpg://", 1)


def create_engine(settings: DatabaseSettings) -> AsyncEngine:
    return create_async_engine(async_database_url(settings.url.get_secret_value()))


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
