import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import INTERNAL_AUDIENCE, mint_token
from stakeout_shared.db import upsert_telegram_user
from stakeout_shared.settings import Settings

pytestmark = pytest.mark.integration

EMAIL = "viewer@example.com"


def internal(settings: Settings) -> dict[str, str]:
    assert settings.auth.jwt_secret is not None
    token = mint_token(
        settings.auth.jwt_secret, "web", timedelta(minutes=1), audience=INTERNAL_AUDIENCE
    )
    return {"Authorization": f"Bearer {token}"}


def user_bearer(settings: Settings, user: uuid.UUID | str) -> dict[str, str]:
    assert settings.auth.jwt_secret is not None
    token = mint_token(settings.auth.jwt_secret, uuid.UUID(str(user)), timedelta(minutes=5))
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def client(settings: Settings, database: AsyncEngine) -> AsyncIterator[AsyncClient]:
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=internal(settings)
        ) as c,
    ):
        yield c


async def create_user(client: AsyncClient, email: str = EMAIL) -> str:
    response = await client.post("/internal/auth/users", json={"email": email})
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def test_a_user_is_created_by_email_once_and_stored_lowercase(client: AsyncClient) -> None:
    created = await client.post("/internal/auth/users", json={"email": "Viewer@Example.com"})
    again = await client.post("/internal/auth/users", json={"email": EMAIL})

    assert created.status_code == 201
    assert again.status_code == 200
    assert created.json() == {"id": created.json()["id"], "email": EMAIL, "email_verified_at": None}
    assert again.json()["id"] == created.json()["id"]


async def test_creating_again_fills_a_missing_verification_but_never_moves_it(
    client: AsyncClient,
) -> None:
    await create_user(client)
    first = "2026-12-01T10:00:00Z"

    await client.post("/internal/auth/users", json={"email": EMAIL, "email_verified_at": first})
    later = await client.post(
        "/internal/auth/users",
        json={"email": EMAIL, "email_verified_at": "2026-12-02T10:00:00Z"},
    )

    assert later.json()["email_verified_at"] == first


async def test_a_user_is_found_by_id_and_by_email(client: AsyncClient) -> None:
    user = await create_user(client)

    by_id = await client.get(f"/internal/auth/users/{user}")
    by_email = await client.get("/internal/auth/users", params={"email": "VIEWER@example.com"})

    assert by_id.json() == by_email.json()
    assert by_id.json()["id"] == user


async def test_a_telegram_only_user_has_no_email(
    client: AsyncClient, database: AsyncEngine
) -> None:
    user = await upsert_telegram_user(database, 7, 7)

    response = await client.get(f"/internal/auth/users/{user}")

    assert response.json() == {"id": str(user), "email": None, "email_verified_at": None}


@pytest.mark.parametrize(
    "path",
    [
        f"/internal/auth/users/{uuid.uuid4()}",
        "/internal/auth/users?email=nobody@example.com",
        "/internal/auth/users?provider=google&provider_account_id=123",
    ],
)
async def test_an_unknown_user_is_not_found(client: AsyncClient, path: str) -> None:
    response = await client.get(path)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "USER_NOT_FOUND"


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?provider=google",
        "?provider_account_id=1",
        "?email=a@b.co&provider=google&provider_account_id=1",
    ],
)
async def test_a_lookup_takes_an_email_or_an_identity(client: AsyncClient, query: str) -> None:
    response = await client.get(f"/internal/auth/users{query}")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REQUEST_INVALID"


async def test_the_email_is_verified_by_a_patch(client: AsyncClient) -> None:
    user = await create_user(client)
    at = "2026-12-01T10:00:00Z"

    patched = await client.patch(f"/internal/auth/users/{user}", json={"email_verified_at": at})
    missing = await client.patch(
        f"/internal/auth/users/{uuid.uuid4()}", json={"email_verified_at": at}
    )

    assert patched.json()["email_verified_at"] == at
    assert (await client.get(f"/internal/auth/users/{user}")).json()["email_verified_at"] == at
    assert missing.status_code == 404


async def test_linking_an_identity_is_idempotent_and_finds_the_user(client: AsyncClient) -> None:
    user = await create_user(client)
    identity = {"user_id": user, "provider": "google", "provider_account_id": "g-1"}

    first = await client.post("/internal/auth/identities", json=identity)
    again = await client.post("/internal/auth/identities", json=identity)
    found = await client.get(
        "/internal/auth/users", params={"provider": "google", "provider_account_id": "g-1"}
    )

    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json() == again.json() == identity
    assert found.json()["id"] == user


