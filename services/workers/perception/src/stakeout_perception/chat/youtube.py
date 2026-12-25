import json
from collections import deque
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import structlog

from stakeout_perception.chat.model import ChatEvent, ChatMessage, ChatStatus, Clock
from stakeout_perception.chat.stats import youtube_emotes

API_BASE = "https://www.googleapis.com/youtube/v3"
FALLBACK_FAILURES = 3
FALLBACK_WINDOW_SECONDS = 120
MIN_STREAM_SECONDS = 30
MIN_POLL_SECONDS = 10.0
BACKOFF_SECONDS = (2.0, 5.0, 15.0, 30.0)
SEEN_LIMIT = 10_000
MAX_QUOTA_SLEEP_SECONDS = 60.0
VIDEOS_UNITS = 1
CHAT_UNITS = 5
PACIFIC = ZoneInfo("America/Los_Angeles")
QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded"}
UNAVAILABLE_REASONS = {"liveChatDisabled", "forbidden", "liveChatNotFound"}
TEXT_MESSAGE = "textMessageEvent"
CHAT_ENDED_EVENT = "chatEndedEvent"

log = structlog.get_logger("stakeout.perception.chat")


def next_pacific_midnight(now: datetime) -> datetime:
    local = now.astimezone(PACIFIC)
    midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), PACIFIC)
    return midnight.astimezone(now.tzinfo)


class YouTubeQuota:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.units_today = 0
        self.exhausted_until: datetime | None = None
        self._resets_at = next_pacific_midnight(clock.now())

    def charge(self, call: str, units: int, **context: Any) -> None:
        now = self.clock.now()
        if now >= self._resets_at:
            self.units_today = 0
            self._resets_at = next_pacific_midnight(now)
        self.units_today += units
        log.info(
            "chat.youtube.call", call=call, units=units, units_today=self.units_today, **context
        )

    def exhaust(self) -> None:
        if not self.exhausted:
            self.exhausted_until = next_pacific_midnight(self.clock.now())
            log.warning("chat.quota_exhausted", until=self.exhausted_until.isoformat())

    @property
    def exhausted(self) -> bool:
        return self.exhausted_until is not None and self.clock.now() < self.exhausted_until

    async def wait_for_reset(self) -> None:
        while self.exhausted_until is not None and self.clock.now() < self.exhausted_until:
            remaining = (self.exhausted_until - self.clock.now()).total_seconds()
            await self.clock.sleep(min(remaining, MAX_QUOTA_SLEEP_SECONDS))
        self.exhausted_until = None


class _QuotaExceededError(Exception):
    pass


class _UnavailableError(Exception):
    pass


class _EndedError(Exception):
    pass


class _TransientError(Exception):
    pass


def _error_reason(status: int, body: bytes) -> Exception:
    try:
        reason = json.loads(body)["error"]["errors"][0]["reason"]
    except (ValueError, KeyError, IndexError, TypeError):
        return _TransientError(f"http {status}")
    if reason in QUOTA_REASONS:
        return _QuotaExceededError(reason)
    if reason in UNAVAILABLE_REASONS:
        return _UnavailableError(reason)
    if reason == "liveChatEnded":
        return _EndedError(reason)
    return _TransientError(f"http {status} {reason}")


def _parse_message(raw: dict[str, Any]) -> ChatMessage | None:
    snippet = raw.get("snippet", {})
    if snippet.get("type") != TEXT_MESSAGE:
        return None
    text = snippet.get("displayMessage") or ""
    return ChatMessage(
        id=raw["id"],
        sent_at=datetime.fromisoformat(snippet["publishedAt"]),
        author=raw.get("authorDetails", {}).get("channelId", ""),
        text=text,
        emotes=tuple(youtube_emotes(text)),
    )


def _objects(buffer: str) -> tuple[list[dict[str, Any]], str]:
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    while True:
        buffer = buffer.lstrip(" \r\n\t,[")
        if not buffer or buffer.startswith("]"):
            return found, "" if buffer.startswith("]") else buffer
        try:
            value, end = decoder.raw_decode(buffer)
        except ValueError:
            return found, buffer
        found.append(value)
        buffer = buffer[end:]


