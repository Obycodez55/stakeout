import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import CaptureEnded, TranscriptChunk
from stakeout_contracts import Moment as MomentMessage
from stakeout_shared.bus import (
    CAPTURE_ENDED,
    PERCEPTION_TRANSCRIPT,
    UNDERSTANDING_MOMENT,
    publish,
)
from stakeout_shared.db import CaptureSession, FuserRun, ModelCall, Moment, Stream
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models, ModelUnavailableError
from stakeout_shared.models.base import Completion, Message, ProviderError, Usage
from stakeout_shared.models.config import load_models_file, resolve_roles
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_understanding.common import NotReadyError, StreamNotRegisteredError
from stakeout_understanding.fuser import (
    FUSER_PROMPT,
    FUSER_ROLE,
    GROUP,
    Fuser,
    NewMoment,
    consume_moments,
)

pytestmark = pytest.mark.integration

STREAM_ID = "yt:abc123"
CAPTURE_ID = "cap-1"


class FakeChat:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str]] = []
        self.script: list[Any] = []
        self.respond: Callable[[str], dict[str, Any]] | None = None
        self.delay = 0.0

    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        self.calls.append((system, messages[-1]["content"]))
        await asyncio.sleep(self.delay)
        if self.respond:
            answer: Any = self.respond(messages[-1]["content"])
        else:
            answer = self.script.pop(0) if self.script else {"actions": []}
        if isinstance(answer, Exception):
            raise answer
        return Completion(json.dumps(answer), Usage(900, 80))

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
def fuser(database: AsyncEngine, chat: FakeChat, redis: Any, settings: Settings) -> Fuser:
    models_file = load_models_file()
    chains = resolve_roles(models_file, "local", {}, [FUSER_ROLE])
    models = Models(chains, models_file, {"ollama": chat}, database)
    return Fuser(database, models, redis, settings.bus)


def start(seq: int) -> float:
    return seq * 5.0


async def store(
    database: AsyncEngine, stream_pk: uuid.UUID, seqs: Iterable[int], *, speech: bool = True
) -> None:
    async with database.begin() as conn:
        for seq in seqs:
            await conn.execute(
                insert(TranscriptRow).values(
                    stream_id=stream_pk,
                    capture_id=CAPTURE_ID,
                    seq=seq,
                    stream_time_start=start(seq),
                    stream_time_end=start(seq) + 5.0,
                    text=f"words {seq}" if speech else "",
                    has_speech=speech,
                )
            )


