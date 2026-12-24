import asyncio
import hashlib
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import SplitResult, parse_qs, urlsplit, urlunsplit

Fetch = Callable[[str], dict[str, Any]]

_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
_TWITCH_HOSTS = {"twitch.tv", "www.twitch.tv", "m.twitch.tv"}
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_CHANNEL_LIVE = re.compile(r"/(@[\w.-]+|channel/UC[\w-]{22})/live/?")
_TWITCH_CHANNEL = re.compile(r"/(\w{1,25})/?")
MAX_BROADCAST_AGE = timedelta(hours=12)
_DEFAULT_PORTS = {"http": 80, "https": 443}


class UnsupportedUrlError(ValueError):
    pass


class StreamNotLiveError(Exception):
    pass


@dataclass(frozen=True)
class ParsedUrl:
    platform: str
    url: str
    stream_id: str | None


@dataclass(frozen=True)
class ResolvedStream:
    stream_id: str
    platform: str
    url: str
    title: str | None
    live: bool
    broadcast_started_at: datetime | None
    media_url: str


def _split(url: str) -> SplitResult:
    url = url.strip()
    if "://" not in url:
        url = f"https://{url}"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsupportedUrlError(url) from exc
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
        raise UnsupportedUrlError(url)
    host = parts.hostname
    if port is not None and port != _DEFAULT_PORTS[parts.scheme]:
        host = f"{host}:{port}"
    return parts._replace(netloc=host, fragment="")


def youtube_watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


# stream_time runs ahead of the video by up to ~25 s (startup burst and live-edge delay), so a
# link starts early enough to land before the moment rather than after it.
DEEP_LINK_LEAD_SECONDS = 30


def deep_link(
    stream_id: str,
    origin_stream_id: str | None,
    start_offset: float | None,
    stream_time: float,
    *,
    anchored: bool = True,
) -> str | None:
    # A Twitch timestamp needs the VOD id, so the link is the live channel.
    if stream_id.startswith("twitch:"):
        channel = stream_id.removeprefix("twitch:").split("/")[0]
        return f"https://www.twitch.tv/{channel}"
    if stream_id.startswith("replay:"):
        if origin_stream_id is None:
            return None
        stream_id = origin_stream_id
        anchored = start_offset is not None
        stream_time += start_offset or 0.0
    if not stream_id.startswith("yt:"):
        return None
    link = youtube_watch_url(stream_id.removeprefix("yt:"))
    return f"{link}&t={max(0, int(stream_time - DEEP_LINK_LEAD_SECONDS))}s" if anchored else link


def _youtube(parts: SplitResult) -> ParsedUrl | None:
    video_id: str | None = None
    if parts.hostname == "youtu.be":
        video_id = parts.path.strip("/")
    elif parts.path in ("/watch", "/watch/"):
        video_id = next(iter(parse_qs(parts.query).get("v", [])), None)
    elif parts.path.startswith("/live/"):
        video_id = parts.path.removeprefix("/live/").strip("/")
    elif _CHANNEL_LIVE.fullmatch(parts.path):
        return ParsedUrl("youtube", f"https://www.youtube.com{parts.path.rstrip('/')}", None)
    if video_id and _VIDEO_ID.fullmatch(video_id):
        return ParsedUrl("youtube", youtube_watch_url(video_id), f"yt:{video_id}")
    return None


def _twitch(parts: SplitResult) -> ParsedUrl | None:
    match = _TWITCH_CHANNEL.fullmatch(parts.path)
    if not match:
        return None
    return ParsedUrl("twitch", f"https://www.twitch.tv/{match[1].lower()}", None)


def _hls(parts: SplitResult) -> ParsedUrl | None:
    if not parts.path.endswith(".m3u8"):
        return None
    url = urlunsplit(parts)
    return ParsedUrl("hls", url, f"hls:{hashlib.sha256(url.encode()).hexdigest()[:16]}")


def parse_url(url: str) -> ParsedUrl:
    parts = _split(url)
    host = parts.hostname
    if host in _YOUTUBE_HOSTS or host == "youtu.be":
        parsed = _youtube(parts)
    elif host in _TWITCH_HOSTS:
        parsed = _twitch(parts)
    else:
        parsed = _hls(parts)
    if parsed is None:
        raise UnsupportedUrlError(url)
    return parsed


def ytdlp_info(url: str) -> dict[str, Any]:
    import yt_dlp

    options = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info: dict[str, Any] = ydl.sanitize_info(ydl.extract_info(url, download=False))
    except yt_dlp.utils.DownloadError as exc:
        # yt-dlp reports "not currently live", private and removed videos the same way.
        raise StreamNotLiveError(str(exc)) from exc
    return info


def _now() -> datetime:
    return datetime.now(UTC)


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, int | float):
        return None
    started = datetime.fromtimestamp(value, UTC)
    return started if _now() - started <= MAX_BROADCAST_AGE else None


def _title(info: dict[str, Any]) -> str | None:
    # yt-dlp appends the current date and time to a live stream's "title".
    return info.get("fulltitle") or info.get("title")


async def resolve_youtube(parsed: ParsedUrl, fetch: Fetch) -> ResolvedStream:
    info = await asyncio.to_thread(fetch, parsed.url)
    video_id = str(info["id"])
    return ResolvedStream(
        stream_id=f"yt:{video_id}",
        platform="youtube",
        url=parsed.url,
        title=_title(info),
        live=info.get("live_status") == "is_live",
        broadcast_started_at=_timestamp(info.get("release_timestamp")),
        media_url=youtube_watch_url(video_id),
    )


def _twitch_title(info: dict[str, Any]) -> str | None:
    # On Twitch yt-dlp's title is only the channel name; the streamer's own title is elsewhere.
    channel, own = info.get("uploader"), (info.get("description") or "").strip()
    return f"{channel}: {own}" if channel and own else _title(info)


async def resolve_twitch(parsed: ParsedUrl, fetch: Fetch) -> ResolvedStream:
    info = await asyncio.to_thread(fetch, parsed.url)
    channel = parsed.url.rsplit("/", 1)[-1]
    return ResolvedStream(
        stream_id=f"twitch:{channel}/{info['id']}",
        platform="twitch",
        url=parsed.url,
        title=_twitch_title(info),
        live=info.get("live_status") == "is_live",
        broadcast_started_at=_timestamp(info.get("timestamp")),
        media_url=parsed.url,
    )


async def resolve_hls(parsed: ParsedUrl, fetch: Fetch) -> ResolvedStream:
    assert parsed.stream_id is not None
    return ResolvedStream(
        stream_id=parsed.stream_id,
        platform="hls",
        url=parsed.url,
        title=None,
        live=True,
        broadcast_started_at=None,
        media_url=parsed.url,
    )


def hls_playlist_ended(url: str, timeout: float = 10.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            playlist: bytes = response.read()
    except urllib.error.HTTPError as exc:
        return exc.code in (404, 410)
    except (urllib.error.URLError, TimeoutError):
        return False
    return b"#EXT-X-ENDLIST" in playlist


_RESOLVERS = {"youtube": resolve_youtube, "twitch": resolve_twitch, "hls": resolve_hls}


async def resolve(url: str, fetch: Fetch = ytdlp_info) -> ResolvedStream:
    parsed = parse_url(url)
    return await _RESOLVERS[parsed.platform](parsed, fetch)
