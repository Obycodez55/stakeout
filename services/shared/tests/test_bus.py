import asyncio
import contextlib
import os
import signal
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import structlog
from pydantic import BaseModel
from redis.asyncio import Redis
from structlog.testing import capture_logs

from stakeout_contracts import MediaSegment
from stakeout_shared.bus import (
    BATCH_SIZE,
    CAPTURE_SEGMENT,
    consume,
    dlq_stream,
    log_unknown_value,
    pending_messages,
    publish,
    read_history,
    stop_on_signals,
    unhandled_messages,
)
from stakeout_shared.dlq import apply_redrive, plan_redrive, read_entries
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import BusSettings, Settings

pytestmark = pytest.mark.integration

STREAM = "stakeout.test.ping"
STAGE = "test"
GROUP = "test-group"


class Ping(BaseModel):
    stream_id: str
    n: int


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


FAST = BusSettings(claim_idle_seconds=0.2, max_deliveries=3, lag_log_interval_seconds=60)


async def wait_for(condition: Callable[[], Awaitable[bool]], within: float = 10) -> None:
    deadline = time.monotonic() + within
    while not await condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.05)


def _stream_key(msg: Any) -> str:
    return str(msg.stream_id)


@contextlib.asynccontextmanager
async def running(
    redis: Any,
    handler: Callable[[Any], Awaitable[None]],
    *,
    model: type[BaseModel] = Ping,
    stream: str = STREAM,
    consumer: str = "c1",
    bus: BusSettings = FAST,
    max_in_flight: int | None = None,
) -> AsyncIterator[asyncio.Event]:
    stop = asyncio.Event()
    task = asyncio.create_task(
        consume(
            redis,
            stage=STAGE,
            stream=stream,
            group=GROUP,
            consumer=consumer,
            model=model,
            handler=handler,
            bus=bus,
            stop=stop,
            key=_stream_key if max_in_flight else None,
            max_in_flight=max_in_flight or 1,
        )
    )
    try:
        yield stop
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


async def pending(redis: Any, stream: str = STREAM) -> int:
    return int((await redis.xpending(stream, GROUP))["pending"])


async def test_publish_writes_exactly_type_id_data(redis: Any) -> None:
    await publish(redis, STREAM, "Ping", "m1", Ping(stream_id="s", n=1), FAST)
    await publish(redis, STREAM, "Ping", "m2", {"stream_id": "s", "n": 2}, FAST)
    entries = await redis.xrange(STREAM)
    assert len(entries) == 2
    for _, fields in entries:
        assert set(fields) == {b"type", b"id", b"data"}
    assert entries[0][1][b"id"] == b"m1"
    assert entries[1][1][b"data"] == b'{"stream_id": "s", "n": 2}'


async def test_publish_trims_by_minid_not_count(redis: Any) -> None:
    default_node_size = (await redis.config_get("stream-node-max-entries"))[
        "stream-node-max-entries"
    ]
    await redis.config_set("stream-node-max-entries", 2)
    try:
        for ms in range(1, 7):
            await redis.xadd(STREAM, {"type": "Ping", "id": f"old{ms}", "data": "{}"}, id=f"{ms}-0")
        await publish(redis, STREAM, "Ping", "fresh", {"stream_id": "s", "n": 1}, FAST)
        ids = [fields[b"id"] for _, fields in await redis.xrange(STREAM)]
    finally:
        await redis.config_set("stream-node-max-entries", default_node_size)
    assert b"fresh" in ids
    assert b"old1" not in ids
    assert len(ids) < 7


async def test_consumes_validates_and_acks_after_success(redis: Any) -> None:
    seen: list[Ping] = []
    contexts: list[dict[str, Any]] = []

    async def handler(msg: Ping) -> None:
        seen.append(msg)
        contexts.append(structlog.contextvars.get_contextvars())

    await publish(redis, STREAM, "Ping", "m1", {"stream_id": "yt:abc", "n": 7}, FAST)
    with structlog.testing.capture_logs() as logs:
        async with running(redis, handler):
            await wait_for(lambda: _done(seen))
            await asyncio.sleep(0.1)
    assert seen[0].n == 7
    assert await pending(redis) == 0
    assert contexts[0] == {
        "stage": STAGE,
        "stream": STREAM,
        "msg_id": "m1",
        "deliveries": 1,
        "stream_id": "yt:abc",
    }
    handled = [entry for entry in logs if entry["event"] == "bus.handled"]
    assert len(handled) == 1
    assert handled[0]["duration_ms"] >= 0
    assert structlog.contextvars.get_contextvars() == {}


