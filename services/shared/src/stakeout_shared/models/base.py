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

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cached_input_tokens + other.cached_input_tokens,
            self.audio_seconds + other.audio_seconds,
        )


@dataclass(frozen=True)
class Completion:
    text: str
    usage: Usage


@dataclass(frozen=True)
class SpeechSegment:
    text: str
    # Whisper's own scores; None from a provider that has no such measure.
    no_speech_prob: float | None = None
    avg_logprob: float | None = None
    compression_ratio: float | None = None


@dataclass(frozen=True)
class Transcription:
    segments: list[SpeechSegment]
    language: str | None
    audio_seconds: float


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


def wav_seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav), "rb") as w:
        return w.getnframes() / w.getframerate()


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

    async def transcribe(self, model: str, wav: bytes, prompt: str | None) -> Transcription: ...
