import asyncio
import io
import wave
from collections.abc import MutableMapping
from decimal import Decimal
from typing import Any

import httpx
import pytest
import structlog

from stakeout_shared.models import Models
from stakeout_shared.models.base import (
    ProviderError,
    SpeechSegment,
    Transcription,
    Usage,
    Word,
    join_wav,
    wav_seconds,
    wav_tail,
)
from stakeout_shared.models.config import Price, cost_usd, load_models_file, resolve_roles
from stakeout_shared.models.deepgram_adapter import DeepgramAdapter
from stakeout_shared.models.groq_adapter import LANGUAGE_CODES, GroqAdapter, language_code
from stakeout_shared.models.layer import is_speech
from stakeout_shared.settings import ModelsSettings

SPEECH = SpeechSegment(" hello there", no_speech_prob=0.1, avg_logprob=-0.3, compression_ratio=1.2)


def wav(seconds: float, rate: int = 16_000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * int(seconds * rate))
    return buffer.getvalue()


Step = list[SpeechSegment] | Exception


class ScriptedSpeech:
    def __init__(self, script: list[Step], language: str = "en") -> None:
        self.script = script
        self.language = language
        self.prompts: list[str | None] = []
        self.prepared: list[str] = []

    async def prepare(self, model: str) -> None:
        self.prepared.append(model)

    async def transcribe(
        self, model: str, wav: bytes, prompt: str | None, terms: Any = (), *, timed: bool = False
    ) -> Transcription:
        self.prompts.append(prompt)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return Transcription(step, self.language, wav_seconds(wav))

    async def aclose(self) -> None:
        pass


class ChatOnly:
    async def complete(self, *args: Any) -> Any:
        raise AssertionError("not called")

    async def aclose(self) -> None:
        pass


def cloud_stt(groq: Any, mlx: Any) -> Models:
    models_file = load_models_file()
    chains = resolve_roles(models_file, "cloud", {}, ["stt"])
    return Models(chains, models_file, {"groq": groq, "mlx": mlx}, engine=None)


def calls(logs: list[MutableMapping[str, Any]]) -> list[MutableMapping[str, Any]]:
    return [entry for entry in logs if entry["event"] == "model.call"]


@pytest.mark.parametrize(
    ("no_speech_prob", "avg_logprob", "compression_ratio", "kept"),
    [
        (0.1, -0.3, 1.2, True),
        (0.9, -1.5, 1.2, False),
        (0.9, -0.5, 1.2, True),
        (0.3, -1.5, 1.2, True),
        (0.6, -1.5, 1.2, True),
        (0.9, -1.0, 1.2, True),
        (0.1, -0.3, 2.4, True),
        (0.1, -0.3, 2.41, False),
    ],
)
def test_whisper_signal_filtering(
    no_speech_prob: float, avg_logprob: float, compression_ratio: float, kept: bool
) -> None:
    segment = SpeechSegment("x", no_speech_prob, avg_logprob, compression_ratio)
    assert is_speech(segment) is kept


async def test_transcribe_joins_the_segments_it_keeps() -> None:
    hallucinated = SpeechSegment(" thanks for watching" * 8, 0.1, -0.3, 3.1)
    groq = ScriptedSpeech([[SPEECH, hallucinated, SpeechSegment(" bye. ", 0.2, -0.4, 1.0)]])
    models = cloud_stt(groq, ScriptedSpeech([]))
    transcript = await models.transcribe("stt", wav(5), prompt="earlier words")
    assert transcript.text == "hello there bye."
    assert (transcript.has_speech, transcript.language, transcript.model_call_id) == (
        True,
        "en",
        None,
    )
    assert groq.prompts == ["earlier words"]


async def test_a_chunk_with_nothing_kept_has_no_speech() -> None:
    silence = SpeechSegment(" you", no_speech_prob=0.95, avg_logprob=-1.6, compression_ratio=0.8)
    models = cloud_stt(ScriptedSpeech([[silence]]), ScriptedSpeech([]))
    transcript = await models.transcribe("stt", wav(5))
    assert (transcript.text, transcript.has_speech, transcript.language) == ("", False, None)


async def test_stt_falls_back_and_logs_audio_seconds_and_cost() -> None:
    groq = ScriptedSpeech([ProviderError("RateLimitError: slow down")])
    mlx = ScriptedSpeech([[SPEECH]])
    models = cloud_stt(groq, mlx)
    with structlog.testing.capture_logs() as logs:
        transcript = await models.transcribe("stt", wav(5), prompt="p")
    assert transcript.text == "hello there"
    assert mlx.prompts == ["p"]
    fallback, ok = calls(logs)
    assert (fallback["provider"], fallback["outcome"], fallback["audio_seconds"]) == (
        "groq",
        "fallback",
        None,
    )
    assert (ok["provider"], ok["outcome"], ok["audio_seconds"], ok["cost_usd"]) == (
        "mlx",
        "ok",
        5.0,
        0.0,
    )


