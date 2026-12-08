from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_shared.db import ModelCall, Stream
from stakeout_shared.models import Models
from stakeout_shared.models.base import Completion, Message, ProviderError, Usage
from stakeout_shared.models.config import load_models_file, resolve_roles

pytestmark = pytest.mark.integration


class FlakyFirstModel:
    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        if model == "qwen3-vl:4b":
            raise ProviderError("ConnectionError: ollama is down")
        return Completion(
            "noted", Usage(input_tokens=1200, output_tokens=80, cached_input_tokens=200)
        )

    async def aclose(self) -> None:
        pass


async def test_every_attempt_writes_a_model_calls_row(database: AsyncEngine) -> None:
    async with database.begin() as connection:
        stream_pk = await connection.scalar(
            insert(Stream)
            .values(stream_id="yt:abc", platform="youtube", url="https://x", status="live")
            .returning(Stream.id)
        )
    models_file = load_models_file()
    chains = resolve_roles(
        models_file, "local", {"notes": "ollama:qwen3-vl:4b,anthropic:claude-haiku-5-5"}, ["notes"]
    )
    adapter = FlakyFirstModel()
    models = Models(chains, models_file, {"ollama": adapter, "anthropic": adapter}, database)

    text = await models.generate("notes", "hi", prompt_version="notes@1", stream_id=stream_pk)

    assert text == "noted"
    async with database.connect() as connection:
        rows = (await connection.execute(select(ModelCall).order_by(ModelCall.id))).all()
    fallback, ok = rows
    assert (fallback.provider, fallback.outcome, fallback.input_tokens) == (
        "ollama",
        "fallback",
        None,
    )
    assert fallback.error == "ConnectionError: ollama is down"
    assert ok.provider == "anthropic"
    assert ok.model == "claude-haiku-5-5"
    assert ok.outcome == "ok"
    assert ok.error is None
    assert (ok.input_tokens, ok.output_tokens, ok.cached_input_tokens) == (1200, 80, 200)
    assert ok.cost_usd == Decimal("0.000142")
    assert ok.latency_ms >= 0
    assert ok.created_at is not None
    for row in rows:
        assert (row.stream_id, row.role, row.prompt_version) == (stream_pk, "notes", "notes@1")
