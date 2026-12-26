import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_api.triggers import MAX_COMPILES_PER_HOUR
from stakeout_shared.auth import mint_token
from stakeout_shared.compiler import COMPILER_VERSION, CompiledTrigger, CompilerFailedError
from stakeout_shared.db import Follow, Trigger, User
from stakeout_shared.platforms import resolve
from stakeout_shared.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

LIVE_VIDEO = {"id": "4t4AQ15yj1M", "live_status": "is_live", "title": "lofi radio"}


class StubCompiler:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.titles: list[str | None] = []

    async def __call__(
        self, text: str, *, title: str | None = None, stream_id: uuid.UUID
    ) -> CompiledTrigger:
        self.calls.append(text)
        self.titles.append(title)
        if "slide" in text:
            return CompiledTrigger(status="unsupported", reason="That needs vision.")
        if "broken" in text:
            raise CompilerFailedError("the compiled form failed validation twice")
        return CompiledTrigger(
            status="ok",
            summary=f"Summary of {text}",
            keywords=["giveaway"],
            verifier_question="Is a giveaway announced?",
            kind="repeating",
            cooldown_s=600,
        )


@pytest.fixture
def compiler() -> StubCompiler:
    return StubCompiler()


@pytest.fixture
def client_for(settings: Settings, compiler: StubCompiler) -> Callable[..., Any]:
    @asynccontextmanager
    async def make(user: uuid.UUID | None) -> AsyncIterator[AsyncClient]:
        app = create_app(
            settings, resolve=partial(resolve, fetch=lambda url: LIVE_VIDEO), compile=compiler
        )
        headers = {}
        if user is not None:
            assert settings.auth.jwt_secret is not None
            token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
            headers = {"Authorization": f"Bearer {token}"}
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test", headers=headers
            ) as c,
        ):
            yield c

    return make


async def new_user(database: AsyncEngine) -> uuid.UUID:
    async with database.begin() as conn:
        return (await conn.execute(insert(User).returning(User.id))).scalar_one()


@pytest.fixture
async def client(
    database: AsyncEngine, client_for: Callable[..., Any]
) -> AsyncIterator[AsyncClient]:
    async with client_for(await new_user(database)) as c:
        yield c


async def follow(client: AsyncClient) -> str:
    response = await client.post("/v1/follows", json={"url": "https://youtu.be/4t4AQ15yj1M"})
    return str(response.json()["stream"]["id"])


@pytest.fixture
async def stream(client: AsyncClient) -> str:
    return await follow(client)


async def create(client: AsyncClient, stream: str, text: str = "a giveaway") -> dict[str, Any]:
    response = await client.post(f"/v1/streams/{stream}/triggers", json={"text": text})
    assert response.status_code == 201, response.text
    return dict(response.json())


async def patch(client: AsyncClient, trigger: dict[str, Any], **changes: Any) -> Any:
    return await client.patch(f"/v1/triggers/{trigger['id']}", json=changes)


async def listed(client: AsyncClient, stream: str) -> list[dict[str, Any]]:
    return list((await client.get(f"/v1/streams/{stream}/triggers")).json()["items"])


async def stored(database: AsyncEngine) -> list[Any]:
    async with database.connect() as conn:
        return list(await conn.execute(select(Trigger.id, Trigger.status)))


async def test_a_new_trigger_is_a_compiled_draft(client: AsyncClient, stream: str) -> None:
    body = await create(client, stream, "a giveaway")

    assert uuid.UUID(body["id"]).version == 7
    assert body["stream_id"] == stream
    assert body["text"] == "a giveaway"
    assert body["status"] == "draft"
    assert body["kind"] == "repeating"
    assert body["cooldown_s"] == 600
    assert body["compiler_version"] == COMPILER_VERSION
    assert body["compiled"]["summary"] == "Summary of a giveaway"
    assert body["compiled"]["keywords"] == ["giveaway"]
    assert body["last_fired_stream_time"] is None


async def test_a_draft_is_saved_paused_resumed_and_deleted(
    client: AsyncClient, stream: str
) -> None:
    trigger = await create(client, stream)

    for status in ("active", "paused", "active"):
        response = await patch(client, trigger, status=status)
        assert response.status_code == 200
        assert response.json()["status"] == status
        assert [t["status"] for t in await listed(client, stream)] == [status]

    assert (await client.delete(f"/v1/triggers/{trigger['id']}")).status_code == 204
    assert await listed(client, stream) == []
    assert (await client.delete(f"/v1/triggers/{trigger['id']}")).status_code == 404
    assert (await patch(client, trigger, status="active")).status_code == 404


async def test_deleting_keeps_the_row(
    client: AsyncClient, stream: str, database: AsyncEngine
) -> None:
    trigger = await create(client, stream)

    await client.delete(f"/v1/triggers/{trigger['id']}")

    assert [row.status for row in await stored(database)] == ["deleted"]


