import asyncio
import uuid
from collections.abc import AsyncIterator, Iterable, Sequence
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import CaptureEnded, TranscriptChunk
from stakeout_shared.bus import CAPTURE_ENDED, PERCEPTION_TRANSCRIPT, publish
from stakeout_shared.db import CaptureSession, ModelCall, Stream, Summary
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models, ModelUnavailableError
from stakeout_shared.models.base import Completion, Message, ProviderError, Usage
from stakeout_shared.models.config import load_models_file, resolve_roles
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_understanding.common import NotReadyError, StreamNotRegisteredError
from stakeout_understanding.notes import (
    NOTES_PROMPT,
    NOTES_ROLE,
    MinuteNotes,
    consume_notes,
)

pytestmark = pytest.mark.integration

STREAM_ID = "yt:abc123"
CAPTURE_ID = "cap-1"


class FakeChat:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str]] = []
        self.failures: list[Exception] = []

    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        self.calls.append((system, messages[-1]["content"]))
        if self.failures:
            raise self.failures.pop(0)
        return Completion(f"  Note {len(self.calls)}\n about the minute. ", Usage(400, 30))

    async def aclose(self) -> None:
        pass


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
async def stream_pk(database: AsyncEngine) -> uuid.UUID:
    async with database.begin() as conn:
        pk = await conn.scalar(
            insert(Stream)
            .values(stream_id=STREAM_ID, platform="youtube", url="https://x", status="live")
            .returning(Stream.id)
        )
        assert isinstance(pk, uuid.UUID)
        await conn.execute(
            insert(CaptureSession).values(id=CAPTURE_ID, stream_id=pk, source="server")
        )
    return pk


@pytest.fixture
def chat() -> FakeChat:
    return FakeChat()


@pytest.fixture
def notes(database: AsyncEngine, chat: FakeChat) -> MinuteNotes:
    models_file = load_models_file()
    chains = resolve_roles(models_file, "local", {}, [NOTES_ROLE])
    return MinuteNotes(database, Models(chains, models_file, {"ollama": chat}, database))


def start(seq: int, offset: float = 0.0) -> float:
    return offset + seq * 5.0


async def store(
    database: AsyncEngine,
    stream_pk: uuid.UUID,
    seqs: Iterable[int],
    *,
    offset: float = 0.0,
    speech: bool = True,
) -> None:
    async with database.begin() as conn:
        for seq in seqs:
            await conn.execute(
                insert(TranscriptRow).values(
                    stream_id=stream_pk,
                    capture_id=CAPTURE_ID,
                    seq=seq,
                    stream_time_start=start(seq, offset),
                    stream_time_end=start(seq, offset) + 5.0,
                    text=f"words {seq}" if speech else "",
                    has_speech=speech,
                )
            )


def chunk(seq: int, offset: float = 0.0) -> TranscriptChunk:
    return TranscriptChunk(
        stream_id=STREAM_ID,
        capture_id=CAPTURE_ID,
        seq=seq,
        stream_time_start=start(seq, offset),
        stream_time_end=start(seq, offset) + 5.0,
        text=f"words {seq}",
        has_speech=True,
        created_at="2026-12-09T00:00:00Z",
    )


def ended(last_seq: int | None) -> CaptureEnded:
    return CaptureEnded(
        stream_id=STREAM_ID, capture_id=CAPTURE_ID, last_seq=last_seq, reason="stream_ended"
    )


async def end_session(database: AsyncEngine, last_seq: int, capture_id: str = CAPTURE_ID) -> None:
    async with database.begin() as conn:
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.id == capture_id)
            .values(ended_at=func.now(), ended_reason="stream_ended", last_seq=last_seq)
        )


async def summaries(database: AsyncEngine) -> list[Any]:
    async with database.connect() as conn:
        return list((await conn.execute(select(Summary).order_by(Summary.range_start))).all())


async def model_calls(database: AsyncEngine) -> list[Any]:
    async with database.connect() as conn:
        return list((await conn.execute(select(ModelCall))).all())