async def test_an_identity_cannot_move_to_another_user(client: AsyncClient) -> None:
    owner = await create_user(client)
    other = await create_user(client, "other@example.com")
    identity = {"user_id": owner, "provider": "google", "provider_account_id": "g-1"}
    await client.post("/internal/auth/identities", json=identity)

    response = await client.post("/internal/auth/identities", json={**identity, "user_id": other})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "IDENTITY_TAKEN"


async def test_an_identity_needs_an_existing_user(client: AsyncClient) -> None:
    response = await client.post(
        "/internal/auth/identities",
        json={"user_id": str(uuid.uuid4()), "provider": "google", "provider_account_id": "g-1"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "USER_NOT_FOUND"


def token_body(token: str, expires_in: timedelta = timedelta(minutes=15)) -> dict[str, str]:
    return {
        "identifier": EMAIL,
        "token": token,
        "expires_at": (datetime.now(UTC) + expires_in).isoformat(),
    }


async def use(client: AsyncClient, token: str) -> int:
    response = await client.post(
        "/internal/auth/verification-tokens/use", json={"identifier": EMAIL, "token": token}
    )
    return response.status_code


async def test_a_verification_token_works_exactly_once(client: AsyncClient) -> None:
    created = await client.post("/internal/auth/verification-tokens", json=token_body("hashed"))

    first = await client.post(
        "/internal/auth/verification-tokens/use", json={"identifier": EMAIL, "token": "hashed"}
    )

    assert created.status_code == 201
    assert first.status_code == 200
    assert first.json() == created.json()
    assert await use(client, "hashed") == 404


async def test_concurrent_uses_of_one_token_succeed_once(client: AsyncClient) -> None:
    await client.post("/internal/auth/verification-tokens", json=token_body("hashed"))

    results = await asyncio.gather(*(use(client, "hashed") for _ in range(5)))

    assert sorted(results) == [200, 404, 404, 404, 404]


async def test_creating_a_token_clears_expired_ones(client: AsyncClient) -> None:
    await client.post(
        "/internal/auth/verification-tokens", json=token_body("old", timedelta(minutes=-1))
    )
    await client.post("/internal/auth/verification-tokens", json=token_body("new"))

    assert await use(client, "old") == 404
    assert await use(client, "new") == 200


ROUTES = [
    ("POST", "/internal/auth/users"),
    ("GET", "/internal/auth/users?email=a@example.com"),
    ("GET", f"/internal/auth/users/{uuid.uuid4()}"),
    ("PATCH", f"/internal/auth/users/{uuid.uuid4()}"),
    ("POST", "/internal/auth/identities"),
    ("POST", "/internal/auth/verification-tokens"),
    ("POST", "/internal/auth/verification-tokens/use"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_a_user_token_is_refused_on_internal_routes(
    client: AsyncClient, settings: Settings, method: str, path: str
) -> None:
    user = await create_user(client)

    for headers in (user_bearer(settings, user), {"Authorization": ""}):
        response = await client.request(method, path, headers=headers)

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_an_internal_token_is_refused_on_user_routes(client: AsyncClient) -> None:
    response = await client.get("/v1/me")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


async def ask(client: AsyncClient, email: str, ip: str | None) -> int:
    body = {"email": email, "client_ip": ip}
    response = await client.post("/internal/auth/magic-links", json=body)
    return response.status_code


def address() -> str:
    return f"{uuid.uuid4().hex}@example.com"


async def test_an_address_gets_five_sign_in_links_in_a_quarter_hour(client: AsyncClient) -> None:
    email = address()

    allowed = [await ask(client, email, f"ip-{uuid.uuid4()}") for _ in range(5)]
    sixth = await client.post(
        "/internal/auth/magic-links", json={"email": email.upper(), "client_ip": None}
    )

    assert allowed == [204] * 5
    assert sixth.status_code == 429
    assert sixth.json()["error"]["code"] == "SIGN_IN_LINK_LIMIT"


async def test_one_ip_gets_thirty_sign_in_links_in_a_quarter_hour(client: AsyncClient) -> None:
    ip, victim = f"ip-{uuid.uuid4()}", address()

    allowed = [await ask(client, address(), ip) for _ in range(30)]
    refused = [await ask(client, victim, ip) for _ in range(6)]

    assert allowed == [204] * 30
    assert refused == [429] * 6
    # A refused caller doesn't use up the address's own allowance.
    assert await ask(client, victim, f"ip-{uuid.uuid4()}") == 204
