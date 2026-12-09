import asyncio
import contextlib
import io
import os
import shutil
import signal
import sys
import tempfile
import wave
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

from stakeout_capture.build import JPEG_QSCALE, MAX_FRAME_SIDE

SAMPLE_RATE = 16_000
CHUNK_SECONDS = 5.0
CHUNK_BYTES = int(SAMPLE_RATE * CHUNK_SECONDS) * 2
FRAME_INTERVAL_MS = 20_000
FRAME_WAIT_SECONDS = 2.0
STOP_TIMEOUT_SECONDS = 2.0
RELAY_READ_BYTES = 1 << 16

_SECONDS = FRAME_INTERVAL_MS // 1000
FRAME_SELECT = (
    f"select='isnan(prev_selected_t)+gt(floor(t/{_SECONDS}),floor(prev_selected_t/{_SECONDS}))'"
)

YOUTUBE_QUALITY = "720p60,720p,480p60,480p,best"
STREAMLINK_MAX_QUALITY = ">=1080p"


class ToolMissingError(RuntimeError):
    pass


def find_tool(name: str) -> str:
    beside_python = Path(sys.executable).parent / name
    if beside_python.is_file():
        return str(beside_python)
    found = shutil.which(name)
    if found is None:
        raise ToolMissingError(f"{name} not found on PATH")
    return found


def source_command(platform: str, media_url: str) -> list[str]:
    streamlink = [find_tool("streamlink"), "--stdout", "--loglevel", "warning"]
    if platform == "youtube":
        return [*streamlink, media_url, YOUTUBE_QUALITY]
    if platform in ("twitch", "hls"):
        url = media_url if platform == "twitch" else f"hls://{media_url}"
        return [*streamlink, "--stream-sorting-excludes", STREAMLINK_MAX_QUALITY, url, "best"]
    raise ValueError(f"no capture pipeline for platform {platform!r}")


def ffmpeg_command(frames_dir: Path) -> list[str]:
    side = MAX_FRAME_SIDE
    scale = f"scale=w='if(gt(iw,ih),min({side},iw),-2)':h='if(gt(iw,ih),-2,min({side},ih))'"
    return [
        find_tool("ffmpeg"),
        "-hide_banner",
        "-loglevel",
        "error",
        "-skip_frame:v",
        "nokey",
        "-i",
        "pipe:0",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "s16le",
        "pipe:1",
        "-map",
        "0:v:0",
        "-vf",
        f"{FRAME_SELECT},{scale},format=yuvj420p,settb=1/1000",
        "-fps_mode",
        "vfr",
        "-enc_time_base:v",
        "1/1000",
        "-threads:v",
        "1",
        "-q:v",
        JPEG_QSCALE,
        "-f",
        "image2",
        "-atomic_writing",
        "1",
        "-frame_pts",
        "1",
        str(frames_dir / "%d.jpg"),
    ]


def frame_boundary(start_ms: int, end_ms: int) -> int | None:
    boundary = -(-start_ms // FRAME_INTERVAL_MS) * FRAME_INTERVAL_MS
    return boundary if boundary < end_ms else None


def stream_time_offset(first_sample_at: datetime, broadcast_started_at: datetime | None) -> float:
    if broadcast_started_at is None:
        return 0.0
    return max(0.0, (first_sample_at - broadcast_started_at).total_seconds())


def wav_bytes(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buffer.getvalue()


class Pipeline:
    def __init__(self, source: list[str]) -> None:
        self.source_args = source
        self.frames = tempfile.TemporaryDirectory(prefix="stakeout-frames-")
        self.frames_dir = Path(self.frames.name)
        self.first_sample_at: datetime | None = None
        self.source_bytes = 0
        self.errors: deque[str] = deque(maxlen=20)
        self._processes: list[asyncio.subprocess.Process] = []
        self._drains: list[asyncio.Task[None]] = []
        self._relay: asyncio.Task[None] | None = None
        self._stopping: asyncio.Future[None] | None = None

    async def start(self) -> None:
        try:
            source = await asyncio.create_subprocess_exec(
                *self.source_args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            self._processes.append(source)
            ffmpeg = await asyncio.create_subprocess_exec(
                *ffmpeg_command(self.frames_dir),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            self._processes.append(ffmpeg)
        except BaseException:
            await self.stop()
            raise
        for process, name in ((source, Path(self.source_args[0]).name), (ffmpeg, "ffmpeg")):
            assert process.stderr is not None
            self._drains.append(asyncio.create_task(self._drain(process.stderr, name)))
        assert source.stdout is not None and ffmpeg.stdin is not None
        self._relay = asyncio.create_task(self._relay_source(source.stdout, ffmpeg.stdin))

    async def _relay_source(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while data := await reader.read(RELAY_READ_BYTES):
                self.source_bytes += len(data)
                writer.write(data)
                await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()

    async def _drain(self, stream: asyncio.StreamReader, name: str) -> None:
        async for line in stream:
            text = line.decode(errors="replace").strip()
            if text:
                self.errors.append(f"{name}: {text}")

    async def read_chunk(self, stall_seconds: float) -> bytes:
        if len(self._processes) < 2:
            return b""
        stdout = self._processes[1].stdout
        assert stdout is not None
        buffer = bytearray()
        while len(buffer) < CHUNK_BYTES:
            data = await asyncio.wait_for(stdout.read(CHUNK_BYTES - len(buffer)), stall_seconds)
            if not data:
                break
            if self.first_sample_at is None:
                self.first_sample_at = datetime.now(UTC)
            buffer += data
        return bytes(buffer[: len(buffer) - len(buffer) % 2])

    def _frame_times(self) -> list[int]:
        return sorted(int(path.stem) for path in self.frames_dir.glob("*.jpg"))

    async def take_frames(self, start_ms: int, end_ms: int) -> list[tuple[int, bytes]]:
        boundary = frame_boundary(start_ms, end_ms)
        if boundary is not None:
            deadline = asyncio.get_running_loop().time() + FRAME_WAIT_SECONDS
            while not any(t >= boundary for t in self._frame_times()):
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.1)
        frames = []
        for t in self._frame_times():
            if t >= end_ms:
                break
            path = self.frames_dir / f"{t}.jpg"
            if t >= start_ms:
                frames.append((t, path.read_bytes()))
            path.unlink()
        return frames

    def exit_codes(self) -> list[int | None]:
        return [process.returncode for process in self._processes]

    async def stop(self) -> None:
        if self._stopping is None:
            self._stopping = asyncio.ensure_future(self._stop())
        await asyncio.shield(self._stopping)

    async def _stop(self) -> None:
        if self._relay is not None:
            self._relay.cancel()
        for process in self._processes:
            if process.returncode is None:
                _signal_group(process.pid, signal.SIGTERM)
        for process in self._processes:
            try:
                await asyncio.wait_for(process.wait(), STOP_TIMEOUT_SECONDS)
            except TimeoutError:
                _signal_group(process.pid, signal.SIGKILL)
                await process.wait()
        await asyncio.gather(
            *self._drains, *([self._relay] if self._relay else []), return_exceptions=True
        )
        self.frames.cleanup()


def _signal_group(pid: int, sig: signal.Signals) -> None:
    # macOS answers EPERM, not ESRCH, for a group whose processes have exited but aren't reaped.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)
