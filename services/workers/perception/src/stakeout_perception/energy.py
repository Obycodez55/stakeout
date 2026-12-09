import asyncio
import uuid
from datetime import UTC, datetime

import numpy as np
import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import AudioEnergy as AudioEnergyMessage
from stakeout_contracts import MediaSegment
from stakeout_perception.common import (
    CODEC,
    SAMPLE_RATE,
    STAGE,
    StreamNotRegisteredError,
    parse_s3_uri,
    pcm_samples,
)
from stakeout_shared.bus import (
    CAPTURE_SEGMENT,
    PERCEPTION_ENERGY,
    consume,
    log_unknown_value,
    publish,
)
from stakeout_shared.db import AudioEnergy, Stream
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client

GROUP = "perception-energy"
AUDIO_ENERGY = "AudioEnergy"
FLOOR_DB = -90.0
MAX_IN_FLIGHT = 4

log = structlog.get_logger("stakeout.perception.energy")


def energy_message_id(stream_id: str, capture_id: str, seq: int) -> str:
    return f"{stream_id}:{capture_id}:{seq}:energy"


def _db(amplitude: float) -> float:
    return max(FLOOR_DB, 20 * float(np.log10(max(amplitude, 1e-12))))


def measure(samples: np.ndarray, sample_rate: int) -> tuple[list[float], float]:
    if samples.size == 0:
        return [], FLOOR_DB
    rms = [
        _db(float(np.sqrt(np.mean(np.square(samples[start : start + sample_rate])))))
        for start in range(0, samples.size, sample_rate)
    ]
    return rms, _db(float(np.max(np.abs(samples))))


def energy_message(row: AudioEnergy, segment: MediaSegment) -> AudioEnergyMessage:
    return AudioEnergyMessage(
        stream_id=segment.stream_id,
        capture_id=row.capture_id,
        seq=row.seq,
        stream_time_start=row.stream_time_start,
        rms_db=row.rms_db,
        peak_db=row.peak_db,
        created_at=row.created_at,
    )


class EnergyMeter:
    def __init__(self, settings: Settings, engine: AsyncEngine, redis: Redis, s3: S3Client) -> None:
        self.settings = settings
        self.engine = engine
        self.redis = redis
        self.s3 = s3

    async def handle(self, segment: MediaSegment) -> None:
        with structlog.contextvars.bound_contextvars(
            capture_id=segment.capture_id, seq=segment.seq
        ):
            stream_pk = await self._stream_pk(segment.stream_id)
            row = await self._stored(stream_pk, segment)
            if row is None:
                if (segment.audio.codec, segment.audio.sample_rate) != (CODEC, SAMPLE_RATE):
                    log_unknown_value("audio", f"{segment.audio.codec}@{segment.audio.sample_rate}")
                    return
                row = await self._measure(stream_pk, segment)
            await publish(
                self.redis,
                PERCEPTION_ENERGY,
                AUDIO_ENERGY,
                energy_message_id(segment.stream_id, segment.capture_id, segment.seq),
                energy_message(row, segment),
                self.settings.bus,
            )

    async def _measure(self, stream_pk: uuid.UUID, segment: MediaSegment) -> AudioEnergy:
        bucket, key = parse_s3_uri(segment.audio.uri)
        response = await self.s3.get_object(Bucket=bucket, Key=key)
        async with response["Body"] as body:
            wav = await body.read()
        rms_db, peak_db = await asyncio.to_thread(lambda: measure(pcm_samples(wav), SAMPLE_RATE))
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(AudioEnergy)
                .values(
                    stream_id=stream_pk,
                    capture_id=segment.capture_id,
                    seq=segment.seq,
                    stream_time_start=segment.stream_time,
                    rms_db=rms_db,
                    peak_db=peak_db,
                )
                .on_conflict_do_nothing(
                    index_elements=[AudioEnergy.stream_id, AudioEnergy.capture_id, AudioEnergy.seq]
                )
            )
        row = await self._stored(stream_pk, segment)
        assert row is not None
        lag = (datetime.now(UTC) - segment.wall_time).total_seconds()
        log.info("energy.measured", peak_db=round(peak_db, 1), lag_seconds=round(lag, 2))
        return row

    async def _stream_pk(self, stream_id: str) -> uuid.UUID:
        async with self.engine.connect() as conn:
            pk = await conn.scalar(select(Stream.id).where(Stream.stream_id == stream_id))
        if pk is None:
            raise StreamNotRegisteredError(f"stream {stream_id!r} has no streams row")
        return pk

    async def _stored(self, stream_pk: uuid.UUID, segment: MediaSegment) -> AudioEnergy | None:
        async with AsyncSession(self.engine) as db:
            return await db.scalar(
                select(AudioEnergy).where(
                    AudioEnergy.stream_id == stream_pk,
                    AudioEnergy.capture_id == segment.capture_id,
                    AudioEnergy.seq == segment.seq,
                )
            )


async def consume_energy(
    redis: Redis, meter: EnergyMeter, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await consume(
        redis,
        stage=STAGE,
        stream=CAPTURE_SEGMENT,
        group=GROUP,
        consumer=consumer,
        model=MediaSegment,
        handler=meter.handle,
        bus=settings.bus,
        stop=stop,
        max_in_flight=MAX_IN_FLIGHT,
    )