async def test_the_first_chunk_of_the_next_minute_closes_the_minute(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(13))
    for seq in range(12):
        await notes.on_chunk(chunk(seq))
    assert chat.calls == []

    await notes.on_chunk(chunk(12))

    [(system, prompt)] = chat.calls
    assert system == NOTES_PROMPT.system
    lines = [f"[0:00:{seq * 5:02}] words {seq}" for seq in range(12)]
    assert prompt == '<transcript untrusted="true">\n' + "\n".join(lines) + "\n</transcript>"
    [note] = await summaries(database)
    [call] = await model_calls(database)
    assert (note.stream_id, note.capture_id, note.level) == (stream_pk, CAPTURE_ID, "minute")
    assert (note.range_start, note.range_end) == (0.0, 60.0)
    assert (note.text, note.has_speech, note.model_call_id) == (
        "Note 1 about the minute.",
        True,
        call.id,
    )
    assert (call.role, call.prompt_version, call.stream_id) == ("notes", "notes@1", stream_pk)


async def test_minutes_follow_stream_time_not_seq(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    offset = 3637.0
    await store(database, stream_pk, range(6), offset=offset)
    for seq in range(6):
        await notes.on_chunk(chunk(seq, offset))

    [(_, prompt)] = chat.calls
    assert "[1:00:37] words 0" in prompt
    assert "[1:00:57] words 4" in prompt
    assert "words 5" not in prompt
    [note] = await summaries(database)
    assert (note.range_start, note.range_end) == (3600.0, 3660.0)


async def test_a_redelivered_chunk_makes_no_second_model_call(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(13))
    await notes.on_chunk(chunk(12))
    await notes.on_chunk(chunk(12))

    assert len(chat.calls) == 1
    assert len(await summaries(database)) == 1
    assert len(await model_calls(database)) == 1


async def test_a_minute_missing_a_chunk_is_not_ready_until_it_arrives(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, [*range(7), *range(8, 13)])

    with pytest.raises(NotReadyError, match=r"missing seqs \[7\]"):
        await notes.on_chunk(chunk(12))
    assert chat.calls == []
    assert await summaries(database) == []

    await store(database, stream_pk, [7])
    await notes.on_chunk(chunk(12))
    assert len(await summaries(database)) == 1
    assert "words 7" in chat.calls[0][1]


async def test_a_previous_chunk_stored_late_is_waited_for(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, [*range(11), 12])

    with pytest.raises(NotReadyError, match="seq 11 has no transcript yet"):
        await notes.on_chunk(chunk(12))

    await store(database, stream_pk, [11])
    await notes.on_chunk(chunk(11))
    assert chat.calls == []
    await notes.on_chunk(chunk(12))
    [note] = await summaries(database)
    assert note.range_start == 0.0
    assert "words 11" in chat.calls[0][1]


async def test_a_minute_missing_its_first_chunk_is_not_ready(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, [*range(12), *range(13, 25)])

    with pytest.raises(NotReadyError, match="may start at the missing seq 12"):
        await notes.on_chunk(chunk(24))
    assert chat.calls == []


async def test_a_silent_minute_is_stored_empty_without_a_model_call(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(13), speech=False)
    await notes.on_chunk(chunk(12))

    assert chat.calls == []
    assert await model_calls(database) == []
    [note] = await summaries(database)
    assert (note.text, note.has_speech, note.model_call_id) == ("", False, None)


async def test_speech_in_one_chunk_is_enough_for_a_note(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, [*range(5), *range(6, 13)], speech=False)
    await store(database, stream_pk, [5])
    await notes.on_chunk(chunk(12))

    [(_, prompt)] = chat.calls
    assert prompt == '<transcript untrusted="true">\n[0:00:25] words 5\n</transcript>'
    [note] = await summaries(database)
    assert note.has_speech


async def test_capture_ended_flushes_the_last_open_minute(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(16))
    await notes.on_chunk(chunk(12))

    await notes.on_capture_ended(ended(15))
    await notes.on_capture_ended(ended(15))

    assert len(chat.calls) == 2
    assert "words 11" not in chat.calls[1][1]
    assert "[0:01:15] words 15" in chat.calls[1][1]
    first, last = await summaries(database)
    assert (first.range_start, last.range_start, last.range_end) == (0.0, 60.0, 120.0)
    assert last.text == "Note 2 about the minute."


async def test_capture_ended_waits_for_the_last_transcript(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))

    with pytest.raises(NotReadyError, match="last seq 3 has no transcript yet"):
        await notes.on_capture_ended(ended(3))

    await store(database, stream_pk, [3])
    await notes.on_capture_ended(ended(3))
    [note] = await summaries(database)
    assert note.range_start == 0.0