async def _done(seen: list[Any], count: int = 1) -> bool:
    return len(seen) >= count


async def test_failing_handler_is_retried_then_dead_lettered(redis: Any) -> None:
    calls: list[int] = []

    async def handler(msg: Ping) -> None:
        calls.append(msg.n)
        raise RuntimeError("boom")

    await publish(redis, STREAM, "Ping", "m1", {"stream_id": "s", "n": 1}, FAST)
    with structlog.testing.capture_logs() as logs:
        async with running(redis, handler):
            await wait_for(lambda: _dlq_len(redis, 1))
    assert len(calls) == FAST.max_deliveries
    assert await pending(redis) == 0
    events = [entry["event"] for entry in logs]
    assert events.count("bus.retry") == FAST.max_deliveries - 1
    assert events.count("bus.dead_lettered") == 1
    [(_, dead)] = await redis.xrange(dlq_stream(STAGE))
    assert dead[b"deliveries"] == str(FAST.max_deliveries).encode()
    assert b"RuntimeError: boom" in dead[b"error"]
    assert dead[b"id"] == b"m1"


async def test_a_dead_lettered_message_is_handled_once_after_a_redrive(redis: Any) -> None:
    fixed = False
    handled: list[str] = []

    async def handler(msg: Ping) -> None:
        if not fixed:
            raise RuntimeError("boom")
        handled.append(f"{msg.stream_id}:{msg.n}")

    await publish(redis, STREAM, "Ping", "m1", {"stream_id": "s", "n": 1}, FAST)
    async with running(redis, handler):
        await wait_for(lambda: _dlq_len(redis, 1))
        fixed = True
        for _ in range(2):
            plan = plan_redrive(await read_entries(redis, STAGE), entry_ids=[], select_all=True)
            await apply_redrive(redis, STAGE, plan, FAST)
        await wait_for(lambda: _done(handled))
        await asyncio.sleep(0.5)
    assert handled == ["s:1"]
    assert await redis.xlen(dlq_stream(STAGE)) == 0


async def _dlq_len(redis: Any, count: int) -> bool:
    return int(await redis.xlen(dlq_stream(STAGE))) >= count


async def test_invalid_payload_goes_to_dlq_without_retries(redis: Any) -> None:
    calls: list[Ping] = []

    async def handler(msg: Ping) -> None:
        calls.append(msg)

    await publish(redis, STREAM, "Ping", "bad", {"stream_id": "s", "n": "not-a-number"}, FAST)
    async with running(redis, handler):
        await wait_for(lambda: _dlq_len(redis, 1))
    assert calls == []
    assert await pending(redis) == 0
    [(_, dead)] = await redis.xrange(dlq_stream(STAGE))
    assert set(dead) == {
        b"type",
        b"id",
        b"data",
        b"error",
        b"stage",
        b"deliveries",
        b"failed_at",
        b"source_stream",
    }
    assert dead[b"source_stream"] == STREAM.encode()
    assert dead[b"type"] == b"Ping"
    assert dead[b"id"] == b"bad"
    assert dead[b"data"] == b'{"stream_id": "s", "n": "not-a-number"}'
    assert b"n:" in dead[b"error"]
    assert b"not-a-number" not in dead[b"error"]
    assert dead[b"stage"] == STAGE.encode()
    assert dead[b"deliveries"] == b"1"
    assert dead[b"failed_at"].endswith(b"+00:00")


async def test_unknown_open_set_value_is_handled_and_acked(redis: Any) -> None:
    seen: list[MediaSegment] = []

    async def handler(segment: MediaSegment) -> None:
        if segment.source not in {"server", "extension", "file"}:
            log_unknown_value("source", segment.source)
        seen.append(segment)

    payload = {
        "stream_id": "carrier:xyz",
        "source": "carrier-pigeon",
        "capture_id": "c1",
        "seq": 0,
        "stream_time": 0.0,
        "wall_time": "2026-01-01T00:00:00Z",
        "audio": {"uri": "s3://a", "codec": "flac", "sample_rate": 44100, "duration": 2.0},
    }
    await publish(redis, CAPTURE_SEGMENT, "MediaSegment", "m1", payload, FAST)
    with structlog.testing.capture_logs() as logs:
        async with running(redis, handler, model=MediaSegment, stream=CAPTURE_SEGMENT):
            await wait_for(lambda: _done(seen))
            await asyncio.sleep(0.1)
    assert await pending(redis, CAPTURE_SEGMENT) == 0
    assert await redis.exists(dlq_stream(STAGE)) == 0
    unknown = [entry for entry in logs if entry["event"] == "bus.unknown_value"]
    assert unknown[0]["field"] == "source"
    assert unknown[0]["value"] == "carrier-pigeon"


