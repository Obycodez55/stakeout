import asyncio

from stakeout_shared.segments import CHUNK_SECONDS, SAMPLE_RATE

MAX_BYTES = 64 * 1024
MAX_SAMPLES = int(CHUNK_SECONDS * SAMPLE_RATE)
DECODE_SECONDS = 5.0
# Past this the output is cut off, so a small file holding hours of sound can't fill memory.
OUTPUT_SECONDS = CHUNK_SECONDS + 0.1


class AudioError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _mono_ogg_opus(data: bytes) -> bool:
    return data[:4] == b"OggS" and data[28:36] == b"OpusHead" and data[37:38] == b"\x01"


async def decode(data: bytes, samples: int) -> bytes:
    """The chunk as 16 kHz mono PCM, exactly `samples` long."""
    if len(data) > MAX_BYTES:
        raise AudioError("too_large")
    if not 0 < samples <= MAX_SAMPLES:
        raise AudioError("wrong_length")
    if not _mono_ogg_opus(data):
        raise AudioError("undecodable")
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "quiet", "-protocol_whitelist", "pipe",
        "-f", "ogg", "-c:a", "libopus", "-i", "pipe:0", "-map", "0:a:0",
        "-t", str(OUTPUT_SECONDS), "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        async with asyncio.timeout(DECODE_SECONDS):
            pcm, _ = await process.communicate(data)
    except TimeoutError:
        raise AudioError("undecodable") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0 or not pcm:
        raise AudioError("undecodable")
    if len(pcm) != samples * 2:
        raise AudioError("wrong_length")
    return pcm
