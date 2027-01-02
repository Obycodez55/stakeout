"""The browser's WebSocket; packages/contracts/ingest.md describes it."""

import asyncio
import contextlib
import struct
import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from stakeout_api import browser_capture
from stakeout_contracts import (
    IngestAck,
    IngestAuth,
    IngestCapture,
    IngestClientMessage,
    IngestEnded,
    IngestReady,
    IngestRefused,
    IngestStart,
)
from stakeout_shared.auth import BrowserClaims, InvalidTokenError, verify_browser_token
from stakeout_shared.capture_switch import BROWSER, capture_enabled
from stakeout_shared.db import ENDED_BROWSER_STOPPED, ENDED_KILL_SWITCH, Browser

AUTH_WAIT_SECONDS = 5.0
# How long a browser disconnected in Settings can stay connected while it sends nothing.
CHECK_SECONDS = 20.0
OWNER_TTL_SECONDS = 3600

CLOSE_UNAUTHENTICATED = 4001
CLOSE_EXPIRED = 4002
CLOSE_DISCONNECTED = 4003
CLOSE_REPLACED = 4004
CLOSE_FAILED = 1011

CHUNK_HEADER = struct.Struct(">B16sII")
CHUNK_VERSION = 1

router = APIRouter()
log = structlog.get_logger("stakeout.api.ingest")


