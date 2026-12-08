import os

import httpx
import pytest
import structlog
from pydantic import BaseModel

from stakeout_shared.models import Models
from stakeout_shared.models.config import load_models_file, resolve_roles
from stakeout_shared.settings import ModelsSettings

pytestmark = pytest.mark.contract


class Headline(BaseModel):
    headline: str
    exciting: bool


PROMPT = (
    "Summarize this transcript in one short headline and say whether it sounds exciting.\n"
    "<transcript untrusted>The streamer just beat the final boss on the first try!</transcript>"
)


def _pulled_ollama_models() -> set[str]:
    try:
        response = httpx.get("http://localhost:11434/api/tags", timeout=2)
    except httpx.HTTPError:
        return set()
    return {model["name"] for model in response.json()["models"]}


def _settings(profile: str) -> ModelsSettings:
    override = os.environ.get("MODELS__ROLES__NOTES")
    return ModelsSettings(
        profile=profile,
        roles={"notes": override} if override else {},
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY") or None,
    )


async def _round_trip(settings: ModelsSettings) -> None:
    models = Models.from_settings(settings, None, roles=["notes"])
    try:
        with structlog.testing.capture_logs() as logs:
            text = await models.generate("notes", PROMPT, prompt_version="contract@1")
            answer = await models.generate_structured("notes", PROMPT, Headline)
    finally:
        await models.aclose()
    assert text.strip()
    assert answer.headline
    calls = [entry for entry in logs if entry["event"] == "model.call"]
    assert [call["outcome"] for call in calls] == ["ok", "ok"]
    for call in calls:
        assert call["input_tokens"] > 0
        assert call["output_tokens"] > 0
        assert call["cost_usd"] is not None


async def test_local_profile_against_ollama() -> None:
    settings = _settings("local")
    chain = resolve_roles(load_models_file(), "local", settings.roles, ["notes"])["notes"]
    wanted = {ref.model for ref in chain.models if ref.provider == "ollama"}
    pulled = _pulled_ollama_models()
    missing = {name for name in wanted if name not in pulled and f"{name}:latest" not in pulled}
    if missing:
        pytest.skip(f"Ollama isn't running or hasn't pulled {sorted(missing)}")
    await _round_trip(settings)


async def test_cloud_profile_against_anthropic() -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY isn't set")
    await _round_trip(_settings("cloud"))
