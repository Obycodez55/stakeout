import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, SecretStr, StringConstraints
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.auth import CurrentUser
from stakeout_api.errors import ApiError
from stakeout_shared.auth import mint_token
from stakeout_shared.db import Browser
from stakeout_shared.settings import Settings

router = APIRouter(prefix="/v1/browsers")

TOKEN_TTL = timedelta(minutes=10)


class BrowserIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class BrowserKey(BaseModel):
    id: uuid.UUID
    key: str


class BrowserOut(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    last_used_at: datetime | None


class BrowserList(BaseModel):
    items: list[BrowserOut]
    next_cursor: str | None


class TokenIn(BaseModel):
    key: SecretStr


class BrowserToken(BaseModel):
    token: str
    expires_at: datetime


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _decode_cursor(cursor: str) -> uuid.UUID:
    try:
        return uuid.UUID(cursor)
    except ValueError as exc:
        raise ApiError(
            422, "REQUEST_INVALID", "The cursor isn't valid.", {"cursor": cursor}
        ) from exc


@router.post("", status_code=201)
async def connect_browser(
    body: BrowserIn, request: Request, response: Response, user: CurrentUser
) -> BrowserKey:
    key = secrets.token_urlsafe(32)
    browser = Browser(user_id=user, name=body.name, key_hash=_hash(key))
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        db.add(browser)
        await db.flush()
        browser_id = browser.id
    response.headers["Cache-Control"] = "no-store"
    return BrowserKey(id=browser_id, key=key)


@router.get("")
async def list_browsers(
    request: Request,
    user: CurrentUser,
    cursor: str | None = None,
    limit: int = Query(20, ge=1, le=100),
) -> BrowserList:
    query = select(Browser).where(Browser.user_id == user, Browser.revoked_at.is_(None))
    if cursor:
        query = query.where(Browser.id < _decode_cursor(cursor))
    async with AsyncSession(request.app.state.engine) as db:
        browsers = list(await db.scalars(query.order_by(Browser.id.desc()).limit(limit + 1)))
    page = browsers[:limit]
    return BrowserList(
        items=[BrowserOut.model_validate(b, from_attributes=True) for b in page],
        next_cursor=str(page[-1].id) if len(browsers) > limit else None,
    )


@router.delete("/{browser_id}", status_code=204)
async def disconnect_browser(
    browser_id: uuid.UUID, request: Request, user: CurrentUser
) -> Response:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        await db.execute(
            update(Browser)
            .where(Browser.id == browser_id, Browser.user_id == user, Browser.revoked_at.is_(None))
            .values(revoked_at=func.now())
        )
    return Response(status_code=204)


@router.post("/token")
async def browser_token(body: TokenIn, request: Request, response: Response) -> BrowserToken:
    settings: Settings = request.app.state.settings
    if settings.auth.jwt_secret is None:
        raise RuntimeError("AUTH__JWT_SECRET is not set")
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        result = await db.execute(
            update(Browser)
            .where(
                Browser.key_hash == _hash(body.key.get_secret_value()),
                Browser.revoked_at.is_(None),
            )
            .values(last_used_at=func.now())
            .returning(Browser.user_id, Browser.id)
        )
        row = result.one_or_none()
    if row is None:
        raise ApiError(401, "UNAUTHENTICATED", "This browser isn't connected.")
    issued = datetime.now(UTC).replace(microsecond=0)
    response.headers["Cache-Control"] = "no-store"
    return BrowserToken(
        token=mint_token(
            settings.auth.jwt_secret, row.user_id, TOKEN_TTL, now=issued, browser=row.id
        ),
        expires_at=issued + TOKEN_TTL,
    )
