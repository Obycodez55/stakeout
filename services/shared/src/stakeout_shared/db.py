import os
import time
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID, insert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from stakeout_shared.settings import DatabaseSettings

STREAM_LIVE = "live"
STREAM_ENDED = "ended"
STREAM_ERROR = "error"
STREAM_CAPTURE_DISABLED = "capture_disabled"

TRIGGER_DRAFT = "draft"
TRIGGER_ACTIVE = "active"
TRIGGER_FIRED = "fired"
TRIGGER_PAUSED = "paused"
TRIGGER_EXPIRED = "expired"
TRIGGER_DELETED = "deleted"
TRIGGER_REPEATING = "repeating"
# Active and paused triggers one user may have on one stream.
MAX_SAVED_TRIGGERS = 10

ALERT_TRIGGER = "trigger"
ALERT_AUTOMATIC = "automatic"
ALERT_HYPE = "hype"

CHANNEL_TELEGRAM = "telegram"
CHANNEL_PUSH = "push"

DELIVERY_SENDING = "sending"
DELIVERY_SENT = "sent"
DELIVERY_FAILED = "failed"
DELIVERY_UNKNOWN = "unknown"
DELIVERY_SKIPPED = "skipped"

SOURCE_FILE = "file"
SOURCE_SERVER = "server"
SOURCE_EXTENSION = "extension"

ENDED_STREAM_ENDED = "stream_ended"
ENDED_PIPELINE_ERROR = "pipeline_error"
ENDED_WORKER_LOST = "worker_lost"
ENDED_KILL_SWITCH = "kill_switch"
ENDED_REPLAY_DONE = "replay_done"
ENDED_NO_FOLLOWERS = "no_followers"
ENDED_BROWSER_STOPPED = "browser_stopped"

SUMMARY_MINUTE = "minute"

OUTCOME_OK = "ok"
OUTCOME_FALLBACK = "fallback"
OUTCOME_ERROR = "error"


def uuid7() -> uuid.UUID:
    unix_ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10))
    rand_a = rand >> 68
    rand_b = rand & ((1 << 62) - 1)
    value = (unix_ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    return uuid.UUID(int=value)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


def _timestamp(**kwargs: Any) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), **kwargs)


class Stream(Base):
    __tablename__ = "streams"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[str] = mapped_column(Text, unique=True)
    platform: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    broadcast_started_at: Mapped[datetime | None] = _timestamp()
    origin_stream_id: Mapped[str | None] = mapped_column(Text)
    start_offset: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())
    updated_at: Mapped[datetime] = _timestamp(server_default=func.now(), onupdate=func.now())


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    email: Mapped[str | None] = mapped_column(Text, unique=True)
    email_verified_at: Mapped[datetime | None] = _timestamp()
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())
    updated_at: Mapped[datetime] = _timestamp(server_default=func.now(), onupdate=func.now())


