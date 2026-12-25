"""Serves the API with a stand-in trigger compiler, so end-to-end runs call no model.

Usage: serve_api.py <port>
"""

import sys
import uuid

import uvicorn

from stakeout_api.app import create_app
from stakeout_shared.compiler import CompiledTrigger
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


uvicorn.run(
    create_app(get_settings(), compile=compile_stub),
    port=int(sys.argv[1]),
    timeout_graceful_shutdown=1,
)
