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
from typing import NamedTuple

import structlog

from stakeout_capture.build import (
    FRAME_TIME,
    JPEG_QSCALE,
    MAX_FRAME_SIDE,
    MIN_FRAME_GAP,
    SCENE_THRESHOLD,
    SCENE_TIME,
)
from stakeout_capture.frames import SCENE_CHANGE, pick_window

SAMPLE_RATE = 16_000
CHUNK_SECONDS = 5.0
CHUNK_BYTES = int(SAMPLE_RATE * CHUNK_SECONDS) * 2
FRAME_INTERVAL_MS = 20_000
FRAME_WAIT_SECONDS = 2.0
STOP_TIMEOUT_SECONDS = 2.0
SCENE_WIDTH = 320
KEYFRAMES_DIR = "keyframes"
SCENES_FILE = "scenes.txt"
SCENE_WAIT_SECONDS = 5.0
TIME_MATCH_MS = 2
RELAY_READ_BYTES = 1 << 16
# Live capture restarts after 60 s without output, so one run cannot fall further behind than
# that plus the 30 s or so a live playlist holds.
MAX_GAP_SECONDS = 90
MAX_REWIND_SECONDS = 2.5
# Twitch's keyframe spacing; only keyframes are decoded, so this is the video's usual step.
KEYFRAME_SECONDS = 2

_SECONDS = FRAME_INTERVAL_MS // 1000
FRAME_SELECT = (
    f"select='isnan(prev_selected_t)+gt(floor(t/{_SECONDS}),floor(prev_selected_t/{_SECONDS}))'"
)

SEGMENT_THREADS = "4"
YOUTUBE_QUALITY = "720p60,720p,480p60,480p,best"
STREAMLINK_MAX_QUALITY = ">=1080p"


log = structlog.get_logger("stakeout.capture.pipeline")


class CapturedFrame(NamedTuple):
    time_ms: int
    reason: str
    jpeg: bytes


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
    # Low-latency streams send one-second segments, which take longer than that to fetch one by one.
    streamlink += ["--stream-segment-threads", SEGMENT_THREADS]
    if platform == "youtube":
        return [*streamlink, media_url, YOUTUBE_QUALITY]
    if platform in ("twitch", "hls"):
        url = media_url if platform == "twitch" else f"hls://{media_url}"
        return [*streamlink, "--stream-sorting-excludes", STREAMLINK_MAX_QUALITY, url, "best"]
    raise ValueError(f"no capture pipeline for platform {platform!r}")


def _without_jumps(expected_step: str) -> str:
    """A setpts expression that keeps skipped media as a gap but closes up a clock jump."""
    step = f"st(1,PTS-PREV_INPTS-{expected_step}/TB)"
    jumped = f"gt({step},{MAX_GAP_SECONDS}/TB)+lt(ld(1),-{MAX_REWIND_SECONDS}/TB)"
    return f"PTS+st(0,ld(0)-if({jumped},ld(1)))"


