import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol


@dataclass(frozen=True)
class ChatMessage:
    id: str
    sent_at: datetime
    author: str
    text: str
    emotes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChatStatus:
    available: bool
    reason: str | None = None


type ChatEvent = ChatMessage | ChatStatus


class ChatSource(Protocol):
    name: str

    def events(self) -> AsyncIterator[ChatEvent]: ...


class Clock(Protocol):
    def now(self) -> datetime: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
