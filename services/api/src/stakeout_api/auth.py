import uuid
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.errors import ApiError
from stakeout_shared.auth import InvalidTokenError, verify_token
from stakeout_shared.db import User
from stakeout_shared.settings import Settings


def _unauthenticated(message: str) -> ApiError:
    return ApiError(401, "UNAUTHENTICATED", message)


async def current_user(request: Request) -> uuid.UUID:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _unauthenticated("Send a bearer token in the Authorization header.")
    settings: Settings = request.app.state.settings
    if settings.auth.jwt_secret is None:
        raise RuntimeError("AUTH__JWT_SECRET is not set")
    try:
        user_id = verify_token(settings.auth.jwt_secret, token)
    except InvalidTokenError as exc:
        raise _unauthenticated("The token is missing, expired or invalid.") from exc
    async with AsyncSession(request.app.state.engine) as db:
        if await db.scalar(select(User.id).where(User.id == user_id)) is None:
            raise _unauthenticated("The token is for a user that doesn't exist.")
    return user_id


CurrentUser = Annotated[uuid.UUID, Depends(current_user)]
