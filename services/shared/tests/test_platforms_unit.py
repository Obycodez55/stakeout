import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from stakeout_shared import platforms
from stakeout_shared.platforms import (
    ResolvedStream,
    StreamNotLiveError,
    UnsupportedUrlError,
    deep_link,
    parse_url,
    resolve,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ytdlp"


def fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text())
    return data


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=4t4AQ15yj1M",
        "https://youtube.com/watch?v=4t4AQ15yj1M&t=30s",
        "https://www.youtube.com/watch?feature=share&v=4t4AQ15yj1M",
        "http://youtu.be/4t4AQ15yj1M",
        "https://youtu.be/4t4AQ15yj1M?si=abc",
        "https://www.youtube.com/live/4t4AQ15yj1M",
        "https://www.youtube.com/live/4t4AQ15yj1M?feature=shared",
        "https://m.youtube.com/watch?v=4t4AQ15yj1M",
        "https://m.youtube.com/live/4t4AQ15yj1M",
        "youtu.be/4t4AQ15yj1M",
        "  https://WWW.YouTube.com/watch?v=4t4AQ15yj1M  ",
    ],
)
def test_youtube_video_url_forms_map_to_one_stream_id(url: str) -> None:
    parsed = parse_url(url)
    assert parsed.platform == "youtube"
    assert parsed.stream_id == "yt:4t4AQ15yj1M"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/@LofiGirl/live",
        "https://m.youtube.com/@LofiGirl/live",
        "https://www.youtube.com/channel/UCSJ4gkVC6NrvII8umztf0Ow/live",
    ],
)
def test_youtube_channel_live_urls_need_a_lookup(url: str) -> None:
    parsed = parse_url(url)
    assert parsed.platform == "youtube"
    assert parsed.stream_id is None


@pytest.mark.parametrize(
    "url", ["https://www.twitch.tv/lofigirl", "https://twitch.tv/LofiGirl/", "twitch.tv/lofigirl"]
)
def test_twitch_channel_urls_need_a_lookup(url: str) -> None:
    parsed = parse_url(url)
    assert parsed.platform == "twitch"
    assert parsed.stream_id is None
    assert parsed.url == "https://www.twitch.tv/lofigirl"


def test_hls_id_is_a_hash_of_the_normalized_url() -> None:
    a = parse_url("https://CDN.example.com/live/index.m3u8?token=1#frag")
    b = parse_url("https://cdn.example.com:443/live/index.m3u8?token=1")
    assert a.platform == b.platform == "hls"
    assert a.stream_id == b.stream_id == "hls:dd25e34012b21b4f"
    assert a.url == "https://cdn.example.com/live/index.m3u8?token=1"


def test_hls_urls_that_differ_in_path_or_query_are_different_streams() -> None:
    base = parse_url("https://cdn.example.com/live/index.m3u8").stream_id
    assert parse_url("https://cdn.example.com/live/other.m3u8").stream_id != base
    assert parse_url("https://cdn.example.com/live/index.m3u8?q=2").stream_id != base


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "ftp://www.youtube.com/watch?v=4t4AQ15yj1M",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/@LofiGirl",
        "https://www.youtube.com/playlist?list=PL123",
        "https://www.twitch.tv/videos/123456",
        "https://vimeo.com/123456",
        "https://example.com/video.mp4",
    ],
)
def test_unrecognized_urls_are_unsupported(url: str) -> None:
    with pytest.raises(UnsupportedUrlError):
        parse_url(url)


def fake_fetch(info: dict[str, Any], calls: list[str] | None = None) -> Any:
    def fetch(url: str) -> dict[str, Any]:
        if calls is not None:
            calls.append(url)
        return info

    return fetch


async def test_youtube_channel_url_resolves_to_the_live_video() -> None:
    calls: list[str] = []
    resolved = await resolve(
        "https://www.youtube.com/@LofiGirl/live", fetch=fake_fetch(fixture("youtube_live"), calls)
    )
    assert calls == ["https://www.youtube.com/@LofiGirl/live"]
    assert resolved == ResolvedStream(
        stream_id="yt:4t4AQ15yj1M",
        platform="youtube",
        url="https://www.youtube.com/@LofiGirl/live",
        title="christmas lofi radio 🎄 cozy ambience to relax to",
        live=True,
        broadcast_started_at=None,
        media_url="https://www.youtube.com/watch?v=4t4AQ15yj1M",
    )


async def test_youtube_channel_and_video_urls_resolve_to_the_same_stream_id() -> None:
    info = fixture("youtube_live")
    by_channel = await resolve("https://www.youtube.com/@LofiGirl/live", fetch=fake_fetch(info))
    by_video = await resolve("https://youtu.be/4t4AQ15yj1M", fetch=fake_fetch(info))
    assert by_channel.stream_id == by_video.stream_id == "yt:4t4AQ15yj1M"


