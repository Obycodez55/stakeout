import io
import uuid
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypedDict, runtime_checkable


class Message(TypedDict):
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    audio_seconds: float = 0.0
    # Audio sent with terms to expect, which some providers charge more for.
    keyterm_seconds: float = 0.0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cached_input_tokens + other.cached_input_tokens,
            self.audio_seconds + other.audio_seconds,
            self.keyterm_seconds + other.keyterm_seconds,
        )


@dataclass(frozen=True)
class Completion:
    text: str
    usage: Usage


@dataclass(frozen=True)
class Word:
    text: str
    # Seconds from the start of the audio.
    start: float
    end: float


@dataclass(frozen=True)
class SpeechSegment:
    text: str
    # Whisper's own scores; None from a provider that has no such measure.
    no_speech_prob: float | None = None
    avg_logprob: float | None = None
    compression_ratio: float | None = None
    # From a provider that scores each segment, so a rejected segment takes its words with it.
    words: list[Word] | None = None


@dataclass(frozen=True)
class Transcription:
    segments: list[SpeechSegment]
    language: str | None
    audio_seconds: float
    # None from a provider that doesn't time words.
    words: list[Word] | None = None
    keyterm_seconds: float = 0.0


@dataclass(frozen=True)
class Generation:
    text: str
    model_call_id: uuid.UUID | None


@dataclass(frozen=True)
class Structured[M]:
    value: M
    model_call_id: uuid.UUID | None


@dataclass(frozen=True)
class Transcript:
    text: str
    has_speech: bool
    language: str | None
    model_call_id: uuid.UUID | None
    words: list[Word] | None = None


def wav_seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav), "rb") as w:
        return w.getnframes() / w.getframerate()


def wav_tail(wav: bytes, seconds: float) -> bytes:
    with wave.open(io.BytesIO(wav), "rb") as w:
        params = w.getparams()
        frames = min(w.getnframes(), round(seconds * w.getframerate()))
        w.setpos(w.getnframes() - frames)
        return _wav(params, w.readframes(frames))


def join_wav(first: bytes, second: bytes) -> bytes:
    with wave.open(io.BytesIO(first), "rb") as a, wave.open(io.BytesIO(second), "rb") as b:
        return _wav(a.getparams(), a.readframes(a.getnframes()) + b.readframes(b.getnframes()))


def _wav(params: Any, frames: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setparams(params)
        w.writeframes(frames)
    return buffer.getvalue()


class ProviderError(Exception):
    def __init__(
        self, message: str, *, config_error: bool = False, usage: Usage | None = None
    ) -> None:
        super().__init__(message)
        self.config_error = config_error
        self.usage = usage


class Adapter(Protocol):
    async def aclose(self) -> None: ...


@runtime_checkable
class ChatAdapter(Adapter, Protocol):
    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion: ...


@runtime_checkable
class SpeechAdapter(Adapter, Protocol):
    async def prepare(self, model: str) -> None: ...

    async def transcribe(
        self,
        model: str,
        wav: bytes,
        prompt: str | None,
        terms: Sequence[str] = (),
        *,
        timed: bool = False,
    ) -> Transcription:
        """`terms` are names the audio is likely to hold; a provider may ignore them. `timed`
        asks a provider that only times words on request to time them."""
        ...