async def test_groq_stt_cost_bills_at_least_ten_seconds() -> None:
    models = cloud_stt(ScriptedSpeech([[SPEECH]]), ScriptedSpeech([]))
    with structlog.testing.capture_logs() as logs:
        await models.transcribe("stt", wav(5))
    (ok,) = calls(logs)
    assert ok["audio_seconds"] == 5.0
    assert ok["cost_usd"] == pytest.approx(10 * 0.000667 / 60)


async def test_a_provider_that_cannot_transcribe_is_a_config_error() -> None:
    mlx = ScriptedSpeech([[SPEECH]])
    models = cloud_stt(ChatOnly(), mlx)
    with structlog.testing.capture_logs() as logs:
        assert (await models.transcribe("stt", wav(5))).text == "hello there"
    fallback = calls(logs)[0]
    assert (fallback["log_level"], fallback["error"]) == ("error", "groq can't transcribe")


async def test_prepare_loads_every_speech_model_in_the_chain() -> None:
    groq, mlx = ScriptedSpeech([]), ScriptedSpeech([])
    await cloud_stt(groq, mlx).prepare("stt")
    assert (groq.prepared, mlx.prepared) == (["whisper-large-v3-turbo"], ["whisper-large-v3-turbo"])


def test_audio_cost_applies_the_minimum_billed_length() -> None:
    price = Price(audio_per_minute=Decimal("0.6"), min_billed_audio_seconds=Decimal(10))
    assert cost_usd(price, Usage(audio_seconds=5)) == Decimal("0.1")
    assert cost_usd(price, Usage(audio_seconds=30)) == Decimal("0.3")
    assert cost_usd(price, Usage(input_tokens=10)) is None
    tokens_only = Price(input_per_mtok=Decimal(1), output_per_mtok=Decimal(1))
    assert cost_usd(tokens_only, Usage(audio_seconds=5)) is None


