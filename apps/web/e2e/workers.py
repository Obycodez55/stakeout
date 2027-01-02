"""Turns captured sound into moments with stand-in models, so end-to-end runs call none.

Usage: workers.py
"""

import asyncio
import json
import re
from collections.abc import Sequence
from typing import Any

from stakeout_perception.stt import STT_ROLE, Transcriber, consume_segments
from stakeout_shared.db import create_engine
from stakeout_shared.models import Models
from stakeout_shared.models.base import Completion, Message, SpeechSegment, Transcription, Usage
from stakeout_shared.models.config import load_models_file, resolve_roles
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import get_settings
from stakeout_shared.storage import create_s3_client
from stakeout_understanding.fuser import FUSER_ROLE, Fuser, consume_moments

SEQ_LINE = re.compile(r"\[seq (\d+) [^\]]*\] (.*)")


class StubWhisper:
    async def prepare(self, model: str) -> None:
        pass

    async def transcribe(
        self, model: str, wav: bytes, prompt: str | None, terms: Any = (), *, timed: bool = False
    ) -> Transcription:
        heard = SpeechSegment(
            "the tone is still playing",
            no_speech_prob=0.05,
            avg_logprob=-0.2,
            compression_ratio=1.1,
        )
        return Transcription([heard], "en", 5.0)

    async def aclose(self) -> None:
        pass


class StubChat:
    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        new = messages[-1]["content"].split('part="new">', 1)[1]
        first = SEQ_LINE.search(new)
        assert first is not None
        seq, text = int(first.group(1)), first.group(2)
        action = {
            "action": "create",
            "kind": "scene",
            "title": "A tone plays",
            "detail": "Heard by the browser.",
            "evidence": [{"seq": seq, "quote": text}],
            "confidence": 0.9,
            "start_seq": seq,
            "end_seq": seq,
        }
        return Completion(json.dumps({"actions": [action]}), Usage(900, 80))

    async def aclose(self) -> None:
        pass


async def main() -> None:
    settings = get_settings()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    models_file = load_models_file()
    chains = resolve_roles(models_file, "local", {}, [STT_ROLE, FUSER_ROLE])
    models = Models(chains, models_file, {"mlx": StubWhisper(), "ollama": StubChat()}, engine)
    stop = asyncio.Event()
    async with create_s3_client(settings.storage) as s3:
        # a tone isn't speech, so the detector that would skip it is stood in for too
        transcriber = Transcriber(settings, engine, redis, s3, models, lambda samples: 5.0)
        fuser = Fuser(engine, models, redis, settings.bus)
        print("ready", flush=True)
        await asyncio.gather(
            consume_segments(redis, transcriber, settings, stop, "e2e"),
            consume_moments(redis, fuser, settings, stop, "e2e"),
        )


asyncio.run(main())
