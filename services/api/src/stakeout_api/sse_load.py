"""Load test for live stream events, against a running API on the same database and Redis."""

import argparse
import asyncio
import json
import math
import resource
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from redis.asyncio import Redis
from sqlalchemy import delete, insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import HypePoint as HypeMessage
from stakeout_contracts import Moment as MomentMessage
from stakeout_shared.auth import mint_token
from stakeout_shared.bus import UNDERSTANDING_HYPE, UNDERSTANDING_MOMENT, publish
from stakeout_shared.db import CaptureSession, FuserRun, Moment, Stream, User, create_engine
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import BusSettings, Settings, get_settings

PER_USER = 10
CONNECT_AT_ONCE = 100
P95_LIMIT_SECONDS = 1.0


class Seed:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.run = uuid.uuid4().hex[:8]
        self.users: list[uuid.UUID] = []
        self.streams: list[tuple[uuid.UUID, str, uuid.UUID]] = []

    async def create(self, users: int, streams: int) -> None:
        async with self.engine.begin() as conn:
            for _ in range(users):
                user = await conn.execute(insert(User).returning(User.id))
                self.users.append(user.scalar_one())
            for number in range(streams):
                stream_id = f"replay:_sse-load:{self.run}-{number}"
                pk = (
                    await conn.execute(
                        insert(Stream)
                        .values(
                            stream_id=stream_id,
                            platform="replay",
                            url="https://example.com",
                            status="live",
                        )
                        .returning(Stream.id)
                    )
                ).scalar_one()
                capture = f"sse-load-{self.run}-{number}"
                await conn.execute(
                    insert(CaptureSession).values(
                        id=capture,
                        stream_id=pk,
                        source="replay",
                        ended_at=datetime.now(UTC),
                        ended_reason="replay_done",
                    )
                )
                fuser_run = (
                    await conn.execute(
                        insert(FuserRun)
                        .values(stream_id=pk, capture_id=capture, window_last_seq=0)
                        .returning(FuserRun.id)
                    )
                ).scalar_one()
                self.streams.append((pk, stream_id, fuser_run))

    async def moment(self, pk: uuid.UUID, fuser_run: uuid.UUID, start: float) -> uuid.UUID:
        async with self.engine.begin() as conn:
            inserted = await conn.execute(
                insert(Moment)
                .values(
                    stream_id=pk,
                    stream_time_start=start,
                    stream_time_end=start + 8,
                    kind="statement",
                    title="A load test moment with a title of ordinary length",
                    detail="One or two sentences on what was said and why it matters. " * 3,
                    evidence=[
                        {
                            "type": "transcript",
                            "capture_id": f"sse-load-{self.run}",
                            "seq": 1,
                            "stream_time": start,
                            "quote": "the words that were said, more or less as heard",
                        }
                    ],
                    confidence=0.8,
                    fuser_run_id=fuser_run,
                )
                .returning(Moment.id)
            )
            moment_id: uuid.UUID = inserted.scalar_one()
        return moment_id

    async def delete(self) -> None:
        pks = [pk for pk, _, _ in self.streams]
        async with self.engine.begin() as conn:
            for table in (Moment, FuserRun, CaptureSession):
                await conn.execute(delete(table).where(table.stream_id.in_(pks)))
            await conn.execute(delete(Stream).where(Stream.id.in_(pks)))
            await conn.execute(delete(User).where(User.id.in_(self.users)))