def ffmpeg_command(frames_dir: Path, platform: str) -> list[str]:
    side = MAX_FRAME_SIDE
    scale = f"scale=w='if(gt(iw,ih),min({side},iw),-2)':h='if(gt(iw,ih),-2,min({side},ih))'"
    encode = f"{scale},format=yuvj420p,settb=1/1000"
    scenes = frames_dir / SCENES_FILE
    detect = (
        f"scale={SCENE_WIDTH}:-2,scdet=threshold={SCENE_THRESHOLD * 100:g},"
        f"metadata=mode=print:file={scenes}:direct=1"
    )
    # Twitch only: the video half relies on its keyframe spacing.
    clock, video_times, audio_times = [], "", []
    if platform == "twitch":
        # ffmpeg's own timestamp correction differs between containers and can shift audio
        # and video by different amounts.
        clock = ["-copyts", "-start_at_zero"]
        video_times = f"setpts='{_without_jumps(str(KEYFRAME_SECONDS))}',"
        audio_times = ["-af", f"asetpts='{_without_jumps('NB_SAMPLES/SR')}',aresample=async=1"]
    graph = (
        f"[0:v:0]{video_times}split=3[scheduled][detect][keyframes];"
        f"[scheduled]{FRAME_SELECT},{encode}[s];"
        f"[detect]{detect}[d];"
        f"[keyframes]{encode}[k]"
    )

    def images(label: str, directory: Path) -> list[str]:
        return [
            "-map",
            label,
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
            str(directory / "%d.jpg"),
        ]

    return [
        find_tool("ffmpeg"),
        "-hide_banner",
        "-loglevel",
        "error",
        "-skip_frame:v",
        "nokey",
        *clock,
        "-i",
        "pipe:0",
        "-filter_complex",
        graph,
        "-map",
        "0:a:0",
        *audio_times,
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "s16le",
        "pipe:1",
        *images("[s]", frames_dir),
        "-map",
        "[d]",
        "-f",
        "null",
        "-",
        *images("[k]", frames_dir / KEYFRAMES_DIR),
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
    def __init__(self, source: list[str], platform: str) -> None:
        self.source_args = source
        self.platform = platform
        self.frames = tempfile.TemporaryDirectory(prefix="stakeout-frames-")
        self.frames_dir = Path(self.frames.name)
        (self.frames_dir / KEYFRAMES_DIR).mkdir()
        self._scene_ms: list[int] = []
        self._scenes_covered_ms = -1
        self._audio = bytearray()
        self._audio_changed = asyncio.Event()
        self._audio_done = False
        self._scenes_read = 0
        self._last_scene_ms: int | None = None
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
                *ffmpeg_command(self.frames_dir, self.platform),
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
        assert source.stdout is not None and ffmpeg.stdin is not None and ffmpeg.stdout is not None
        self._drains.append(asyncio.create_task(self._collect_audio(ffmpeg.stdout)))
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

    async def _collect_audio(self, stdout: asyncio.StreamReader) -> None:
        try:
            while data := await stdout.read(RELAY_READ_BYTES):
                if self.first_sample_at is None:
                    self.first_sample_at = datetime.now(UTC)
                self._audio += data
                self._audio_changed.set()
        finally:
            self._audio_done = True
            self._audio_changed.set()

    async def read_chunk(self, stall_seconds: float) -> bytes:
        if len(self._processes) < 2:
            return b""
        while len(self._audio) < CHUNK_BYTES and not self._audio_done:
            self._audio_changed.clear()
            await asyncio.wait_for(self._audio_changed.wait(), stall_seconds)
        chunk = bytes(self._audio[:CHUNK_BYTES])
        del self._audio[:CHUNK_BYTES]
        return chunk[: len(chunk) - len(chunk) % 2]

    def _frame_times(self, directory: Path | None = None) -> list[int]:
        return sorted(int(path.stem) for path in (directory or self.frames_dir).glob("*.jpg"))

    def _read_scene_times(self) -> None:
        path = self.frames_dir / SCENES_FILE
        if not path.exists():
            return
        with path.open("rb") as f:
            f.seek(self._scenes_read)
            data = f.read()
        complete = data[: data.rfind(b"\n") + 1]
        self._scenes_read += len(complete)
        text = complete.decode(errors="replace")
        self._scene_ms += [round(float(m) * 1000) for m in SCENE_TIME.findall(text)]
        printed = [round(float(m) * 1000) for m in FRAME_TIME.findall(text)]
        self._scenes_covered_ms = max([self._scenes_covered_ms, *printed])

    async def _wait_for_scene_detection(self, end_ms: int) -> None:
        deadline = asyncio.get_running_loop().time() + SCENE_WAIT_SECONDS
        self._read_scene_times()
        while self._scenes_covered_ms < end_ms and not self._audio_done:
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.05)
            self._read_scene_times()

    async def take_frames(self, start_ms: int, end_ms: int) -> list[CapturedFrame]:
        boundary = frame_boundary(start_ms, end_ms)
        if boundary is not None:
            deadline = asyncio.get_running_loop().time() + FRAME_WAIT_SECONDS
            while not any(t >= boundary for t in self._frame_times()):
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.1)
        await self._wait_for_scene_detection(end_ms)
        keys_dir = self.frames_dir / KEYFRAMES_DIR
        scheduled = self._frame_times()
        keyframes = self._frame_times(keys_dir)
        self._read_scene_times()
        for t in self._scene_ms:
            if t < start_ms:
                log.warning("capture.scene_frame_late", time_ms=t)
        self._scene_ms = [t for t in self._scene_ms if t >= start_ms]
        scenes = [
            match
            for t in self._scene_ms
            if (match := next((k for k in keyframes if abs(k - t) <= TIME_MATCH_MS), None))
            is not None
        ]
        picks = pick_window(
            scheduled,
            scenes,
            start_ms=start_ms,
            end_ms=end_ms,
            min_gap_ms=round(MIN_FRAME_GAP * 1000),
            previous_scene_ms=self._last_scene_ms,
        )
        frames = []
        for pick in picks:
            directory = keys_dir if pick.reason == SCENE_CHANGE else self.frames_dir
            frames.append(
                CapturedFrame(
                    pick.time_ms, pick.reason, (directory / f"{pick.time_ms}.jpg").read_bytes()
                )
            )
            if pick.reason == SCENE_CHANGE:
                self._last_scene_ms = pick.time_ms
        for directory, times in ((self.frames_dir, scheduled), (keys_dir, keyframes)):
            for t in times:
                if t < end_ms:
                    (directory / f"{t}.jpg").unlink()
        self._scene_ms = [t for t in self._scene_ms if t >= end_ms]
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
