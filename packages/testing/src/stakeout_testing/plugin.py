import os
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_shared.db import Base, create_engine
from stakeout_shared.settings import (
    FLAT_ENV_NAMES,
    AuthSettings,
    DatabaseSettings,
    RedisSettings,
    ReplayOnlySettings,
    Settings,
    StorageSettings,
)
from stakeout_shared.storage import create_s3_client, ensure_bucket

MINIO_ACCESS_KEY = "stakeout-test"
MINIO_SECRET_KEY = "stakeout-test-secret"


@pytest.fixture(autouse=True)
def _no_developer_settings(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    # contract tests call real providers with the developer's own keys
    if request.node.get_closest_marker("contract"):
        return
    groups = {g.upper() for g in (*Settings.model_fields, *ReplayOnlySettings.model_fields)}
    for name in list(os.environ):
        if name.upper() in FLAT_ENV_NAMES or name.upper().split("__")[0] in groups:
            monkeypatch.delenv(name)
    # .env is read from the working directory, here and in subprocesses
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


@pytest.fixture(scope="session")
def compose_images(pytestconfig: pytest.Config) -> dict[str, str]:
    compose_file = Path(pytestconfig.rootpath) / "infra" / "docker-compose.yml"
    services = yaml.safe_load(compose_file.read_text())["services"]
    return {name: service["image"] for name, service in services.items()}


@pytest.fixture(scope="session")
def docker_available() -> None:
    try:
        import docker

        docker.from_env().ping()
    except Exception as exc:
        message = "Docker isn't running. Start Docker to run integration tests."
        if os.environ.get("CI"):
            pytest.fail(f"{message} ({exc})", pytrace=False)
        pytest.skip(message)


@pytest.fixture(scope="session")
def postgres_container(docker_available: None, compose_images: dict[str, str]) -> Iterator[Any]:
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer(
        compose_images["postgres"], username="stakeout", password="stakeout", dbname="stakeout"
    ) as container:
        yield container


@pytest.fixture(scope="session")
def redis_container(docker_available: None, compose_images: dict[str, str]) -> Iterator[Any]:
    from testcontainers.community.redis import RedisContainer

    with RedisContainer(compose_images["redis"]) as container:
        yield container


@pytest.fixture(scope="session")
def minio_container(docker_available: None, compose_images: dict[str, str]) -> Iterator[Any]:
    from testcontainers.community.minio import MinioContainer

    with MinioContainer(
        compose_images["minio"], access_key=MINIO_ACCESS_KEY, secret_key=MINIO_SECRET_KEY
    ) as container:
        yield container


@pytest.fixture
def settings(postgres_container: Any, redis_container: Any, minio_container: Any) -> Settings:
    redis_container.get_client().flushall()
    host = minio_container.get_container_host_ip()
    port = minio_container.get_exposed_port(9000)
    return Settings(
        database=DatabaseSettings(url=postgres_container.get_connection_url(driver=None)),
        redis=RedisSettings(
            url=f"redis://{redis_container.get_container_host_ip()}"
            f":{redis_container.get_exposed_port(6379)}/0"
        ),
        storage=StorageSettings(
            endpoint=f"http://{host}:{port}",
            access_key=MINIO_ACCESS_KEY,
            secret_key=MINIO_SECRET_KEY,
            bucket=f"test-{uuid.uuid4().hex[:16]}",
        ),
        auth=AuthSettings(jwt_secret="test-secret-test-secret-test-secret"),
    )


@pytest.fixture
async def bucket(settings: Settings) -> str:
    async with create_s3_client(settings.storage) as client:
        await ensure_bucket(client, settings.storage.bucket)
    return settings.storage.bucket


@pytest.fixture(scope="session")
def alembic_config(pytestconfig: pytest.Config, postgres_container: Any) -> Config:
    config = Config(Path(pytestconfig.rootpath) / "services" / "shared" / "alembic.ini")
    config.attributes["database_url"] = postgres_container.get_connection_url(driver=None)
    command.upgrade(config, "head")
    return config


@pytest.fixture
async def database(settings: Settings, alembic_config: Config) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(settings.database)
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} CASCADE"))
    yield engine
    await engine.dispose()