class AuthIdentity(Base):
    __tablename__ = "auth_identities"
    __table_args__ = (UniqueConstraint("provider", "provider_account_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    provider: Mapped[str] = mapped_column(Text)
    provider_account_id: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class AuthVerificationToken(Base):
    __tablename__ = "auth_verification_tokens"
    __table_args__ = (UniqueConstraint("identifier", "token"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    identifier: Mapped[str] = mapped_column(Text)
    token: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = _timestamp()


class TelegramLinkCode(Base):
    __tablename__ = "telegram_link_codes"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    code_hash: Mapped[str] = mapped_column(Text, unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    expires_at: Mapped[datetime] = _timestamp()
    used_at: Mapped[datetime | None] = _timestamp()
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class Follow(Base):
    __tablename__ = "follows"
    __table_args__ = (UniqueConstraint("user_id", "stream_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    auto_alerts: Mapped[bool | None] = mapped_column(Boolean)
    hype_alerts: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    push: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    telegram: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class Trigger(Base):
    __tablename__ = "triggers"
    __table_args__ = (Index(None, "user_id", "stream_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    text: Mapped[str] = mapped_column(Text)
    compiled: Mapped[dict[str, Any]] = mapped_column(JSONB)
    compiler_version: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    cooldown_s: Mapped[int] = mapped_column(Integer, server_default="300")
    status: Mapped[str] = mapped_column(Text)
    last_fired_stream_time: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())
    updated_at: Mapped[datetime] = _timestamp(server_default=func.now(), onupdate=func.now())


class TriggerEvaluation(Base):
    __tablename__ = "trigger_evaluations"
    __table_args__ = (UniqueConstraint("stream_id", "capture_id", "seq"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    capture_id: Mapped[str] = mapped_column(ForeignKey("capture_sessions.id"))
    seq: Mapped[int] = mapped_column(Integer)
    stream_time_start: Mapped[float] = mapped_column(Float)
    decisions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    model_call_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID))
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


def _one_alert_per(kind: str, *columns: str) -> Index:
    return Index(
        f"uq_alerts_{kind}",
        *columns,
        unique=True,
        postgresql_where=text(f"kind = '{kind}'"),
    )


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        _one_alert_per(ALERT_TRIGGER, "trigger_id", "capture_id", "seq"),
        _one_alert_per(ALERT_AUTOMATIC, "user_id", "moment_id"),
        _one_alert_per(ALERT_HYPE, "user_id", "stream_id", "hype_window_start"),
        Index(None, "user_id", "id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    kind: Mapped[str] = mapped_column(Text)
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("triggers.id"))
    moment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("moments.id"))
    capture_id: Mapped[str | None] = mapped_column(ForeignKey("capture_sessions.id"))
    seq: Mapped[int | None] = mapped_column(Integer)
    hype_window_start: Mapped[int | None] = mapped_column(Integer)
    stream_time: Mapped[float] = mapped_column(Float)
    title: Mapped[str] = mapped_column(Text)
    context: Mapped[str | None] = mapped_column(Text)
    quote: Mapped[str | None] = mapped_column(Text)
    deep_link: Mapped[str | None] = mapped_column(Text)
    decision: Mapped[dict[str, Any]] = mapped_column(JSONB)
    quiet: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    source_created_at: Mapped[datetime] = _timestamp()
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class AlertDelivery(Base):
    __tablename__ = "alert_deliveries"
    __table_args__ = (UniqueConstraint("alert_id", "channel", "target"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    alert_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("alerts.id"))
    channel: Mapped[str] = mapped_column(Text)
    target: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = _timestamp()
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(Text)
    auth: Mapped[str] = mapped_column(Text)
    user_agent: Mapped[str | None] = mapped_column(Text)
    failure_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    unreachable_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    last_sent_at: Mapped[datetime | None] = _timestamp()
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class Browser(Base):
    __tablename__ = "browsers"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    key_hash: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())
    last_used_at: Mapped[datetime | None] = _timestamp()
    revoked_at: Mapped[datetime | None] = _timestamp()


class Feedback(Base):
    __tablename__ = "feedback"
    __table_args__ = (
        UniqueConstraint("user_id", "alert_id"),
        UniqueConstraint("user_id", "moment_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    alert_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("alerts.id"))
    moment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("moments.id"))
    rating: Mapped[int] = mapped_column(SmallInteger)
    channel: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())
    updated_at: Mapped[datetime] = _timestamp(server_default=func.now(), onupdate=func.now())


class CaptureSession(Base):
    __tablename__ = "capture_sessions"
    __table_args__ = (
        Index(
            "uq_capture_sessions_open_stream_id",
            "stream_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index(
            "uq_capture_sessions_request_id",
            "request_id",
            unique=True,
            postgresql_where=text("request_id IS NOT NULL"),
        ),
    )

    # Text, not UUID: live sessions use a UUIDv7 string, replay sessions their run id, and the
    # bus carries the same value as capture_id.
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    source: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = _timestamp(server_default=func.now())
    ended_at: Mapped[datetime | None] = _timestamp()
    ended_reason: Mapped[str | None] = mapped_column(Text)
    stream_time_offset: Mapped[float] = mapped_column(Float, server_default=text("0"))
    last_heartbeat_at: Mapped[datetime | None] = _timestamp()
    last_seq: Mapped[int | None] = mapped_column(Integer)
    tool_versions: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    request_id: Mapped[str | None] = mapped_column(Text)
    browser_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("browsers.id"))


class ModelCall(Base):
    __tablename__ = "model_calls"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("streams.id"), index=True)
    role: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    prompt_version: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cached_input_tokens: Mapped[int | None] = mapped_column(Integer)
    audio_seconds: Mapped[float | None] = mapped_column(Float)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric)
    latency_ms: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class TranscriptChunk(Base):
    __tablename__ = "transcript_chunks"
    __table_args__ = (UniqueConstraint("stream_id", "capture_id", "seq"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    capture_id: Mapped[str] = mapped_column(ForeignKey("capture_sessions.id"))
    seq: Mapped[int] = mapped_column(Integer)
    stream_time_start: Mapped[float] = mapped_column(Float)
    stream_time_end: Mapped[float] = mapped_column(Float)
    text: Mapped[str] = mapped_column(Text)
    has_speech: Mapped[bool] = mapped_column(Boolean)
    language: Mapped[str | None] = mapped_column(Text)
    model_call_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("model_calls.id"))
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class AudioEnergy(Base):
    __tablename__ = "audio_energy"
    __table_args__ = (UniqueConstraint("stream_id", "capture_id", "seq"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    capture_id: Mapped[str] = mapped_column(ForeignKey("capture_sessions.id"))
    seq: Mapped[int] = mapped_column(Integer)
    stream_time_start: Mapped[float] = mapped_column(Float)
    rms_db: Mapped[list[float]] = mapped_column(ARRAY(Float))
    peak_db: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class Summary(Base):
    __tablename__ = "summaries"
    __table_args__ = (UniqueConstraint("stream_id", "capture_id", "level", "range_start"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    capture_id: Mapped[str] = mapped_column(ForeignKey("capture_sessions.id"))
    level: Mapped[str] = mapped_column(Text)
    range_start: Mapped[float] = mapped_column(Float)
    range_end: Mapped[float] = mapped_column(Float)
    text: Mapped[str] = mapped_column(Text)
    has_speech: Mapped[bool] = mapped_column(Boolean)
    model_call_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("model_calls.id"))
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class FuserRun(Base):
    __tablename__ = "fuser_runs"
    __table_args__ = (UniqueConstraint("stream_id", "capture_id", "window_last_seq"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    capture_id: Mapped[str] = mapped_column(ForeignKey("capture_sessions.id"))
    window_last_seq: Mapped[int] = mapped_column(Integer)
    model_call_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("model_calls.id"))
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class Moment(Base):
    __tablename__ = "moments"
    __table_args__ = (Index(None, "stream_id", "stream_time_start", "id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    stream_time_start: Mapped[float] = mapped_column(Float)
    stream_time_end: Mapped[float] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    detail: Mapped[str] = mapped_column(Text)
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    confidence: Mapped[float] = mapped_column(Float)
    fuser_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("fuser_runs.id"))
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())
    updated_at: Mapped[datetime] = _timestamp(server_default=func.now(), onupdate=func.now())


class ChatWindow(Base):
    __tablename__ = "chat_windows"
    __table_args__ = (UniqueConstraint("stream_id", "window_start"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    window_start: Mapped[int] = mapped_column(Integer)
    window_end: Mapped[int] = mapped_column(Integer)
    chat_available: Mapped[bool] = mapped_column(Boolean)
    message_count: Mapped[int] = mapped_column(Integer)
    unique_authors: Mapped[int] = mapped_column(Integer)
    people_60s: Mapped[int | None] = mapped_column(Integer)
    people_20m: Mapped[int | None] = mapped_column(Integer)
    emote_count: Mapped[int] = mapped_column(Integer)
    top_emotes: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    top_tokens: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    sample: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    source: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


class HypePoint(Base):
    __tablename__ = "hype_points"
    __table_args__ = (UniqueConstraint("stream_id", "window_start"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True, default=uuid7)
    stream_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("streams.id"))
    window_start: Mapped[int] = mapped_column(Integer)
    window_end: Mapped[int] = mapped_column(Integer)
    score: Mapped[int] = mapped_column(Integer)
    components: Mapped[dict[str, dict[str, float]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _timestamp(server_default=func.now())


def async_database_url(url: str) -> str:
    return url.replace("postgresql://", "postgresql+asyncpg://", 1)


def create_engine(settings: DatabaseSettings) -> AsyncEngine:
    # Statement parameters can hold push endpoints and keys, so errors must not print them.
    return create_async_engine(
        async_database_url(settings.url.get_secret_value()), hide_parameters=True
    )


async def ensure_user(engine: AsyncEngine, user_id: uuid.UUID) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            insert(User).values(id=user_id).on_conflict_do_nothing(index_elements=[User.id])
        )


async def upsert_email_user(
    engine: AsyncEngine, email: str, email_verified_at: datetime | None
) -> tuple[uuid.UUID, bool]:
    new_id = uuid7()
    statement = insert(User).values(
        id=new_id, email=email.lower(), email_verified_at=email_verified_at
    )
    statement = statement.on_conflict_do_update(
        index_elements=[User.email],
        set_={
            "email_verified_at": func.coalesce(
                User.email_verified_at, statement.excluded.email_verified_at
            )
        },
    )
    async with engine.begin() as connection:
        user_id = (await connection.execute(statement.returning(User.id))).scalar_one()
    return user_id, user_id == new_id


async def upsert_telegram_user(
    engine: AsyncEngine, telegram_user_id: int, chat_id: int
) -> uuid.UUID:
    statement = (
        insert(User)
        .values(telegram_user_id=telegram_user_id, telegram_chat_id=chat_id)
        .on_conflict_do_update(
            index_elements=[User.telegram_user_id],
            set_={"telegram_chat_id": chat_id, "updated_at": func.now()},
        )
        .returning(User.id)
    )
    async with engine.begin() as connection:
        return (await connection.execute(statement)).scalar_one()


async def find_telegram_user(engine: AsyncEngine, telegram_user_id: int) -> uuid.UUID | None:
    async with engine.connect() as connection:
        return await connection.scalar(
            select(User.id).where(User.telegram_user_id == telegram_user_id)
        )
