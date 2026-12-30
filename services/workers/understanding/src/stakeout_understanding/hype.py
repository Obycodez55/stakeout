import asyncio
import math
import statistics
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import AudioEnergy, CaptureEnded, ChatWindow, TranscriptChunk
from stakeout_contracts import HypePoint as HypePointMessage
from stakeout_shared.bus import (
    PERCEPTION_CHAT,
    PERCEPTION_ENERGY,
    UNDERSTANDING_HYPE,
    consume,
    publish,
)
from stakeout_shared.db import AudioEnergy as EnergyRow
from stakeout_shared.db import CaptureSession, FuserRun, HypePoint, Moment
from stakeout_shared.db import ChatWindow as ChatRow
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.settings import BusSettings, HypeSettings, Settings
from stakeout_understanding.common import (
    MAX_IN_FLIGHT,
    STAGE,
    consume_chunks_and_endings,
    ended_last_seq,
    get_chunk,
    stream_pk,
)

GROUP = f"{STAGE}-hype"
MAD_SCALE = 1.4826
MAX_EXPONENT = 700.0
REPUBLISH_S = 180
MIN_PACE_S = 1.0
MINUTE_S = 60

log = structlog.get_logger("stakeout.understanding.hype")


@dataclass(frozen=True)
class WindowSignals:
    chat_rate: float | None = None
    chat_counts: Mapping[str, int] | None = None
    audio_energy: float | None = None
    moment_density: float | None = None
    speech_pace: float | None = None
    people_60s: int | None = None
    people_20m: int | None = None


@dataclass(frozen=True)
class Point:
    score: int
    components: dict[str, dict[str, float]]


@dataclass
class Loaded:
    signals: dict[int, WindowSignals] = field(default_factory=dict)
    late: dict[int, set[str]] = field(default_factory=dict)


def robust_z(
    x: float, baseline: Sequence[float], *, epsilon: float, low: float, high: float
) -> float:
    median = statistics.median(baseline)
    mad = statistics.median(abs(v - median) for v in baseline)
    return min(max((x - median) / (MAD_SCALE * mad + epsilon), low), high)


def sigmoid_score(s: float, center: float, scale: float) -> int:
    exponent = min(max(-(s - center) / scale, -MAX_EXPONENT), MAX_EXPONENT)
    return round(100 / (1 + math.exp(exponent)))


def score_from_z(
    z: Mapping[str, float], weights: Mapping[str, float], center: float, scale: float
) -> Point | None:
    active = {name: weight for name, weight in weights.items() if name in z}
    total = sum(active.values())
    if total <= 0:
        return None
    rescaled = {name: weight / total for name, weight in active.items()}
    s = sum(rescaled[name] * z[name] for name in rescaled)
    return Point(
        sigmoid_score(s, center, scale),
        {name: {"z": z[name], "weight": rescaled[name]} for name in rescaled},
    )


def _top_token(counts: Mapping[str, int]) -> str:
    return min(counts, key=lambda token: (-counts[token], token))


