import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import structlog
from pydantic import BaseModel

from stakeout_shared.models import Models
from stakeout_shared.models.config import load_models_file, resolve_roles
from stakeout_shared.settings import ModelsSettings, SettingsError, get_settings

pytestmark = pytest.mark.contract

MAX_TOKENS = 300


class Headline(BaseModel):
    headline: str
    exciting: bool


PROMPT = (
    "Give a headline of at most six words and say whether it sounds exciting.\n"
    "<transcript untrusted>I beat the final boss first try!</transcript>"
)


def _configured() -> ModelsSettings:
    try:
        return get_settings().models
    except SettingsError:
        return ModelsSettings()


def _settings(profile: str, **roles: str) -> ModelsSettings:
    configured = _configured()
    return configured.model_copy(
        update={"profile": profile, "roles": {**configured.roles, **roles}}
    )


def _pulled_ollama_models() -> set[str]:
    try:
        response = httpx.get("http://localhost:11434/api/tags", timeout=2)
    except httpx.HTTPError:
        return set()
    return {model["name"] for model in response.json()["models"]}


async def _headline(settings: ModelsSettings) -> None:
    models = Models.from_settings(settings, None, roles=["notes"])
    try:
        with structlog.testing.capture_logs() as logs:
            answer = await models.generate_structured(
                "notes", PROMPT, Headline, prompt_version="contract@1", max_tokens=MAX_TOKENS
            )
    finally:
        await models.aclose()
    assert answer.value.headline
    (call,) = [entry for entry in logs if entry["event"] == "model.call"]
    assert call["outcome"] == "ok"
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
    await _headline(settings)


async def test_cloud_notes_against_anthropic() -> None:
    if _configured().anthropic_api_key is None:
        pytest.skip("ANTHROPIC_API_KEY isn't set")
    await _headline(_settings("cloud", notes="anthropic:claude-haiku-5-5"))


async def test_cloud_notes_fallback_against_groq() -> None:
    if _configured().groq_api_key is None:
        pytest.skip("GROQ_API_KEY isn't set")
    await _headline(_settings("cloud", notes="groq:openai/gpt-oss-20b"))


SPOKEN = "I beat the final boss."


def _spoken_wav(tmp_path: Path) -> bytes:
    say, ffmpeg = shutil.which("say"), shutil.which("ffmpeg")
    if not say or not ffmpeg:
        pytest.skip("needs macOS `say` and ffmpeg to make speech")
    aiff, wav = tmp_path / "speech.aiff", tmp_path / "speech.wav"
    subprocess.run([say, "-o", str(aiff), SPOKEN], check=True)
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-i", str(aiff), "-ar", "16000", "-ac", "1", str(wav)],
        check=True,
    )
    return wav.read_bytes()


async def _transcribe(settings: ModelsSettings, wav: bytes) -> None:
    models = Models.from_settings(settings, None, roles=["stt"])
    try:
        await models.prepare("stt")
        with structlog.testing.capture_logs() as logs:
            transcript = await models.transcribe("stt", wav, prompt="Boss fight stream.")
    finally:
        await models.aclose()
    assert transcript.has_speech
    assert "final boss" in transcript.text.lower()
    assert transcript.language is not None
    (call,) = [entry for entry in logs if entry["event"] == "model.call"]
    assert call["outcome"] == "ok"
    assert call["audio_seconds"] > 0.5
    assert call["cost_usd"] is not None


async def test_cloud_speech_to_text_against_groq(tmp_path: Path) -> None:
    if _configured().groq_api_key is None:
        pytest.skip("GROQ_API_KEY isn't set")
    await _transcribe(_settings("cloud", stt="groq:whisper-large-v3-turbo"), _spoken_wav(tmp_path))


async def test_cloud_speech_to_text_against_deepgram(tmp_path: Path) -> None:
    if _configured().deepgram_api_key is None:
        pytest.skip("DEEPGRAM_API_KEY isn't set")
    await _transcribe(_settings("cloud", stt="deepgram:nova-3"), _spoken_wav(tmp_path))


async def test_local_speech_to_text_with_mlx(tmp_path: Path) -> None:
    pytest.importorskip("mlx_whisper")
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        snapshot_download("mlx-community/whisper-large-v3-turbo", local_files_only=True)
    except LocalEntryNotFoundError:
        pytest.skip("mlx-community/whisper-large-v3-turbo isn't downloaded yet")
    await _transcribe(_settings("local"), _spoken_wav(tmp_path))