async def test_message_left_by_a_crashed_consumer_is_reclaimed_and_processed_once(
    redis: Any,
) -> None:
    await publish(redis, STREAM, "Ping", "m1", {"stream_id": "s", "n": 1}, FAST)
    await redis.xgroup_create(STREAM, GROUP, id="0")
    delivered = await redis.xreadgroup(GROUP, "crashed", {STREAM: ">"}, count=1)
    assert len(delivered[0][1]) == 1
    assert await pending(redis) == 1

    seen: list[tuple[int, dict[str, Any]]] = []

    async def handler(msg: Ping) -> None:
        seen.append((msg.n, structlog.contextvars.get_contextvars()))

    async with running(redis, handler, consumer="rescuer"):
        await wait_for(lambda: _done(seen))
        await asyncio.sleep(0.6)
    assert len(seen) == 1
    assert seen[0][1]["deliveries"] == 2
    assert await pending(redis) == 0
    assert await redis.exists(dlq_stream(STAGE)) == 0


@pytest.mark.parametrize("max_in_flight", [None, 2])
async def test_a_redis_stall_longer_than_the_socket_timeout_does_not_end_the_loop(
    redis: Any, settings: Settings, max_in_flight: int | None
) -> None:
    impatient = Redis.from_url(settings.redis.url.get_secret_value(), socket_timeout=0.5)
    seen: list[int] = []

    async def handler(msg: Ping) -> None:
        seen.append(msg.n)

    try:
        with capture_logs() as logs:
            async with running(impatient, handler, max_in_flight=max_in_flight):
                await publish(redis, STREAM, "Ping", "m1", {"stream_id": "s", "n": 1}, FAST)
                await wait_for(lambda: _done(seen))
                await redis.client_pause(1500)
                await publish(redis, STREAM, "Ping", "m2", {"stream_id": "s", "n": 2}, FAST)
                await wait_for(lambda: _done(seen, 2))
                await wait_for(lambda: _pending_is(redis, 0))
    finally:
        await impatient.aclose()

    assert set(seen) == {1, 2}
    assert "bus.redis_unavailable" in {entry["event"] for entry in logs}


async def test_whole_stale_backlog_is_reclaimed_before_new_messages(redis: Any) -> None:
    stale = BATCH_SIZE * 2 + 5
    for n in range(stale):
        await publish(redis, STREAM, "Ping", f"m{n}", {"stream_id": "s", "n": n}, FAST)
    await redis.xgroup_create(STREAM, GROUP, id="0")
    await redis.xreadgroup(GROUP, "crashed", {STREAM: ">"}, count=stale)
    await publish(redis, STREAM, "Ping", "fresh", {"stream_id": "s", "n": -1}, FAST)
    await asyncio.sleep(0.3)

    seen: list[int] = []

    async def handler(msg: Ping) -> None:
        seen.append(msg.n)

    async with running(redis, handler, consumer="rescuer"):
        await wait_for(lambda: _done(seen, stale + 1))
    assert seen[-1] == -1
    assert sorted(seen[:-1]) == list(range(stale))


async def test_message_that_exceeded_max_deliveries_is_dead_lettered_unhandled(
    redis: Any,
) -> None:
    await publish(redis, STREAM, "Ping", "poison", {"stream_id": "s", "n": 1}, FAST)
    await redis.xgroup_create(STREAM, GROUP, id="0")
    for _ in range(FAST.max_deliveries):
        await redis.xreadgroup(GROUP, "crashy", {STREAM: ">"}, count=1)
        await redis.xclaim(STREAM, GROUP, "crashy", 0, [(await redis.xrange(STREAM))[0][0]])
    calls: list[Ping] = []

    async def handler(msg: Ping) -> None:
        calls.append(msg)

    async with running(redis, handler):
        await wait_for(lambda: _dlq_len(redis, 1))
    assert calls == []
    [(_, dead)] = await redis.xrange(dlq_stream(STAGE))
    assert dead[b"error"] == b"max deliveries exceeded"