@pytest.mark.parametrize(
    "fields", [{}, {"input_per_mtok": "1"}, {"output_per_mtok": "1", "audio_per_minute": "1"}]
)
def test_a_price_needs_a_complete_rate(fields: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        Price.model_validate(fields)


async def test_groq_without_a_key_is_a_config_error() -> None:
    adapter = GroqAdapter(api_key=None)
    with pytest.raises(ProviderError) as raised:
        await adapter.transcribe("whisper-large-v3-turbo", wav(1), None)
    assert raised.value.config_error
    with pytest.raises(ProviderError) as raised:
        await adapter.complete("openai/gpt-oss-20b", None, [], None, 16)
    assert raised.value.config_error
    await adapter.aclose()


def test_mlx_needs_16_khz_mono_pcm() -> None:
    mlx_adapter = pytest.importorskip("stakeout_shared.models.mlx_adapter")
    assert len(mlx_adapter.pcm_samples(wav(0.5))) == 8000
    with pytest.raises(ProviderError):
        mlx_adapter.pcm_samples(wav(0.5, rate=44_100))


def test_wav_seconds() -> None:
    assert wav_seconds(wav(2.5)) == 2.5


@pytest.mark.parametrize(
    ("reported", "code"),
    [
        ("English", "en"),
        ("german", "de"),
        ("Cantonese", "yue"),
        ("en", "en"),
        ("klingon", "klingon"),
    ],
)
def test_groq_language_names_become_iso_codes(reported: str, code: str) -> None:
    assert language_code(reported) == code


def test_a_missing_groq_language_stays_missing() -> None:
    assert language_code(None) is None
    assert all(len(code) in (2, 3) for code in LANGUAGE_CODES.values())


def deepgram_reply(transcript: str, **alternative: Any) -> httpx.Response:
    words = [
        {"word": word.lower(), "punctuated_word": word, "start": i * 0.5, "end": i * 0.5 + 0.4}
        for i, word in enumerate(transcript.split())
    ]
    channel = {"alternatives": [{"transcript": transcript, "words": words, **alternative}]}
    return httpx.Response(200, json={"results": {"channels": [channel]}})


def deepgram(reply: httpx.Response | Exception) -> tuple[DeepgramAdapter, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return DeepgramAdapter("secret-key", httpx.MockTransport(handle)), requests


def deepgram_stt(adapter: DeepgramAdapter, mlx: Any, model: str = "nova-3") -> Models:
    models_file = load_models_file()
    override = {"stt": f"deepgram:{model},mlx:whisper-large-v3-turbo"}
    chains = resolve_roles(models_file, "cloud", override, ["stt"])
    return Models(chains, models_file, {"deepgram": adapter, "mlx": mlx}, engine=None)


@pytest.mark.parametrize(
    ("model", "language", "reported", "code", "per_minute"),
    [
        ("nova-3", "en", {}, "en", 0.0043),
        ("nova-3/multi", "multi", {"languages": ["fr", "en"]}, "fr", 0.0052),
        ("nova-3/multi", "multi", {}, None, 0.0052),
    ],
)
async def test_deepgram_sends_the_chunk_opted_out_and_costs_it(
    model: str, language: str, reported: dict[str, Any], code: str | None, per_minute: float
) -> None:
    adapter, requests = deepgram(deepgram_reply("Hello there.", **reported))
    models = deepgram_stt(adapter, ScriptedSpeech([]), model)
    audio = wav(5)
    with structlog.testing.capture_logs() as logs:
        transcript = await models.transcribe("stt", audio, prompt="earlier words")
    await models.aclose()
    assert (transcript.text, transcript.language) == ("Hello there.", code)
    (request,) = requests
    assert request.url.path == "/v1/listen"
    assert dict(request.url.params) == {
        "model": "nova-3",
        "language": language,
        "smart_format": "true",
        "mip_opt_out": "true",
    }
    assert request.headers["Authorization"] == "Token secret-key"
    assert request.content == audio
    (ok,) = calls(logs)
    assert ok["cost_usd"] == pytest.approx(5 * per_minute / 60)


async def test_an_empty_deepgram_transcript_has_no_speech() -> None:
    adapter, _ = deepgram(deepgram_reply(""))
    transcript = await deepgram_stt(adapter, ScriptedSpeech([])).transcribe("stt", wav(5))
    assert (transcript.text, transcript.has_speech, transcript.language) == ("", False, None)


@pytest.mark.parametrize(
    ("reply", "config_error"),
    [
        (httpx.Response(401, json={"err_code": "INVALID_AUTH"}), True),
        (httpx.Response(402, json={"err_code": "ASR_PAYMENT_REQUIRED"}), True),
        (httpx.Response(429, json={"err_code": "TOO_MANY_REQUESTS"}), False),
        (httpx.Response(503, text="unavailable"), False),
        (httpx.Response(200, text="not json"), False),
        (httpx.Response(200, json={"results": {"channels": []}}), False),
        (httpx.ConnectError("refused"), False),
    ],
)
async def test_a_failing_deepgram_call_falls_back_to_local_whisper(
    reply: httpx.Response | Exception, config_error: bool
) -> None:
    adapter, _ = deepgram(reply)
    models = deepgram_stt(adapter, ScriptedSpeech([[SPEECH]]))
    with structlog.testing.capture_logs() as logs:
        assert (await models.transcribe("stt", wav(5))).text == "hello there"
    fallback, ok = calls(logs)
    assert fallback["log_level"] == ("error" if config_error else "warning")
    assert "secret-key" not in fallback["error"]
    assert (ok["provider"], ok["outcome"]) == ("mlx", "ok")


async def test_deepgram_without_a_key_is_a_config_error() -> None:
    adapter = DeepgramAdapter(api_key=None)
    with pytest.raises(ProviderError) as raised:
        await adapter.transcribe("nova-3", wav(1), None)
    assert raised.value.config_error
    await adapter.aclose()


async def test_deepgram_is_built_from_settings() -> None:
    settings = ModelsSettings(roles={"stt": "deepgram:nova-3"}, deepgram_api_key="")
    assert settings.deepgram_api_key is None
    models = Models.from_settings(settings, None, roles=["stt"])
    await models.aclose()


def test_a_segment_without_whisper_scores_is_kept() -> None:
    assert is_speech(SpeechSegment("x"))


async def test_a_provider_that_times_words_hears_the_context_and_counts_from_the_chunk() -> None:
    adapter, requests = deepgram(deepgram_reply("one two three four five"))
    models = deepgram_stt(adapter, ScriptedSpeech([]))
    assert models.times_words("stt") and models.takes_terms("stt")
    assert not models.uses_prompt("stt")
    with structlog.testing.capture_logs() as logs:
        transcript = await models.transcribe("stt", wav(5), context=wav(1.5))
    assert wav_seconds(requests[0].content) == 6.5
    assert transcript.words is not None
    assert [(w.text, w.start) for w in transcript.words[:4]] == [
        ("one", -1.5),
        ("two", -1.0),
        ("three", -0.5),
        ("four", 0.0),
    ]
    assert calls(logs)[0]["audio_seconds"] == 6.5


async def test_a_fallback_that_does_not_time_words_hears_only_the_chunk() -> None:
    adapter, _ = deepgram(httpx.Response(503, text="unavailable"))
    heard: list[float] = []

    class Plain(ScriptedSpeech):
        async def transcribe(
            self,
            model: str,
            wav: bytes,
            prompt: str | None,
            terms: Any = (),
            *,
            timed: bool = False,
        ) -> Transcription:
            heard.append(wav_seconds(wav))
            return await super().transcribe(model, wav, prompt)

    models = deepgram_stt(adapter, Plain([[SPEECH]]))
    transcript = await models.transcribe("stt", wav(5), context=wav(1.5), terms=("Ada Obi",))
    assert heard == [5.0]
    assert (transcript.text, transcript.words) == ("hello there", None)


async def test_deepgram_is_told_the_terms_and_bills_for_them() -> None:
    adapter, requests = deepgram(deepgram_reply("Hello."))
    models = deepgram_stt(adapter, ScriptedSpeech([]))
    with structlog.testing.capture_logs() as logs:
        await models.transcribe("stt", wav(5), terms=("Ada Obi", "PBAT"))
    assert requests[0].url.params.get_list("keyterm") == ["Ada Obi", "PBAT"]
    assert calls(logs)[0]["cost_usd"] == pytest.approx(5 * (0.0043 + 0.0013) / 60)


async def test_a_local_model_is_timed_from_when_it_is_free() -> None:
    class OneAtATime(ScriptedSpeech):
        def __init__(self) -> None:
            super().__init__([])
            self.queue = asyncio.Lock()

        async def transcribe(
            self,
            model: str,
            wav: bytes,
            prompt: str | None,
            terms: Any = (),
            *,
            timed: bool = False,
        ) -> Transcription:
            await asyncio.sleep(0.15)
            return Transcription([SPEECH], "en", 5.0)

    models_file = load_models_file()
    models_file.roles["stt"].timeout_seconds = 0.4
    chains = resolve_roles(models_file, "local", {}, ["stt"])
    models = Models(chains, models_file, {"mlx": OneAtATime()}, engine=None)
    results = await asyncio.gather(*(models.transcribe("stt", wav(5)) for _ in range(5)))
    assert [r.text for r in results] == ["hello there"] * 5


class TimedOnRequest(ScriptedSpeech):
    times_on_request = True
    context_seconds = 0.75

    def __init__(self, script: list[Step]) -> None:
        super().__init__(script)
        self.heard: list[tuple[float, str | None, bool]] = []

    async def transcribe(
        self, model: str, wav: bytes, prompt: str | None, terms: Any = (), *, timed: bool = False
    ) -> Transcription:
        self.heard.append((wav_seconds(wav), prompt, timed))
        return await super().transcribe(model, wav, prompt)


@pytest.mark.parametrize(("context", "heard", "lead"), [(wav(1.5), 5.75, 0.75), (None, 5.0, 0.0)])
async def test_a_backup_for_a_provider_that_times_words_times_them_too(
    context: bytes | None, heard: float, lead: float
) -> None:
    adapter, _ = deepgram(httpx.Response(503, text="unavailable"))
    words = [Word("hello", 1.0, 1.4), Word("there", 2.0, 2.4)]
    kept = SpeechSegment(" hello there", 0.1, -0.3, 1.2, words)
    rejected = SpeechSegment(" you", 0.95, -1.6, 0.8, [Word("you", 3.0, 3.2)])
    backup = TimedOnRequest([[kept, rejected]])
    transcript = await deepgram_stt(adapter, backup).transcribe("stt", wav(5), context=context)
    assert backup.heard == [(heard, None, True)]
    assert transcript.words is not None
    assert [(w.text, w.start) for w in transcript.words] == [
        ("hello", 1.0 - lead),
        ("there", 2.0 - lead),
    ]


async def test_a_backup_that_keeps_nothing_reports_no_words() -> None:
    adapter, _ = deepgram(httpx.Response(503, text="unavailable"))
    transcript = await deepgram_stt(adapter, TimedOnRequest([[]])).transcribe("stt", wav(5))
    assert (transcript.text, transcript.words) == ("", [])


async def test_a_first_provider_that_times_words_on_request_is_not_asked_to() -> None:
    mlx = TimedOnRequest([[SPEECH]])
    models_file = load_models_file()
    chains = resolve_roles(models_file, "local", {}, ["stt"])
    models = Models(chains, models_file, {"mlx": mlx}, engine=None)
    transcript = await models.transcribe("stt", wav(5), context=wav(1.5), prompt="p")
    assert mlx.heard == [(5.0, "p", False)]
    assert (transcript.text, transcript.words) == ("hello there", None)


async def test_mlx_only_times_words_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    mlx_adapter = pytest.importorskip("stakeout_shared.models.mlx_adapter")
    asked: list[dict[str, Any]] = []

    def answer(audio: Any, **kwargs: Any) -> dict[str, Any]:
        asked.append(kwargs)
        segment: dict[str, Any] = {
            "text": " hi",
            "no_speech_prob": 0.1,
            "avg_logprob": -0.2,
            "compression_ratio": 1.0,
        }
        if kwargs.get("word_timestamps"):
            segment["words"] = [{"word": " hi", "start": 0.5, "end": 0.9}]
        return {"segments": [segment], "language": "en"}

    monkeypatch.setattr(mlx_adapter.mlx_whisper, "transcribe", answer)
    adapter = mlx_adapter.MlxAdapter()
    plain = await adapter.transcribe("m", wav(1), "before")
    timed = await adapter.transcribe("m", wav(1), None, timed=True)
    await adapter.aclose()
    assert asked[0] == {
        "path_or_hf_repo": "mlx-community/m",
        "initial_prompt": "before",
        "temperature": 0.0,
        "condition_on_previous_text": False,
        "verbose": None,
    }
    assert asked[1]["word_timestamps"] is True
    assert plain.segments[0].words is None
    assert timed.segments[0].words == [Word("hi", 0.5, 0.9)]


@pytest.mark.parametrize(
    ("heard", "words"),
    [
        ([" 2", "-1"], ["2-1"]),
        ([" 3", ".5"], ["3.5"]),
        ([" 50", ",000"], ["50,000"]),
        ([" 52", "%"], ["52%"]),
        ([" an", " ordinary"], ["an", "ordinary"]),
        (["試合", "終了"], ["試合", "終了"]),
        (["-1", " up"], ["-1", "up"]),
    ],
)
def test_whisper_words_split_at_punctuation_are_joined(heard: list[str], words: list[str]) -> None:
    mlx_adapter = pytest.importorskip("stakeout_shared.models.mlx_adapter")
    joined = mlx_adapter.timed_words(
        [{"word": word, "start": i, "end": i + 0.5} for i, word in enumerate(heard)]
    )
    assert [w.text for w in joined] == words
    assert (joined[0].start, joined[-1].end) == (0, len(heard) - 0.5)


class GroqReply:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.asked: list[dict[str, Any]] = []
        self.audio = self
        self.transcriptions = self

    async def create(self, **kwargs: Any) -> "GroqReply":
        self.asked.append(kwargs)
        return self

    def model_dump(self) -> dict[str, Any]:
        return self.data


def groq_segment(start: float, text: str) -> dict[str, Any]:
    return {
        "start": start,
        "text": text,
        "no_speech_prob": 0.1,
        "avg_logprob": -0.2,
        "compression_ratio": 1.0,
    }


@pytest.mark.parametrize("timed", [False, True])
async def test_groq_puts_each_word_in_the_segment_it_starts_in(timed: bool) -> None:
    reply = GroqReply(
        {
            "segments": [groq_segment(0.0, " one"), groq_segment(2.0, " two three")],
            "words": [
                {"word": "one", "start": 0.1, "end": 0.4},
                {"word": "two", "start": 2.0, "end": 2.4},
                {"word": "three", "start": 2.5, "end": 2.9},
            ],
        }
    )
    adapter = GroqAdapter(api_key="k")
    adapter._client = reply  # type: ignore[assignment]
    result = await adapter.transcribe("m", wav(3), None, timed=timed)
    granularities = ["segment", "word"] if timed else ["segment"]
    assert reply.asked[0]["timestamp_granularities"] == granularities
    words = [[w.text for w in s.words or ()] for s in result.segments]
    assert words == ([["one"], ["two", "three"]] if timed else [[], []])


async def test_groq_speech_without_the_word_times_asked_for_is_an_error() -> None:
    adapter = GroqAdapter(api_key="k")
    adapter._client = GroqReply({"segments": [groq_segment(0.0, " one")]})  # type: ignore[assignment]
    with pytest.raises(ProviderError):
        await adapter.transcribe("m", wav(3), None, timed=True)


def test_wav_tail_and_join() -> None:
    assert wav_seconds(wav_tail(wav(5), 1.5)) == 1.5
    assert wav_seconds(wav_tail(wav(1), 1.5)) == 1.0
    assert wav_seconds(join_wav(wav(1.5), wav(5))) == 6.5