async def test_the_last_chunk_flushes_the_minute_when_the_capture_ended_before_it_arrived(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(15))
    await end_session(database, 15)
    with pytest.raises(NotReadyError, match="last seq 15 has no transcript yet"):
        await notes.on_capture_ended(ended(15))

    await store(database, stream_pk, [15])
    await notes.on_chunk(chunk(15))
    await notes.on_chunk(chunk(15))
    await notes.on_capture_ended(ended(15))

    assert len(chat.calls) == 1
    assert [s.range_start for s in await summaries(database)] == [60.0]


async def test_a_chunk_before_the_session_ends_does_not_flush_and_the_ending_does(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(16))
    await notes.on_chunk(chunk(15))
    assert chat.calls == []

    await end_session(database, 15)
    await notes.on_capture_ended(ended(15))
    await notes.on_chunk(chunk(15))

    assert len(chat.calls) == 1


async def test_a_restarted_capture_gets_its_own_note_for_the_same_minute(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    await end_session(database, 2)
    await notes.on_capture_ended(ended(2))
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(id="cap-2", stream_id=stream_pk, source="server")
        )
        await conn.execute(
            insert(TranscriptRow).values(
                stream_id=stream_pk,
                capture_id="cap-2",
                seq=0,
                stream_time_start=20.0,
                stream_time_end=25.0,
                text="after the restart",
                has_speech=True,
            )
        )
    await end_session(database, 0, "cap-2")
    await notes.on_capture_ended(
        CaptureEnded(stream_id=STREAM_ID, capture_id="cap-2", last_seq=0, reason="stream_ended")
    )

    first, second = await summaries(database)
    assert (first.capture_id, second.capture_id) == (CAPTURE_ID, "cap-2")
    assert len(chat.calls) == 2


async def test_a_capture_that_published_nothing_has_nothing_to_flush(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await notes.on_capture_ended(ended(None))
    assert await summaries(database) == []


async def test_a_failed_model_call_stores_nothing_for_the_retry(
    notes: MinuteNotes, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(13))
    chat.failures.append(ProviderError("ollama 500: boom"))

    with pytest.raises(ModelUnavailableError):
        await notes.on_chunk(chunk(12))
    assert await summaries(database) == []

    await notes.on_chunk(chunk(12))
    [note] = await summaries(database)
    assert note.text == "Note 2 about the minute."


async def test_a_chunk_for_an_unregistered_stream_fails(
    notes: MinuteNotes, database: AsyncEngine
) -> None:
    with pytest.raises(StreamNotRegisteredError):
        await notes.on_chunk(chunk(12))


async def test_the_bus_retries_a_not_ready_minute_and_dedupes_replayed_messages(
    notes: MinuteNotes,
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    stream_pk: uuid.UUID,
    chat: FakeChat,
) -> None:
    bus = settings.bus.model_copy(update={"claim_idle_seconds": 0.2})
    await store(database, stream_pk, [*range(11), *range(12, 16)])
    for seq in range(16):
        msg_id = f"{STREAM_ID}:{CAPTURE_ID}:{seq}:transcript"
        for _ in range(2):
            await publish(redis, PERCEPTION_TRANSCRIPT, "TranscriptChunk", msg_id, chunk(seq), bus)
    for _ in range(2):
        await publish(redis, CAPTURE_ENDED, "CaptureEnded", f"{CAPTURE_ID}:ended", ended(15), bus)

    stop = asyncio.Event()
    loop = asyncio.create_task(
        consume_notes(redis, notes, settings.model_copy(update={"bus": bus}), stop, "test")
    )
    await asyncio.sleep(0.5)
    assert await summaries(database) == []
    assert chat.calls == []
    await store(database, stream_pk, [11])
    for _ in range(100):
        if len(await summaries(database)) == 2:
            break
        await asyncio.sleep(0.05)
    for _ in range(100):
        pending = [
            (await redis.xpending(stream, "understanding"))["pending"]
            for stream in (PERCEPTION_TRANSCRIPT, CAPTURE_ENDED)
        ]
        if pending == [0, 0]:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await loop

    assert pending == [0, 0]
    first, last = await summaries(database)
    assert (first.range_start, last.range_start) == (0.0, 60.0)
    assert len(chat.calls) == 2
    assert "words 11" in next(p for _, p in chat.calls if "words 0" in p)
    assert await redis.xlen("stakeout.understanding.dlq") == 0