class Load:
    def __init__(self, url: str) -> None:
        parts = urlsplit(url)
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or 80
        self.sent: dict[str, float] = {}
        self.latencies: list[float] = []
        self.connected = 0
        self.dropped = 0

    async def watch(self, stream: uuid.UUID, token: str, ready: asyncio.Future[None]) -> None:
        writer = None
        try:
            reader, writer = await asyncio.open_connection(self.host, self.port)
            writer.write(
                f"GET /v1/streams/{stream}/events HTTP/1.1\r\nHost: {self.host}\r\n"
                f"Authorization: Bearer {token}\r\n\r\n".encode()
            )
            status = await reader.readline()
            if b" 200 " not in status:
                raise RuntimeError(f"the API answered {status.decode().strip()!r}")
            name = b""
            while line := await reader.readline():
                if line.startswith(b"retry: "):
                    self.connected += 1
                    ready.set_result(None)
                elif line.startswith(b"event: "):
                    name = line[7:].strip()
                elif line.startswith(b"data: "):
                    received = time.monotonic()
                    data = json.loads(line[6:])
                    key = data["id"] if name == b"moment" else f"hype:{data['window_start']}"
                    self.latencies.append(received - self.sent[key])
            self.dropped += 1
        except (OSError, RuntimeError) as exc:
            if ready.done():
                self.dropped += 1
            else:
                ready.set_exception(exc)
        finally:
            if writer is not None:
                writer.close()

    async def publish(
        self, seed: Seed, redis: Redis, bus: BusSettings, watchers: list[int], number: int
    ) -> int:
        index = number % len(seed.streams)
        pk, stream_id, fuser_run = seed.streams[index]
        start = number * 10
        now = datetime.now(UTC)
        # One moment in four: hype is by far the more frequent message on a real stream.
        if (number // len(seed.streams)) % 4 == 0:
            moment_id = str(await seed.moment(pk, fuser_run, start))
            self.sent[moment_id] = time.monotonic()
            await publish(
                redis,
                UNDERSTANDING_MOMENT,
                "Moment",
                moment_id,
                MomentMessage(
                    moment_id=moment_id,
                    stream_id=stream_id,
                    stream_time_start=start,
                    stream_time_end=start + 8,
                    kind="statement",
                    title="A load test moment with a title of ordinary length",
                    created_at=now,
                ),
                bus,
            )
        else:
            self.sent[f"hype:{start}"] = time.monotonic()
            await publish(
                redis,
                UNDERSTANDING_HYPE,
                "HypePoint",
                f"{stream_id}:{start}",
                HypeMessage(
                    stream_id=stream_id,
                    window_start=start,
                    window_end=start + 10,
                    score=50,
                    created_at=now,
                ),
                bus,
            )
        return watchers[index]


def percentile(ordered: list[float], fraction: float) -> float:
    return ordered[max(math.ceil(len(ordered) * fraction) - 1, 0)]


async def run(args: argparse.Namespace, settings: Settings) -> bool:
    secret = settings.auth.jwt_secret
    if secret is None:
        sys.exit("error: AUTH__JWT_SECRET is not set")
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    seed = Seed(engine)
    load = Load(args.url)
    watching: list[asyncio.Task[None]] = []
    try:
        await seed.create(math.ceil(args.connections / PER_USER), args.streams)
        ttl = timedelta(seconds=args.duration + 600)
        tokens = [mint_token(secret, user, ttl) for user in seed.users]
        watchers = [0] * args.streams
        gate = asyncio.Semaphore(CONNECT_AT_ONCE)

        async def connect(number: int) -> None:
            async with gate:
                ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                pk = seed.streams[number % args.streams][0]
                token = tokens[number // PER_USER]
                watching.append(asyncio.create_task(load.watch(pk, token, ready)))
                async with asyncio.timeout(30):
                    await ready
                watchers[number % args.streams] += 1

        started = time.monotonic()
        await asyncio.gather(*(connect(n) for n in range(args.connections)))
        connect_seconds = time.monotonic() - started

        expected = 0
        published = int(args.duration * args.rate)
        started = time.monotonic()
        for number in range(published):
            await asyncio.sleep(max(started + number / args.rate - time.monotonic(), 0))
            expected += await load.publish(seed, redis, settings.bus, watchers, number)
        publish_seconds = time.monotonic() - started

        with_grace = time.monotonic() + 10
        while len(load.latencies) < expected and time.monotonic() < with_grace:  # noqa: ASYNC110
            await asyncio.sleep(0.1)
        dropped = load.dropped
    finally:
        for task in watching:
            task.cancel()
        await asyncio.gather(*watching, return_exceptions=True)
        await seed.delete()
        await redis.aclose()
        await engine.dispose()

    ordered = sorted(load.latencies)
    if not ordered:
        sys.exit("error: nothing was delivered")
    p95 = percentile(ordered, 0.95)
    print(
        f"connections {load.connected} over {args.streams} streams "
        f"(opened in {connect_seconds:.1f} s), dropped {dropped}\n"
        f"published {published} messages in {publish_seconds:.1f} s "
        f"({published / publish_seconds:.1f}/s)\n"
        f"delivered {len(ordered)} of {expected}\n"
        f"latency p50 {percentile(ordered, 0.5) * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms, "
        f"p99 {percentile(ordered, 0.99) * 1000:.0f} ms, max {ordered[-1] * 1000:.0f} ms"
    )
    return len(ordered) == expected and not dropped and p95 < P95_LIMIT_SECONDS


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m stakeout_api.sse_load")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--connections", type=int, default=1000)
    parser.add_argument("--streams", type=int, default=20)
    parser.add_argument("--duration", type=float, default=60, help="seconds of publishing")
    parser.add_argument("--rate", type=float, default=10, help="bus messages per second")
    args = parser.parse_args()
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    needed = args.connections + 200
    if soft < needed:
        limit = needed if hard == resource.RLIM_INFINITY else min(needed, hard)
        resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    sys.exit(0 if asyncio.run(run(args, get_settings())) else 1)


if __name__ == "__main__":
    main()
