import base64
import uuid
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from pydantic import AfterValidator, BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.auth import CurrentUser
from stakeout_api.errors import ApiError
from stakeout_shared.db import PushSubscription
from stakeout_shared.settings import Settings

router = APIRouter(prefix="/v1/push")
dev_router = APIRouter(prefix="/dev", include_in_schema=False)

_STATIC = Path(__file__).parent
# We post to whatever endpoint is stored, so only the browsers' own push services are accepted.
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com")
PUSH_HOST_SUFFIXES = (".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")


def _push_url(value: str) -> str:
    # backslashes, spaces and userinfo are read differently by different URL parsers
    plain = value.isascii() and value.isprintable() and not {" ", "\\"} & set(value)
    parts = urlsplit(value)
    if len(value) > 2000 or not plain or parts.scheme != "https" or "@" in parts.netloc:
        raise ValueError("must be an https URL of at most 2000 characters")
    host = parts.hostname or ""
    if host not in PUSH_HOSTS and not host.endswith(PUSH_HOST_SUFFIXES):
        raise ValueError("must belong to a known browser push service")
    return value


def _decoded(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _p256_point(value: str) -> str:
    point = _decoded(value)
    if len(point) != 65 or point[0] != 4:
        raise ValueError("must be an uncompressed P-256 public key in base64url")
    return value


def _auth_secret(value: str) -> str:
    if len(_decoded(value)) != 16:
        raise ValueError("must be 16 bytes in base64url")
    return value


Endpoint = Annotated[str, AfterValidator(_push_url)]


class SubscriptionKeys(BaseModel):
    p256dh: Annotated[str, AfterValidator(_p256_point)]
    auth: Annotated[str, AfterValidator(_auth_secret)]


class SubscriptionIn(BaseModel):
    endpoint: Endpoint
    keys: SubscriptionKeys


class SubscriptionRef(BaseModel):
    endpoint: Endpoint


class SubscriptionOut(BaseModel):
    id: uuid.UUID


class PublicKey(BaseModel):
    key: str


@router.get("/key")
async def public_key(request: Request) -> PublicKey:
    settings: Settings = request.app.state.settings
    if settings.push.vapid_public_key is None:
        raise ApiError(503, "PUSH_NOT_CONFIGURED", "Web push isn't set up on this server.")
    return PublicKey(key=settings.push.vapid_public_key)


@router.post("/subscriptions", status_code=201)
async def subscribe(
    body: SubscriptionIn, request: Request, response: Response, user: CurrentUser
) -> SubscriptionOut:
    # The endpoint belongs to one browser, so whoever signed in there last gets its alerts.
    values = {
        "user_id": user,
        "p256dh": body.keys.p256dh,
        "auth": body.keys.auth,
        "user_agent": request.headers.get("User-Agent", "")[:300] or None,
        "failure_count": 0,
        "unreachable_count": 0,
    }
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        subscription_id = await db.scalar(
            insert(PushSubscription)
            .values(endpoint=body.endpoint, **values)
            .on_conflict_do_nothing(index_elements=[PushSubscription.endpoint])
            .returning(PushSubscription.id)
        )
        if subscription_id is None:
            response.status_code = 200
            await db.execute(
                update(PushSubscription)
                .where(PushSubscription.endpoint == body.endpoint)
                .values(**values)
            )
            subscription_id = await db.scalar(
                select(PushSubscription.id).where(PushSubscription.endpoint == body.endpoint)
            )
        assert subscription_id is not None
    return SubscriptionOut(id=subscription_id)


@router.delete("/subscriptions", status_code=204)
async def unsubscribe(body: SubscriptionRef, request: Request, user: CurrentUser) -> Response:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        await db.execute(
            delete(PushSubscription).where(
                PushSubscription.endpoint == body.endpoint, PushSubscription.user_id == user
            )
        )
    return Response(status_code=204)


@dev_router.get("/push")
async def dev_page() -> FileResponse:
    return FileResponse(_STATIC / "dev_push.html", media_type="text/html")


# Served from /dev/ and not /dev/push/, so that its scope covers the page.
@dev_router.get("/push-sw.js")
async def dev_service_worker() -> FileResponse:
    return FileResponse(_STATIC / "dev_push_sw.js", media_type="text/javascript")
