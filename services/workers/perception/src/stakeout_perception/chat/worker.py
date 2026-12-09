import asyncio
import socket
from collections.abc import AsyncIterator

import httpx
import structlog
from redis.asyncio import Redis

from stakeout_contracts import CaptureEnded, CaptureRequested, ChatReplayWindow
from stakeout_perception.chat.manager import ChatManager, SourceFactory, StreamRef
from stakeout_perception.chat.model import ChatEvent, ChatSource, ChatStatus, Clock, SystemClock
from stakeout_perception.chat.twitch import TwitchChatSource, channel_of
from stakeout_perception.chat.youtube import YouTubeChatSource, YouTubeQuota
from stakeout_shared.bus import (
    CAPTURE_ENDED,
    CAPTURE_REQUESTED,
    CHAT_REPLAY,
    consume,
    stop_on_signals,
)
from stakeout_shared.db import create_engine
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client

STAGE = "perception"
GROUP = "perception-chat"
HTTP_TIMEOUT = httpx.Timeout(30.0, read=300.0)

log = structlog.get_logger("stakeout.perception.chat")


class UnavailableSource:
    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason

    async def events(self) -> AsyncIterator[ChatEvent]:
        log.warning("chat.unavailable", source=self.name, reason=self.reason)
        yield ChatStatus(False, self.reason)


def chat_source_factory(settings: Settings, http: httpx.AsyncClient, clock: Clock) -> SourceFactory:
    quota = YouTubeQuota(clock)

    def make(ref: StreamRef) -> ChatSource | None:
        if ref.platform == "twitch":
            return TwitchChatSource(channel_of(ref.stream_id), clock)
        if ref.platform != "youtube":
            return None
        key = settings.chat.youtube_api_key
        if key is None:
            return UnavailableSource("youtube", "no_api_key")
        return YouTubeChatSource(
            ref.stream_id.removeprefix("yt:"), key.get_secret_value(), http, quota, clock
        )

    return make


async def consume_chat(
    redis: Redis, manager: ChatManager, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    async def requested(message: CaptureRequested) -> None:
        await manager.ensure(message.stream_id)

    async def ended(message: CaptureEnded) -> None:
        manager.wake.set()

    async def replay_window(message: ChatReplayWindow) -> None:
        await manager.sink.write_replay(message)

    await asyncio.gather(
        consume(
            redis,
            stage=STAGE,
            stream=CHAT_REPLAY,
            group=GROUP,
            consumer=consumer,
            model=ChatReplayWindow,
            handler=replay_window,
            bus=settings.bus,
            stop=stop,
        ),
        consume(
            redis,
            stage=STAGE,
            stream=CAPTURE_REQUESTED,
            group=GROUP,
            consumer=consumer,
            model=CaptureRequested,
            handler=requested,
            bus=settings.bus,
            stop=stop,
        ),
        consume(
            redis,
            stage=STAGE,
            stream=CAPTURE_ENDED,
            group=GROUP,
            consumer=consumer,
            model=CaptureEnded,
            handler=ended,
            bus=settings.bus,
            stop=stop,
        ),
        manager.supervise(stop),
    )


async def run_chat_worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    clock = SystemClock()
    try:
        async with (
            create_s3_client(settings.storage) as s3,
            httpx.AsyncClient(timeout=HTTP_TIMEOUT) as http,
        ):
            manager = ChatManager(
                settings, engine, redis, s3, clock, chat_source_factory(settings, http, clock)
            )
            try:
                await manager.recover()
                with stop_on_signals(stop):
                    await consume_chat(redis, manager, settings, stop, socket.gethostname())
            finally:
                await manager.close()
    finally:
        await redis.aclose()
        await engine.dispose()
