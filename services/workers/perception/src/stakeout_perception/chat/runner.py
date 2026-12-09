import asyncio
import contextlib
from datetime import datetime
from typing import Any, Protocol

import structlog

from stakeout_perception.chat.model import ChatMessage, ChatSource, ChatStatus, Clock
from stakeout_perception.chat.stats import WindowMessage, author_hash
from stakeout_perception.chat.windows import ClosedWindow, WindowAccumulator

TICK_SECONDS = 1.0
RAW_FLUSH_SECONDS = 5.0
LATE_LOG_SECONDS = 60.0

log = structlog.get_logger("stakeout.perception.chat")


class WindowWriter(Protocol):
    async def write(
        self, stream_pk: Any, stream_id: str, source: str, window: ClosedWindow
    ) -> None: ...


class RawLog(Protocol):
    async def add(self, stream_time: float, message: ChatMessage) -> None: ...

    async def flush(self) -> None: ...


class StreamChat:
    def __init__(
        self,
        *,
        stream_pk: Any,
        stream_id: str,
        source: ChatSource,
        sink: WindowWriter,
        raw: RawLog,
        clock: Clock,
        anchor: datetime,
        last_closed_end: int | None,
    ) -> None:
        self.stream_pk = stream_pk
        self.stream_id = stream_id
        self.source = source
        self.sink = sink
        self.raw = raw
        self.clock = clock
        self.anchor = anchor
        self.last_closed_end = last_closed_end
        self.pending: list[ClosedWindow] = []
        self.windows: WindowAccumulator | None = None
        self.next_flush = 0.0
        self.next_late_log = 0.0

    def start(self) -> None:
        now = self._now()
        self.windows = WindowAccumulator(now, self.last_closed_end)
        self.next_flush = now + RAW_FLUSH_SECONDS
        self.next_late_log = now + LATE_LOG_SECONDS

    async def run(self) -> None:
        self.start()
        pump = asyncio.create_task(self.consume())
        try:
            while True:
                await self.tick()
                await self.clock.sleep(TICK_SECONDS)
        finally:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump
            await asyncio.shield(self.raw.flush())

    async def consume(self) -> None:
        assert self.windows is not None
        try:
            async for event in self.source.events():
                if isinstance(event, ChatStatus):
                    self.windows.set_available(event.available, self._now())
                else:
                    await self._add(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("chat.source_failed", stream_id=self.stream_id)
        self.windows.set_available(False, self._now())

    async def tick(self) -> None:
        assert self.windows is not None
        now = self._now()
        self.pending.extend(self.windows.close_ready(now))
        while self.pending:
            try:
                await self.sink.write(
                    self.stream_pk, self.stream_id, self.source.name, self.pending[0]
                )
            except Exception:
                log.warning("chat.window_write_failed", stream_id=self.stream_id, exc_info=True)
                break
            self.pending.pop(0)
        if now >= self.next_flush:
            await self.raw.flush()
            self.next_flush = now + RAW_FLUSH_SECONDS
        if now >= self.next_late_log:
            late = self.windows.take_late()
            if late:
                log.info("chat.late_messages", stream_id=self.stream_id, count=late)
            self.next_late_log = now + LATE_LOG_SECONDS

    async def _add(self, message: ChatMessage) -> None:
        assert self.windows is not None
        stream_time = (message.sent_at - self.anchor).total_seconds()
        if stream_time >= 0:
            await self.raw.add(stream_time, message)
        self.windows.add(
            WindowMessage(
                stream_time,
                author_hash(self.stream_id, message.author),
                message.text,
                message.emotes,
            )
        )

    def _now(self) -> float:
        return (self.clock.now() - self.anchor).total_seconds()
