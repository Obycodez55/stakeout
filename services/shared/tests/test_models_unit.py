import asyncio
import uuid
from collections.abc import MutableMapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import structlog
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import create_async_engine

from stakeout_shared.models import ModelConfigError, Models, ModelUnavailableError
from stakeout_shared.models.anthropic_adapter import AnthropicAdapter
from stakeout_shared.models.base import Completion, Message, ProviderError, Usage
from stakeout_shared.models.config import (
    ModelRef,
    Price,
    cost_usd,
    load_models_file,
    resolve_roles,
)
from stakeout_shared.settings import ModelsSettings, get_settings

MODELS_TOML = """
[profiles.local]
notes = ["fake:a", "fake:b"]
fuser = ["fake:a"]

[profiles.cloud]
notes = ["other:x"]
fuser = ["other:x"]

[roles.notes]
timeout_seconds = 0.2

[roles.fuser]
timeout_seconds = 1

[prices."fake:a"]
input_per_mtok = "1"
output_per_mtok = "4"
cached_input_per_mtok = "0.1"

[prices.fake]
input_per_mtok = "2"
output_per_mtok = "8"
"""


class Answer(BaseModel):
    title: str
    score: int


Step = str | Exception | float


class ScriptedAdapter:
    def __init__(self, script: dict[str, list[Step]]) -> None:
        self.script = script
        self.requests: list[tuple[str, list[Message], dict[str, Any] | None]] = []

    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        self.requests.append((model, list(messages), schema))
        step = self.script[model].pop(0)
        if isinstance(step, float):
            await asyncio.sleep(step)
            raise AssertionError("should have timed out")
        if isinstance(step, Exception):
            raise step
        return Completion(step, Usage(input_tokens=1000, output_tokens=200))

    async def aclose(self) -> None:
        pass


def make_models(script: dict[str, list[Step]]) -> tuple[Models, ScriptedAdapter]:
    models_file = load_models_file(MODELS_TOML)
    chains = resolve_roles(models_file, "local", {}, ["notes", "fuser"])
    adapter = ScriptedAdapter(script)
    return Models(chains, models_file, {"fake": adapter}, engine=None), adapter


def calls(logs: list[MutableMapping[str, Any]]) -> list[MutableMapping[str, Any]]:
    return [entry for entry in logs if entry["event"] == "model.call"]


def test_the_committed_models_file_resolves_both_profiles() -> None:
    models_file = load_models_file()
    local = resolve_roles(models_file, "local", {}, ["notes", "fuser", "stt"])
    cloud = resolve_roles(models_file, "cloud", {}, ["notes", "fuser", "stt"])
    assert local["notes"].models == (ModelRef("ollama", "qwen3-vl:4b-instruct"),)
    assert local["stt"].models == (ModelRef("mlx", "whisper-large-v3-turbo"),)
    assert cloud["fuser"].models == (
        ModelRef("anthropic", "claude-haiku-5-5"),
        ModelRef("groq", "openai/gpt-oss-20b"),
    )
    assert cloud["stt"].models == (
        ModelRef("groq", "whisper-large-v3-turbo"),
        ModelRef("mlx", "whisper-large-v3-turbo"),
    )
    roles = ["compiler"]
    assert resolve_roles(models_file, "local", {}, roles)["compiler"].models == (
        ModelRef("ollama", "qwen3-vl:4b-instruct"),
    )
    assert resolve_roles(models_file, "cloud", {}, roles)["compiler"].models == (
        ModelRef("anthropic", "claude-sonnet-5-5"),
        ModelRef("groq", "openai/gpt-oss-120b"),
    )
    roles = ["confirmer"]
    assert resolve_roles(models_file, "local", {}, roles)["confirmer"].models == (
        ModelRef("ollama", "qwen3-vl:4b-instruct"),
    )
    assert resolve_roles(models_file, "cloud", {}, roles)["confirmer"].models == (
        ModelRef("anthropic", "claude-sonnet-5-5"),
        ModelRef("groq", "openai/gpt-oss-120b"),
    )
    for chain in [*local.values(), *cloud.values()]:
        for ref in chain.models:
            assert models_file.price(ref) is not None


def test_model_ref_keeps_colons_in_the_model_name() -> None:
    assert ModelRef.parse(" ollama:qwen3-vl:4b ") == ModelRef("ollama", "qwen3-vl:4b")
    with pytest.raises(ModelConfigError):
        ModelRef.parse("no-provider")


def test_an_override_replaces_one_role_only() -> None:
    models_file = load_models_file(MODELS_TOML)
    chains = resolve_roles(models_file, "local", {"notes": "fake:c, other:d"}, ["notes", "fuser"])
    assert chains["notes"].models == (ModelRef("fake", "c"), ModelRef("other", "d"))
    assert chains["fuser"].models == (ModelRef("fake", "a"),)


