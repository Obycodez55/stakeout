import asyncio
import contextlib
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any

import anyio
import structlog
from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse
from fastapi.sse import format_sse_event
from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.types import Receive, Scope, Send

from stakeout_api.auth import CurrentUser
from stakeout_api.streams import StreamOut, stream_not_found, stream_out
from stakeout_api.timeline import HypePointOut, MomentOut, moment_items
from stakeout_contracts import CaptureEnded
from stakeout_contracts import HypePoint as HypeMessage
from stakeout_contracts import Moment as MomentMessage
from stakeout_shared.bus import CAPTURE_ENDED, UNDERSTANDING_HYPE, UNDERSTANDING_MOMENT
from stakeout_shared.db import Moment, Stream

MODELS: dict[str, type[MomentMessage] | type[HypeMessage] | type[CaptureEnded]] = {
    UNDERSTANDING_MOMENT: MomentMessage,
    UNDERSTANDING_HYPE: HypeMessage,
    CAPTURE_ENDED: CaptureEnded,
}

QUEUE_SIZE = 256
MAX_PER_USER = 10
KEEPALIVE_SECONDS = 15.0
LIFETIME_SECONDS = 15 * 60
RETRY_MS = 3000
RESUME_WINDOW_MS = 10 * 60 * 1000
RESUME_OVERLAP_MS = 5000
CLOCK_SKEW_MS = 60 * 1000
READ_COUNT = 100
BLOCK_MS = 1000
CLOSE_GRACE_SECONDS = 1.0

router = APIRouter(prefix="/v1/streams")
log = structlog.get_logger("stakeout.api.events")

_EVENT_ID = re.compile(r"(\d{1,15})(?:-\d{1,15})?")


def resume_start(last_event_id: str, now_ms: int) -> str | None:
    """Where to replay from, or None when the client has to reload."""
    match = _EVENT_ID.fullmatch(last_event_id)
    if match is None:
        return None
    ms = int(match[1])
    if not now_ms - RESUME_WINDOW_MS <= ms <= now_ms + CLOCK_SKEW_MS:
        return None
    return str(max(ms - RESUME_OVERLAP_MS, 0))


@dataclass(eq=False)
class Connection:
    user: uuid.UUID
    stream_id: str
    queue: asyncio.Queue[bytes]
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    evicted: bool = False


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _order(entry_id: str) -> tuple[int, int]:
    ms, _, seq = entry_id.partition("-")
    return int(ms), int(seq or 0)


def _frame(name: str, data: BaseModel | None, entry_id: str) -> bytes:
    return format_sse_event(
        event=name, data_str="{}" if data is None else data.model_dump_json(), id=entry_id
    )


def _log_failure(error: Exception) -> None:
    # Rendering a traceback blocks the loop, and an outage fails here every second.
    if isinstance(error, RedisError):
        log.warning("events.reader_failed", error=str(error))
    else:
        log.exception("events.reader_failed")