@pytest.mark.parametrize(
    ("current", "requested"),
    [
        ("draft", "paused"),
        ("draft", "draft"),
        ("active", "draft"),
        ("active", "fired"),
        ("active", "deleted"),
        ("paused", "expired"),
        ("fired", "active"),
        ("expired", "active"),
    ],
)
async def test_other_status_changes_are_refused(
    client: AsyncClient, stream: str, database: AsyncEngine, current: str, requested: str
) -> None:
    trigger = await create(client, stream)
    async with database.begin() as conn:
        await conn.execute(update(Trigger).values(status=current))

    response = await patch(client, trigger, status=requested)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_TRANSITION"
    assert [row.status for row in await stored(database)] == [current]


async def test_unsupported_text_is_refused_and_nothing_is_saved(
    client: AsyncClient, stream: str, database: AsyncEngine
) -> None:
    response = await client.post(
        f"/v1/streams/{stream}/triggers", json={"text": "when they show the slide"}
    )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "TRIGGER_UNSUPPORTED"
    assert error["details"]["reason"] == "That needs vision."
    assert await stored(database) == []


async def test_a_compiler_failure_is_reported_and_nothing_is_saved(
    client: AsyncClient, stream: str, database: AsyncEngine
) -> None:
    response = await client.post(f"/v1/streams/{stream}/triggers", json={"text": "broken"})

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "COMPILER_FAILED"
    assert await stored(database) == []


@pytest.mark.parametrize("text", ["", "   ", "x" * 301])
async def test_blank_or_overlong_text_is_invalid(
    client: AsyncClient, stream: str, compiler: StubCompiler, text: str
) -> None:
    response = await client.post(f"/v1/streams/{stream}/triggers", json={"text": text})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REQUEST_INVALID"
    assert compiler.calls == []


