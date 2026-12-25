import asyncio
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import CaptureEnded, TranscriptChunk
from stakeout_contracts import Moment as MomentMessage
from stakeout_shared.bus import UNDERSTANDING_MOMENT, publish
from stakeout_shared.db import SUMMARY_MINUTE, FuserRun, Moment, Stream, Summary
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models
from stakeout_shared.settings import BusSettings, Settings
from stakeout_understanding.common import (
    STAGE,
    StreamNotRegisteredError,
    clock,
    consume_chunks_and_endings,
    ended_last_seq,
    get_chunk,
    load_prompt,
    require_seqs,
    stream_pk,
    transcript_lines,
)

FUSER_ROLE = "fuser"
GROUP = f"{STAGE}-moments"
WINDOW_SEQS = 3
LOOKBACK_SEQS = 12
RECENT_MOMENT_SECONDS = 300.0
EXTEND_WITHIN_SECONDS = 60.0
MAX_MOMENT_SECONDS = 180.0
FUSER_TOKENS = 1500
KNOWN_KINDS = frozenset({"statement", "announcement", "appearance", "reaction", "scene"})

log = structlog.get_logger("stakeout.understanding.fuser")

FUSER_PROMPT = load_prompt(Path(__file__).with_name("fuser.md"))


class Quote(BaseModel):
    seq: int
    quote: str


class Action(BaseModel):
    action: str
    kind: str | None = None
    title: str | None = None
    detail: str | None = None
    evidence: list[Quote] = Field(default_factory=list)
    confidence: float | None = None
    start_seq: int | None = None
    end_seq: int | None = None
    moment_id: str | None = None


class FuserOutput(BaseModel):
    actions: list[Action]


@dataclass(frozen=True)
class NewMoment:
    start: float
    end: float
    kind: str
    title: str
    detail: str
    evidence: list[dict[str, Any]]
    confidence: float


@dataclass(frozen=True)
class Extension:
    moment_id: uuid.UUID
    end: float
    title: str | None
    detail: str | None
    evidence: list[dict[str, Any]]
    confidence: float | None


@dataclass(frozen=True)
class MomentState:
    id: uuid.UUID
    end: float
    title: str
    detail: str
    evidence: list[dict[str, Any]]
    confidence: float


def window_bounds(last_seq: int) -> tuple[int, int]:
    return last_seq - last_seq % WINDOW_SEQS, last_seq


