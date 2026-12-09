import json
import uuid

import structlog
from botocore.exceptions import ClientError

from stakeout_perception.chat.model import ChatMessage
from stakeout_perception.chat.stats import author_hash
from stakeout_shared.storage import S3Client

log = structlog.get_logger("stakeout.perception.chat")

MINUTE_SECONDS = 60
KEEP_MINUTES = 3
NOT_FOUND_CODES = {"NoSuchKey", "404"}


def raw_chat_key(stream_pk: uuid.UUID, minute: int) -> str:
    return f"live/{stream_pk}/chat/{minute}.jsonl"


class RawChatLog:
    def __init__(self, s3: S3Client, bucket: str, stream_pk: uuid.UUID, stream_id: str) -> None:
        self.s3 = s3
        self.bucket = bucket
        self.stream_pk = stream_pk
        self.stream_id = stream_id
        self.minutes: dict[int, dict[str, str]] = {}
        self.dirty: set[int] = set()

    async def add(self, stream_time: float, message: ChatMessage) -> None:
        minute = int(stream_time // MINUTE_SECONDS)
        if minute not in self.minutes:
            self.minutes[minute] = await self._load(minute)
        if message.id in self.minutes[minute]:
            return
        self.minutes[minute][message.id] = json.dumps(
            {
                "id": message.id,
                "stream_time": stream_time,
                "sent_at": message.sent_at.isoformat(),
                "author_hash": author_hash(self.stream_id, message.author),
                "text": message.text,
                "emotes": list(message.emotes),
            }
        )
        self.dirty.add(minute)

    async def flush(self) -> None:
        for minute in sorted(self.dirty):
            body = "".join(f"{line}\n" for line in self.minutes[minute].values())
            try:
                await self.s3.put_object(
                    Bucket=self.bucket,
                    Key=raw_chat_key(self.stream_pk, minute),
                    Body=body.encode(),
                )
            except Exception:
                log.warning("chat.raw_flush_failed", minute=minute, exc_info=True)
                continue
            self.dirty.discard(minute)
        newest = max(self.minutes, default=0)
        for minute in [
            m for m in self.minutes if m < newest - KEEP_MINUTES and m not in self.dirty
        ]:
            del self.minutes[minute]

    async def _load(self, minute: int) -> dict[str, str]:
        try:
            response = await self.s3.get_object(
                Bucket=self.bucket, Key=raw_chat_key(self.stream_pk, minute)
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in NOT_FOUND_CODES:
                return {}
            raise
        async with response["Body"] as body:
            text = (await body.read()).decode()
        return {json.loads(line)["id"]: line for line in text.splitlines() if line}