@pytest.mark.parametrize(
    ("profile", "overrides", "roles"),
    [
        ("staging", {}, ["notes"]),
        ("local", {"see": "fake:a"}, ["notes"]),
        ("local", {}, ["stt"]),
        ("local", {"notes": " , "}, ["notes"]),
    ],
)
def test_bad_role_config_fails(profile: str, overrides: dict[str, str], roles: list[str]) -> None:
    with pytest.raises(ModelConfigError):
        resolve_roles(load_models_file(MODELS_TOML), profile, overrides, roles)


def test_price_lookup_falls_back_to_the_provider() -> None:
    models_file = load_models_file(MODELS_TOML)
    a = models_file.price(ModelRef("fake", "a"))
    b = models_file.price(ModelRef("fake", "b"))
    assert a is not None and a.input_per_mtok == Decimal(1)
    assert b is not None and b.input_per_mtok == Decimal(2)
    assert models_file.price(ModelRef("other", "x")) is None


def test_cost_counts_cached_input_at_the_cached_rate() -> None:
    price = Price(
        input_per_mtok=Decimal("0.10"),
        output_per_mtok=Decimal("0.50"),
        cached_input_per_mtok=Decimal("0.01"),
    )
    usage = Usage(input_tokens=1_000_000, output_tokens=200_000, cached_input_tokens=400_000)
    assert cost_usd(price, usage) == Decimal("0.06") + Decimal("0.004") + Decimal("0.10")


def test_cost_is_unknown_without_a_price() -> None:
    no_cached = Price(input_per_mtok=Decimal(1), output_per_mtok=Decimal(1))
    assert cost_usd(None, Usage(10, 10)) is None
    assert cost_usd(no_cached, Usage(10, 10, cached_input_tokens=5)) is None
    assert cost_usd(no_cached, Usage(1_000_000, 0)) == Decimal(1)


async def test_the_first_model_answers() -> None:
    models, _ = make_models({"a": ["hello"]})
    sid = uuid.uuid4()
    with structlog.testing.capture_logs() as logs:
        generation = await models.generate("notes", "hi", prompt_version="notes@1", stream_id=sid)
    assert generation.text == "hello"
    [call] = calls(logs)
    assert call["outcome"] == "ok"
    assert call["model"] == "a"
    assert call["stream_id"] == str(sid)
    assert call["prompt_version"] == "notes@1"
    assert call["input_tokens"] == 1000
    assert call["cost_usd"] == pytest.approx(0.0018)
    assert call["latency_ms"] >= 0


@pytest.mark.parametrize(
    "failure",
    [
        ProviderError("RateLimitError: 429"),
        ProviderError("InternalServerError: 500"),
        ProviderError("APIConnectionError"),
        5.0,
    ],
)
async def test_a_failure_falls_back_to_the_next_model(failure: Step) -> None:
    models, _ = make_models({"a": [failure], "b": ["from b"]})
    with structlog.testing.capture_logs() as logs:
        assert (await models.generate("notes", "hi")).text == "from b"
    first, second = calls(logs)
    assert (first["model"], first["outcome"], first["log_level"]) == ("a", "fallback", "warning")
    assert first["error"]
    assert (second["model"], second["outcome"]) == ("b", "ok")


async def test_a_config_error_falls_back_but_is_logged_as_an_error() -> None:
    error = ProviderError("AuthenticationError: invalid x-api-key", config_error=True)
    models, _ = make_models({"a": [error], "b": ["ok"]})
    with structlog.testing.capture_logs() as logs:
        await models.generate("notes", "hi")
    first, _ = calls(logs)
    assert (first["outcome"], first["log_level"]) == ("fallback", "error")


async def test_every_model_failing_raises() -> None:
    models, _ = make_models({"a": [ProviderError("down")], "b": [ProviderError("down too")]})
    with structlog.testing.capture_logs() as logs, pytest.raises(ModelUnavailableError) as raised:
        await models.generate("notes", "hi")
    assert raised.value.role == "notes"
    assert len(raised.value.errors) == 2
    assert [call["outcome"] for call in calls(logs)] == ["fallback", "error"]
    assert calls(logs)[1]["log_level"] == "error"


async def test_a_failed_call_still_logs_tokens_it_spent() -> None:
    refused = ProviderError("stop_reason refusal", usage=Usage(input_tokens=50, output_tokens=5))
    models, _ = make_models({"a": [refused], "b": [ProviderError("down")]})
    with structlog.testing.capture_logs() as logs, pytest.raises(ModelUnavailableError):
        await models.generate("notes", "hi")
    first, second = calls(logs)
    assert (first["input_tokens"], first["output_tokens"]) == (50, 5)
    assert (second["input_tokens"], second["cost_usd"]) == (None, None)


async def test_structured_answers_are_validated() -> None:
    models, adapter = make_models({"a": ['{"title": "goal", "score": 3}']})
    answer = await models.generate_structured("notes", "hi", Answer)
    assert answer.value == Answer(title="goal", score=3)
    assert answer.model_call_id is None
    assert adapter.requests[0][2] == Answer.model_json_schema()


