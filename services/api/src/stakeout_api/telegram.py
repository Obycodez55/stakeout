from datetime import datetime

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, update

from stakeout_api.auth import CurrentUser
from stakeout_api.errors import ApiError
from stakeout_shared.db import User
from stakeout_shared.settings import Settings
from stakeout_shared.telegram_link import create_link_code

router = APIRouter(prefix="/v1/telegram")


class TelegramLink(BaseModel):
    url: str
    expires_at: datetime


@router.post("/link", status_code=201)
async def link(request: Request, user: CurrentUser) -> TelegramLink:
    settings: Settings = request.app.state.settings
    bot = settings.telegram.bot_username
    if bot is None:
        raise ApiError(503, "TELEGRAM_NOT_CONFIGURED", "Telegram isn't set up on this server.")
    code, expires_at = await create_link_code(request.app.state.engine, user)
    return TelegramLink(url=f"https://t.me/{bot}?start={code}", expires_at=expires_at)


@router.delete("", status_code=204)
async def disconnect(request: Request, user: CurrentUser) -> Response:
    async with request.app.state.engine.begin() as connection:
        await connection.execute(
            update(User)
            .where(User.id == user)
            .values(telegram_user_id=None, telegram_chat_id=None, updated_at=func.now())
        )
    return Response(status_code=204)
