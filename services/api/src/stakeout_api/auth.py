import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.errors import ApiError
from stakeout_shared.auth import (
    INTERNAL_AUDIENCE,
    InvalidTokenError,
    verify_subject,
    verify_token,
)
from stakeout_shared.db import User
from stakeout_shared.settings import Settings

router = APIRouter(prefix="/v1")


def _unauthenticated(message: str) -> ApiError:
    return ApiError(401, "UNAUTHENTICATED", message)


def _bearer(request: Request) -> tuple[SecretStr, str]:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _unauthenticated("Send a bearer token in the Authorization header.")
    settings: Settings = request.app.state.settings
    if settings.auth.jwt_secret is None:
        raise RuntimeError("AUTH__JWT_SECRET is not set")
    return settings.auth.jwt_secret, token


def _invalid_token() -> ApiError:
    return _unauthenticated("The token is missing, expired or invalid.")


async def current_user(request: Request) -> uuid.UUID:
    secret, token = _bearer(request)
    try:
        user_id = verify_token(secret, token)
    except InvalidTokenError as exc:
        raise _invalid_token() from exc
    async with AsyncSession(request.app.state.engine) as db:
        if await db.scalar(select(User.id).where(User.id == user_id)) is None:
            raise _unauthenticated("The token is for a user that doesn't exist.")
    return user_id


async def internal_caller(request: Request) -> None:
    secret, token = _bearer(request)
    try:
        verify_subject(secret, token, INTERNAL_AUDIENCE)
    except InvalidTokenError as exc:
        raise _invalid_token() from exc


CurrentUser = Annotated[uuid.UUID, Depends(current_user)]


class Me(BaseModel):
    id: uuid.UUID
    email: str | None
    telegram_connected: bool


@router.get("/me")
async def get_me(request: Request, user: CurrentUser) -> Me:
    async with AsyncSession(request.app.state.engine) as db:
        row = await db.get_one(User, user)
        return Me(id=row.id, email=row.email, telegram_connected=row.telegram_user_id is not None)
