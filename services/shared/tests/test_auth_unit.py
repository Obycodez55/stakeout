import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from pydantic import SecretStr, ValidationError

from stakeout_shared.auth import (
    AUDIENCE,
    INTERNAL_AUDIENCE,
    InvalidTokenError,
    mint_token,
    parse_ttl,
    verify_subject,
    verify_token,
)
from stakeout_shared.settings import AuthSettings

SECRET = SecretStr("s" * 32)
USER = uuid.uuid4()


def test_a_minted_token_verifies_to_its_user() -> None:
    token = mint_token(SECRET, USER, timedelta(minutes=5))

    assert verify_token(SECRET, token) == USER


def test_the_token_carries_the_documented_claims() -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)

    token = mint_token(SECRET, USER, timedelta(minutes=5), now=now)

    claims = jwt.decode(
        token,
        SECRET.get_secret_value(),
        algorithms=["HS256"],
        audience=AUDIENCE,
        options={"verify_exp": False},
    )
    assert claims == {
        "sub": str(USER),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
        "aud": AUDIENCE,
    }


def test_an_expired_token_is_refused() -> None:
    token = mint_token(SECRET, USER, timedelta(minutes=5), now=datetime.now(UTC) - timedelta(1))

    with pytest.raises(InvalidTokenError):
        verify_token(SECRET, token)


def test_a_wrong_audience_is_refused() -> None:
    now = datetime.now(UTC)
    token = jwt.encode(
        {"sub": str(USER), "iat": now, "exp": now + timedelta(minutes=5), "aud": "other"},
        SECRET.get_secret_value(),
        algorithm="HS256",
    )

    with pytest.raises(InvalidTokenError):
        verify_token(SECRET, token)


def test_a_token_signed_with_another_secret_is_refused() -> None:
    token = mint_token(SecretStr("t" * 32), USER, timedelta(minutes=5))

    with pytest.raises(InvalidTokenError):
        verify_token(SECRET, token)


def test_an_unsigned_token_is_refused() -> None:
    now = datetime.now(UTC)
    token = jwt.encode(
        {"sub": str(USER), "iat": now, "exp": now + timedelta(minutes=5), "aud": AUDIENCE},
        "",
        algorithm="none",
    )

    with pytest.raises(InvalidTokenError):
        verify_token(SECRET, token)


def test_a_subject_that_is_not_a_user_id_is_refused() -> None:
    now = datetime.now(UTC)
    token = jwt.encode(
        {"sub": "nope", "iat": now, "exp": now + timedelta(minutes=5), "aud": AUDIENCE},
        SECRET.get_secret_value(),
        algorithm="HS256",
    )

    with pytest.raises(InvalidTokenError):
        verify_token(SECRET, token)


def test_the_secret_must_be_at_least_32_bytes() -> None:
    with pytest.raises(ValidationError):
        AuthSettings(jwt_secret="short")


@pytest.mark.parametrize(
    ("text", "ttl"),
    [
        ("90s", timedelta(seconds=90)),
        ("30m", timedelta(minutes=30)),
        ("1h", timedelta(hours=1)),
        ("2d", timedelta(days=2)),
    ],
)
def test_ttl_parses_durations(text: str, ttl: timedelta) -> None:
    assert parse_ttl(text) == ttl


def test_a_bad_ttl_is_refused() -> None:
    with pytest.raises(ValueError):
        parse_ttl("soon")


def test_an_internal_token_verifies_only_for_the_internal_audience() -> None:
    token = mint_token(SECRET, "web", timedelta(minutes=1), audience=INTERNAL_AUDIENCE)

    assert verify_subject(SECRET, token, INTERNAL_AUDIENCE) == "web"
    with pytest.raises(InvalidTokenError):
        verify_token(SECRET, token)


def test_a_user_token_is_refused_for_the_internal_audience() -> None:
    token = mint_token(SECRET, USER, timedelta(minutes=5))

    with pytest.raises(InvalidTokenError):
        verify_subject(SECRET, token, INTERNAL_AUDIENCE)
