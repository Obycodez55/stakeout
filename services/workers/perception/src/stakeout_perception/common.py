import io
import wave

import numpy as np

STAGE = "perception"
CODEC = "pcm_s16le"
SAMPLE_RATE = 16_000


class StreamNotRegisteredError(Exception):
    pass


def parse_s3_uri(uri: str) -> tuple[str, str]:
    bucket, _, key = uri.removeprefix("s3://").partition("/")
    if not uri.startswith("s3://") or not bucket or not key:
        raise ValueError(f"{uri!r} isn't an s3://bucket/key uri")
    return bucket, key


def pcm_samples(wav_bytes: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(wav_bytes)) as w:
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768
