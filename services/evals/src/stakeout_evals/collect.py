import math
from collections.abc import Sequence

import httpx
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from stakeout_evals.labels import TriggerLabel
from stakeout_evals.report import (
    AlertRecord,
    HypeCollected,
    HypeRecord,
    MomentRecord,
    TriggerRecord,
)
from stakeout_shared.settings import HypeSettings

TIMELINE_PAGE = 100
HYPE_SPAN_S = 10_000.0
CONSUMER_FRESH_MS = 15_000

SEGMENT_STREAM = "stakeout.capture.segment"
TRANSCRIPT_STREAM = "stakeout.perception.transcript"
CHAT_REPLAY_STREAM = "stakeout.chat.replay"

STT_GROUP = "perception"
ENERGY_GROUP = "perception-energy"
NOTES_GROUP = "understanding"
FUSER_GROUP = "understanding-moments"
CHAT_GROUP = "perception-chat"
HYPE_GROUP = "understanding-hype"

ENERGY_STREAM = "stakeout.perception.energy"
CHAT_STREAM = "stakeout.perception.chat"
ENDED_STREAM = "stakeout.capture.ended"
# these publish the moments and hype points before they acknowledge what caused them
PRODUCER_GROUPS = (
    (TRANSCRIPT_STREAM, FUSER_GROUP),
    (ENDED_STREAM, FUSER_GROUP),
    (TRANSCRIPT_STREAM, HYPE_GROUP),
    (ENERGY_STREAM, HYPE_GROUP),
    (CHAT_STREAM, HYPE_GROUP),
    (ENDED_STREAM, HYPE_GROUP),
)

HYPE_STREAM = "stakeout.understanding.hype"
CASCADE_GROUP = "triggers-cascade"
HYPE_ALERTS_GROUP = "triggers-hype"
MOMENT_STREAM = "stakeout.understanding.moment"
AUTO_ALERTS_GROUP = "triggers-auto"
TRIGGER_GROUPS = (
    (TRANSCRIPT_STREAM, CASCADE_GROUP),
    (HYPE_STREAM, HYPE_ALERTS_GROUP),
    (HYPE_STREAM, AUTO_ALERTS_GROUP),
    (MOMENT_STREAM, AUTO_ALERTS_GROUP),
)

ALERT_PAGE = 100
COMPILE_TIMEOUT_S = 90.0
NOT_CREATABLE = ("TRIGGER_UNSUPPORTED", "COMPILER_FAILED")


class NotReadyError(Exception):
    pass


class _Evidence(BaseModel):
    quote: str = ""


class _Moment(BaseModel):
    id: str
    kind: str
    title: str
    detail: str
    stream_time_start: float
    stream_time_end: float
    evidence: list[_Evidence] = Field(default_factory=list)


class _Timeline(BaseModel):
    items: list[_Moment]
    next_cursor: str | None = None


class _Hype(BaseModel):
    items: list[HypeRecord]


def required_groups(chat: bool) -> list[tuple[str, str]]:
    groups = [
        (SEGMENT_STREAM, STT_GROUP),
        (SEGMENT_STREAM, ENERGY_GROUP),
        (TRANSCRIPT_STREAM, NOTES_GROUP),
        (TRANSCRIPT_STREAM, FUSER_GROUP),
        (TRANSCRIPT_STREAM, HYPE_GROUP),
    ]
    if chat:
        groups.append((CHAT_REPLAY_STREAM, CHAT_GROUP))
    return [*groups, *TRIGGER_GROUPS]


async def check_health(http: httpx.AsyncClient) -> None:
    try:
        response = await http.get("/health")
    except httpx.HTTPError as exc:
        raise NotReadyError(
            f"the API at {http.base_url} isn't reachable ({type(exc).__name__}); "
            "start the stack with `just dev`"
        ) from exc
    if response.status_code != 200:
        checks = response.json().get("checks", {}) if response.content else {}
        failing = ", ".join(f"{name}: {state}" for name, state in checks.items() if state != "ok")
        raise NotReadyError(f"the API reports it is unhealthy ({failing or response.status_code})")


async def check_groups(redis: Redis, groups: Sequence[tuple[str, str]]) -> None:
    problems: list[str] = []
    for stream, group in groups:
        try:
            consumers = await redis.xinfo_consumers(stream, group)
        except ResponseError:
            problems.append(f"nothing has ever consumed {stream} as {group!r}")
            continue
        if not any(int(c["idle"]) <= CONSUMER_FRESH_MS for c in consumers):
            problems.append(f"no live consumer for {group!r} on {stream}")
    if problems:
        raise NotReadyError(
            "the workers aren't running: " + "; ".join(problems) + ". Start them with `just dev`."
        )


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def fetch_moments(http: httpx.AsyncClient, stream_pk: str, token: str) -> list[MomentRecord]:
    records: list[MomentRecord] = []
    cursor: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": TIMELINE_PAGE}
        if cursor:
            params["cursor"] = cursor
        response = await http.get(
            f"/v1/streams/{stream_pk}/timeline", params=params, headers=_bearer(token)
        )
        response.raise_for_status()
        page = _Timeline.model_validate(response.json())
        records += [
            MomentRecord(
                id=m.id,
                start=m.stream_time_start,
                end=m.stream_time_end,
                kind=m.kind,
                title=m.title,
                detail=m.detail,
                quotes=[e.quote for e in m.evidence],
            )
            for m in page.items
        ]
        cursor = page.next_cursor
        if cursor is None:
            return records


