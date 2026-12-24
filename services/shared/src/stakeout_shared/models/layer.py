import asyncio
import contextlib
import importlib.util
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any

import structlog
from pydantic import BaseModel, ValidationError
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_shared.db import OUTCOME_ERROR, OUTCOME_FALLBACK, OUTCOME_OK, ModelCall, uuid7
from stakeout_shared.models.base import (
    Adapter,
    ChatAdapter,
    Generation,
    Message,
    ProviderError,
    SpeechAdapter,
    SpeechSegment,
    Structured,
    Transcript,
    Usage,
    Word,
    join_wav,
    wav_seconds,
    wav_tail,
)
from stakeout_shared.models.config import (
    ModelConfigError,
    ModelRef,
    ModelsFile,
    RoleChain,
    cost_usd,
    load_models_file,
    resolve_roles,
)
from stakeout_shared.settings import ModelsSettings

log = structlog.get_logger("stakeout.models")

EXTRA_MODULES = {
    "anthropic": "anthropic",
    "ollama": "ollama",
    "groq": "groq",
    "mlx": "mlx_whisper",
    "deepgram": "httpx",
}

NO_SPEECH_PROB = 0.6
NO_SPEECH_LOGPROB = -1.0
MAX_COMPRESSION_RATIO = 2.4


class ModelUnavailableError(Exception):
    def __init__(self, role: str, errors: list[str]) -> None:
        self.role = role
        self.errors = errors
        super().__init__(f"every model for role {role!r} failed: " + "; ".join(errors))


class InvalidStructuredOutputError(Exception):
    pass


def is_speech(segment: SpeechSegment) -> bool:
    silent = (
        segment.no_speech_prob is not None
        and segment.avg_logprob is not None
        and segment.no_speech_prob > NO_SPEECH_PROB
        and segment.avg_logprob < NO_SPEECH_LOGPROB
    )
    ratio = segment.compression_ratio
    return not silent and (ratio is None or ratio <= MAX_COMPRESSION_RATIO)


def _adapter(provider: str, settings: ModelsSettings) -> Adapter:
    if provider == "anthropic":
        from stakeout_shared.models.anthropic_adapter import AnthropicAdapter

        key = settings.anthropic_api_key
        return AnthropicAdapter(key.get_secret_value() if key else None)
    if provider == "groq":
        from stakeout_shared.models.groq_adapter import GroqAdapter

        groq_key = settings.groq_api_key
        return GroqAdapter(groq_key.get_secret_value() if groq_key else None)
    if provider == "deepgram":
        from stakeout_shared.models.deepgram_adapter import DeepgramAdapter

        deepgram_key = settings.deepgram_api_key
        return DeepgramAdapter(deepgram_key.get_secret_value() if deepgram_key else None)
    if provider == "mlx":
        from stakeout_shared.models.mlx_adapter import MlxAdapter

        return MlxAdapter()
    from stakeout_shared.models.ollama_adapter import OllamaAdapter

    return OllamaAdapter()


