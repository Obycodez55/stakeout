import asyncio
import contextlib
import json
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from stakeout_shared.redis import create_redis
from stakeout_shared.settings import BusSettings, get_settings

CAPTURE_SEGMENT = "stakeout.capture.segment"
CAPTURE_REQUESTED = "stakeout.capture.requested"
CAPTURE_ENDED = "stakeout.capture.ended"
PERCEPTION_TRANSCRIPT = "stakeout.perception.transcript"

BATCH_SIZE = 10
MAX_BLOCK_MS = 1000
MAX_ERROR_LENGTH = 1000

log = structlog.get_logger("stakeout.bus")


def dlq_stream(stage: str) -> str:
    return f"stakeout.{stage}.dlq"


def encode_envelope(type: str, id: str, payload: BaseModel | Mapping[str, Any]) -> dict[str, str]:
    data = (
        payload.model_dump_json() if isinstance(payload, BaseModel) else json.dumps(dict(payload))
    )
    return {"type": type, "id": id, "data": data}


def build_dlq_entry(
    fields: Mapping[Any, Any], error: str, stage: str, deliveries: int, failed_at: datetime
) -> dict[Any, Any]:
    return {
        **fields,
        "error": error[:MAX_ERROR_LENGTH],
        "stage": stage,
        "deliveries": str(deliveries),
        "failed_at": failed_at.isoformat(),
    }


def log_unknown_value(field: str, value: object) -> None:
    log.info("bus.unknown_value", field=field, value=value)


async def publish(
    redis: Redis,
    stream: str,
    type: str,
    id: str,
    payload: BaseModel | Mapping[str, Any],
    bus: BusSettings,
) -> str:
    retention_hours = bus.retention_hours
    min_ms = int((time.time() - retention_hours * 3600) * 1000)
    fields: Any = encode_envelope(type, id, payload)
    entry_id = _text(await redis.xadd(stream, fields, minid=min_ms, approximate=True))
    log.info("bus.published", stream=stream, type=type, msg_id=id, entry_id=entry_id)
    return entry_id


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

    async def run(self) -> None:
        try:
            await self._ensure_group()
            next_lag_log = time.monotonic()
            while not self.stop.is_set():
                if time.monotonic() >= next_lag_log:
                    await self._log_lag()
                    next_lag_log = time.monotonic() + self.bus.lag_log_interval_seconds
                await self._reclaim()
                if self.stop.is_set():
                    break
                await self._read_new()
        finally:
            self.stop_wait.cancel()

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
                pending = await self.redis.xpending_range(
                    self.stream, self.group, min=entry_id, max=entry_id, count=1
                )
                if pending:
                    await self._process(entry_id, fields, int(pending[0]["times_delivered"]))
            cursor = _text(result[0])
            if cursor == "0-0":
                return

    async def _read_new(self) -> None:
        result: Any = await self.redis.xreadgroup(
            self.group,
            self.consumer,
            {self.stream: ">"},
            count=BATCH_SIZE,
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
            with structlog.contextvars.bound_contextvars(
                stream_id=getattr(payload, "stream_id", None)
            ):
                await self._handle(entry_id, fields, deliveries, payload)

    async def _handle(
        self, entry_id: str, fields: Mapping[Any, Any], deliveries: int, payload: M
    ) -> None:
        started = time.monotonic()
        try:
            await self._run_handler(payload)
        except _Released:
            log.warning("bus.released", entry_id=entry_id)
            return
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if deliveries >= self.bus.max_deliveries:
                await self._dead_letter(entry_id, fields, deliveries, error)
            else:
                log.warning("bus.retry", entry_id=entry_id, error=error[:MAX_ERROR_LENGTH])
            return
        await self.redis.xack(self.stream, self.group, entry_id)
        log.info(
            "bus.handled",
            entry_id=entry_id,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
        )

    async def _run_handler(self, payload: M) -> None:
        task = asyncio.ensure_future(self.handler(payload))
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
        entry = build_dlq_entry(fields, error, self.stage, deliveries, datetime.now(UTC))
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
) -> None:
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
        sys.exit("usage: python -m stakeout_shared.bus <stream>")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_tail_configured(sys.argv[1]))


if __name__ == "__main__":
    main()
