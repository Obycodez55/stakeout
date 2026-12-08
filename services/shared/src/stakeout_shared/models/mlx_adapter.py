import asyncio
import io
import wave
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

import mlx_whisper
import numpy as np

from stakeout_shared.models.base import ProviderError, SpeechSegment, Transcription

SAMPLE_RATE = 16_000
REPO_PREFIX = "mlx-community/"


def pcm_samples(wav: bytes) -> np.ndarray[Any, np.dtype[np.float32]]:
    with wave.open(io.BytesIO(wav), "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SAMPLE_RATE, 1, 2):
            raise ProviderError("mlx-whisper needs 16 kHz mono 16-bit WAV", config_error=True)
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


class MlxAdapter:
    def __init__(self) -> None:
        # MLX keeps per-thread GPU streams, so every call runs on the same thread.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx-whisper")

    async def _run(self, model: str, audio: np.ndarray[Any, Any], prompt: str | None) -> Any:
        call = partial(
            mlx_whisper.transcribe,
            audio,
            path_or_hf_repo=REPO_PREFIX + model,
            initial_prompt=prompt,
            temperature=0.0,
            condition_on_previous_text=False,
            verbose=None,
        )
        try:
            return await asyncio.get_running_loop().run_in_executor(self._executor, call)
        except Exception as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}") from exc

    async def prepare(self, model: str) -> None:
        await self._run(model, np.zeros(SAMPLE_RATE, dtype=np.float32), None)

    async def transcribe(self, model: str, wav: bytes, prompt: str | None) -> Transcription:
        audio = pcm_samples(wav)
        result = await self._run(model, audio, prompt)
        return Transcription(
            segments=[
                SpeechSegment(
                    text=segment["text"],
                    no_speech_prob=segment["no_speech_prob"],
                    avg_logprob=segment["avg_logprob"],
                    compression_ratio=segment["compression_ratio"],
                )
                for segment in result["segments"]
            ],
            language=result.get("language"),
            audio_seconds=len(audio) / SAMPLE_RATE,
        )

    async def aclose(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