async def test_sigterm_lets_the_in_flight_handler_finish_and_exits_promptly(
    redis: Any,
) -> None:
    started = asyncio.Event()
    finished: list[int] = []

    async def handler(msg: Ping) -> None:
        started.set()
        await asyncio.sleep(1)
        finished.append(msg.n)

    await publish(redis, STREAM, "Ping", "m1", {"stream_id": "s", "n": 1}, FAST)
    stop = asyncio.Event()
    with stop_on_signals(stop):
        task = asyncio.create_task(
            consume(
                redis, stage=STAGE, stream=STREAM, group=GROUP, consumer="c1", model=Ping,
                handler=handler, bus=FAST, stop=stop,
            )
        )  # fmt: skip
        await asyncio.wait_for(started.wait(), 10)
        began = time.monotonic()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, 10)
    assert time.monotonic() - began < 10
    assert finished == [1]
    assert await pending(redis) == 0


async def test_slow_handler_is_released_unacked_on_shutdown(redis: Any) -> None:
    started = asyncio.Event()

    async def handler(msg: Ping) -> None:
        started.set()
        await asyncio.sleep(60)

    await publish(redis, STREAM, "Ping", "m1", {"stream_id": "s", "n": 1}, FAST)
    stop = asyncio.Event()
    task = asyncio.create_task(
        consume(
            redis, stage=STAGE, stream=STREAM, group=GROUP, consumer="c1", model=Ping,
            handler=handler, bus=FAST, stop=stop, shutdown_grace_seconds=0.5,
        )
    )  # fmt: skip
    await asyncio.wait_for(started.wait(), 10)
    began = time.monotonic()
    stop.set()
    await asyncio.wait_for(task, 10)
    assert time.monotonic() - began < 10
    assert await pending(redis) == 1
    assert await redis.exists(dlq_stream(STAGE)) == 0


async def test_cancellation_leaves_the_in_flight_message_unacked(redis: Any) -> None:
    started = asyncio.Event()

    async def handler(msg: Ping) -> None:
        started.set()
        await asyncio.sleep(60)

    await publish(redis, STREAM, "Ping", "m1", {"stream_id": "s", "n": 1}, FAST)
    task = asyncio.create_task(
        consume(
            redis, stage=STAGE, stream=STREAM, group=GROUP, consumer="c1", model=Ping,
            handler=handler, bus=FAST, stop=asyncio.Event(),
        )
    )  # fmt: skip
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert await pending(redis) == 1


async def test_cancellation_starts_none_of_the_queued_keyed_messages(redis: Any) -> None:
    started: list[int] = []

    async def stuck(msg: Ping) -> None:
        started.append(msg.n)
        await asyncio.Event().wait()

    for n in range(3):
        await publish(redis, STREAM, "Ping", f"m{n}", {"stream_id": "s", "n": n}, FAST)
    task = asyncio.create_task(
        consume(
            redis,
            stage=STAGE,
            stream=STREAM,
            group=GROUP,
            consumer="c1",
            model=Ping,
            handler=stuck,
            bus=FAST,
            stop=asyncio.Event(),
            key=_stream_key,
        )
    )
    await wait_for(lambda: _done(started))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.2)

    assert started == [0]
    assert await pending(redis) == 3


async def test_logs_group_lag_and_pending(redis: Any) -> None:
    async def handler(msg: Ping) -> None:
        pass

    bus = BusSettings(claim_idle_seconds=0.2, lag_log_interval_seconds=0.2)
    with structlog.testing.capture_logs() as logs:
        async with running(redis, handler, bus=bus):
            await asyncio.sleep(0.8)
    lag = [entry for entry in logs if entry["event"] == "bus.lag"]
    assert len(lag) >= 2
    assert lag[0]["stream"] == STREAM
    assert "lag" in lag[0]
    assert "pending" in lag[0]