def _words(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", "", text.casefold()).split())


def quoted(chunks: Mapping[int, TranscriptRow], seq: int, quote: str) -> bool:
    chunk = chunks.get(seq)
    needle = _words(quote)
    return chunk is not None and bool(needle) and needle in _words(chunk.text)


def moment_aliases(moments: Sequence[Moment]) -> dict[str, Moment]:
    return {f"m{i}": m for i, m in enumerate(moments, 1)}


def _extendable(moment: Moment, window_end: float) -> bool:
    # Measured to the window's end, so that no extension can take a moment past the limit.
    return (
        moment.stream_time_end >= window_end - EXTEND_WITHIN_SECONDS
        and window_end - moment.stream_time_start <= MAX_MOMENT_SECONDS
    )


def build_prompt(
    stream: Stream,
    moments: Sequence[Moment],
    note: Summary | None,
    lookback: Sequence[TranscriptRow],
    window: Sequence[TranscriptRow],
) -> str:
    window_end = window[-1].stream_time_end
    recent = [
        f"- {alias} kind={m.kind} {clock(m.stream_time_start)}-{clock(m.stream_time_end)} "
        f"{m.title!r}"
        + (" (extendable)" if _extendable(m, window_end) else " (finished)")
        + (f": {m.detail}" if m.detail else "")
        for alias, m in moment_aliases(moments).items()
    ]
    first_seq = (lookback or window)[0].seq
    note_text = (
        f"{clock(note.range_start)}-{clock(note.range_end)}: {note.text}"
        if note and note.has_speech
        else "none yet"
    )
    earlier = transcript_lines(lookback, with_seq=True)
    new = transcript_lines(window, with_seq=True)
    return (
        f"Stream: {stream.title or 'untitled'} ({stream.url})\n\n"
        "Moments from the last few minutes:\n" + ("\n".join(recent) or "none yet") + "\n\n"
        f"An extend may end on seq {first_seq} to {window[-1].seq}.\n\n"
        f"Latest minute note: {note_text}\n\n"
        f'<transcript untrusted="true" part="earlier">\n{earlier}\n</transcript>\n\n'
        f'<transcript untrusted="true" part="new">\n{new}\n</transcript>'
    )


def _clamp(value: float) -> float:
    return min(1.0, max(0.0, value))


def _evidence(
    chunks: Mapping[int, TranscriptRow], capture_id: str, items: Sequence[Quote]
) -> list[dict[str, Any]]:
    kept = []
    for item in items:
        if not quoted(chunks, item.seq, item.quote):
            log.info("fuser.evidence_dropped", seq=item.seq)
            continue
        kept.append(
            {
                "type": "transcript",
                "capture_id": capture_id,
                "seq": item.seq,
                "stream_time": chunks[item.seq].stream_time_start,
                "quote": item.quote.strip(),
            }
        )
    return kept


def validate_actions(
    actions: Sequence[Action],
    *,
    chunks: Mapping[int, TranscriptRow],
    capture_id: str,
    extendable: Mapping[str, MomentState],
) -> tuple[list[NewMoment], list[Extension]]:
    creates: list[NewMoment] = []
    extensions: list[Extension] = []
    for action in actions:
        reason = None
        if action.action == "create":
            created = _create(action, chunks, capture_id)
            if isinstance(created, NewMoment):
                creates.append(created)
            else:
                reason = created
        elif action.action == "extend":
            extended = _extend(action, chunks, capture_id, extendable)
            if isinstance(extended, Extension):
                extensions.append(extended)
            else:
                reason = extended
        else:
            log.info("fuser.unknown_action", action=action.action)
            reason = "unknown action"
        if reason:
            log.info(
                "fuser.action_dropped",
                action=action.action,
                moment_id=action.moment_id,
                end_seq=action.end_seq,
                reason=reason,
            )
    return creates, extensions


def _create(
    action: Action, chunks: Mapping[int, TranscriptRow], capture_id: str
) -> NewMoment | str:
    if not (action.kind and action.title and action.confidence is not None):
        return "create is missing kind, title or confidence"
    start, end = action.start_seq, action.end_seq
    if start is None or end is None or start > end or start not in chunks or end not in chunks:
        return "seq range is outside the window and lookback"
    evidence = _evidence(chunks, capture_id, action.evidence)
    if not evidence:
        return "no evidence quote matches the transcript"
    if action.kind not in KNOWN_KINDS:
        log.info("fuser.unknown_kind", kind=action.kind)
    return NewMoment(
        start=chunks[start].stream_time_start,
        end=chunks[end].stream_time_end,
        kind=action.kind,
        title=action.title.strip(),
        detail=(action.detail or "").strip(),
        evidence=evidence,
        confidence=_clamp(action.confidence),
    )


def _extend(
    action: Action,
    chunks: Mapping[int, TranscriptRow],
    capture_id: str,
    extendable: Mapping[str, MomentState],
) -> Extension | str:
    alias = re.match(r"m\d+", action.moment_id or "")
    target = extendable.get(alias.group()) if alias else None
    if target is None:
        return "moment is unknown or no longer extendable"
    end_seq = max(chunks) if action.end_seq is None else action.end_seq
    if end_seq not in chunks:
        return "seq range is outside the window and lookback"
    return Extension(
        moment_id=target.id,
        end=chunks[end_seq].stream_time_end,
        title=(action.title or "").strip() or None,
        detail=(action.detail or "").strip() or None,
        evidence=_evidence(chunks, capture_id, action.evidence),
        confidence=None if action.confidence is None else _clamp(action.confidence),
    )


def apply_extension(state: MomentState, extension: Extension) -> MomentState:
    return MomentState(
        id=state.id,
        end=max(state.end, extension.end),
        title=extension.title or state.title,
        detail=extension.detail or state.detail,
        evidence=[*state.evidence, *extension.evidence],
        confidence=state.confidence if extension.confidence is None else extension.confidence,
    )


class Fuser:
    def __init__(self, engine: AsyncEngine, models: Models, redis: Redis, bus: BusSettings) -> None:
        self.engine = engine
        self.models = models
        self.redis = redis
        self.bus = bus

    async def on_chunk(self, chunk: TranscriptChunk) -> None:
        closes_window = chunk.seq % WINDOW_SEQS == WINDOW_SEQS - 1
        if closes_window or await ended_last_seq(self.engine, chunk.capture_id) == chunk.seq:
            await self._window(chunk.stream_id, chunk.capture_id, chunk.seq)

    async def on_capture_ended(self, ended: CaptureEnded) -> None:
        if ended.last_seq is None or ended.last_seq % WINDOW_SEQS == WINDOW_SEQS - 1:
            return
        stream = await stream_pk(self.engine, ended.stream_id)
        if await get_chunk(self.engine, stream, ended.capture_id, ended.last_seq) is None:
            log.info("fuser.flush_deferred", capture_id=ended.capture_id, seq=ended.last_seq)
            return
        await self._window(ended.stream_id, ended.capture_id, ended.last_seq)

    async def _window(self, stream_id: str, capture_id: str, last_seq: int) -> None:
        first_seq = window_bounds(last_seq)[0]
        with structlog.contextvars.bound_contextvars(
            capture_id=capture_id, window_last_seq=last_seq
        ):
            async with AsyncSession(self.engine) as db:
                stream = await db.scalar(select(Stream).where(Stream.stream_id == stream_id))
                if stream is None:
                    raise StreamNotRegisteredError(f"stream {stream_id!r} has no streams row")
                lookback_first = max(0, first_seq - LOOKBACK_SEQS)
                if await self._has_run(db, stream.id, capture_id, last_seq):
                    log.info("fuser.already_run")
                    # The run may have committed and then died before publishing.
                    await self._publish(stream, capture_id, lookback_first)
                    return
                rows = list(
                    await db.scalars(
                        select(TranscriptRow)
                        .where(
                            TranscriptRow.stream_id == stream.id,
                            TranscriptRow.capture_id == capture_id,
                            TranscriptRow.seq >= lookback_first,
                            TranscriptRow.seq <= last_seq,
                        )
                        .order_by(TranscriptRow.seq)
                    )
                )
                chunks = {c.seq: c for c in rows}
                require_seqs(
                    [chunks[s] for s in sorted(chunks) if s >= first_seq],
                    first_seq,
                    last_seq,
                    "window",
                )
                window = [chunks[s] for s in range(first_seq, last_seq + 1)]
                lookback = [c for c in rows if c.seq < first_seq]
                if not any(c.has_speech for c in window):
                    await self._record(stream.id, capture_id, last_seq, None, [], [], {})
                    log.info("fuser.silent")
                    return
                window_end = window[-1].stream_time_end
                moments = list(
                    await db.scalars(
                        select(Moment)
                        .where(
                            Moment.stream_id == stream.id,
                            Moment.stream_time_end
                            >= window[0].stream_time_start - RECENT_MOMENT_SECONDS,
                        )
                        .order_by(Moment.stream_time_start, Moment.id)
                    )
                )
                note = await db.scalar(
                    select(Summary)
                    .where(
                        Summary.stream_id == stream.id,
                        Summary.level == SUMMARY_MINUTE,
                        Summary.range_end <= window[0].stream_time_start,
                    )
                    .order_by(Summary.range_start.desc())
                    .limit(1)
                )
                prompt = build_prompt(stream, moments, note, lookback, window)
                extendable = {
                    alias: MomentState(
                        m.id, m.stream_time_end, m.title, m.detail, list(m.evidence), m.confidence
                    )
                    for alias, m in moment_aliases(moments).items()
                    if _extendable(m, window_end)
                }
            result = await self.models.generate_structured(
                FUSER_ROLE,
                prompt,
                FuserOutput,
                system=FUSER_PROMPT.system,
                prompt_version=FUSER_PROMPT.ref,
                stream_id=stream.id,
                max_tokens=FUSER_TOKENS,
            )
            creates, extensions = validate_actions(
                result.value.actions, chunks=chunks, capture_id=capture_id, extendable=extendable
            )
            written = await self._record(
                stream.id,
                capture_id,
                last_seq,
                result.model_call_id,
                creates,
                extensions,
                extendable,
            )
            if written:
                await self._publish(stream, capture_id, lookback_first, written)
            log.info(
                "fuser.lost_race" if written is None else "fuser.written",
                actions=len(result.value.actions),
                created=len(creates),
                extended=len(extensions),
            )

    async def _publish(
        self,
        stream: Stream,
        capture_id: str,
        first_seq: int,
        moment_ids: Sequence[uuid.UUID] | None = None,
    ) -> None:
        # A moment doesn't store its end seq, but its end time is a chunk's.
        query = (
            select(Moment, TranscriptRow.seq)
            .join(
                TranscriptRow,
                (TranscriptRow.stream_id == Moment.stream_id)
                & (TranscriptRow.stream_time_end == Moment.stream_time_end),
            )
            .where(
                Moment.stream_id == stream.id,
                TranscriptRow.capture_id == capture_id,
                TranscriptRow.seq >= first_seq,
            )
            .order_by(Moment.stream_time_start, Moment.id)
        )
        if moment_ids is not None:
            query = query.where(Moment.id.in_(moment_ids))
        async with AsyncSession(self.engine) as db:
            found = list(await db.execute(query))
        for moment, end_seq in found:
            await publish(
                self.redis,
                UNDERSTANDING_MOMENT,
                "Moment",
                f"{moment.id}:{end_seq}",
                MomentMessage(
                    moment_id=str(moment.id),
                    stream_id=stream.stream_id,
                    stream_time_start=moment.stream_time_start,
                    stream_time_end=moment.stream_time_end,
                    kind=moment.kind,
                    title=moment.title,
                    created_at=moment.created_at,
                ),
                self.bus,
            )

    async def _has_run(
        self, db: AsyncSession, stream_pk: uuid.UUID, capture_id: str, last_seq: int
    ) -> bool:
        found = await db.scalar(
            select(FuserRun.id).where(
                FuserRun.stream_id == stream_pk,
                FuserRun.capture_id == capture_id,
                FuserRun.window_last_seq == last_seq,
            )
        )
        return found is not None

    async def _record(
        self,
        stream_pk: uuid.UUID,
        capture_id: str,
        last_seq: int,
        model_call_id: uuid.UUID | None,
        creates: Sequence[NewMoment],
        extensions: Sequence[Extension],
        extendable: Mapping[str, MomentState],
    ) -> list[uuid.UUID] | None:
        async with self.engine.begin() as conn:
            run_id = await conn.scalar(
                insert(FuserRun)
                .values(
                    stream_id=stream_pk,
                    capture_id=capture_id,
                    window_last_seq=last_seq,
                    model_call_id=model_call_id,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        FuserRun.stream_id,
                        FuserRun.capture_id,
                        FuserRun.window_last_seq,
                    ]
                )
                .returning(FuserRun.id)
            )
            if run_id is None:
                return None
            written = []
            for moment in creates:
                moment_id = await conn.scalar(
                    insert(Moment)
                    .values(
                        stream_id=stream_pk,
                        stream_time_start=moment.start,
                        stream_time_end=moment.end,
                        kind=moment.kind,
                        title=moment.title,
                        detail=moment.detail,
                        evidence=moment.evidence,
                        confidence=moment.confidence,
                        fuser_run_id=run_id,
                    )
                    .returning(Moment.id)
                )
                assert moment_id is not None
                written.append(moment_id)
            states = {state.id: state for state in extendable.values()}
            for extension in extensions:
                states[extension.moment_id] = apply_extension(
                    states[extension.moment_id], extension
                )
            for moment_id in {e.moment_id for e in extensions}:
                state = states[moment_id]
                await conn.execute(
                    update(Moment)
                    .where(Moment.id == moment_id, Moment.stream_id == stream_pk)
                    .values(
                        stream_time_end=state.end,
                        title=state.title,
                        detail=state.detail,
                        evidence=state.evidence,
                        confidence=state.confidence,
                    )
                )
                written.append(moment_id)
        return written


async def consume_moments(
    redis: Redis, fuser: Fuser, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await consume_chunks_and_endings(
        redis,
        settings,
        stop,
        consumer,
        group=GROUP,
        on_chunk=fuser.on_chunk,
        on_ended=fuser.on_capture_ended,
    )
