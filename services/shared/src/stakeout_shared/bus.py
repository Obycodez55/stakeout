import asyncio
import contextlib
import json
import signal
import sys
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime
from enum import Enum, auto
from typing import Any

import structlog
from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from stakeout_shared.redis import create_redis
from stakeout_shared.settings import BusSettings, get_settings

CAPTURE_SEGMENT = "stakeout.capture.segment"
CAPTURE_REQUESTED = "stakeout.capture.requested"
CAPTURE_ENDED = "stakeout.capture.ended"
PERCEPTION_TRANSCRIPT = "stakeout.perception.transcript"
PERCEPTION_ENERGY = "stakeout.perception.energy"
PERCEPTION_CHAT = "stakeout.perception.chat"
CHAT_REPLAY = "stakeout.chat.replay"
ALERTS = "stakeout.alerts"
UNDERSTANDING_HYPE = "stakeout.understanding.hype"
UNDERSTANDING_MOMENT = "stakeout.understanding.moment"

BATCH_SIZE = 10
MAX_BLOCK_MS = 1000
MAX_ERROR_LENGTH = 1000
HELD_PER_SLOT = 4
HISTORY_PAGE = 1000
RECONNECT_SECONDS = 1.0

log = structlog.get_logger("stakeout.bus")


def dlq_stream(stage: str) -> str:
    return f"stakeout.{stage}.dlq"


def encode_envelope(type: str, id: str, payload: BaseModel | Mapping[str, Any]) -> dict[str, str]:
    data = (
        payload.model_dump_json() if isinstance(payload, BaseModel) else json.dumps(dict(payload))
    )
    return {"type": type, "id": id, "data": data}


def build_dlq_entry(
    fields: Mapping[Any, Any],
    error: str,
    stage: str,
    deliveries: int,
    failed_at: datetime,
    source_stream: str,
) -> dict[Any, Any]:
    return {
        **fields,
        "error": error[:MAX_ERROR_LENGTH],
        "stage": stage,
        "deliveries": str(deliveries),
        "failed_at": failed_at.isoformat(),
        "source_stream": source_stream,
    }


def log_unknown_value(field: str, value: object) -> None:
    log.info("bus.unknown_value", field=field, value=value)


def trim_threshold_ms(bus: BusSettings) -> int:
    return int((time.time() - bus.retention_hours * 3600) * 1000)


async def publish_envelope(
    redis: Redis, stream: str, envelope: Mapping[str, str], bus: BusSettings
) -> str:
    fields: Any = dict(envelope)
    return _text(await redis.xadd(stream, fields, minid=trim_threshold_ms(bus), approximate=True))


async def publish(
    redis: Redis,
    stream: str,
    type: str,
    id: str,
    payload: BaseModel | Mapping[str, Any],
    bus: BusSettings,
) -> str:
    entry_id = await publish_envelope(redis, stream, encode_envelope(type, id, payload), bus)
    log.info("bus.published", stream=stream, type=type, msg_id=id, entry_id=entry_id)
    return entry_id


def _parsed[M: BaseModel](stream: str, entries: Any, model: type[M]) -> list[M]:
    messages: list[M] = []
    for entry_id, fields in entries:
        try:
            messages.append(model.model_validate_json(_field(fields, "data") or ""))
        except ValidationError:
            log.warning("bus.history_skipped", stream=stream, entry_id=_text(entry_id))
    return messages


async def read_history[M: BaseModel](
    redis: Redis, stream: str, model: type[M], *, start: str = "-"
) -> list[M]:
    messages: list[M] = []
    while True:
        page: Any = await redis.xrange(stream, min=start, count=HISTORY_PAGE)
        messages += _parsed(stream, page, model)
        if len(page) < HISTORY_PAGE:
            return messages
        start = f"({_text(page[-1][0])}"


async def pending_messages[M: BaseModel](
    redis: Redis, stream: str, group: str, model: type[M]
) -> list[M]:
    """The messages a group has been handed and hasn't finished."""
    messages: list[M] = []
    start = "-"
    while True:
        try:
            page = await redis.xpending_range(stream, group, min=start, max="+", count=HISTORY_PAGE)
        except ResponseError as exc:
            if "NOGROUP" not in str(exc):
                raise
            return messages
        for item in page:
            entry_id = _text(item["message_id"])
            entries = await redis.xrange(stream, min=entry_id, max=entry_id)
            messages += _parsed(stream, entries, model)
        if len(page) < HISTORY_PAGE:
            return messages
        start = f"({_text(page[-1]['message_id'])}"