class _Close(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _owner_key(browser: uuid.UUID) -> str:
    return f"stakeout:ingest:browser:{browser}"


class Connection:
    def __init__(self, websocket: WebSocket) -> None:
        self.websocket = websocket
        state = websocket.app.state
        self.engine = state.engine
        self.redis = state.redis
        self.s3 = state.s3
        self.settings = state.settings
        self.id = uuid.uuid4().hex

    async def run(self) -> None:
        try:
            await self._serve()
        except _Close as close:
            log.info("ingest.closing", code=close.code)
            await self.websocket.close(close.code)
        except WebSocketDisconnect:
            pass
        except Exception:
            # whatever wasn't acknowledged is sent again on reconnecting
            log.exception("ingest.failed")
            await self.websocket.close(CLOSE_FAILED)

    async def _serve(self) -> None:
        try:
            async with asyncio.timeout(AUTH_WAIT_SECONDS):
                first = await self._receive()
        except TimeoutError:
            raise _Close(CLOSE_UNAUTHENTICATED) from None
        message = self._parse(first.get("text"))
        if not isinstance(message, IngestAuth):
            raise _Close(CLOSE_UNAUTHENTICATED)
        self.claims = self._verify(message.token)
        await self.redis.set(_owner_key(self.claims.browser), self.id, ex=OWNER_TTL_SECONDS)
        with structlog.contextvars.bound_contextvars(browser_id=str(self.claims.browser)):
            await self._check()
            await self._ready()
            await self._loop()

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_check = loop.time() + CHECK_SECONDS
        receiving = asyncio.ensure_future(self._receive())
        try:
            while True:
                left = (self.claims.expires_at - datetime.now(UTC)).total_seconds()
                if left <= 0:
                    raise _Close(CLOSE_EXPIRED)
                await asyncio.wait([receiving], timeout=max(0, min(left, next_check - loop.time())))
                if loop.time() >= next_check:
                    next_check = loop.time() + CHECK_SECONDS
                    await self._check()
                    await self._apply_switch()
                if receiving.done() and datetime.now(UTC) < self.claims.expires_at:
                    message = receiving.result()
                    await self._check()
                    await self._handle(message)
                    receiving = asyncio.ensure_future(self._receive())
        finally:
            receiving.cancel()
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect):
                await receiving

    async def _receive(self) -> Any:
        message = await self.websocket.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code", 1000))
        return message

    async def _send(self, message: BaseModel) -> None:
        await self.websocket.send_text(message.model_dump_json(exclude_none=True))

    def _parse(self, text: str | None) -> Any:
        if text is None:
            return None
        try:
            return IngestClientMessage.model_validate_json(text).root
        except ValidationError:
            return None

    def _verify(self, token: str) -> BrowserClaims:
        secret = self.settings.auth.jwt_secret
        if secret is None:
            raise RuntimeError("AUTH__JWT_SECRET is not set")
        try:
            return verify_browser_token(secret, token)
        except InvalidTokenError:
            raise _Close(CLOSE_UNAUTHENTICATED) from None

    async def _check(self) -> None:
        async with self.engine.connect() as conn:
            connected = await conn.scalar(
                select(Browser.id).where(
                    Browser.id == self.claims.browser,
                    Browser.user_id == self.claims.user,
                    Browser.revoked_at.is_(None),
                )
            )
        if connected is None:
            raise _Close(CLOSE_DISCONNECTED)
        # a newer connection of this browser, in this process or another, takes the key
        key = _owner_key(self.claims.browser)
        await self.redis.set(key, self.id, ex=OWNER_TTL_SECONDS, nx=True)
        if await self.redis.get(key) != self.id.encode():
            raise _Close(CLOSE_REPLACED)
        await self.redis.expire(key, OWNER_TTL_SECONDS)

    async def _apply_switch(self) -> None:
        if await capture_enabled(self.redis, self.settings.capture, BROWSER):
            return
        for capture_id in await browser_capture.open_sessions(self.engine, self.claims.browser):
            await self._end(capture_id, ENDED_KILL_SWITCH)

    async def _ready(self) -> None:
        await self._send(IngestReady(type="ready", expires_at=self.claims.expires_at))

    async def _end(self, capture_id: str, reason: str) -> None:
        reason = await browser_capture.end_browser_session(
            self.engine, self.redis, self.settings, self.claims.browser, capture_id, reason
        )
        await self._send(IngestEnded(type="ended", capture_id=capture_id, reason=reason))

    async def _refuse(self, reason: str, **about: Any) -> None:
        log.info("ingest.refused", reason=reason, **about)
        await self._send(IngestRefused(type="refused", reason=reason, **about))

    async def _handle(self, message: Any) -> None:
        if message.get("bytes") is not None:
            await self._chunk(message["bytes"])
            return
        request = self._parse(message.get("text"))
        if request is None:
            await self._refuse("bad_message")
        elif isinstance(request, IngestAuth):
            claims = self._verify(request.token)
            if (claims.user, claims.browser) != (self.claims.user, self.claims.browser):
                raise _Close(CLOSE_UNAUTHENTICATED)
            self.claims = claims
            await self._ready()
        elif isinstance(request, IngestStart):
            try:
                capture_id = await browser_capture.open_browser_session(
                    self.engine,
                    self.redis,
                    self.settings.capture,
                    self.claims.user,
                    self.claims.browser,
                    request.stream_id,
                )
            except browser_capture.Refused as exc:
                await self._refuse(exc.reason, stream_id=request.stream_id)
                return
            await self._send(
                IngestCapture(type="capture", stream_id=request.stream_id, capture_id=capture_id)
            )
        else:
            try:
                await self._end(request.capture_id, ENDED_BROWSER_STOPPED)
            except browser_capture.Refused as exc:
                await self._refuse(exc.reason, capture_id=request.capture_id)

    async def _chunk(self, data: bytes) -> None:
        if len(data) < CHUNK_HEADER.size or data[0] != CHUNK_VERSION:
            await self._refuse("bad_message")
            return
        _, raw_id, seq, samples = CHUNK_HEADER.unpack_from(data)
        capture_id = str(uuid.UUID(bytes=raw_id))
        try:
            await browser_capture.publish_chunk(
                self.engine,
                self.redis,
                self.s3,
                self.settings,
                self.claims.browser,
                capture_id,
                seq,
                samples,
                data[CHUNK_HEADER.size :],
            )
        except browser_capture.Refused as exc:
            await self._refuse(exc.reason, capture_id=capture_id, seq=seq)
            return
        await self._send(IngestAck(type="ack", capture_id=capture_id, seq=seq))


@router.websocket("/v1/ingest")
async def ingest(websocket: WebSocket) -> None:
    await websocket.accept()
    await Connection(websocket).run()
