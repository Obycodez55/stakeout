import argparse
import re
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from pydantic import SecretStr

from stakeout_shared.settings import get_settings

AUDIENCE = "stakeout-api"
INTERNAL_AUDIENCE = "stakeout-internal"
ALGORITHM = "HS256"


class InvalidTokenError(Exception):
    pass


def mint_token(
    secret: SecretStr,
    subject: uuid.UUID | str,
    ttl: timedelta,
    now: datetime | None = None,
    audience: str = AUDIENCE,
) -> str:
    issued = (now or datetime.now(UTC)).replace(microsecond=0)
    return jwt.encode(
        {"sub": str(subject), "iat": issued, "exp": issued + ttl, "aud": audience},
        secret.get_secret_value(),
        algorithm=ALGORITHM,
    )


def verify_subject(secret: SecretStr, token: str, audience: str = AUDIENCE) -> str:
    try:
        claims = jwt.decode(
            token,
            secret.get_secret_value(),
            algorithms=[ALGORITHM],
            audience=audience,
            options={"require": ["sub", "iat", "exp", "aud"]},
        )
    except jwt.InvalidTokenError as exc:
        raise InvalidTokenError(str(exc)) from exc
    return str(claims["sub"])


def verify_token(secret: SecretStr, token: str) -> uuid.UUID:
    try:
        return uuid.UUID(verify_subject(secret, token))
    except ValueError as exc:
        raise InvalidTokenError(str(exc)) from exc


_TTL = re.compile(r"(\d+)([smhd])")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_ttl(text: str) -> timedelta:
    match = _TTL.fullmatch(text)
    if match is None:
        raise ValueError(f"{text!r} isn't a duration like 30m, 1h or 2d")
    return timedelta(**{_UNITS[match[2]]: int(match[1])})


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m stakeout_shared.auth")
    parser.add_argument("user_id", type=uuid.UUID)
    parser.add_argument("--ttl", default="1h")
    args = parser.parse_args()
    secret = get_settings().auth.jwt_secret
    if secret is None:
        parser.exit(1, "error: AUTH__JWT_SECRET is not set\n")
    try:
        ttl = parse_ttl(args.ttl)
    except ValueError as exc:
        parser.exit(1, f"error: {exc}\n")
    print(mint_token(secret, args.user_id, ttl))


if __name__ == "__main__":
    main()
