import random
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

import aiohttp
import structlog

from stakeout_perception.chat.model import ChatEvent, ChatMessage, ChatStatus, Clock
from stakeout_shared.bus import log_unknown_value

IRC_URL = "wss://irc-ws.chat.twitch.tv"
BACKOFF_SECONDS = (2.0, 5.0, 15.0, 30.0)
SEEN_LIMIT = 10_000
HEARTBEAT_SECONDS = 30.0
ACTION_PREFIX = "\x01ACTION "
IGNORED_COMMANDS = frozenset(
    {
        "001",
        "002",
        "003",
        "004",
        "353",
        "366",
        "372",
        "375",
        "376",
        "CAP",
        "CLEARCHAT",
        "CLEARMSG",
        "GLOBALUSERSTATE",
        "HOSTTARGET",
        "NOTICE",
        "PART",
        "ROOMSTATE",
        "USERNOTICE",
        "USERSTATE",
    }
)
_ESCAPES = {":": ";", "s": " ", "\\": "\\", "r": "\r", "n": "\n"}

log = structlog.get_logger("stakeout.perception.chat")


@dataclass(frozen=True)
class IrcLine:
    tags: dict[str, str]
    prefix: str | None
    command: str
    params: list[str]


class _ReconnectRequested(Exception):
    pass


def channel_of(stream_id: str) -> str:
    return stream_id.removeprefix("twitch:").split("/", 1)[0]


def unescape_tag(value: str) -> str:
    out: list[str] = []
    chars = iter(value)
    for char in chars:
        if char != "\\":
            out.append(char)
            continue
        escaped = next(chars, None)
        if escaped is not None:
            out.append(_ESCAPES.get(escaped, escaped))
    return "".join(out)


def parse_line(raw: str) -> IrcLine:
    rest = raw
    tags: dict[str, str] = {}
    if rest.startswith("@"):
        raw_tags, _, rest = rest[1:].partition(" ")
        for part in raw_tags.split(";"):
            key, _, value = part.partition("=")
            if key:
                tags[key] = unescape_tag(value)
    rest = rest.lstrip(" ")
    prefix = None
    if rest.startswith(":"):
        prefix, _, rest = rest[1:].partition(" ")
    head, has_trailing, trailing = rest.partition(" :")
    parts = head.split()
    params = parts[1:]
    if has_trailing:
        params.append(trailing)
    return IrcLine(tags, prefix, parts[0] if parts else "", params)


def _emotes(raw: str, text: str) -> tuple[str, ...]:
    found: list[tuple[int, str]] = []
    for entry in raw.split("/"):
        _, _, ranges = entry.partition(":")
        for span in ranges.split(","):
            first, _, last = span.partition("-")
            if not (first.isdigit() and last.isdigit()):
                continue
            start, end = int(first), int(last)
            if start <= end < len(text):
                found.append((start, text[start : end + 1]))
    return tuple(name for _, name in sorted(found))


def parse_message(line: IrcLine, fallback_time: datetime | None = None) -> ChatMessage | None:
    message_id = line.tags.get("id")
    if line.command != "PRIVMSG" or not message_id:
        return None
    sent_at = fallback_time
    sent_ms = line.tags.get("tmi-sent-ts", "")
    if sent_ms.isdigit():
        sent_at = datetime.fromtimestamp(int(sent_ms) / 1000, UTC)
    if sent_at is None:
        return None
    text = line.params[1] if len(line.params) > 1 else ""
    if text.startswith(ACTION_PREFIX) and text.endswith("\x01"):
        text = text[len(ACTION_PREFIX) : -1]
    author = line.tags.get("user-id") or (line.prefix or "").split("!", 1)[0]
    return ChatMessage(
        id=message_id,
        sent_at=sent_at,
        author=author,
        text=text,
        emotes=_emotes(line.tags.get("emotes", ""), text),
    )


class TwitchChatSource:
    name = "twitch"

    def __init__(
        self, channel: str, clock: Clock, url: str = IRC_URL, seen_limit: int = SEEN_LIMIT
    ) -> None:
        self.channel = channel.lower()
        self.clock = clock
        self.url = url
        self.seen: set[str] = set()
        self.seen_order: deque[str] = deque(maxlen=seen_limit)
        self.failures = 0
        self.available = True

    async def events(self) -> AsyncIterator[ChatEvent]:
        async with aiohttp.ClientSession() as session:
            while True:
                reason = "disconnected"
                try:
                    async with session.ws_connect(self.url, heartbeat=HEARTBEAT_SECONDS) as ws:
                        await ws.send_str("CAP REQ :twitch.tv/tags")
                        await ws.send_str(f"NICK justinfan{random.randint(10_000, 99_999_999)}")
                        await ws.send_str(f"JOIN #{self.channel}")
                        async for frame in ws:
                            if frame.type != aiohttp.WSMsgType.TEXT:
                                break
                            for raw in frame.data.splitlines():
                                async for event in self._handle(raw, ws):
                                    yield event
                except _ReconnectRequested:
                    reason = "reconnect"
                except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                    log.warning(
                        "chat.twitch.connection_failed", channel=self.channel, error=str(exc)
                    )
                if self.available:
                    self.available = False
                    yield ChatStatus(False, reason)
                if reason == "reconnect":
                    continue
                self.failures += 1
                await self.clock.sleep(
                    BACKOFF_SECONDS[min(self.failures, len(BACKOFF_SECONDS)) - 1]
                )

    async def _handle(
        self, raw: str, ws: aiohttp.ClientWebSocketResponse
    ) -> AsyncIterator[ChatEvent]:
        line = parse_line(raw)
        match line.command:
            case "PING":
                await ws.send_str(f"PONG :{line.params[0] if line.params else 'tmi.twitch.tv'}")
            case "RECONNECT":
                raise _ReconnectRequested
            case "JOIN":
                if line.params[:1] == [f"#{self.channel}"] and not self.available:
                    self.available = True
                    yield ChatStatus(True)
            case "PRIVMSG":
                message = parse_message(line, self.clock.now())
                if message is not None and message.id not in self.seen:
                    self._remember(message.id)
                    self.failures = 0
                    yield message
            case command if command not in IGNORED_COMMANDS:
                log_unknown_value("twitch.command", command)

    def _remember(self, message_id: str) -> None:
        if len(self.seen_order) == self.seen_order.maxlen:
            self.seen.discard(self.seen_order[0])
        self.seen_order.append(message_id)
        self.seen.add(message_id)