class Models:
    def __init__(
        self,
        chains: Mapping[str, RoleChain],
        models_file: ModelsFile,
        adapters: Mapping[str, Adapter],
        engine: AsyncEngine | None,
    ) -> None:
        self._chains = chains
        self._models_file = models_file
        self._adapters = adapters
        self._engine = engine
        self._unpriced: set[ModelRef] = set()

    @classmethod
    def from_settings(
        cls,
        settings: ModelsSettings,
        engine: AsyncEngine | None,
        roles: Collection[str],
        models_file: ModelsFile | None = None,
    ) -> "Models":
        models_file = models_file or load_models_file()
        chains = resolve_roles(models_file, settings.profile, settings.roles, list(roles))
        providers = {ref.provider for chain in chains.values() for ref in chain.models}
        for provider in sorted(providers):
            if provider not in EXTRA_MODULES:
                raise ModelConfigError(f"unknown model provider {provider!r}")
            if importlib.util.find_spec(EXTRA_MODULES[provider]) is None:
                raise ModelConfigError(
                    f"provider {provider!r} needs the extra: install stakeout-shared[{provider}]"
                )
        adapters = {provider: _adapter(provider, settings) for provider in providers}
        return cls(chains, models_file, adapters, engine)

    async def aclose(self) -> None:
        for adapter in self._adapters.values():
            await adapter.aclose()

    async def generate(
        self,
        role: str,
        prompt: str,
        *,
        system: str | None = None,
        prompt_version: str | None = None,
        stream_id: uuid.UUID | None = None,
        max_tokens: int = 4096,
    ) -> Generation:
        result, call_id = await self._call(
            role, prompt, system, None, prompt_version, stream_id, max_tokens
        )
        assert isinstance(result, str)
        return Generation(result, call_id)

    async def generate_structured[M: BaseModel](
        self,
        role: str,
        prompt: str,
        schema: type[M],
        *,
        system: str | None = None,
        prompt_version: str | None = None,
        stream_id: uuid.UUID | None = None,
        max_tokens: int = 4096,
    ) -> Structured[M]:
        result, call_id = await self._call(
            role, prompt, system, schema, prompt_version, stream_id, max_tokens
        )
        assert isinstance(result, schema)
        return Structured(result, call_id)

    async def prepare(self, role: str) -> None:
        for ref in self._chain(role).models:
            adapter = self._adapters[ref.provider]
            if isinstance(adapter, SpeechAdapter):
                await adapter.prepare(ref.model)

    def uses_prompt(self, role: str) -> bool:
        return bool(getattr(self._first(role), "uses_prompt", True))

    def times_words(self, role: str) -> bool:
        return bool(getattr(self._first(role), "word_times", False))

    def takes_terms(self, role: str) -> bool:
        return bool(getattr(self._first(role), "takes_terms", False))

    def _first(self, role: str) -> Adapter:
        return self._adapters[self._chain(role).models[0].provider]

    async def transcribe(
        self,
        role: str,
        wav: bytes,
        *,
        context: bytes | None = None,
        prompt: str | None = None,
        terms: Sequence[str] = (),
        stream_id: uuid.UUID | None = None,
    ) -> Transcript:
        """`context` is the audio just before `wav`. It and word times are only used when the
        first provider times words, and then every provider that can do so answers the same way.
        Word times count from the start of `wav`, so words in the context are negative."""
        timed = self.times_words(role)
        language: list[str | None] = []
        words: list[list[Word] | None] = []

        async def attempt(ref: ModelRef, spent: list[Usage]) -> list[SpeechSegment]:
            adapter = self._adapters[ref.provider]
            if not isinstance(adapter, SpeechAdapter):
                raise ProviderError(f"{ref.provider} can't transcribe", config_error=True)
            audio, lead = wav, 0.0
            can_time = getattr(adapter, "word_times", False) or getattr(
                adapter, "times_on_request", False
            )
            if context is not None and timed and can_time:
                most = getattr(adapter, "context_seconds", None)
                tail = context if most is None else wav_tail(context, most)
                audio, lead = join_wav(tail, wav), wav_seconds(tail)
            result = await adapter.transcribe(ref.model, audio, prompt, terms, timed=timed)
            heard = result.words
            if heard is None and timed and all(s.words is not None for s in result.segments):
                heard = [w for s in result.segments if is_speech(s) for w in s.words or ()]
            words.append(
                None
                if heard is None
                else [Word(w.text, w.start - lead, w.end - lead) for w in heard]
            )
            spent.append(
                Usage(audio_seconds=result.audio_seconds, keyterm_seconds=result.keyterm_seconds)
            )
            language.append(result.language)
            return result.segments

        segments, call_id = await self._run(role, None, stream_id, attempt)
        text = " ".join(s.text.strip() for s in segments if is_speech(s) and s.text.strip())
        return Transcript(
            text=text,
            has_speech=bool(text),
            language=language[-1] if text else None,
            model_call_id=call_id,
            words=words[-1],
        )

    def _chain(self, role: str) -> RoleChain:
        chain = self._chains.get(role)
        if chain is None:
            raise ModelConfigError(f"role {role!r} wasn't loaded by this process")
        return chain

    async def _call(
        self,
        role: str,
        prompt: str,
        system: str | None,
        schema: type[BaseModel] | None,
        prompt_version: str | None,
        stream_id: uuid.UUID | None,
        max_tokens: int,
    ) -> tuple[str | BaseModel, uuid.UUID | None]:
        async def attempt(ref: ModelRef, spent: list[Usage]) -> str | BaseModel:
            return await self._attempt(ref, prompt, system, schema, max_tokens, spent)

        return await self._run(role, prompt_version, stream_id, attempt)

    async def _run[T](
        self,
        role: str,
        prompt_version: str | None,
        stream_id: uuid.UUID | None,
        attempt: Callable[[ModelRef, list[Usage]], Awaitable[T]],
    ) -> tuple[T, uuid.UUID | None]:
        chain = self._chain(role)
        errors: list[str] = []
        for index, ref in enumerate(chain.models):
            spent: list[Usage] = []
            started = time.monotonic()
            # A local model runs one call at a time, and the wait for it mustn't count as the
            # call timing out.
            queue = getattr(self._adapters[ref.provider], "queue", None)
            try:
                async with queue or contextlib.nullcontext():
                    async with asyncio.timeout(chain.timeout_seconds):
                        result = await attempt(ref, spent)
            except (ProviderError, InvalidStructuredOutputError, TimeoutError) as exc:
                error = str(exc) or f"timed out after {chain.timeout_seconds}s"
                errors.append(f"{ref}: {error}")
                last = index == len(chain.models) - 1
                await self._record(
                    chain.role,
                    ref,
                    prompt_version,
                    stream_id,
                    spent,
                    started,
                    OUTCOME_ERROR if last else OUTCOME_FALLBACK,
                    error,
                    "error" if last or getattr(exc, "config_error", False) else "warning",
                )
                continue
            call_id = await self._record(
                chain.role, ref, prompt_version, stream_id, spent, started, OUTCOME_OK, None, "info"
            )
            return result, call_id
        raise ModelUnavailableError(role, errors)

    async def _attempt(
        self,
        ref: ModelRef,
        prompt: str,
        system: str | None,
        schema: type[BaseModel] | None,
        max_tokens: int,
        spent: list[Usage],
    ) -> str | BaseModel:
        adapter = self._adapters[ref.provider]
        if not isinstance(adapter, ChatAdapter):
            raise ProviderError(f"{ref.provider} can't generate text", config_error=True)
        json_schema = schema.model_json_schema() if schema else None
        messages: list[Message] = [{"role": "user", "content": prompt}]
        for retry in (False, True):
            try:
                completion = await adapter.complete(
                    ref.model, system, messages, json_schema, max_tokens
                )
            except ProviderError as exc:
                if exc.usage:
                    spent.append(exc.usage)
                raise
            spent.append(completion.usage)
            if schema is None:
                return completion.text
            try:
                return schema.model_validate_json(completion.text)
            except ValidationError as exc:
                if retry:
                    raise InvalidStructuredOutputError(f"invalid structured output: {exc}") from exc
                messages += [
                    {"role": "assistant", "content": completion.text},
                    {
                        "role": "user",
                        "content": "That answer didn't match the JSON schema:\n"
                        f"{exc}\nAnswer again with JSON that matches the schema.",
                    },
                ]
        raise AssertionError("unreachable")

    async def _record(
        self,
        role: str,
        ref: ModelRef,
        prompt_version: str | None,
        stream_id: uuid.UUID | None,
        spent: list[Usage],
        started: float,
        outcome: str,
        error: str | None,
        level: str,
    ) -> uuid.UUID | None:
        usage = sum(spent, Usage()) if spent else None
        price = self._models_file.price(ref)
        cost = cost_usd(price, usage) if usage else None
        tokens = usage if usage and not usage.audio_seconds else None
        audio = usage if usage and usage.audio_seconds else None
        if usage and cost is None and ref not in self._unpriced:
            self._unpriced.add(ref)
            log.warning("model.price_missing", provider=ref.provider, model=ref.model)
        row: dict[str, Any] = {
            "id": uuid7(),
            "stream_id": stream_id,
            "role": role,
            "provider": ref.provider,
            "model": ref.model,
            "prompt_version": prompt_version,
            "input_tokens": tokens.input_tokens if tokens else None,
            "output_tokens": tokens.output_tokens if tokens else None,
            "cached_input_tokens": tokens.cached_input_tokens if tokens else None,
            "audio_seconds": audio.audio_seconds if audio else None,
            "cost_usd": cost,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "outcome": outcome,
            "error": error[:2000] if error else None,
        }
        getattr(log, level)("model.call", **_loggable(row))
        if self._engine is None:
            return None
        try:
            async with self._engine.begin() as connection:
                await connection.execute(insert(ModelCall).values(**row))
        except Exception:
            log.exception("model.call_log_failed", id=str(row["id"]))
            return None
        call_id: uuid.UUID = row["id"]
        return call_id


def _loggable(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: str(value)
        if isinstance(value, uuid.UUID)
        else float(value)
        if isinstance(value, Decimal)
        else value
        for key, value in row.items()
    }