async def test_an_invalid_answer_is_retried_once_with_the_error() -> None:
    models, adapter = make_models({"a": ['{"title": "goal"}', '{"title": "goal", "score": 1}']})
    with structlog.testing.capture_logs() as logs:
        answer = await models.generate_structured("notes", "hi", Answer)
    assert answer.value.score == 1
    retry = adapter.requests[1][1]
    assert [message["role"] for message in retry] == ["user", "assistant", "user"]
    assert "score" in retry[2]["content"]
    [call] = calls(logs)
    assert (call["outcome"], call["input_tokens"], call["output_tokens"]) == ("ok", 2000, 400)


async def test_still_invalid_after_the_retry_falls_back() -> None:
    models, _ = make_models({"a": ["nope", "{}"], "b": ['{"title": "t", "score": 2}']})
    with structlog.testing.capture_logs() as logs:
        answer = await models.generate_structured("notes", "hi", Answer)
    assert answer.value.score == 2
    assert [call["outcome"] for call in calls(logs)] == ["fallback", "ok"]
    assert "invalid structured output" in calls(logs)[0]["error"]


async def test_a_missing_price_logs_null_cost_and_warns_once() -> None:
    models_file = load_models_file(MODELS_TOML)
    chains = resolve_roles(models_file, "cloud", {}, ["notes"])
    adapter = ScriptedAdapter({"x": ["one", "two"]})
    models = Models(chains, models_file, {"other": adapter}, engine=None)
    with structlog.testing.capture_logs() as logs:
        await models.generate("notes", "hi")
        await models.generate("notes", "hi")
    assert [call["cost_usd"] for call in calls(logs)] == [None, None]
    assert [entry["event"] for entry in logs].count("model.price_missing") == 1


async def test_a_role_this_process_did_not_load_is_refused() -> None:
    models, _ = make_models({})
    with pytest.raises(ModelConfigError):
        await models.generate("stt", "hi")


async def test_a_failed_log_write_does_not_fail_the_call() -> None:
    models_file = load_models_file(MODELS_TOML)
    chains = resolve_roles(models_file, "local", {}, ["notes"])
    engine = create_async_engine("postgresql+asyncpg://u:p@127.0.0.1:1/none")
    models = Models(chains, models_file, {"fake": ScriptedAdapter({"a": ["fine"]})}, engine)
    with structlog.testing.capture_logs() as logs:
        assert (await models.generate("notes", "hi")).text == "fine"
    assert "model.call_log_failed" in [entry["event"] for entry in logs]
    await engine.dispose()


def test_a_provider_without_its_extra_fails_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
    with pytest.raises(ModelConfigError, match=r"stakeout-shared\[ollama\]"):
        Models.from_settings(ModelsSettings(), None, roles=["notes"])


def test_an_unknown_provider_fails_at_startup() -> None:
    settings = ModelsSettings(roles={"notes": "openai:gpt"})
    with pytest.raises(ModelConfigError, match="openai"):
        Models.from_settings(settings, None, roles=["notes"])


async def test_from_settings_builds_only_the_providers_its_roles_use() -> None:
    models = Models.from_settings(ModelsSettings(profile="cloud"), None, roles=["fuser"])
    assert set(models._adapters) == {"anthropic", "groq"}
    await models.aclose()


def test_models_settings_come_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "DATABASE_URL": "postgresql://u:p@localhost/db",
        "REDIS_URL": "redis://localhost:6379/0",
        "S3_ENDPOINT": "http://localhost:9000",
        "S3_ACCESS_KEY": "a",
        "S3_SECRET_KEY": "s",
        "S3_BUCKET": "b",
        "MODELS__PROFILE": "cloud",
        "MODELS__ROLES__NOTES": "ollama:llama3.2,anthropic:claude-haiku-5-5",
        "ANTHROPIC_API_KEY": "sk-test-not-real",
        "GROQ_API_KEY": "gsk-test-not-real",
    }.items():
        monkeypatch.setenv(name, value)
    models = get_settings().models
    assert models.profile == "cloud"
    assert models.roles == {"notes": "ollama:llama3.2,anthropic:claude-haiku-5-5"}
    assert models.anthropic_api_key is not None
    assert models.anthropic_api_key.get_secret_value() == "sk-test-not-real"
    assert models.groq_api_key is not None
    assert models.groq_api_key.get_secret_value() == "gsk-test-not-real"


def test_blank_api_keys_are_unset() -> None:
    assert ModelsSettings(anthropic_api_key="").anthropic_api_key is None
    assert ModelsSettings(groq_api_key="").groq_api_key is None
    assert ModelsSettings().profile == "local"


async def test_missing_anthropic_credentials_are_a_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    adapter = AnthropicAdapter(api_key=None)
    with pytest.raises(ProviderError) as raised:
        await adapter.complete(
            "claude-haiku-5-5", None, [{"role": "user", "content": "hi"}], None, 16
        )
    assert raised.value.config_error
    await adapter.aclose()
