import time
import uuid

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import ChatReplayWindow
from stakeout_contracts import ChatWindow as ChatWindowMessage
from stakeout_perception.chat.stats import WindowMessage, window_stats
from stakeout_perception.chat.windows import ClosedWindow, PeopleCounter
from stakeout_perception.common import StreamNotRegisteredError
from stakeout_shared.bus import PERCEPTION_CHAT, publish
from stakeout_shared.db import ChatWindow, Stream
from stakeout_shared.settings import BusSettings

CHAT_WINDOW = "ChatWindow"
SOURCE_REPLAY = "replay"
REPLAY_IDLE_S = 3600.0


def chat_window_message_id(stream_id: str, window_start: int) -> str:
    return f"{stream_id}:chat:{window_start}"


class ChatWindowSink:
    def __init__(self, engine: AsyncEngine, redis: Redis, bus: BusSettings) -> None:
        self.engine = engine
        self.redis = redis
        self.bus = bus
        self._replay_people: dict[str, tuple[float, PeopleCounter]] = {}

    def _people(self, stream_id: str) -> PeopleCounter:
        # A replay's end can be heard before its last windows, so its counter goes once unused.
        now = time.monotonic()
        self._replay_people = {
            key: (used, counter)
            for key, (used, counter) in self._replay_people.items()
            if now - used < REPLAY_IDLE_S
        }
        _, people = self._replay_people.get(stream_id, (now, PeopleCounter()))
        self._replay_people[stream_id] = (now, people)
        return people

    async def write_replay(self, message: ChatReplayWindow) -> None:
        async with self.engine.connect() as conn:
            stream_pk = await conn.scalar(
                select(Stream.id).where(Stream.stream_id == message.stream_id)
            )
        if stream_pk is None:
            raise StreamNotRegisteredError(f"stream {message.stream_id!r} has no streams row")
        stats = window_stats(
            [
                WindowMessage(m.stream_time, m.author_hash, m.text, tuple(m.emotes or ()))
                for m in message.messages
            ]
        )
        available = message.chat_available is not False
        authors = [m.author_hash for m in message.messages] if available else None
        window = ClosedWindow(
            message.window_start,
            message.window_end,
            available,
            stats,
            *self._people(message.stream_id).add(message.window_start, authors),
        )
        await self.write(stream_pk, message.stream_id, SOURCE_REPLAY, window)

    async def write(
        self, stream_pk: uuid.UUID, stream_id: str, source: str, window: ClosedWindow
    ) -> None:
        stats = window.stats
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(ChatWindow)
                .values(
                    stream_id=stream_pk,
                    window_start=window.window_start,
                    window_end=window.window_end,
                    chat_available=window.chat_available,
                    message_count=stats.message_count,
                    unique_authors=stats.unique_authors,
                    emote_count=stats.emote_count,
                    top_emotes=stats.top_emotes,
                    top_tokens=stats.top_tokens,
                    sample=stats.sample,
                    source=source,
                    people_60s=window.people_60s,
                    people_20m=window.people_20m,
                )
                .on_conflict_do_nothing(
                    index_elements=[ChatWindow.stream_id, ChatWindow.window_start]
                )
            )
            row = (
                await conn.execute(
                    select(ChatWindow).where(
                        ChatWindow.stream_id == stream_pk,
                        ChatWindow.window_start == window.window_start,
                    )
                )
            ).one()
        published = ChatWindowMessage(
            stream_id=stream_id,
            window_start=row.window_start,
            window_end=row.window_end,
            chat_available=row.chat_available,
            message_count=row.message_count,
            unique_authors=row.unique_authors,
            people_60s=row.people_60s,
            people_20m=row.people_20m,
            emote_count=row.emote_count,
            top_emotes=row.top_emotes,
            top_tokens=row.top_tokens,
            sample=row.sample,
            source=row.source,
        )
        await publish(
            self.redis,
            PERCEPTION_CHAT,
            CHAT_WINDOW,
            chat_window_message_id(stream_id, row.window_start),
            published.model_dump(mode="json", exclude_none=True),
            self.bus,
        )