async def test_youtube_video_is_looked_up_by_its_canonical_watch_url() -> None:
    calls: list[str] = []
    await resolve(
        "https://m.youtube.com/live/4t4AQ15yj1M?feature=shared",
        fetch=fake_fetch(fixture("youtube_live"), calls),
    )
    assert calls == ["https://www.youtube.com/watch?v=4t4AQ15yj1M"]


async def test_youtube_video_that_is_not_live_resolves_as_not_live() -> None:
    resolved = await resolve(
        "https://youtu.be/dQw4w9WgXcQ", fetch=fake_fetch(fixture("youtube_not_live"))
    )
    assert resolved.stream_id == "yt:dQw4w9WgXcQ"
    assert resolved.live is False
    assert resolved.broadcast_started_at is None


async def test_a_start_within_twelve_hours_is_kept_and_an_older_one_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = datetime(2026, 11, 3, 18, 0, 39, tzinfo=UTC)
    for hours, expected in ((11, started), (13, None)):
        monkeypatch.setattr(platforms, "_now", lambda hours=hours: started + timedelta(hours=hours))
        resolved = await resolve(
            "https://www.youtube.com/watch?v=4t4AQ15yj1M", fetch=fake_fetch(fixture("youtube_live"))
        )
        assert resolved.broadcast_started_at == expected


async def test_twitch_channel_resolves_to_its_current_broadcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(platforms, "_now", lambda: datetime(2026, 12, 8, 17, 0, tzinfo=UTC))
    resolved = await resolve("https://twitch.tv/LofiGirl", fetch=fake_fetch(fixture("twitch_live")))
    assert resolved == ResolvedStream(
        stream_id="twitch:lofigirl/318602854755",
        platform="twitch",
        url="https://www.twitch.tv/lofigirl",
        title="LofiGirl (live)",
        live=True,
        broadcast_started_at=datetime(2026, 12, 8, 15, 6, 22, tzinfo=UTC),
        media_url="https://www.twitch.tv/lofigirl",
    )


async def test_a_twitch_stream_is_named_by_the_title_its_streamer_gave_it() -> None:
    info = fixture("twitch_live") | {"uploader": "LofiGirl", "description": " 24/7 beats "}
    resolved = await resolve("https://twitch.tv/LofiGirl", fetch=fake_fetch(info))
    assert resolved.title == "LofiGirl: 24/7 beats"


async def test_hls_resolves_without_a_lookup() -> None:
    calls: list[str] = []
    resolved = await resolve("https://cdn.example.com/live/index.m3u8", fetch=fake_fetch({}, calls))
    assert calls == []
    assert resolved.platform == "hls"
    assert resolved.live is True
    assert resolved.title is None
    assert resolved.broadcast_started_at is None
    assert resolved.media_url == "https://cdn.example.com/live/index.m3u8"


async def test_lookup_failure_means_not_live() -> None:
    def fetch(url: str) -> dict[str, Any]:
        raise StreamNotLiveError("The channel is not currently live")

    with pytest.raises(StreamNotLiveError):
        await resolve("https://www.youtube.com/@someone/live", fetch=fetch)


async def test_unsupported_url_fails_before_any_lookup() -> None:
    calls: list[str] = []
    with pytest.raises(UnsupportedUrlError):
        await resolve("https://vimeo.com/1", fetch=fake_fetch({}, calls))
    assert calls == []


@pytest.mark.parametrize(
    ("stream_id", "origin", "offset", "stream_time", "expected"),
    [
        ("yt:4t4AQ15yj1M", None, None, 125.9, "https://www.youtube.com/watch?v=4t4AQ15yj1M&t=95s"),
        ("yt:4t4AQ15yj1M", None, None, 0.0, "https://www.youtube.com/watch?v=4t4AQ15yj1M&t=0s"),
        (
            "replay:clip:run1",
            "yt:4t4AQ15yj1M",
            600.0,
            30.0,
            "https://www.youtube.com/watch?v=4t4AQ15yj1M&t=600s",
        ),
        (
            "replay:clip:run1",
            "yt:4t4AQ15yj1M",
            0.0,
            30.0,
            "https://www.youtube.com/watch?v=4t4AQ15yj1M&t=0s",
        ),
        ("replay:synthetic:run1", None, 0.0, 30.0, None),
        ("replay:clip:run1", "twitch:chan/1", 0.0, 30.0, None),
        ("twitch:chan/123", None, None, 30.0, "https://www.twitch.tv/chan"),
        ("hls:abcdef0123456789", None, None, 30.0, None),
    ],
)
def test_deep_link(
    stream_id: str,
    origin: str | None,
    offset: float | None,
    stream_time: float,
    expected: str | None,
) -> None:
    assert deep_link(stream_id, origin, offset, stream_time) == expected


def test_a_live_youtube_link_without_a_known_start_has_no_timestamp() -> None:
    assert deep_link("yt:4t4AQ15yj1M", None, None, 125.0, anchored=False) == (
        "https://www.youtube.com/watch?v=4t4AQ15yj1M"
    )
    assert deep_link("replay:clip:run1", "yt:4t4AQ15yj1M", None, 30.0) == (
        "https://www.youtube.com/watch?v=4t4AQ15yj1M"
    )