async def test_a_trigger_needs_a_follow(client: AsyncClient, compiler: StubCompiler) -> None:
    response = await client.post(f"/v1/streams/{uuid.uuid4()}/triggers", json={"text": "hi"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "NOT_FOLLOWING"
    assert compiler.calls == []


async def test_new_text_recompiles_back_to_draft(
    client: AsyncClient, stream: str, compiler: StubCompiler
) -> None:
    trigger = await create(client, stream, "a giveaway")
    await patch(client, trigger, status="active")

    response = await patch(client, trigger, text="a raffle")

    assert response.status_code == 200
    assert response.json()["status"] == "draft"
    assert response.json()["text"] == "a raffle"
    assert response.json()["compiled"]["summary"] == "Summary of a raffle"
    assert compiler.calls == ["a giveaway", "a raffle"]
    assert compiler.titles == ["lofi radio", "lofi radio"]


async def test_the_same_text_is_not_recompiled(
    client: AsyncClient, stream: str, compiler: StubCompiler
) -> None:
    trigger = await create(client, stream, "a giveaway")
    await patch(client, trigger, status="active")

    response = await patch(client, trigger, text="a giveaway")

    assert response.json()["status"] == "active"
    assert compiler.calls == ["a giveaway"]


async def test_unsupported_new_text_leaves_the_trigger_alone(
    client: AsyncClient, stream: str
) -> None:
    trigger = await create(client, stream)

    response = await patch(client, trigger, text="the next slide")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "TRIGGER_UNSUPPORTED"
    assert (await listed(client, stream))[0]["text"] == "a giveaway"


async def test_text_and_status_cannot_change_together(client: AsyncClient, stream: str) -> None:
    trigger = await create(client, stream)

    response = await patch(client, trigger, text="a raffle", status="active")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_TRANSITION"


async def test_an_expired_trigger_cannot_be_edited(
    client: AsyncClient, stream: str, database: AsyncEngine
) -> None:
    trigger = await create(client, stream)
    async with database.begin() as conn:
        await conn.execute(update(Trigger).values(status="expired"))

    response = await patch(client, trigger, text="a raffle")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_TRANSITION"


async def test_the_user_can_override_kind_and_cooldown(client: AsyncClient, stream: str) -> None:
    trigger = await create(client, stream)

    response = await patch(client, trigger, kind="one_shot", cooldown_s=120)

    assert response.json()["kind"] == "one_shot"
    assert response.json()["cooldown_s"] == 120
    assert response.json()["status"] == "draft"


@pytest.mark.parametrize("changes", [{"cooldown_s": 119}, {"cooldown_s": 1801}, {"kind": "x"}])
async def test_an_out_of_range_override_is_invalid(
    client: AsyncClient, stream: str, changes: dict[str, Any]
) -> None:
    trigger = await create(client, stream)

    response = await patch(client, trigger, **changes)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REQUEST_INVALID"


async def test_ten_saved_triggers_is_the_limit(
    client: AsyncClient, stream: str, compiler: StubCompiler
) -> None:
    spare = await create(client, stream)
    saved = [await create(client, stream) for _ in range(10)]
    for trigger in saved:
        assert (await patch(client, trigger, status="active")).status_code == 200
    await patch(client, saved[0], status="paused")
    compiler.calls.clear()

    created = await client.post(f"/v1/streams/{stream}/triggers", json={"text": "one more"})
    activated = await patch(client, spare, status="active")

    for response in (created, activated):
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "TRIGGER_LIMIT"
    assert compiler.calls == []
    assert (await patch(client, saved[0], status="active")).status_code == 200
    await client.delete(f"/v1/triggers/{saved[1]['id']}")
    assert (await patch(client, spare, status="active")).status_code == 200


async def test_a_user_never_sees_another_users_triggers(
    client: AsyncClient,
    stream: str,
    client_for: Callable[..., Any],
    database: AsyncEngine,
) -> None:
    mine = await create(client, stream)

    async with client_for(await new_user(database)) as theirs:
        await follow(theirs)
        assert await listed(theirs, stream) == []
        for response in (
            await patch(theirs, mine, status="active"),
            await patch(theirs, mine, text="a raffle"),
            await theirs.delete(f"/v1/triggers/{mine['id']}"),
        ):
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "TRIGGER_NOT_FOUND"

    assert [t["status"] for t in await listed(client, stream)] == ["draft"]


async def test_unfollowing_deletes_my_triggers_only(
    client: AsyncClient,
    stream: str,
    client_for: Callable[..., Any],
    database: AsyncEngine,
) -> None:
    mine = await create(client, stream)
    await patch(client, mine, status="active")

    async with client_for(await new_user(database)) as theirs:
        await follow(theirs)
        kept = await create(theirs, stream)

        assert (await client.delete(f"/v1/follows/{stream}")).status_code == 204

        assert [t["id"] for t in await listed(theirs, stream)] == [kept["id"]]
    await follow(client)
    assert await listed(client, stream) == []
    assert sorted(row.status for row in await stored(database)) == ["deleted", "draft"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", f"/v1/streams/{uuid.uuid4()}/triggers"),
        ("GET", f"/v1/streams/{uuid.uuid4()}/triggers"),
        ("PATCH", f"/v1/triggers/{uuid.uuid4()}"),
        ("DELETE", f"/v1/triggers/{uuid.uuid4()}"),
    ],
)
async def test_the_trigger_endpoints_need_a_token(
    client_for: Callable[..., Any], method: str, path: str
) -> None:
    async with client_for(None) as c:
        response = await c.request(method, path, json={"text": "hi"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_a_fired_triggers_text_cannot_be_edited(
    client: AsyncClient, database: AsyncEngine, stream: str, compiler: StubCompiler
) -> None:
    trigger = await create(client, stream)
    async with database.begin() as conn:
        await conn.execute(update(Trigger).values(status="fired"))

    response = await patch(client, trigger, text="something else")

    assert (response.status_code, response.json()["error"]["code"]) == (409, "INVALID_TRANSITION")
    assert compiler.calls == ["a giveaway"]
    assert [t.status for t in await stored(database)] == ["fired"]


async def test_new_text_needs_a_follow_before_it_is_compiled(
    client: AsyncClient, database: AsyncEngine, stream: str, compiler: StubCompiler
) -> None:
    trigger = await create(client, stream)
    async with database.begin() as conn:
        await conn.execute(delete(Follow))

    response = await patch(client, trigger, text="something else")

    assert (response.status_code, response.json()["error"]["code"]) == (409, "NOT_FOLLOWING")
    assert compiler.calls == ["a giveaway"]


async def test_compiles_are_limited_per_user_and_stream(
    client: AsyncClient, stream: str, compiler: StubCompiler
) -> None:
    trigger = await create(client, stream)
    for _ in range(MAX_COMPILES_PER_HOUR - 1):
        await create(client, stream)

    for response in (
        await client.post(f"/v1/streams/{stream}/triggers", json={"text": "one more"}),
        await patch(client, trigger, text="one more"),
    ):
        assert (response.status_code, response.json()["error"]["code"]) == (429, "COMPILE_LIMIT")
    assert len(compiler.calls) == MAX_COMPILES_PER_HOUR
    assert (await patch(client, trigger, status="active")).status_code == 200


async def test_cooldown_is_still_in_the_contract_but_marked_deprecated(client: AsyncClient) -> None:
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]

    for name in ("TriggerOut", "TriggerPatch"):
        assert schemas[name]["properties"]["cooldown_s"]["deprecated"] is True