async def test_two_loops_sharing_one_stop_event_both_drain(redis: Any) -> None:
    started = {"a": asyncio.Event(), "b": asyncio.Event()}
    finished: list[str] = []
    stop = asyncio.Event()

    def make(name: str, stream: str) -> asyncio.Task[None]:
        async def handler(msg: Ping) -> None:
            started[name].set()
            await asyncio.sleep(0.5)
            finished.append(name)

        return asyncio.create_task(
            consume(
                redis, stage=name, stream=stream, group=GROUP, consumer="c1", model=Ping,
                handler=handler, bus=FAST, stop=stop,
            )
        )  # fmt: skip

    await publish(redis, "stakeout.test.a", "Ping", "a1", {"stream_id": "s", "n": 1}, FAST)
    await publish(redis, "stakeout.test.b", "Ping", "b1", {"stream_id": "s", "n": 1}, FAST)
    tasks = [make("a", "stakeout.test.a"), make("b", "stakeout.test.b")]
    await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started.values())), 10)
    stop.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert sorted(finished) == ["a", "b"]
    assert await pending(redis, "stakeout.test.a") == 0
    assert await pending(redis, "stakeout.test.b") == 0


async def test_stream_id_does_not_leak_into_later_logs(redis: Any) -> None:
    async def handler(msg: Ping) -> None:
        pass

    await publish(redis, STREAM, "Ping", "m1", {"stream_id": "yt:abc", "n": 1}, FAST)
    await publish(redis, STREAM, "Ping", "bad", {"n": "x"}, FAST)
    contexts: list[dict[str, Any]] = []

    def capture(_: Any, __: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        if event_dict["event"] == "bus.dead_lettered":
            contexts.append(structlog.contextvars.get_contextvars())
        return event_dict

    with structlog.testing.capture_logs(processors=[capture]):  # type: ignore[list-item]
        async with running(redis, handler):
            await wait_for(lambda: _dlq_len(redis, 1))
    assert contexts
    assert "stream_id" not in contexts[0]
    assert contexts[0]["msg_id"] == "bad"


class Tracker:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.running: dict[str, int] = {}
        self.most_at_once = 0
        self.most_per_key = 0
        self.done: list[tuple[str, int]] = []
        self.calls = 0

    async def __call__(self, msg: Ping) -> None:
        self.calls += 1
        self.running[msg.stream_id] = self.running.get(msg.stream_id, 0) + 1
        self.most_at_once = max(self.most_at_once, sum(self.running.values()))
        self.most_per_key = max(self.most_per_key, self.running[msg.stream_id])
        await asyncio.sleep(self.seconds)
        self.running[msg.stream_id] -= 1
        self.done.append((msg.stream_id, msg.n))


async def _publish_pings(redis: Any, keys: list[str], per_key: int) -> None:
    for n in range(per_key):
        for key in keys:
            await publish(redis, STREAM, "Ping", f"{key}:{n}", {"stream_id": key, "n": n}, FAST)


async def test_keyed_messages_run_in_order_per_key_and_in_parallel_across_keys(
    redis: Any,
) -> None:
    tracker = Tracker(0.05)
    await _publish_pings(redis, ["a", "b", "c"], 6)
    async with running(redis, tracker, max_in_flight=4):
        await wait_for(lambda: _count_done(tracker, 18))
    for key in "abc":
        assert [n for k, n in tracker.done if k == key] == list(range(6))
    assert tracker.most_per_key == 1
    assert tracker.most_at_once == 3
    assert await pending(redis) == 0


async def test_keyed_messages_never_exceed_the_in_flight_cap(redis: Any) -> None:
    tracker = Tracker(0.05)
    await _publish_pings(redis, [f"s{i}" for i in range(6)], 3)
    async with running(redis, tracker, max_in_flight=2):
        await wait_for(lambda: _count_done(tracker, 18))
    assert tracker.most_at_once == 2


async def test_messages_waiting_their_turn_are_not_reclaimed_as_idle(redis: Any) -> None:
    tracker = Tracker(0.3)
    await _publish_pings(redis, ["a"], 5)
    async with running(redis, tracker, max_in_flight=2):
        await wait_for(lambda: _count_done(tracker, 5))
    assert tracker.calls == 5
    assert [n for _, n in tracker.done] == list(range(5))


async def test_a_stop_mid_batch_leaves_unfinished_messages_for_the_next_consumer(
    redis: Any,
) -> None:
    first = Tracker(0.2)
    await _publish_pings(redis, ["a", "b"], 5)
    async with running(redis, first, consumer="c1", max_in_flight=2):
        await wait_for(lambda: _count_done(first, 3))
    finished = set(first.done)
    second = Tracker(0.01)
    async with running(redis, second, consumer="c2", max_in_flight=2):
        await wait_for(lambda: _pending_is(redis, 0))
    assert finished | set(second.done) == {(k, n) for k in "ab" for n in range(5)}
    assert not finished & set(second.done)
    for key in "ab":
        assert [n for k, n in second.done if k == key] == sorted(
            n for k, n in second.done if k == key
        )


async def test_a_failed_keyed_message_is_retried_before_the_keys_later_messages(
    redis: Any,
) -> None:
    seen: list[tuple[str, int]] = []
    failed = False

    async def flaky(msg: Ping) -> None:
        nonlocal failed
        if msg.stream_id == "a" and msg.n == 1 and not failed:
            failed = True
            raise RuntimeError("boom")
        seen.append((msg.stream_id, msg.n))

    await _publish_pings(redis, ["a", "b"], 4)
    async with running(redis, flaky, max_in_flight=2):
        await wait_for(lambda: _count_seen(seen, 8))
        await wait_for(lambda: _pending_is(redis, 0))
    assert [n for k, n in seen if k == "a"] == [0, 1, 2, 3]
    assert [n for k, n in seen if k == "b"] == [0, 1, 2, 3]
    assert await redis.xlen(dlq_stream(STAGE)) == 0


async def test_a_keyed_message_that_keeps_failing_is_dead_lettered_with_its_delivery_count(
    redis: Any,
) -> None:
    calls: list[int] = []
    delivered: list[int] = []

    async def broken(msg: Ping) -> None:
        calls.append(msg.n)
        if msg.n == 0:
            [(first_id, _)] = await redis.xrange(STREAM, count=1)
            [entry] = await redis.xpending_range(STREAM, GROUP, first_id, first_id, 1)
            delivered.append(entry["times_delivered"])
            raise RuntimeError("boom")

    await _publish_pings(redis, ["a"], 2)
    async with running(redis, broken, max_in_flight=2):
        await wait_for(lambda: _dlq_len(redis, 1))
        await wait_for(lambda: _pending_is(redis, 0))
    assert calls == [0] * FAST.max_deliveries + [1]
    assert delivered == [1, 2, 3]
    [(_, dead)] = await redis.xrange(dlq_stream(STAGE))
    assert dead[b"deliveries"] == str(FAST.max_deliveries).encode()


async def _count_seen(seen: list[tuple[str, int]], n: int) -> bool:
    return len(seen) >= n


async def _count_done(tracker: Tracker, n: int) -> bool:
    return len(tracker.done) >= n


async def _pending_is(redis: Any, n: int) -> bool:
    return await pending(redis) == n


async def test_history_returns_parsed_messages_across_pages_and_skips_unparseable_ones(
    redis: Any,
) -> None:
    for n in range(1002):
        await publish(redis, STREAM, "Ping", f"m{n}", {"stream_id": "s", "n": n}, FAST)
    await redis.xadd(STREAM, {"type": "Ping", "id": "bad", "data": "{not json"})
    await publish(redis, STREAM, "Ping", "last", {"stream_id": "s", "n": 1002}, FAST)
    history = await read_history(redis, STREAM, Ping)
    assert [m.n for m in history] == list(range(1003))


class TwoStep:
    def __init__(self, delays: dict[int, float] | None = None, fail: dict[int, int] | None = None):
        self.delays = delays or {}
        self.fail = fail or {}
        self.running: dict[str, int] = {}
        self.most: dict[str, int] = {}
        self.handled: list[tuple[str, int]] = []
        self.done: list[tuple[str, int]] = []

    async def handle(self, msg: Ping) -> None:
        key = msg.stream_id
        self.running[key] = self.running.get(key, 0) + 1
        self.most[key] = max(self.most.get(key, 0), self.running[key])
        try:
            await asyncio.sleep(self.delays.get(msg.n, 0.02))
            if self.fail.get(msg.n, 0) > 0:
                self.fail[msg.n] -= 1
                raise RuntimeError("boom")
            self.handled.append((key, msg.n))
        finally:
            self.running[key] -= 1

    async def then(self, msg: Ping) -> None:
        self.done.append((msg.stream_id, msg.n))


@contextlib.asynccontextmanager
async def running_in_turn(
    redis: Any, step: TwoStep, *, consumer: str = "c1", grace: float = 8.0
) -> AsyncIterator[asyncio.Event]:
    stop = asyncio.Event()
    task = asyncio.create_task(
        consume(
            redis,
            stage=STAGE,
            stream=STREAM,
            group=GROUP,
            consumer=consumer,
            model=Ping,
            handler=step.handle,
            then=step.then,
            bus=FAST,
            stop=stop,
            key=_stream_key,
            max_in_flight=8,
            per_key=3,
            shutdown_grace_seconds=grace,
        )
    )
    try:
        yield stop
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


async def test_one_keys_messages_run_together_and_finish_in_order(redis: Any) -> None:
    step = TwoStep(delays={0: 0.3, 3: 0.2})
    await _publish_pings(redis, ["a", "b"], 6)
    async with running_in_turn(redis, step):
        await wait_for(lambda: _count_seen(step.done, 12))
        await wait_for(lambda: _pending_is(redis, 0))
    for key in "ab":
        assert [n for k, n in step.done if k == key] == list(range(6))
        assert step.most[key] == 3
    assert [n for k, n in step.handled if k == "a"] != list(range(6))


async def test_a_failure_holds_back_the_later_messages_until_its_retry(redis: Any) -> None:
    step = TwoStep(fail={1: 1})
    await _publish_pings(redis, ["a"], 6)
    async with running_in_turn(redis, step):
        await wait_for(lambda: _count_seen(step.done, 6))
        await wait_for(lambda: _pending_is(redis, 0))
    assert [n for _, n in step.done] == list(range(6))
    assert step.handled.index(("a", 2)) < step.handled.index(("a", 1))
    assert await redis.xlen(dlq_stream(STAGE)) == 0


async def test_a_dead_lettered_message_stops_holding_back_the_later_ones(redis: Any) -> None:
    step = TwoStep(fail={1: 100})
    await _publish_pings(redis, ["a"], 6)
    async with running_in_turn(redis, step):
        await wait_for(lambda: _count_seen(step.done, 5))
        await wait_for(lambda: _pending_is(redis, 0))
    assert [n for _, n in step.done] == [0, 2, 3, 4, 5]
    assert await redis.xlen(dlq_stream(STAGE)) == 1


async def test_a_stop_leaves_the_messages_behind_an_unfinished_one_pending(redis: Any) -> None:
    step = TwoStep(delays={0: 30})
    await _publish_pings(redis, ["a"], 3)
    async with running_in_turn(redis, step, grace=0.1):
        await wait_for(lambda: _count_seen(step.handled, 2))
    assert step.done == []
    assert await pending(redis) == 3

    again = TwoStep()
    async with running_in_turn(redis, again, consumer="c2"):
        await wait_for(lambda: _pending_is(redis, 0))
    assert [n for _, n in again.done] == [0, 1, 2]


async def test_a_second_step_needs_a_key(redis: Any) -> None:
    step = TwoStep()
    with pytest.raises(ValueError, match="need a key"):
        await consume(
            redis,
            stage=STAGE,
            stream=STREAM,
            group=GROUP,
            consumer="c1",
            model=Ping,
            handler=step.handle,
            then=step.then,
            bus=FAST,
            stop=asyncio.Event(),
        )


async def test_unhandled_messages_are_the_queued_and_the_unfinished_ones(redis: Any) -> None:
    async def numbers(read: Any) -> list[int]:
        return [m.n for m in await read(redis, STREAM, GROUP, Ping)]

    assert await numbers(unhandled_messages) == []
    assert await numbers(pending_messages) == []
    for n in range(5):
        await publish(redis, STREAM, "Ping", f"m{n}", {"stream_id": "s", "n": n}, FAST)
    assert await numbers(unhandled_messages) == [0, 1, 2, 3, 4]
    assert await numbers(pending_messages) == []

    await redis.xgroup_create(STREAM, GROUP, id="0")
    [[_, entries]] = await redis.xreadgroup(GROUP, "c1", {STREAM: ">"}, count=3)
    await redis.xack(STREAM, GROUP, entries[1][0])

    assert await numbers(pending_messages) == [0, 2]
    assert await numbers(unhandled_messages) == [3, 4, 0, 2]

    await redis.xdel(STREAM, entries[0][0])
    assert await numbers(pending_messages) == [2]
