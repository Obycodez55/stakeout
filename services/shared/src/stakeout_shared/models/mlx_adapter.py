import asyncio
import io
import unicodedata
import wave
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

import mlx_whisper
import numpy as np

from stakeout_shared.models.base import ProviderError, SpeechSegment, Transcription, Word

SAMPLE_RATE = 16_000
REPO_PREFIX = "mlx-community/"


def pcm_samples(wav: bytes) -> np.ndarray[Any, np.dtype[np.float32]]:
    with wave.open(io.BytesIO(wav), "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SAMPLE_RATE, 1, 2):
            raise ProviderError("mlx-whisper needs 16 kHz mono 16-bit WAV", config_error=True)
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


def timed_words(words: list[dict[str, Any]]) -> list[Word]:
    # Whisper splits "2-1" and "52%" at the punctuation; only the missing space shows they are one.
    joined: list[Word] = []
    for w in words:
        text, end = w["word"], float(w["end"])
        if joined and text and unicodedata.category(text[0])[0] in "PS":
            previous = joined.pop()
            joined.append(Word(previous.text + text.rstrip(), previous.start, end))
        else:
            joined.append(Word(text.strip(), float(w["start"]), end))
    return joined


class MlxAdapter:
    uses_prompt = True
    times_on_request = True
    # With a longer lead-in than this, Whisper more often skips speech that follows it.
    context_seconds = 0.75

    def __init__(self) -> None:
        self.queue = asyncio.Lock()
        # MLX keeps per-thread GPU streams, so every call runs on the same thread.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx-whisper")

    async def _run(
        self, model: str, audio: np.ndarray[Any, Any], prompt: str | None, timed: bool = False
    ) -> Any:
        call = partial(
            mlx_whisper.transcribe,
            audio,
            path_or_hf_repo=REPO_PREFIX + model,
            initial_prompt=prompt,
            temperature=0.0,
            condition_on_previous_text=False,
            verbose=None,
            **({"word_timestamps": True} if timed else {}),
        )
        try:
            return await asyncio.get_running_loop().run_in_executor(self._executor, call)
        except Exception as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}") from exc

    async def prepare(self, model: str) -> None:
        # Word timing compiles on its first call, which would make the first backup answer late.
        await self._run(model, np.zeros(SAMPLE_RATE, dtype=np.float32), None, timed=True)

    async def transcribe(
        self,
        model: str,
        wav: bytes,
        prompt: str | None,
        terms: Sequence[str] = (),
        *,
        timed: bool = False,
    ) -> Transcription:
        audio = pcm_samples(wav)
        result = await self._run(model, audio, prompt, timed)
        return Transcription(
            segments=[
                SpeechSegment(
                    text=segment["text"],
                    no_speech_prob=segment["no_speech_prob"],
                    avg_logprob=segment["avg_logprob"],
                    compression_ratio=segment["compression_ratio"],
                    words=timed_words(segment["words"]) if timed else None,
                )
                for segment in result["segments"]
            ],
            language=result.get("language"),
            audio_seconds=len(audio) / SAMPLE_RATE,
        )

    async def aclose(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