class YouTubeChatSource:
    name = "youtube"

    def __init__(
        self,
        video_id: str,
        api_key: str,
        http: httpx.AsyncClient,
        quota: YouTubeQuota,
        clock: Clock,
        base_url: str = API_BASE,
        seen_limit: int = SEEN_LIMIT,
    ) -> None:
        self.video_id = video_id
        self.api_key = api_key
        self.http = http
        self.quota = quota
        self.clock = clock
        self.base_url = base_url
        self.page_token: str | None = None
        self.seen: set[str] = set()
        self.seen_order: deque[str] = deque(maxlen=seen_limit)
        self.consecutive_failures = 0
        self.failures: deque[datetime] = deque()
        self.polling = False

    async def events(self) -> AsyncIterator[ChatEvent]:
        chat_id: str | None = None
        down = False
        while True:
            if self.quota.exhausted:
                yield ChatStatus(False, "quota_exhausted")
                await self.quota.wait_for_reset()
                yield ChatStatus(True)
            try:
                if chat_id is None:
                    chat_id = await self._chat_id()
                async for batch in self._batches(chat_id):
                    if down:
                        down = False
                        yield ChatStatus(True)
                    for raw in batch:
                        message = _parse_message(raw)
                        if message is not None and message.id not in self.seen:
                            self._remember(message.id)
                            yield message
            except _QuotaExceededError:
                self.quota.exhaust()
            except _UnavailableError as exc:
                log.warning("chat.unavailable", video_id=self.video_id, reason=str(exc))
                yield ChatStatus(False, str(exc))
                return
            except _EndedError:
                return
            except (_TransientError, httpx.HTTPError) as exc:
                self._record_failure(exc)
                if not down:
                    down = True
                    yield ChatStatus(False, "disconnected")
                delay = BACKOFF_SECONDS[min(self.consecutive_failures, len(BACKOFF_SECONDS)) - 1]
                await self.clock.sleep(delay)

    def _remember(self, message_id: str) -> None:
        if len(self.seen_order) == self.seen_order.maxlen:
            self.seen.discard(self.seen_order[0])
        self.seen_order.append(message_id)
        self.seen.add(message_id)

    def _record_failure(self, exc: Exception) -> None:
        self.consecutive_failures += 1
        log.warning(
            "chat.youtube.stream_failed",
            video_id=self.video_id,
            error=str(exc),
            polling=self.polling,
            consecutive=self.consecutive_failures,
        )
        if self.polling:
            return
        now = self.clock.now()
        self.failures.append(now)
        while (now - self.failures[0]).total_seconds() > FALLBACK_WINDOW_SECONDS:
            self.failures.popleft()
        if len(self.failures) >= FALLBACK_FAILURES:
            self.polling = True
            log.warning("chat.youtube.fallback", video_id=self.video_id)

    async def _chat_id(self) -> str:
        self.quota.charge("videos.list", VIDEOS_UNITS, video_id=self.video_id)
        response = await self.http.get(
            f"{self.base_url}/videos",
            params={"part": "liveStreamingDetails", "id": self.video_id, "key": self.api_key},
        )
        if response.status_code >= 400:
            raise _error_reason(response.status_code, response.content)
        items = response.json().get("items", [])
        chat_id = (
            items[0].get("liveStreamingDetails", {}).get("activeLiveChatId") if items else None
        )
        if not chat_id:
            raise _UnavailableError("no_active_live_chat")
        return str(chat_id)

    def _params(self, chat_id: str) -> dict[str, str]:
        params = {"liveChatId": chat_id, "part": "snippet,authorDetails", "key": self.api_key}
        if self.page_token:
            params["pageToken"] = self.page_token
        return params

    def _batches(self, chat_id: str) -> AsyncIterator[list[dict[str, Any]]]:
        return self._poll(chat_id) if self.polling else self._stream(chat_id)

    async def _stream(self, chat_id: str) -> AsyncIterator[list[dict[str, Any]]]:
        self.quota.charge("streamList", CHAT_UNITS, video_id=self.video_id)
        started = self.clock.now()
        pages = 0
        async with self.http.stream(
            "GET", f"{self.base_url}/liveChat/messages/stream", params=self._params(chat_id)
        ) as response:
            if response.status_code >= 400:
                raise _error_reason(response.status_code, await response.aread())
            buffer = ""
            async for chunk in response.aiter_text():
                objects, buffer = _objects(buffer + chunk)
                for page in objects:
                    self.page_token = page.get("nextPageToken", self.page_token)
                    items = page.get("items", [])
                    pages += 1
                    self.consecutive_failures = 0
                    if any(i.get("snippet", {}).get("type") == CHAT_ENDED_EVENT for i in items):
                        raise _EndedError("chatEnded")
                    yield items
        if pages == 0 and (self.clock.now() - started).total_seconds() < MIN_STREAM_SECONDS:
            raise _TransientError("connection closed with nothing delivered")

    async def _poll(self, chat_id: str) -> AsyncIterator[list[dict[str, Any]]]:
        while True:
            self.quota.charge("liveChatMessages.list", CHAT_UNITS, video_id=self.video_id)
            response = await self.http.get(
                f"{self.base_url}/liveChat/messages", params=self._params(chat_id)
            )
            if response.status_code >= 400:
                raise _error_reason(response.status_code, response.content)
            page = response.json()
            self.consecutive_failures = 0
            self.page_token = page.get("nextPageToken", self.page_token)
            yield page.get("items", [])
            interval = page.get("pollingIntervalMillis", 0) / 1000
            await self.clock.sleep(max(interval, MIN_POLL_SECONDS))