def window_z(
    current: WindowSignals,
    baseline: Sequence[WindowSignals],
    hype: HypeSettings,
    *,
    recent: Sequence[WindowSignals] = (),
    minutes: Sequence[WindowSignals] = (),
) -> dict[str, tuple[float, float]]:
    """Recent holds the windows just before the current one, minutes one window every 60 s."""
    min_samples = max(1, hype.warmup_windows // 2)
    out: dict[str, tuple[float, float]] = {}

    def z_of(x: float, history: Sequence[float], epsilon: float = hype.epsilon) -> float:
        return robust_z(x, history, epsilon=epsilon, low=hype.clip_low, high=hype.clip_high)

    for name in ("audio_energy", "moment_density", "speech_pace"):
        x: float | None = getattr(current, name)
        if x is None:
            continue
        history = [v for b in baseline if (v := getattr(b, name)) is not None]
        if len(history) >= min_samples:
            epsilon = hype.count_epsilon if name == "moment_density" else hype.epsilon
            out[name] = (x, z_of(x, history, epsilon))

    if current.people_20m is not None and current.people_20m < hype.min_people_20m:
        return out

    rates = [b.chat_rate for b in baseline if b.chat_rate is not None]
    if current.chat_rate is not None and len(rates) >= min_samples:
        people = current.chat_rate * hype.window_seconds
        slow = statistics.median(rates) * hype.window_seconds < hype.slow_chat_median_people
        readings = [m.people_60s for m in minutes if m.people_60s is not None]
        if slow and current.people_60s is not None and len(readings) >= min_samples:
            rate = current.people_60s / MINUTE_S
            z = z_of(current.people_60s, readings, hype.count_epsilon)
        else:
            rate = current.chat_rate
            z = z_of(rate, rates)
            short = [b.chat_rate for b in recent if b.chat_rate is not None]
            enough = len(short) >= max(1, hype.short_baseline_windows // 2)
            if enough and people >= hype.short_baseline_min_people:
                z = max(z, z_of(rate, short))
        if (
            slow
            and current.people_60s is not None
            and current.people_60s < hype.slow_chat_min_people
        ):
            z = min(z, 0.0)
        out["chat_rate"] = (rate, z)

    if current.chat_counts is not None:
        windows = [b.chat_counts for b in baseline if b.chat_counts is not None]
        if len(windows) >= min_samples:
            if not current.chat_counts:
                out["chat_burst"] = (0.0, 0.0)
            else:
                token = _top_token(current.chat_counts)
                count = current.chat_counts[token]
                out["chat_burst"] = (
                    float(count),
                    z_of(count, [w.get(token, 0) for w in windows], hype.count_epsilon),
                )
    return out


def score_window(
    current: WindowSignals,
    baseline: Sequence[WindowSignals],
    hype: HypeSettings,
    *,
    recent: Sequence[WindowSignals] = (),
    minutes: Sequence[WindowSignals] = (),
) -> Point | None:
    measured = window_z(current, baseline, hype, recent=recent, minutes=minutes)
    point = score_from_z(
        {name: z for name, (_, z) in measured.items()},
        hype.weights.model_dump(),
        hype.sigmoid_center,
        hype.sigmoid_scale,
    )
    if point is None:
        return None
    return Point(
        point.score,
        {name: {"raw": measured[name][0], **parts} for name, parts in point.components.items()},
    )


def ripe_through(clock: float, hype: HypeSettings) -> int:
    width = hype.window_seconds
    return math.floor((clock - hype.hold_seconds - width) / width) * width


def warmed_up(first: int, last_ripe: int, hype: HypeSettings) -> bool:
    return last_ripe >= first + (hype.warmup_windows - 1) * hype.window_seconds


def baseline_starts(w: int, first: int, hype: HypeSettings) -> range:
    width = hype.window_seconds
    warm_end = first + hype.warmup_windows * width
    if w < warm_end:
        return range(first, warm_end, width)
    return range(max(first, w - hype.baseline_windows * width), w, width)


def score_windows(
    signals: Mapping[int, WindowSignals], first: int, targets: Iterable[int], hype: HypeSettings
) -> dict[int, Point]:
    out: dict[int, Point] = {}
    for w in targets:
        current = signals.get(w)
        if current is None:
            continue
        width = hype.window_seconds
        baseline = [signals[s] for s in baseline_starts(w, first, hype) if s in signals]
        recent_starts = range(w - hype.short_baseline_windows * width, w, width)
        minute_starts = range(w - MINUTE_S, w - hype.baseline_windows * width - 1, -MINUTE_S)
        point = score_window(
            current,
            baseline,
            hype,
            recent=[signals[s] for s in recent_starts if s in signals],
            minutes=[signals[s] for s in minute_starts if s in signals],
        )
        if point is not None:
            out[w] = point
    return out


class HypeMeter:
    def __init__(
        self, engine: AsyncEngine, hype: HypeSettings, redis: Redis, bus: BusSettings
    ) -> None:
        self.engine = engine
        self.hype = hype
        self.redis = redis
        self.bus = bus
        self._published: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def on_chat(self, window: ChatWindow) -> None:
        await self._advance(window.stream_id, float(window.window_end))

    async def on_energy(self, energy: AudioEnergy) -> None:
        await self._advance(energy.stream_id, energy.stream_time_start + len(energy.rms_db))

    async def on_chunk(self, chunk: TranscriptChunk) -> None:
        if await ended_last_seq(self.engine, chunk.capture_id) == chunk.seq:
            await self._advance(chunk.stream_id, None)
        else:
            await self._advance(chunk.stream_id, chunk.stream_time_end)

    async def on_capture_ended(self, ended: CaptureEnded) -> None:
        if ended.last_seq is not None:
            pk = await stream_pk(self.engine, ended.stream_id)
            if await get_chunk(self.engine, pk, ended.capture_id, ended.last_seq) is None:
                log.info("hype.flush_deferred", capture_id=ended.capture_id, seq=ended.last_seq)
                return
        await self._advance(ended.stream_id, None)

    async def _advance(self, stream_id: str, clock: float | None) -> None:
        pk = await stream_pk(self.engine, stream_id)
        lock = self._locks.setdefault(stream_id, asyncio.Lock())
        async with lock, AsyncSession(self.engine) as db:
            if stream_id not in self._published:
                latest = select(func.max(HypePoint.window_start)).where(HypePoint.stream_id == pk)
                stored = await db.scalar(latest)
                self._published[stream_id] = -1 if stored is None else stored - REPUBLISH_S - 1
            await self._compute(db, pk, clock)
            await self._publish(db, stream_id, pk)

    # A crash or bus error between the insert and the publish leaves the watermark behind, or
    # loses it with the process, so the stored points go out again.
    async def _publish(self, db: AsyncSession, stream_id: str, pk: uuid.UUID) -> None:
        since = self._published[stream_id]
        rows = await db.scalars(
            select(HypePoint)
            .where(HypePoint.stream_id == pk, HypePoint.window_start > since)
            .order_by(HypePoint.window_start)
        )
        for row in rows:
            await publish(
                self.redis,
                UNDERSTANDING_HYPE,
                "HypePoint",
                f"{stream_id}:hype:{row.window_start}",
                HypePointMessage(
                    stream_id=stream_id,
                    window_start=row.window_start,
                    window_end=row.window_end,
                    score=row.score,
                    created_at=row.created_at,
                ),
                self.bus,
            )
            self._published[stream_id] = row.window_start

    async def _compute(self, db: AsyncSession, pk: uuid.UUID, clock: float | None) -> None:
        width = self.hype.window_seconds
        last = await db.scalar(
            select(func.max(HypePoint.window_start)).where(HypePoint.stream_id == pk)
        )
        extent = await self._extent(db, pk)
        if extent is None:
            return
        first, last_data, present = extent
        if clock is None and await self._has_open_session(db, pk):
            clock = float(last_data)
        last_ripe = last_data if clock is None else min(ripe_through(clock, self.hype), last_data)
        if last is None:
            if not warmed_up(first, last_ripe, self.hype):
                return
            start = first
            lo = first
        else:
            start = max(first, last + width)
            lo = max(first, start - self.hype.baseline_windows * width)
        if last_ripe < start:
            return
        loaded = await self._load(db, pk, lo, last_ripe + width, present)
        points = score_windows(
            loaded.signals, first, range(start, last_ripe + width, width), self.hype
        )
        for w in sorted(points):
            for signal in sorted(loaded.late.get(w, ())):
                log.info("hype.signal_late", signal=signal, window_start=w)
        if not points:
            return
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(HypePoint)
                .values(
                    [
                        {
                            "stream_id": pk,
                            "window_start": w,
                            "window_end": w + width,
                            "score": point.score,
                            "components": point.components,
                        }
                        for w, point in points.items()
                    ]
                )
                .on_conflict_do_nothing(
                    index_elements=[HypePoint.stream_id, HypePoint.window_start]
                )
            )
        log.info("hype.points", count=len(points), first=min(points), last=max(points))

    async def _has_open_session(self, db: AsyncSession, pk: uuid.UUID) -> bool:
        open_id = await db.scalar(
            select(CaptureSession.id).where(
                CaptureSession.stream_id == pk, CaptureSession.ended_at.is_(None)
            )
        )
        return open_id is not None

    async def _extent(
        self, db: AsyncSession, pk: uuid.UUID
    ) -> tuple[int, int, frozenset[str]] | None:
        width = self.hype.window_seconds
        queries = {
            "chat": (ChatRow.window_start, ChatRow.stream_id),
            "energy": (EnergyRow.stream_time_start, EnergyRow.stream_id),
            "transcript": (TranscriptRow.stream_time_start, TranscriptRow.stream_id),
        }
        lows: list[float] = []
        highs: list[float] = []
        present: set[str] = set()
        for source, (column, owner) in queries.items():
            row = (
                await db.execute(select(func.min(column), func.max(column)).where(owner == pk))
            ).one()
            if row[0] is not None:
                lows.append(row[0])
                highs.append(row[1])
                present.add(source)
        if not lows:
            return None
        return (
            math.floor(min(lows) / width) * width,
            math.floor(max(highs) / width) * width,
            frozenset(present),
        )

    async def _load(
        self, db: AsyncSession, pk: uuid.UUID, lo: int, hi: int, present: frozenset[str]
    ) -> Loaded:
        width = self.hype.window_seconds

        def bucket(t: float) -> int:
            return math.floor((t + 1e-6) / width) * width

        chat_rows: dict[int, list[ChatRow]] = defaultdict(list)
        for row in await db.scalars(
            select(ChatRow).where(
                ChatRow.stream_id == pk, ChatRow.window_start >= lo, ChatRow.window_start < hi
            )
        ):
            chat_rows[bucket(row.window_start)].append(row)

        energy: dict[int, list[float]] = defaultdict(list)
        for start, values in await db.execute(
            select(EnergyRow.stream_time_start, EnergyRow.rms_db).where(
                EnergyRow.stream_id == pk,
                EnergyRow.stream_time_start >= lo - width,
                EnergyRow.stream_time_start < hi,
            )
        ):
            for i, value in enumerate(values):
                if lo <= (b := bucket(start + i)) < hi:
                    energy[b].append(value)

        covered: dict[int, float] = defaultdict(float)
        last_seq: dict[tuple[int, str], int] = {}
        words: dict[int, float] = defaultdict(float)
        for start, end, text, has_speech, capture_id, seq in await db.execute(
            select(
                TranscriptRow.stream_time_start,
                TranscriptRow.stream_time_end,
                TranscriptRow.text,
                TranscriptRow.has_speech,
                TranscriptRow.capture_id,
                TranscriptRow.seq,
            ).where(
                TranscriptRow.stream_id == pk,
                TranscriptRow.stream_time_end > lo,
                TranscriptRow.stream_time_start < hi,
            )
        ):
            n = len(text.split()) if has_speech else 0
            for w in range(max(lo, bucket(start)), min(hi, bucket(end - 1e-6) + width), width):
                overlap = min(end, w + width) - max(start, w)
                if overlap > 0:
                    covered[w] += overlap
                    key = (w, capture_id)
                    last_seq[key] = max(last_seq.get(key, seq), seq)
                    words[w] += n * overlap / max(end - start, 1e-9)

        fuser_reached = {
            capture_id: reached
            for capture_id, reached in await db.execute(
                select(FuserRun.capture_id, func.max(FuserRun.window_last_seq))
                .where(FuserRun.stream_id == pk)
                .group_by(FuserRun.capture_id)
            )
        }
        moments = list(
            await db.execute(
                select(Moment.stream_time_start, Moment.stream_time_end).where(
                    Moment.stream_id == pk,
                    Moment.stream_time_end >= lo,
                    Moment.stream_time_start < hi,
                )
            )
        )

        loaded = Loaded()
        for w in range(lo, hi, width):
            late: set[str] = set()
            chat_rate: float | None = None
            chat_counts: dict[str, int] | None = None
            people_60s: int | None = None
            people_20m: int | None = None
            rows = chat_rows.get(w)
            if rows is None:
                if "chat" in present:
                    late |= {"chat_rate", "chat_burst"}
            elif all(r.chat_available for r in rows):
                chat_rate = sum(r.unique_authors for r in rows) / width
                last = max(rows, key=lambda r: r.window_start)
                people_60s, people_20m = last.people_60s, last.people_20m
                chat_counts = defaultdict(int)
                for r in rows:
                    for item in r.top_tokens:
                        chat_counts[f"t:{item['token']}"] += item["count"]
                    for item in r.top_emotes:
                        chat_counts[f"e:{item['emote']}"] += item["count"]
                chat_counts = dict(chat_counts)

            audio = energy.get(w)
            if audio is None and "energy" in present:
                late.add("audio_energy")

            pace: float | None = None
            density: float | None = None
            if w in covered:
                # a sliver at the end of a capture turns a few words into hundreds a second
                if covered[w] >= MIN_PACE_S:
                    pace = words[w] / covered[w]
                if all(
                    fuser_reached.get(capture_id, -1) >= seq
                    for (window, capture_id), seq in last_seq.items()
                    if window == w
                ):
                    density = float(
                        sum(1 for s, e in moments if s < w + width and (e > w or s >= w))
                    )
                else:
                    late.add("moment_density")
            elif "transcript" in present:
                late |= {"speech_pace", "moment_density"}

            loaded.signals[w] = WindowSignals(
                chat_rate=chat_rate,
                chat_counts=chat_counts,
                audio_energy=statistics.fmean(audio) if audio else None,
                moment_density=density,
                speech_pace=pace,
                people_60s=people_60s,
                people_20m=people_20m,
            )
            if late:
                loaded.late[w] = late
        return loaded


async def consume_hype(
    redis: Redis, meter: HypeMeter, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await asyncio.gather(
        consume_chunks_and_endings(
            redis,
            settings,
            stop,
            consumer,
            group=GROUP,
            on_chunk=meter.on_chunk,
            on_ended=meter.on_capture_ended,
        ),
        consume(
            redis,
            stage=STAGE,
            stream=PERCEPTION_CHAT,
            group=GROUP,
            consumer=consumer,
            model=ChatWindow,
            handler=meter.on_chat,
            bus=settings.bus,
            stop=stop,
            key=lambda window: window.stream_id,
            max_in_flight=MAX_IN_FLIGHT,
        ),
        consume(
            redis,
            stage=STAGE,
            stream=PERCEPTION_ENERGY,
            group=GROUP,
            consumer=consumer,
            model=AudioEnergy,
            handler=meter.on_energy,
            bus=settings.bus,
            stop=stop,
            key=lambda energy: energy.stream_id,
            max_in_flight=MAX_IN_FLIGHT,
        ),
    )
