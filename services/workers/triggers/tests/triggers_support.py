import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import Alert, TranscriptChunk
from stakeout_shared.bus import ALERTS, PERCEPTION_TRANSCRIPT, publish
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import (
    HypePoint,
    Trigger,
    TriggerEvaluation,
)
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models.base import Completion, Message, Usage
from stakeout_shared.settings import Settings
from stakeout_triggers.cascade import GROUP

STREAM_ID = "yt:abc123"
CAPTURE_ID = "cap-1"
EXCERPT = re.compile(r"<transcript[^>]*>\n(.*)\n</transcript>", re.DOTALL)
TRIGGER_LINE = re.compile(r'^\{"id".*\}$', re.MULTILINE)


class FakeVerifier:
    """Says yes to a trigger whose question ends in a word the excerpt contains."""

    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str]] = []
        self.answers: list[Any] = []

    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        prompt = messages[-1]["content"]
        self.calls.append((system, prompt))
        answer: Any = self.answers.pop(0) if self.answers else self._answer(prompt)
        if isinstance(answer, Exception):
            raise answer
        return Completion(json.dumps(answer), Usage(900, 80))

    def _answer(self, prompt: str) -> dict[str, Any]:
        excerpt = EXCERPT.search(prompt)
        assert excerpt
        results = []
        for line in TRIGGER_LINE.findall(prompt):
            asked = json.loads(line)
            word = asked["question"].rstrip("?").split()[-1]
            found = word in excerpt.group(1)
            results.append(
                {
                    "id": asked["id"],
                    "decision": "yes" if found else "no",
                    "confidence": 0.9,
                    "reason": "stub",
                    "evidence_quote": word if found else "",
                    "headline": f"{word} is said" if found else "",
                    "new": True,
                }
            )
        return {"results": results}

    async def aclose(self) -> None:
        pass


async def published(redis: Redis) -> list[Alert]:
    entries: Any = await redis.xrange(ALERTS)
    return [Alert.model_validate_json(fields[b"data"]) for _, fields in entries]


async def queue(redis: Redis, settings: Settings, chunk: TranscriptChunk) -> None:
    msg_id = f"{chunk.capture_id}:{chunk.seq}"
    await publish(redis, PERCEPTION_TRANSCRIPT, "TranscriptChunk", msg_id, chunk, settings.bus)


async def hand_out(redis: Redis) -> None:
    """Delivers what is queued to a worker that never finishes it."""
    await redis.xgroup_create(PERCEPTION_TRANSCRIPT, GROUP, id="0")
    await redis.xreadgroup(GROUP, "gone", {PERCEPTION_TRANSCRIPT: ">"})


async def alert_rows(engine: AsyncEngine) -> list[Any]:
    async with engine.connect() as conn:
        return list(await conn.execute(select(AlertRow).order_by(AlertRow.id)))


class Seeded:
    def __init__(self, engine: AsyncEngine, stream: uuid.UUID, user: uuid.UUID) -> None:
        self.engine = engine
        self.stream = stream
        self.user = user

    async def trigger(
        self, word: str, *, status: str = "active", kind: str = "one_shot", **values: Any
    ) -> uuid.UUID:
        compiled = {
            "summary": f"Someone says {word}",
            "keywords": values.pop("keywords", [word]),
            "patterns": values.pop("patterns", []),
            "verifier_question": f"Does the speaker say {word}?",
            "min_hype": values.pop("min_hype", None),
        }
        if "mode" in values:
            compiled["mode"] = values.pop("mode")
        async with self.engine.begin() as conn:
            pk = await conn.scalar(
                insert(Trigger)
                .values(
                    user_id=self.user,
                    stream_id=self.stream,
                    text=word,
                    compiled=compiled,
                    compiler_version="1",
                    kind=kind,
                    status=status,
                    **values,
                )
                .returning(Trigger.id)
            )
        assert isinstance(pk, uuid.UUID)
        return pk

    async def chunk(self, seq: int, text: str) -> TranscriptChunk:
        start = seq * 5.0
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(TranscriptRow).values(
                    stream_id=self.stream,
                    capture_id=CAPTURE_ID,
                    seq=seq,
                    stream_time_start=start,
                    stream_time_end=start + 5.0,
                    text=text,
                    has_speech=bool(text),
                )
            )
        return TranscriptChunk(
            stream_id=STREAM_ID,
            capture_id=CAPTURE_ID,
            seq=seq,
            stream_time_start=start,
            stream_time_end=start + 5.0,
            text=text,
            has_speech=bool(text),
            created_at=datetime.now(UTC),
        )

    async def hype(self, window_start: int, score: int) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(HypePoint).values(
                    stream_id=self.stream,
                    window_start=window_start,
                    window_end=window_start + 10,
                    score=score,
                    components={},
                )
            )

    async def evaluations(self) -> list[Any]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(select(TriggerEvaluation).order_by(TriggerEvaluation.seq))
            return list(rows)


def verdicts(row: Any, stage: str = "verifier") -> dict[uuid.UUID, str]:
    return {uuid.UUID(d["trigger_id"]): d["decision"] for d in row.decisions if d["stage"] == stage}


def answer(
    id: str, decision: str, quote: str, confidence: float = 0.9, new: bool | None = None
) -> dict[str, Any]:
    return {
        "id": id,
        "decision": decision,
        "confidence": confidence,
        "reason": "r",
        "evidence_quote": quote,
        **({} if new is None else {"new": new}),
    }


def said(
    decision: str, confidence: float, quote: str = "price", new: bool | None = None
) -> dict[str, Any]:
    return {"results": [answer("t1", decision, quote, confidence, new)]}
