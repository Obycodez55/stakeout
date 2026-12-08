from collections.abc import Sequence
from typing import Any

import groq

from stakeout_shared.models.base import (
    Completion,
    Message,
    ProviderError,
    SpeechSegment,
    Transcription,
    Usage,
    wav_seconds,
)

CONFIG_ERRORS = (
    groq.AuthenticationError,
    groq.PermissionDeniedError,
    groq.BadRequestError,
    groq.NotFoundError,
    groq.UnprocessableEntityError,
)


class GroqAdapter:
    def __init__(self, api_key: str | None) -> None:
        self._client = groq.AsyncGroq(api_key=api_key, max_retries=0) if api_key else None

    def _require_client(self) -> groq.AsyncGroq:
        if self._client is None:
            raise ProviderError("no Groq credentials: set GROQ_API_KEY", config_error=True)
        return self._client

    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        client = self._require_client()
        chat: list[Any] = [{"role": "system", "content": system}] if system else []
        chat += [{"role": message["role"], "content": message["content"]} for message in messages]
        params: dict[str, Any] = {}
        if schema is not None:
            params["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "answer", "schema": schema},
            }
        try:
            response = await client.chat.completions.create(
                model=model, messages=chat, max_completion_tokens=max_tokens, **params
            )
        except CONFIG_ERRORS as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}", config_error=True) from exc
        except groq.GroqError as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}") from exc

        usage = Usage()
        if response.usage is not None:
            details = response.usage.prompt_tokens_details
            usage = Usage(
                input_tokens=response.usage.prompt_tokens,
                output_tokens=response.usage.completion_tokens,
                cached_input_tokens=details.cached_tokens if details else 0,
            )
        choice = response.choices[0]
        if choice.finish_reason != "stop":
            raise ProviderError(f"finish_reason {choice.finish_reason}", usage=usage)
        return Completion(choice.message.content or "", usage)

    async def prepare(self, model: str) -> None:
        pass

    async def transcribe(self, model: str, wav: bytes, prompt: str | None) -> Transcription:
        client = self._require_client()
        try:
            response = await client.audio.transcriptions.create(
                model=model,
                file=("segment.wav", wav),
                prompt=prompt or groq.omit,
                response_format="verbose_json",
                timestamp_granularities=["segment"],
                temperature=0.0,
            )
        except CONFIG_ERRORS as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}", config_error=True) from exc
        except groq.GroqError as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}") from exc
        data = response.model_dump()
        segments = [
            SpeechSegment(
                text=segment["text"],
                no_speech_prob=segment["no_speech_prob"],
                avg_logprob=segment["avg_logprob"],
                compression_ratio=segment["compression_ratio"],
            )
            for segment in data.get("segments") or []
        ]
        language = data.get("language")
        return Transcription(
            segments=segments,
            language=language.lower() if isinstance(language, str) else None,
            audio_seconds=wav_seconds(wav),
        )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