async def fetch_hype(
    http: httpx.AsyncClient, stream_pk: str, token: str, duration_s: float | None = None
) -> HypeCollected:
    points: dict[float, HypeRecord] = {}
    span_start = 0.0
    while True:
        params: dict[str, float] = {}
        if duration_s is not None:
            params = {"from": span_start, "to": min(span_start + HYPE_SPAN_S, duration_s)}
        response = await http.get(
            f"/v1/streams/{stream_pk}/hype", params=params, headers=_bearer(token)
        )
        if response.status_code == 404 and _error_code(response) != "STREAM_NOT_FOUND":
            return HypeCollected(
                available=False, reason="this API has no /hype endpoint (hype meter not built)"
            )
        response.raise_for_status()
        for record in _Hype.model_validate(response.json()).items:
            points[record.window_start] = record
        span_start += HYPE_SPAN_S
        if duration_s is None or span_start >= duration_s:
            return HypeCollected(
                available=True, points=sorted(points.values(), key=lambda p: p.window_start)
            )


def _error_code(response: httpx.Response) -> str | None:
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return str(code)


def hype_complete(
    *, available: bool, duration_s: float, points: Sequence[HypeRecord], hype: HypeSettings
) -> bool:
    width = hype.window_seconds
    if not available or duration_s < width * hype.warmup_windows:
        return True
    last_window_end = math.floor(duration_s / width) * width
    return any(p.window_end >= last_window_end for p in points)


def _entry_id(value: str | bytes) -> tuple[int, int]:
    text = value.decode() if isinstance(value, bytes) else value
    millis, _, sequence = text.partition("-")
    return int(millis), int(sequence or 0)


async def stream_heads(redis: Redis, groups: Sequence[tuple[str, str]]) -> dict[str, str]:
    heads = {}
    for stream, _ in groups:
        head = (await redis.xinfo_stream(stream))["last-generated-id"]
        heads[stream] = head.decode() if isinstance(head, bytes) else head
    return heads


async def groups_passed(
    redis: Redis, groups: Sequence[tuple[str, str]], heads: dict[str, str]
) -> bool:
    for stream, group in groups:
        head = heads[stream]
        for info in await redis.xinfo_groups(stream):
            name = info["name"]
            if (name.decode() if isinstance(name, bytes) else name) != group:
                continue
            if _entry_id(info["last-delivered-id"]) < _entry_id(head):
                return False
        if await redis.xpending_range(stream, group, min="-", max=head, count=1):
            return False
    return True


async def create_triggers(
    http: httpx.AsyncClient, stream_pk: str, token: str, labels: Sequence[TriggerLabel]
) -> list[TriggerRecord]:
    headers = _bearer(token)
    records = []
    for label in labels:
        response = await http.post(
            f"/v1/streams/{stream_pk}/triggers",
            json={"text": label.text},
            headers=headers,
            timeout=COMPILE_TIMEOUT_S,
        )
        code = _error_code(response) if response.is_error else None
        if code in NOT_CREATABLE:
            message = response.json()["error"]["message"]
            records.append(
                TriggerRecord(label_id=label.id, text=label.text, error=f"{code}: {message}")
            )
            continue
        _raise_for_api_error(response)
        created = response.json()
        activated = await http.patch(
            f"/v1/triggers/{created['id']}", json={"status": "active"}, headers=headers
        )
        _raise_for_api_error(activated)
        records.append(
            TriggerRecord(
                label_id=label.id,
                trigger_id=created["id"],
                text=label.text,
                compiled=created["compiled"],
                compiler_version=created["compiler_version"],
            )
        )
    return records


def _raise_for_api_error(response: httpx.Response) -> None:
    if response.is_error:
        raise NotReadyError(
            f"the API refused {response.request.method} {response.request.url.path} with "
            f"{response.status_code} {_error_code(response)}"
        )


async def fetch_alerts(http: httpx.AsyncClient, stream_pk: str, token: str) -> list[AlertRecord]:
    records: list[AlertRecord] = []
    cursor: str | None = None
    while True:
        params: dict[str, str | int] = {"stream_id": stream_pk, "limit": ALERT_PAGE}
        if cursor:
            params["cursor"] = cursor
        response = await http.get("/v1/alerts", params=params, headers=_bearer(token))
        _raise_for_api_error(response)
        page = response.json()
        records += [AlertRecord.model_validate(item) for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            return sorted(records, key=lambda a: a.stream_time)
