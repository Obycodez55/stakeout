import hashlib
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import AwareDatetime, BaseModel, StringConstraints
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.auth import internal_caller
from stakeout_api.errors import ApiError
from stakeout_shared.db import AuthIdentity, AuthVerificationToken, User, upsert_email_user

LINK_WINDOW_SECONDS = 15 * 60
MAX_LINKS_PER_EMAIL = 5
MAX_LINKS_PER_IP = 30

router = APIRouter(prefix="/internal/auth", dependencies=[Depends(internal_caller)])

Email = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=3)]
NonEmpty = Annotated[str, StringConstraints(min_length=1)]


class UserIn(BaseModel):
    email: Email
    email_verified_at: AwareDatetime | None = None


class UserPatch(BaseModel):
    email_verified_at: AwareDatetime


class UserOut(BaseModel):
    id: uuid.UUID
    email: str | None
    email_verified_at: datetime | None


class Identity(BaseModel):
    user_id: uuid.UUID
    provider: NonEmpty
    provider_account_id: NonEmpty


class LinkRequest(BaseModel):
    email: Email
    client_ip: str | None


class TokenRef(BaseModel):
    identifier: NonEmpty
    token: NonEmpty


class VerificationToken(TokenRef):
    expires_at: AwareDatetime


def _no_user() -> ApiError:
    return ApiError(404, "USER_NOT_FOUND", "There's no such user.")


def _user_out(user: User) -> UserOut:
    return UserOut(id=user.id, email=user.email, email_verified_at=user.email_verified_at)


async def _count_link(request: Request, of: str, value: str, limit: int) -> None:
    key = f"stakeout:sign-in-links:{of}:{hashlib.sha256(value.encode()).hexdigest()}"
    async with request.app.state.redis.pipeline() as pipe:
        pipe.set(key, 0, ex=LINK_WINDOW_SECONDS, nx=True)
        pipe.incr(key)
        _, asked = await pipe.execute()
    if asked > limit:
        raise ApiError(429, "SIGN_IN_LINK_LIMIT", "Too many sign-in links. Try again later.")


@router.post("/magic-links", status_code=204)
async def allow_magic_link(body: LinkRequest, request: Request) -> None:
    # The IP first, so a caller already refused can't use up an address's allowance.
    if body.client_ip:
        await _count_link(request, "ip", body.client_ip, MAX_LINKS_PER_IP)
    await _count_link(request, "email", body.email, MAX_LINKS_PER_EMAIL)


@router.post("/users", status_code=201)
async def create_user(body: UserIn, request: Request, response: Response) -> UserOut:
    engine = request.app.state.engine
    user_id, created = await upsert_email_user(engine, body.email, body.email_verified_at)
    if not created:
        response.status_code = 200
    async with AsyncSession(engine) as db:
        return _user_out(await db.get_one(User, user_id))


@router.get("/users")
async def find_user(
    request: Request,
    email: Email | None = None,
    provider: str | None = None,
    provider_account_id: str | None = None,
) -> UserOut:
    by_identity = provider is not None and provider_account_id is not None
    partial_identity = (provider is None) != (provider_account_id is None)
    if partial_identity or (email is None) != by_identity:
        raise ApiError(
            422, "REQUEST_INVALID", "Ask by email, or by provider and provider_account_id."
        )
    query = select(User)
    if email is not None:
        query = query.where(User.email == email)
    else:
        query = query.join(AuthIdentity, AuthIdentity.user_id == User.id).where(
            AuthIdentity.provider == provider,
            AuthIdentity.provider_account_id == provider_account_id,
        )
    async with AsyncSession(request.app.state.engine) as db:
        user = await db.scalar(query)
    if user is None:
        raise _no_user()
    return _user_out(user)


@router.get("/users/{user_id}")
async def get_user(user_id: uuid.UUID, request: Request) -> UserOut:
    async with AsyncSession(request.app.state.engine) as db:
        user = await db.get(User, user_id)
    if user is None:
        raise _no_user()
    return _user_out(user)


@router.patch("/users/{user_id}")
async def update_user(user_id: uuid.UUID, body: UserPatch, request: Request) -> UserOut:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        user = await db.scalar(
            update(User)
            .where(User.id == user_id)
            .values(email_verified_at=body.email_verified_at, updated_at=func.now())
            .returning(User)
        )
        if user is None:
            raise _no_user()
        return _user_out(user)


@router.post("/identities", status_code=201)
async def link_identity(body: Identity, request: Request, response: Response) -> Identity:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        if await db.get(User, body.user_id) is None:
            raise _no_user()
        inserted = await db.scalar(
            insert(AuthIdentity)
            .values(**body.model_dump())
            .on_conflict_do_nothing(
                index_elements=[AuthIdentity.provider, AuthIdentity.provider_account_id]
            )
            .returning(AuthIdentity.id)
        )
        if inserted is None:
            owner = await db.scalar(
                select(AuthIdentity.user_id).where(
                    AuthIdentity.provider == body.provider,
                    AuthIdentity.provider_account_id == body.provider_account_id,
                )
            )
            if owner != body.user_id:
                raise ApiError(409, "IDENTITY_TAKEN", "That sign-in belongs to another account.")
            response.status_code = 200
    return body


@router.post("/verification-tokens", status_code=201)
async def create_verification_token(body: VerificationToken, request: Request) -> VerificationToken:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        await db.execute(
            delete(AuthVerificationToken).where(
                AuthVerificationToken.expires_at < datetime.now(UTC)
            )
        )
        await db.execute(
            insert(AuthVerificationToken).values(**body.model_dump()).on_conflict_do_nothing()
        )
    return body


@router.post("/verification-tokens/use")
async def use_verification_token(body: TokenRef, request: Request) -> VerificationToken:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        expires_at = await db.scalar(
            delete(AuthVerificationToken)
            .where(
                AuthVerificationToken.identifier == body.identifier,
                AuthVerificationToken.token == body.token,
            )
            .returning(AuthVerificationToken.expires_at)
        )
    if expires_at is None:
        raise ApiError(404, "VERIFICATION_TOKEN_NOT_FOUND", "That sign-in link isn't valid.")
    return VerificationToken(identifier=body.identifier, token=body.token, expires_at=expires_at)