class Hub:
    """One per process: reads the bus once and feeds every connection from memory."""

    def __init__(self, redis: Redis, engine: AsyncEngine) -> None:
        self.redis = redis
        self.engine = engine
        self.streams: dict[str, set[Connection]] = {}
        self.users: dict[uuid.UUID, list[Connection]] = {}
        self.positions: dict[Any, Any] = {}
        self.task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        try:
            await self._find_positions()
        except Exception as error:
            _log_failure(error)
        self.task = asyncio.create_task(self._read())

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task

    def connect(self, user: uuid.UUID, stream_id: str) -> Connection:
        mine = self.users.setdefault(user, [])
        while len(mine) >= MAX_PER_USER:
            mine[0].evicted = True
            self.disconnect(mine[0])
        connection = Connection(user, stream_id, asyncio.Queue(QUEUE_SIZE))
        mine.append(connection)
        self.streams.setdefault(stream_id, set()).add(connection)
        return connection

    def disconnect(self, connection: Connection) -> None:
        connection.closed.set()
        mine = self.users.get(connection.user, [])
        if connection in mine:
            mine.remove(connection)
            if not mine:
                del self.users[connection.user]
        watching = self.streams.get(connection.stream_id)
        if watching is not None:
            watching.discard(connection)
            if not watching:
                del self.streams[connection.stream_id]

    async def _find_positions(self) -> None:
        # Fixed ids rather than "$", which would skip whatever arrives between two reads.
        for stream in MODELS:
            if stream not in self.positions:
                last = await self.redis.xrevrange(stream, count=1)
                self.positions[stream] = _text(last[0][0]) if last else "0-0"

    async def _read(self) -> None:
        while True:
            try:
                await self._find_positions()
                batch: Any = await self.redis.xread(
                    dict(self.positions), count=READ_COUNT, block=BLOCK_MS
                )
                for name, entries in batch or []:
                    stream = _text(name)
                    for entry_id, fields in entries:
                        await self._deliver(stream, _text(entry_id), fields)
                        self.positions[stream] = _text(entry_id)
            except Exception as error:
                _log_failure(error)
                await asyncio.sleep(1)

    async def _deliver(self, stream: str, entry_id: str, fields: dict[bytes, bytes]) -> None:
        message = self._parse(stream, entry_id, fields)
        if message is None or message.stream_id not in self.streams:
            return
        try:
            frames = await self._frames([(entry_id, message)])
        except ValueError:
            # A row or message that can't be rendered never will be, so retrying it would
            # stall every stream.
            log.exception("events.message_skipped", stream=stream, entry_id=entry_id)
            return
        for frame in frames:
            for connection in list(self.streams.get(message.stream_id, ())):
                try:
                    connection.queue.put_nowait(frame)
                except asyncio.QueueFull:
                    log.info("events.client_too_slow", stream_id=message.stream_id)
                    self.disconnect(connection)

    def _parse(
        self, stream: str, entry_id: str, fields: dict[bytes, bytes]
    ) -> MomentMessage | HypeMessage | CaptureEnded | None:
        try:
            return MODELS[stream].model_validate_json(fields.get(b"data", b""))
        except ValueError:
            log.warning("events.message_skipped", stream=stream, entry_id=entry_id)
            return None

    async def _frames(
        self, messages: Sequence[tuple[str, MomentMessage | HypeMessage | CaptureEnded]]
    ) -> list[bytes]:
        """Frames for one stream's messages, in order."""
        if not messages:
            return []
        stream_id = messages[0][1].stream_id
        frames: list[bytes] = []
        items: dict[str, MomentOut] = {}
        status: StreamOut | None = None
        moment_ids = [uuid.UUID(m.moment_id) for _, m in messages if isinstance(m, MomentMessage)]
        ended = any(isinstance(m, CaptureEnded) for _, m in messages)
        if moment_ids or ended:
            async with AsyncSession(self.engine) as db:
                row = await db.scalar(select(Stream).where(Stream.stream_id == stream_id))
                if row is None:
                    moment_ids = []
                elif ended:
                    status = await stream_out(db, row)
                moments = (
                    list(await db.scalars(select(Moment).where(Moment.id.in_(moment_ids))))
                    if moment_ids
                    else []
                )
            if row is not None and moments:
                built = await moment_items(self.engine, row, moments)
                items = {str(item.id): item for item in built}
        for entry_id, message in messages:
            match message:
                case HypeMessage():
                    point = HypePointOut(
                        window_start=message.window_start,
                        window_end=message.window_end,
                        score=message.score,
                    )
                    frames.append(_frame("hype", point, entry_id))
                case CaptureEnded() if status is not None:
                    frames.append(_frame("status", status, entry_id))
                case MomentMessage() if item := items.get(str(uuid.UUID(message.moment_id))):
                    frames.append(_frame("moment", item, entry_id))
        return frames

    async def replay(self, stream_id: str, last_event_id: str) -> list[bytes]:
        seconds, microseconds = await self.redis.time()
        now_ms = seconds * 1000 + microseconds // 1000
        start = resume_start(last_event_id, now_ms)
        if start is None:
            return [_frame("reset", None, f"{now_ms}-0")]
        missed = []
        for stream in MODELS:
            history: Any = await self.redis.xrange(stream, min=start)
            for raw_id, fields in history:
                entry_id = _text(raw_id)
                message = self._parse(stream, entry_id, fields)
                if message is not None and message.stream_id == stream_id:
                    missed.append((entry_id, message))
        missed.sort(key=lambda entry: _order(entry[0]))
        try:
            return await self._frames(missed)
        except ValueError:
            return await self._renderable(missed)

    async def _renderable(
        self, messages: Sequence[tuple[str, MomentMessage | HypeMessage | CaptureEnded]]
    ) -> list[bytes]:
        frames: list[bytes] = []
        for entry_id, message in messages:
            try:
                frames += await self._frames([(entry_id, message)])
            except ValueError:
                log.exception("events.message_skipped", entry_id=entry_id)
        return frames


class EventStream(StreamingResponse):
    media_type = "text/event-stream"

    def __init__(self, hub: Hub, connection: Connection, last_event_id: str | None) -> None:
        self.hub = hub
        self.connection = connection
        self.last_event_id = last_event_id
        super().__init__(
            self._body(), headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        )

    async def _body(self) -> AsyncGenerator[bytes]:
        yield format_sse_event(retry=RETRY_MS)
        if self.last_event_id:
            for frame in await self.hub.replay(self.connection.stream_id, self.last_event_id):
                yield frame
        while True:
            try:
                async with asyncio.timeout(KEEPALIVE_SECONDS):
                    frame = await self.connection.queue.get()
            except TimeoutError:
                frame = format_sse_event(comment="keep-alive")
            yield frame

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.hub.disconnect(self.connection)

    async def stream_response(self, send: Send) -> None:
        await send(
            {"type": "http.response.start", "status": 200, "headers": self.raw_headers},
        )
        # Cancelling is the only way out of a send that is blocked on a client not reading.
        async with anyio.create_task_group() as tasks:

            async def close_when_due() -> None:
                with anyio.move_on_after(LIFETIME_SECONDS):
                    await self.connection.closed.wait()
                tasks.cancel_scope.cancel()

            tasks.start_soon(close_when_due)
            body: AsyncIterator[Any] = self.body_iterator.__aiter__()
            async for chunk in body:
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
        with anyio.move_on_after(CLOSE_GRACE_SECONDS):
            # Without being told, the client would reconnect and close the next oldest.
            last = (
                format_sse_event(event="evicted", data_str="{}") if self.connection.evicted else b""
            )
            await send({"type": "http.response.body", "body": last, "more_body": False})


@router.get(
    "/{id}/events",
    status_code=200,
    response_class=EventStream,
    responses={
        200: {
            "model": MomentOut | HypePointOut | StreamOut,
            "description": "Server-sent events: `moment` (MomentOut), `hype` (HypePointOut), "
            "`status` (StreamOut), `reset` (an empty object) when the client has to reload, and "
            "`evicted` (an empty object) when a newer connection took this one's place.",
        }
    },
)
async def stream_events(
    id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    last_event_id: Annotated[str | None, Header()] = None,
) -> EventStream:
    async with AsyncSession(request.app.state.engine) as db:
        stream = await db.get(Stream, id)
    if stream is None:
        raise stream_not_found(id)
    hub: Hub = request.app.state.hub
    return EventStream(hub, hub.connect(user, stream.stream_id), last_event_id)