def chunk(seq: int) -> TranscriptChunk:
    return TranscriptChunk(
        stream_id=STREAM_ID,
        capture_id=CAPTURE_ID,
        seq=seq,
        stream_time_start=start(seq),
        stream_time_end=start(seq) + 5.0,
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


def create(seq: int = 1, **fields: Any) -> dict[str, Any]:
    return {
        "action": "create",
        "kind": "announcement",
        "title": "Big news",
        "detail": "They announced something.",
        "evidence": [{"seq": seq, "quote": f"words {seq}"}],
        "confidence": 0.8,
        "start_seq": seq,
        "end_seq": seq,
        **fields,
    }


async def rows(database: AsyncEngine, table: Any) -> list[Any]:
    async with database.connect() as conn:
        return list((await conn.execute(select(table))).all())


async def moments(database: AsyncEngine) -> list[Any]:
    async with database.connect() as conn:
        return list(
            (await conn.execute(select(Moment).order_by(Moment.stream_time_start, Moment.id))).all()
        )


async def test_the_window_runs_when_its_third_chunk_arrives(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    chat.script.append({"actions": [create(1)]})
    await fuser.on_chunk(chunk(0))
    await fuser.on_chunk(chunk(1))
    assert chat.calls == []

    await fuser.on_chunk(chunk(2))

    [(system, prompt)] = chat.calls
    assert system == FUSER_PROMPT.system
    assert '<transcript untrusted="true" part="new">' in prompt
    [call] = await rows(database, ModelCall)
    assert (call.role, call.prompt_version, call.stream_id) == ("fuser", "fuser@4", stream_pk)
    [run] = await rows(database, FuserRun)
    assert (run.stream_id, run.capture_id, run.window_last_seq) == (stream_pk, CAPTURE_ID, 2)
    assert run.model_call_id == call.id
    [moment] = await moments(database)
    assert (moment.kind, moment.title, moment.detail) == (
        "announcement",
        "Big news",
        "They announced something.",
    )
    assert (moment.stream_time_start, moment.stream_time_end, moment.confidence) == (5.0, 10.0, 0.8)
    assert moment.fuser_run_id == run.id
    assert moment.evidence == [
        {
            "type": "transcript",
            "capture_id": CAPTURE_ID,
            "seq": 1,
            "stream_time": 5.0,
            "quote": "words 1",
        }
    ]


async def test_a_redelivered_window_makes_no_second_model_call_and_no_duplicate_moments(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    chat.script.append({"actions": [create(1)]})
    await fuser.on_chunk(chunk(2))
    await fuser.on_chunk(chunk(2))

    assert len(chat.calls) == 1
    assert len(await rows(database, ModelCall)) == 1
    assert len(await rows(database, FuserRun)) == 1
    assert len(await moments(database)) == 1


async def test_two_workers_racing_on_one_window_store_it_once(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    chat.delay = 0.1
    chat.script += [{"actions": [create(1)]}, {"actions": [create(2, title="Other")]}]

    await asyncio.gather(fuser.on_chunk(chunk(2)), fuser.on_chunk(chunk(2)))

    assert len(chat.calls) == 2
    assert len(await rows(database, FuserRun)) == 1
    [moment] = await moments(database)
    assert moment.fuser_run_id == (await rows(database, FuserRun))[0].id


async def test_a_failed_moment_write_rolls_back_the_run_so_the_retry_can_write_it(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID
) -> None:
    broken = NewMoment(0.0, 5.0, "scene", "t", "d", [{"quote": object()}], 0.5)
    with pytest.raises(Exception, match="not JSON serializable"):
        await fuser._record(stream_pk, CAPTURE_ID, 2, None, [broken], [], {})
    assert await rows(database, FuserRun) == []
    assert await moments(database) == []

    good = NewMoment(0.0, 5.0, "scene", "t", "d", [], 0.5)
    assert await fuser._record(stream_pk, CAPTURE_ID, 2, None, [good], [], {})
    assert not await fuser._record(stream_pk, CAPTURE_ID, 2, None, [good], [], {})
    assert len(await rows(database, FuserRun)) == 1
    assert len(await moments(database)) == 1


async def test_an_all_silent_window_is_recorded_without_a_model_call(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3), speech=False)
    await fuser.on_chunk(chunk(2))
    await fuser.on_chunk(chunk(2))

    assert chat.calls == []
    assert await rows(database, ModelCall) == []
    [run] = await rows(database, FuserRun)
    assert run.model_call_id is None
    assert await moments(database) == []


async def test_a_window_missing_a_chunk_is_not_ready_until_it_is_stored(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, [0, 2])
    with pytest.raises(NotReadyError, match=r"missing seqs \[1\]"):
        await fuser.on_chunk(chunk(2))
    assert chat.calls == []
    assert await rows(database, FuserRun) == []

    await store(database, stream_pk, [1])
    await fuser.on_chunk(chunk(2))
    assert len(chat.calls) == 1
    assert "words 1" in chat.calls[0][1]


async def test_capture_ended_flushes_a_partial_last_window_once(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(5))
    await fuser.on_chunk(chunk(2))
    assert len(chat.calls) == 1

    await fuser.on_capture_ended(ended(3))
    await fuser.on_capture_ended(ended(3))

    assert len(chat.calls) == 2
    new = chat.calls[1][1].split('part="new"')[1]
    assert "words 3" in new
    assert "words 2" not in new
    assert sorted(r.window_last_seq for r in await rows(database, FuserRun)) == [2, 3]


async def test_capture_ended_on_a_full_window_or_nothing_adds_no_run(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    await fuser.on_capture_ended(ended(2))
    await fuser.on_capture_ended(ended(None))
    assert chat.calls == []
    assert await rows(database, FuserRun) == []


async def test_capture_ended_defers_to_the_last_transcript_without_failing(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    await fuser.on_capture_ended(ended(3))
    assert chat.calls == []
    await store(database, stream_pk, [3])
    await fuser.on_capture_ended(ended(3))
    assert len(chat.calls) == 1


async def test_the_last_chunk_flushes_a_partial_window_when_the_capture_ended_first(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    await end_session(database, 3)
    await fuser.on_capture_ended(ended(3))
    assert chat.calls == []

    await store(database, stream_pk, [3])
    await fuser.on_chunk(chunk(3))
    await fuser.on_chunk(chunk(3))
    await fuser.on_capture_ended(ended(3))

    assert len(chat.calls) == 1
    assert [r.window_last_seq for r in await rows(database, FuserRun)] == [3]


async def test_a_last_chunk_before_the_session_ends_waits_for_the_ending(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(4))
    await fuser.on_chunk(chunk(3))
    assert chat.calls == []

    await end_session(database, 3)
    await fuser.on_capture_ended(ended(3))
    await fuser.on_chunk(chunk(3))

    assert len(chat.calls) == 1


async def test_the_next_window_extends_a_recent_moment_and_sees_it_in_its_context(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(6))
    chat.script.append({"actions": [create(1)]})
    await fuser.on_chunk(chunk(2))
    [first] = await moments(database)

    chat.script.append(
        {
            "actions": [
                {
                    "action": "extend",
                    "moment_id": "m1",
                    "end_seq": 4,
                    "detail": "It went on.",
                    "evidence": [{"seq": 4, "quote": "words 4"}, {"seq": 4, "quote": "made up"}],
                    "confidence": 0.9,
                }
            ]
        }
    )
    await fuser.on_chunk(chunk(5))

    assert "- m1 kind=announcement 0:00:05-0:00:10 'Big news' (extendable)" in chat.calls[1][1]
    assert str(first.id) not in chat.calls[1][1]
    [moment] = await moments(database)
    assert moment.id == first.id
    assert (moment.stream_time_start, moment.stream_time_end) == (5.0, 25.0)
    assert (moment.title, moment.detail, moment.confidence) == ("Big news", "It went on.", 0.9)
    assert [e["seq"] for e in moment.evidence] == [1, 4]
    assert moment.updated_at >= first.updated_at


async def test_a_moment_that_ended_over_a_minute_ago_is_closed_to_extension(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(18))
    chat.script.append({"actions": [create(1)]})
    await fuser.on_chunk(chunk(2))

    chat.script.append({"actions": [{"action": "extend", "moment_id": "m1", "end_seq": 17}]})
    await fuser.on_chunk(chunk(17))

    [moment] = await moments(database)
    assert moment.stream_time_end == 10.0
    assert len(await rows(database, FuserRun)) == 2
    assert "- m1 kind=" in chat.calls[1][1]
    assert "(extendable)" not in chat.calls[1][1]


async def test_a_moment_that_has_run_three_minutes_is_closed_to_extension(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    async with database.begin() as conn:
        run = await conn.scalar(
            insert(FuserRun)
            .values(stream_id=stream_pk, capture_id=CAPTURE_ID, window_last_seq=35)
            .returning(FuserRun.id)
        )
        await conn.execute(
            insert(Moment).values(
                stream_id=stream_pk,
                stream_time_start=0.0,
                stream_time_end=180.0,
                kind="scene",
                title="Long talk",
                detail="",
                evidence=[],
                confidence=0.5,
                fuser_run_id=run,
            )
        )
    await store(database, stream_pk, range(36, 39))
    chat.script.append({"actions": [{"action": "extend", "moment_id": "m1"}]})

    await fuser.on_chunk(chunk(38))

    [moment] = await moments(database)
    assert moment.stream_time_end == 180.0
    assert "- m1 kind=" in chat.calls[0][1]
    assert "(extendable)" not in chat.calls[0][1]


async def test_a_moment_of_another_stream_cannot_be_extended(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    async with database.begin() as conn:
        other = await conn.scalar(
            insert(Stream)
            .values(stream_id="yt:other", platform="youtube", url="https://y", status="live")
            .returning(Stream.id)
        )
        await conn.execute(
            insert(CaptureSession).values(id="cap-2", stream_id=other, source="server")
        )
        run = await conn.scalar(
            insert(FuserRun)
            .values(stream_id=other, capture_id="cap-2", window_last_seq=2)
            .returning(FuserRun.id)
        )
        await conn.execute(
            insert(Moment).values(
                stream_id=other,
                stream_time_start=5.0,
                stream_time_end=10.0,
                kind="scene",
                title="Theirs",
                detail="",
                evidence=[],
                confidence=0.5,
                fuser_run_id=run,
            )
        )
    await store(database, stream_pk, range(3))
    chat.script.append({"actions": [{"action": "extend", "moment_id": "m1", "end_seq": 2}]})

    await fuser.on_chunk(chunk(2))

    [theirs] = await moments(database)
    assert theirs.stream_time_end == 10.0
    assert "Theirs" not in chat.calls[0][1]


async def test_unknown_kinds_are_kept_and_evidence_less_creates_are_dropped(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    chat.script.append(
        {
            "actions": [
                create(1, kind="plot-twist", evidence=[{"seq": 1, "quote": "words 1"}]),
                create(2, title="Made up", evidence=[{"seq": 2, "quote": "not said"}]),
                create(0, title="Out of range", start_seq=40, end_seq=41),
            ]
        }
    )
    await fuser.on_chunk(chunk(2))

    [moment] = await moments(database)
    assert (moment.kind, [e["quote"] for e in moment.evidence]) == ("plot-twist", ["words 1"])


async def test_a_failed_model_call_stores_nothing_for_the_retry(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    chat.script += [ProviderError("ollama 500: boom"), {"actions": [create(1)]}]

    with pytest.raises(ModelUnavailableError):
        await fuser.on_chunk(chunk(2))
    assert await rows(database, FuserRun) == []

    await fuser.on_chunk(chunk(2))
    assert len(await moments(database)) == 1


async def test_output_that_isnt_the_schema_counts_as_a_failed_call(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat
) -> None:
    await store(database, stream_pk, range(3))
    chat.script += [{"moments": []}, {"moments": []}]
    with pytest.raises(ModelUnavailableError):
        await fuser.on_chunk(chunk(2))
    assert await rows(database, FuserRun) == []


async def test_a_chunk_for_an_unregistered_stream_fails(
    fuser: Fuser, database: AsyncEngine
) -> None:
    with pytest.raises(StreamNotRegisteredError):
        await fuser.on_chunk(chunk(2))


async def published(redis: Any) -> list[tuple[str, MomentMessage]]:
    entries = await redis.xrange(UNDERSTANDING_MOMENT)
    return [
        (fields[b"id"].decode(), MomentMessage.model_validate_json(fields[b"data"]))
        for _, fields in entries
    ]


async def test_a_new_and_an_extended_moment_are_each_published(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat, redis: Any
) -> None:
    await store(database, stream_pk, range(6))
    chat.script.append({"actions": [create(1)]})
    await fuser.on_chunk(chunk(2))
    [moment] = await moments(database)

    chat.script.append({"actions": [{"action": "extend", "moment_id": "m1", "end_seq": 4}]})
    await fuser.on_chunk(chunk(5))

    [(first_id, first), (second_id, second)] = await published(redis)
    assert (first_id, second_id) == (f"{moment.id}:1", f"{moment.id}:4")
    assert (first.moment_id, first.stream_id) == (str(moment.id), STREAM_ID)
    assert (first.stream_time_start, first.stream_time_end) == (5.0, 10.0)
    assert (first.kind, first.title, first.created_at) == (
        "announcement",
        "Big news",
        moment.created_at,
    )
    assert second.stream_time_end == 25.0


async def test_a_redelivered_window_republishes_its_moments_after_a_lost_publish(
    fuser: Fuser, database: AsyncEngine, stream_pk: uuid.UUID, chat: FakeChat, redis: Any
) -> None:
    await store(database, stream_pk, range(3))
    chat.script.append({"actions": [create(1)]})
    await fuser.on_chunk(chunk(2))
    [moment] = await moments(database)
    await redis.delete(UNDERSTANDING_MOMENT)

    await fuser.on_chunk(chunk(2))

    [(message_id, message)] = await published(redis)
    assert (message_id, message.stream_time_end) == (f"{moment.id}:1", 10.0)


async def drain(redis: Any, database: AsyncEngine, expected_runs: int) -> None:
    for _ in range(200):
        pending = [
            (await redis.xpending(stream, GROUP))["pending"]
            for stream in (PERCEPTION_TRANSCRIPT, CAPTURE_ENDED)
        ]
        if pending == [0, 0] and len(await rows(database, FuserRun)) == expected_runs:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"not drained: pending={pending}")


async def test_a_replay_rerun_with_the_same_run_id_changes_nothing(
    fuser: Fuser,
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    stream_pk: uuid.UUID,
    chat: FakeChat,
) -> None:
    await store(database, stream_pk, range(8))

    def respond(prompt: str) -> dict[str, Any]:
        seq = int(prompt.split('part="new"')[1].split("[seq ")[1].split(" ")[0])
        return {"actions": [create(seq, title=f"Moment {seq}")]}

    chat.respond = respond

    async def replay() -> None:
        for seq in range(8):
            msg_id = f"{STREAM_ID}:{CAPTURE_ID}:{seq}:transcript"
            await publish(
                redis, PERCEPTION_TRANSCRIPT, "TranscriptChunk", msg_id, chunk(seq), settings.bus
            )
        await publish(
            redis, CAPTURE_ENDED, "CaptureEnded", f"{CAPTURE_ID}:ended", ended(7), settings.bus
        )

    stop = asyncio.Event()
    loop = asyncio.create_task(consume_moments(redis, fuser, settings, stop, "test"))
    await replay()
    await drain(redis, database, expected_runs=3)
    before = (len(chat.calls), await moments(database), await rows(database, FuserRun))
    assert before[0] == 3

    await replay()
    await asyncio.sleep(1.0)
    await drain(redis, database, expected_runs=3)
    stop.set()
    await loop

    assert len(chat.calls) == before[0]
    assert await moments(database) == before[1]
    assert await rows(database, FuserRun) == before[2]
    assert [m.title for m in before[1]] == ["Moment 0", "Moment 3", "Moment 6"]
    assert await redis.xlen("stakeout.understanding.dlq") == 0
