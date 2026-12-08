import asyncio
import importlib.util
import time
import uuid
from collections.abc import Collection, Mapping
from decimal import Decimal
from typing import Any

import structlog
from pydantic import BaseModel, ValidationError
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_shared.db import OUTCOME_ERROR, OUTCOME_FALLBACK, OUTCOME_OK, ModelCall, uuid7
from stakeout_shared.models.base import Adapter, Message, ProviderError, Usage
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

PROVIDERS = ("anthropic", "ollama")


class ModelUnavailableError(Exception):
    def __init__(self, role: str, errors: list[str]) -> None:
        self.role = role
        self.errors = errors
        super().__init__(f"every model for role {role!r} failed: " + "; ".join(errors))


class InvalidStructuredOutputError(Exception):
    pass


def _adapter(provider: str, settings: ModelsSettings) -> Adapter:
    if provider == "anthropic":
        from stakeout_shared.models.anthropic_adapter import AnthropicAdapter

        key = settings.anthropic_api_key
        return AnthropicAdapter(key.get_secret_value() if key else None)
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
            if provider not in PROVIDERS:
                raise ModelConfigError(f"unknown model provider {provider!r}")
            if importlib.util.find_spec(provider) is None:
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
    ) -> str:
        result = await self._call(role, prompt, system, None, prompt_version, stream_id, max_tokens)
        assert isinstance(result, str)
        return result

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
    ) -> M:
        result = await self._call(
            role, prompt, system, schema, prompt_version, stream_id, max_tokens
        )
        assert isinstance(result, schema)
        return result

    async def _call(
        self,
        role: str,
        prompt: str,
        system: str | None,
        schema: type[BaseModel] | None,
        prompt_version: str | None,
        stream_id: uuid.UUID | None,
        max_tokens: int,
    ) -> str | BaseModel:
        chain = self._chains.get(role)
        if chain is None:
            raise ModelConfigError(f"role {role!r} wasn't loaded by this process")
        errors: list[str] = []
        for index, ref in enumerate(chain.models):
            spent: list[Usage] = []
            started = time.monotonic()
            try:
                async with asyncio.timeout(chain.timeout_seconds):
                    result = await self._attempt(ref, prompt, system, schema, max_tokens, spent)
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
            await self._record(
                chain.role, ref, prompt_version, stream_id, spent, started, OUTCOME_OK, None, "info"
            )
            return result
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
    ) -> None:
        usage = sum(spent, Usage()) if spent else None
        price = self._models_file.price(ref)
        cost = cost_usd(price, usage) if usage else None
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
            "input_tokens": usage.input_tokens if usage else None,
            "output_tokens": usage.output_tokens if usage else None,
            "cached_input_tokens": usage.cached_input_tokens if usage else None,
            "cost_usd": cost,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "outcome": outcome,
            "error": error[:2000] if error else None,
        }
        getattr(log, level)("model.call", **_loggable(row))
        if self._engine is None:
            return
        try:
            async with self._engine.begin() as connection:
                await connection.execute(insert(ModelCall).values(**row))
        except Exception:
            log.exception("model.call_log_failed", id=str(row["id"]))


def _loggable(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: str(value)
        if isinstance(value, uuid.UUID)
        else float(value)
        if isinstance(value, Decimal)
        else value
        for key, value in row.items()
    }
