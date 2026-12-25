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
    Word,
    wav_seconds,
)

CONFIG_ERRORS = (
    groq.AuthenticationError,
    groq.PermissionDeniedError,
    groq.BadRequestError,
    groq.NotFoundError,
    groq.UnprocessableEntityError,
)

LANGUAGE_CODES = {
    "english": "en",
    "chinese": "zh",
    "german": "de",
    "spanish": "es",
    "russian": "ru",
    "korean": "ko",
    "french": "fr",
    "japanese": "ja",
    "portuguese": "pt",
    "turkish": "tr",
    "polish": "pl",
    "catalan": "ca",
    "dutch": "nl",
    "arabic": "ar",
    "swedish": "sv",
    "italian": "it",
    "indonesian": "id",
    "hindi": "hi",
    "finnish": "fi",
    "vietnamese": "vi",
    "hebrew": "he",
    "ukrainian": "uk",
    "greek": "el",
    "malay": "ms",
    "czech": "cs",
    "romanian": "ro",
    "danish": "da",
    "hungarian": "hu",
    "tamil": "ta",
    "norwegian": "no",
    "thai": "th",
    "urdu": "ur",
    "croatian": "hr",
    "bulgarian": "bg",
    "lithuanian": "lt",
    "latin": "la",
    "maori": "mi",
    "malayalam": "ml",
    "welsh": "cy",
    "slovak": "sk",
    "telugu": "te",
    "persian": "fa",
    "latvian": "lv",
    "bengali": "bn",
    "serbian": "sr",
    "azerbaijani": "az",
    "slovenian": "sl",
    "kannada": "kn",
    "estonian": "et",
    "macedonian": "mk",
    "breton": "br",
    "basque": "eu",
    "icelandic": "is",
    "armenian": "hy",
    "nepali": "ne",
    "mongolian": "mn",
    "bosnian": "bs",
    "kazakh": "kk",
    "albanian": "sq",
    "swahili": "sw",
    "galician": "gl",
    "marathi": "mr",
    "punjabi": "pa",
    "sinhala": "si",
    "khmer": "km",
    "shona": "sn",
    "yoruba": "yo",
    "somali": "so",
    "afrikaans": "af",
    "occitan": "oc",
    "georgian": "ka",
    "belarusian": "be",
    "tajik": "tg",
    "sindhi": "sd",
    "gujarati": "gu",
    "amharic": "am",
    "yiddish": "yi",
    "lao": "lo",
    "uzbek": "uz",
    "faroese": "fo",
    "haitian creole": "ht",
    "pashto": "ps",
    "turkmen": "tk",
    "nynorsk": "nn",
    "maltese": "mt",
    "sanskrit": "sa",
    "luxembourgish": "lb",
    "myanmar": "my",
    "tibetan": "bo",
    "tagalog": "tl",
    "malagasy": "mg",
    "assamese": "as",
    "tatar": "tt",
    "hawaiian": "haw",
    "lingala": "ln",
    "hausa": "ha",
    "bashkir": "ba",
    "javanese": "jw",
    "sundanese": "su",
    "cantonese": "yue",
}


def language_code(language: object) -> str | None:
    if not isinstance(language, str):
        return None
    name = language.strip().lower()
    return LANGUAGE_CODES.get(name, name)


def _words_by_segment(
    segments: list[dict[str, Any]], words: list[dict[str, Any]]
) -> list[list[Word]]:
    # Groq lists words apart from the segments that carry the scores.
    grouped: list[list[Word]] = [[] for _ in segments]
    for word in words if segments else []:
        index = sum(segment["start"] <= word["start"] for segment in segments[1:])
        grouped[index].append(Word(word["word"].strip(), word["start"], word["end"]))
    return grouped


class GroqAdapter:
    uses_prompt = True
    times_on_request = True
    context_seconds = 0.75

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

    async def transcribe(
        self,
        model: str,
        wav: bytes,
        prompt: str | None,
        terms: Sequence[str] = (),
        *,
        timed: bool = False,
    ) -> Transcription:
        client = self._require_client()
        try:
            response = await client.audio.transcriptions.create(
                model=model,
                file=("segment.wav", wav),
                prompt=prompt or groq.omit,
                response_format="verbose_json",
                timestamp_granularities=["segment", "word"] if timed else ["segment"],
                temperature=0.0,
            )
        except CONFIG_ERRORS as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}", config_error=True) from exc
        except groq.GroqError as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}") from exc
        data = response.model_dump()
        heard = data.get("segments") or []
        words = _words_by_segment(heard, data.get("words") or []) if timed else None
        if words is not None and not any(words) and any(s["text"].strip() for s in heard):
            raise ProviderError("Groq sent no word times")
        segments = [
            SpeechSegment(
                text=segment["text"],
                no_speech_prob=segment["no_speech_prob"],
                avg_logprob=segment["avg_logprob"],
                compression_ratio=segment["compression_ratio"],
                words=words[index] if words is not None else None,
            )
            for index, segment in enumerate(heard)
        ]
        return Transcription(
            segments=segments,
            language=language_code(data.get("language")),
            audio_seconds=wav_seconds(wav),
        )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