async def unhandled_messages[M: BaseModel](
    redis: Redis, stream: str, group: str, model: type[M]
) -> list[M]:
    """The messages a group still has to finish, handed out or not. One may be listed twice."""
    if not await redis.exists(stream):
        return []
    start = "-"
    for info in await redis.xinfo_groups(stream):
        if _text(info["name"]) == group:
            start = f"({_text(info['last-delivered-id'])}"
    # In this order, a message handed out in between is still in one of the two.
    undelivered = await read_history(redis, stream, model, start=start)
    return undelivered + await pending_messages(redis, stream, group, model)


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _field(fields: Mapping[Any, Any], name: str) -> str | None:
    value = fields.get(name)
    if value is None:
        value = fields.get(name.encode())
    return None if value is None else _text(value)


def _validation_error(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
        for error in exc.errors(include_input=False, include_url=False)
    )


class _Released(Exception):
    pass


class _Outcome(Enum):
    DONE = auto()
    RETRY = auto()
    LEFT_PENDING = auto()


def _entry_order(entry_id: str) -> tuple[int, int]:
    ms, _, seq = entry_id.partition("-")
    return int(ms), int(seq or 0)


type _Entry[M] = tuple[str, Mapping[Any, Any], int, M]


class _Consumer[M: BaseModel]:
    def __init__(
        self,
        redis: Redis,
        *,
        stage: str,
        stream: str,
        group: str,
        consumer: str,
        model: type[M],
        handler: Callable[[M], Awaitable[None]],
        bus: BusSettings,
        stop: asyncio.Event,
        shutdown_grace_seconds: float,
        key: Callable[[M], str] | None = None,
        max_in_flight: int = 1,
        per_key: int = 1,
        then: Callable[[M], Awaitable[None]] | None = None,
    ) -> None:
        self.redis = redis
        self.stage = stage
        self.stream = stream
        self.group = group
        self.consumer = consumer
        self.model = model
        self.handler = handler
        self.bus = bus
        self.stop = stop
        self.grace = shutdown_grace_seconds
        self.stop_wait = asyncio.ensure_future(stop.wait())
        self.claim_idle_ms = int(bus.claim_idle_seconds * 1000)
        self.block_ms = max(50, min(MAX_BLOCK_MS, self.claim_idle_ms))
        self.key = key
        self.max_in_flight = max_in_flight
        self.max_held = max_in_flight * HELD_PER_SLOT
        self.per_key = per_key
        self.then = then
        self.queues: dict[str, deque[_Entry[M]]] = {}
        self.tasks: set[asyncio.Task[None]] = set()
        self.active: Counter[str] = Counter()
        # Resolves when the key's latest started entry ends, to True if nothing of it is pending.
        self.turns: dict[str, asyncio.Future[bool]] = {}
        self.held: set[str] = set()
        self.freed = asyncio.Event()

    async def run(self) -> None:
        try:
            await self._ensure_group()
            next_lag_log = time.monotonic()
            while not self.stop.is_set():
                try:
                    if time.monotonic() >= next_lag_log:
                        await self._log_lag()
                        next_lag_log = time.monotonic() + self.bus.lag_log_interval_seconds
                    await self._keep_held()
                    await self._reclaim()
                    if self.stop.is_set():
                        break
                    free = self.max_held - len(self.held) if self.key else BATCH_SIZE
                    if free > 0:
                        await self._read_new(min(BATCH_SIZE, free))
                    else:
                        await self._wait_for_room()
                except (RedisConnectionError, RedisTimeoutError) as exc:
                    # Anything Redis handed over but we never received stays pending, so a later
                    # reclaim picks it up.
                    log.warning(
                        "bus.redis_unavailable",
                        stage=self.stage,
                        stream=self.stream,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    await asyncio.wait({self.stop_wait}, timeout=RECONNECT_SECONDS)
        finally:
            # A task that ends here would otherwise start the next queued message, in a task
            # that nothing waits for or cancels.
            self.queues.clear()
            tasks = list(self.tasks)
            if not self.stop.is_set():
                for task in tasks:
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self.stop_wait.cancel()

    async def _keep_held(self) -> None:
        # Messages waiting their turn stay pending; claiming them back to ourselves with JUSTID
        # resets their idle time without counting a delivery, so no reclaim takes them meanwhile.
        if self.held:
            await self.redis.xclaim(
                self.stream, self.group, self.consumer, 0, list(self.held), justid=True
            )

    async def _wait_for_room(self) -> None:
        self.freed.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.freed.wait(), self.block_ms / 1000)

    async def _ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(self.stream, self.group, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def _reclaim(self) -> None:
        cursor = "0-0"
        while not self.stop.is_set():
            result = await self.redis.xautoclaim(
                self.stream,
                self.group,
                self.consumer,
                min_idle_time=self.claim_idle_ms,
                start_id=cursor,
                count=BATCH_SIZE,
            )
            for entry_id, fields in result[1]:
                if not fields:
                    continue
                entry_id = _text(entry_id)
                if entry_id in self.held:
                    continue
                pending = await self.redis.xpending_range(
                    self.stream, self.group, min=entry_id, max=entry_id, count=1
                )
                if pending:
                    await self._process(entry_id, fields, int(pending[0]["times_delivered"]))
            cursor = _text(result[0])
            if cursor == "0-0":
                return

    async def _read_new(self, count: int = BATCH_SIZE) -> None:
        result: Any = await self.redis.xreadgroup(
            self.group,
            self.consumer,
            {self.stream: ">"},
            count=count,
            block=self.block_ms,
        )
        for _, entries in result or []:
            for entry_id, fields in entries:
                await self._process(_text(entry_id), fields, 1)

    async def _log_lag(self) -> None:
        for info in await self.redis.xinfo_groups(self.stream):
            if _text(info["name"]) == self.group:
                log.info(
                    "bus.lag",
                    stage=self.stage,
                    stream=self.stream,
                    group=self.group,
                    lag=info.get("lag"),
                    pending=info.get("pending"),
                )

    async def _process(self, entry_id: str, fields: Mapping[Any, Any], deliveries: int) -> None:
        msg_id = _field(fields, "id") or entry_id
        with structlog.contextvars.bound_contextvars(
            stage=self.stage, stream=self.stream, msg_id=msg_id, deliveries=deliveries
        ):
            if deliveries > self.bus.max_deliveries:
                await self._dead_letter(entry_id, fields, deliveries, "max deliveries exceeded")
                return
            data = _field(fields, "data")
            if data is None:
                await self._dead_letter(entry_id, fields, deliveries, "envelope has no data")
                return
            try:
                payload = self.model.model_validate_json(data)
            except ValidationError as exc:
                await self._dead_letter(entry_id, fields, deliveries, _validation_error(exc))
                return
            if self.key is not None:
                self._enqueue(self.key(payload), (entry_id, fields, deliveries, payload))
                return
            with structlog.contextvars.bound_contextvars(
                stream_id=getattr(payload, "stream_id", None)
            ):
                await self._handle(entry_id, fields, deliveries, payload)

    def _enqueue(self, key: str, entry: _Entry[M]) -> None:
        if entry[0] in self.held:
            return
        self.held.add(entry[0])
        self.queues.setdefault(key, deque()).append(entry)
        self._dispatch()

    def _dispatch(self) -> None:
        while self.active.total() < self.max_in_flight:
            waiting = [k for k, q in self.queues.items() if q and self.active[k] < self.per_key]
            if not waiting:
                return
            key = min(waiting, key=lambda k: _entry_order(self.queues[k][0][0]))
            entry = self.queues[key].popleft()
            if not self.queues[key]:
                del self.queues[key]
            previous = self.turns.get(key)
            turn = self.turns[key] = asyncio.get_running_loop().create_future()
            self.active[key] += 1
            task = asyncio.create_task(self._run_entry(key, entry, previous, turn))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def _run_entry(
        self,
        key: str,
        entry: _Entry[M],
        previous: asyncio.Future[bool] | None,
        turn: asyncio.Future[bool],
    ) -> None:
        entry_id, fields, deliveries, payload = entry
        holds_slot = True
        outcome = _Outcome.LEFT_PENDING

        def free_slot() -> None:
            nonlocal holds_slot
            if holds_slot:
                holds_slot = False
                self.active[key] -= 1
                if not self.stop.is_set():
                    self._dispatch()

        async def wait_turn() -> None:
            free_slot()
            if previous is None:
                return
            await asyncio.wait({previous})
            if self.stop.is_set() and not previous.result():
                raise _Released

        try:
            while True:
                with structlog.contextvars.bound_contextvars(
                    stage=self.stage,
                    stream=self.stream,
                    msg_id=_field(fields, "id") or entry_id,
                    deliveries=deliveries,
                    stream_id=getattr(payload, "stream_id", None),
                ):
                    outcome = await self._handle(entry_id, fields, deliveries, payload, wait_turn)
                if outcome is not _Outcome.RETRY or not await self._wait_to_retry(entry_id):
                    break
                deliveries += 1
        except Exception:
            outcome = _Outcome.LEFT_PENDING
            log.exception("bus.handler_task_failed", entry_id=entry_id)
        finally:
            turn.set_result(outcome is _Outcome.DONE)
            if self.turns.get(key) is turn:
                del self.turns[key]
            self.held.discard(entry_id)
            self.freed.set()
            free_slot()
            if not self.stop.is_set():
                self._dispatch()

    async def _wait_to_retry(self, entry_id: str) -> bool:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(self.stop_wait), self.claim_idle_ms / 1000)
        if self.stop.is_set():
            return False
        # A plain claim, unlike the JUSTID refresh, counts a delivery, so max_deliveries still
        # dead-letters a message that keeps failing in place.
        await self.redis.xclaim(self.stream, self.group, self.consumer, 0, [entry_id])
        return True

    async def _handle(
        self,
        entry_id: str,
        fields: Mapping[Any, Any],
        deliveries: int,
        payload: M,
        wait_turn: Callable[[], Awaitable[None]] | None = None,
    ) -> _Outcome:
        started = time.monotonic()
        try:
            await self._run_handler(self.handler, payload)
            if self.then is not None and wait_turn is not None:
                await wait_turn()
                await self._run_handler(self.then, payload)
        except _Released:
            log.warning("bus.released", entry_id=entry_id)
            return _Outcome.LEFT_PENDING
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if deliveries >= self.bus.max_deliveries:
                await self._dead_letter(entry_id, fields, deliveries, error)
                return _Outcome.DONE
            log.warning("bus.retry", entry_id=entry_id, error=error[:MAX_ERROR_LENGTH])
            return _Outcome.RETRY if self.key is not None else _Outcome.LEFT_PENDING
        await self.redis.xack(self.stream, self.group, entry_id)
        log.info(
            "bus.handled",
            entry_id=entry_id,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
        )
        return _Outcome.DONE

    async def _run_handler(self, handler: Callable[[M], Awaitable[None]], payload: M) -> None:
        task = asyncio.ensure_future(handler(payload))
        try:
            await asyncio.wait({task, self.stop_wait}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                await asyncio.wait({task}, timeout=self.grace)
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise _Released
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        task.result()

    async def _dead_letter(
        self, entry_id: str, fields: Mapping[Any, Any], deliveries: int, error: str
    ) -> None:
        entry = build_dlq_entry(
            fields, error, self.stage, deliveries, datetime.now(UTC), self.stream
        )
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.xadd(dlq_stream(self.stage), entry)
            pipe.xack(self.stream, self.group, entry_id)
            await pipe.execute()
        log.error("bus.dead_lettered", entry_id=entry_id, error=error[:MAX_ERROR_LENGTH])


@contextlib.contextmanager
def stop_on_signals(stop: asyncio.Event) -> Iterator[None]:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        yield
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


async def consume[M: BaseModel](
    redis: Redis,
    *,
    stage: str,
    stream: str,
    group: str,
    consumer: str,
    model: type[M],
    handler: Callable[[M], Awaitable[None]],
    bus: BusSettings,
    stop: asyncio.Event,
    shutdown_grace_seconds: float = 8.0,
    key: Callable[[M], str] | None = None,
    max_in_flight: int = 1,
    per_key: int = 1,
    then: Callable[[M], Awaitable[None]] | None = None,
) -> None:
    """With `key`, up to `per_key` messages of a key run `handler` at once. `then` runs one at a
    time per key, in the order the messages were started, and the ack follows it."""
    if key is None and (per_key != 1 or then is not None):
        raise ValueError("per_key and then need a key")
    await _Consumer(
        redis,
        stage=stage,
        stream=stream,
        group=group,
        consumer=consumer,
        model=model,
        handler=handler,
        bus=bus,
        stop=stop,
        shutdown_grace_seconds=shutdown_grace_seconds,
        key=key,
        max_in_flight=max_in_flight,
        per_key=per_key,
        then=then,
    ).run()


def format_entry(entry_id: str, fields: Mapping[Any, Any]) -> str:
    return "  ".join(
        [
            entry_id,
            _field(fields, "type") or "-",
            _field(fields, "id") or "-",
            _field(fields, "data") or "",
        ]
    )


async def tail(redis: Redis, stream: str) -> None:
    last = "0"
    while True:
        result: Any = await redis.xread({stream: last}, count=BATCH_SIZE, block=MAX_BLOCK_MS)
        for _, entries in result or []:
            for entry_id, fields in entries:
                last = _text(entry_id)
                print(format_entry(last, fields), flush=True)


async def _tail_configured(stream: str) -> None:
    redis = create_redis(get_settings().redis)
    try:
        await tail(redis, stream)
    finally:
        await redis.aclose()


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: just bus-tail <stream>")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_tail_configured(sys.argv[1]))


if __name__ == "__main__":
    main()
