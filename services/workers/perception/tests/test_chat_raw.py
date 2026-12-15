import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from stakeout_perception.chat.model import ChatMessage
from stakeout_perception.chat.raw import RawChatLog
from stakeout_shared.segments import raw_chat_key
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client

pytestmark = pytest.mark.integration

STREAM_PK = uuid.uuid4()
SENT = datetime(2026, 12, 9, 12, 0, 7, tzinfo=UTC)


def message(id: str, text: str = "hi", author: str = "UC1") -> ChatMessage:
    return ChatMessage(id, SENT, author, text, (":_pog:",))


@pytest.fixture
async def s3(settings: Settings, bucket: str) -> AsyncIterator[S3Client]:
    async with create_s3_client(settings.storage) as client:
        yield client


async def lines(s3: S3Client, bucket: str, minute: int) -> list[dict[str, Any]]:
    response = await s3.get_object(Bucket=bucket, Key=raw_chat_key(STREAM_PK, minute))
    async with response["Body"] as body:
        return [json.loads(line) for line in (await body.read()).decode().splitlines()]


def test_the_key_is_per_stream_and_minute() -> None:
    assert raw_chat_key(STREAM_PK, 7) == f"live/{STREAM_PK}/chat/7.jsonl"


async def test_messages_land_in_their_minute_file(s3: S3Client, bucket: str) -> None:
    log = RawChatLog(s3, bucket, STREAM_PK, "yt:x")
    await log.add(59.5, message("a", "first"))
    await log.add(60.0, message("b", "second"))
    await log.flush()
    [first] = await lines(s3, bucket, 0)
    assert first == {
        "id": "a",
        "stream_time": 59.5,
        "sent_at": "2026-12-09T12:00:07+00:00",
        "author_hash": first["author_hash"],
        "text": "first",
        "emotes": [":_pog:"],
    }
    assert "UC1" not in first["author_hash"]
    assert [row["id"] for row in await lines(s3, bucket, 1)] == ["b"]


async def test_a_second_flush_rewrites_the_file_with_everything(s3: S3Client, bucket: str) -> None:
    log = RawChatLog(s3, bucket, STREAM_PK, "yt:x")
    await log.add(1, message("a"))
    await log.flush()
    await log.add(2, message("b"))
    await log.flush()
    assert [row["id"] for row in await lines(s3, bucket, 0)] == ["a", "b"]


async def test_a_restarted_log_keeps_what_the_minute_already_had(s3: S3Client, bucket: str) -> None:
    first = RawChatLog(s3, bucket, STREAM_PK, "yt:x")
    await first.add(1, message("a"))
    await first.flush()
    second = RawChatLog(s3, bucket, STREAM_PK, "yt:x")
    await second.add(1, message("a"))
    await second.add(30, message("b"))
    await second.flush()
    assert [row["id"] for row in await lines(s3, bucket, 0)] == ["a", "b"]


async def test_a_flush_with_nothing_new_writes_nothing(s3: S3Client, bucket: str) -> None:
    log = RawChatLog(s3, bucket, STREAM_PK, "yt:x")
    await log.flush()
    listing = await s3.list_objects_v2(Bucket=bucket)
    assert listing.get("KeyCount", 0) == 0
