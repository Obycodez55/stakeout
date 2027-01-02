"""Serves the API with a stand-in trigger compiler, so end-to-end runs call no model.

Usage: serve_api.py <port>
"""

import sys
import uuid

import uvicorn

from stakeout_api.app import create_app
from stakeout_shared.compiler import CompiledTrigger
from stakeout_shared.platforms import ResolvedStream, parse_url, resolve
from stakeout_shared.settings import get_settings


async def compile_stub(
    text: str, *, title: str | None = None, stream_id: uuid.UUID
) -> CompiledTrigger:
    if "on screen" in text:
        return CompiledTrigger(status="unsupported", reason="We only listen to the stream.")
    return CompiledTrigger(
        status="ok",
        summary=f"Someone says: {text}",
        keywords=text.lower().split()[:3],
        verifier_question=f"Did this happen: {text}?",
    )


# The streams the extension's local pages pretend to show, so no platform is asked about them.
# A YouTube id starting "e2e" is a test's own, so that one run can't find another's capture open.
STAND_INS = ("https://www.youtube.com/watch?v=e2e", "https://www.twitch.tv/e2e_channel")


async def resolve_stub(url: str) -> ResolvedStream:
    parsed = parse_url(url)
    if not parsed.url.startswith(STAND_INS):
        return await resolve(url)
    return ResolvedStream(
        stream_id=parsed.stream_id or "twitch:e2e_channel/1",
        platform=parsed.platform,
        url=parsed.url,
        title="A stand-in stream",
        live=True,
        broadcast_started_at=None,
        media_url=parsed.url,
    )


uvicorn.run(
    create_app(get_settings(), resolve=resolve_stub, compile=compile_stub),
    port=int(sys.argv[1]),
    timeout_graceful_shutdown=1,
)
