import os
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

FLAT_ENV_NAMES: dict[str, tuple[str, str]] = {
    "DATABASE_URL": ("database", "url"),
    "REDIS_URL": ("redis", "url"),
    "S3_ENDPOINT": ("storage", "endpoint"),
    "S3_ACCESS_KEY": ("storage", "access_key"),
    "S3_SECRET_KEY": ("storage", "secret_key"),
    "S3_BUCKET": ("storage", "bucket"),
    "ANTHROPIC_API_KEY": ("models", "anthropic_api_key"),
    "GROQ_API_KEY": ("models", "groq_api_key"),
    "DEEPGRAM_API_KEY": ("models", "deepgram_api_key"),
    "YOUTUBE_API_KEY": ("chat", "youtube_api_key"),
}

ENV_FILE = ".env"


class DatabaseSettings(BaseModel):
    url: SecretStr

    @field_validator("url")
    @classmethod
    def _postgres_scheme(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql://"):
            raise ValueError("must start with postgresql://")
        return value


class RedisSettings(BaseModel):
    url: SecretStr

    @field_validator("url")
    @classmethod
    def _redis_scheme(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith(("redis://", "rediss://")):
            raise ValueError("must start with redis:// or rediss://")
        return value


class StorageSettings(BaseModel):
    endpoint: str
    access_key: str
    secret_key: SecretStr
    bucket: str


class ReplayStorageSettings(StorageSettings):
    endpoint: str = Field(min_length=1)
    access_key: str = Field(min_length=1)
    secret_key: SecretStr = Field(min_length=1)
    bucket: str = Field(default="stakeout-replays", min_length=1)


class BusSettings(BaseModel):
    retention_hours: int = Field(default=48, gt=0)
    claim_idle_seconds: float = Field(default=30, gt=0)
    max_deliveries: int = Field(default=5, ge=1)
    lag_log_interval_seconds: float = Field(default=30, gt=0)


class ModelsSettings(BaseModel):
    profile: str = "local"
    roles: dict[str, str] = Field(default_factory=dict)
    anthropic_api_key: SecretStr | None = None
    groq_api_key: SecretStr | None = None
    deepgram_api_key: SecretStr | None = None

    @field_validator("anthropic_api_key", "groq_api_key", "deepgram_api_key")
    @classmethod
    def _blank_is_unset(cls, value: SecretStr | None) -> SecretStr | None:
        return value if value and value.get_secret_value() else None


class ChatSettings(BaseModel):
    youtube_api_key: SecretStr | None = None

    @field_validator("youtube_api_key")
    @classmethod
    def _blank_is_unset(cls, value: SecretStr | None) -> SecretStr | None:
        return value if value and value.get_secret_value() else None


class HypeWeights(BaseModel):
    chat_rate: float = Field(default=0.35, ge=0)
    chat_burst: float = Field(default=0.15, ge=0)
    audio_energy: float = Field(default=0.25, ge=0)
    moment_density: float = Field(default=0.15, ge=0)
    speech_pace: float = Field(default=0.10, ge=0)


class HypeSettings(BaseModel):
    weights: HypeWeights = Field(default_factory=HypeWeights)
    window_seconds: int = Field(default=10, gt=0)
    hold_seconds: float = Field(default=30, ge=0)
    baseline_windows: int = Field(default=120, ge=1)
    warmup_windows: int = Field(default=18, ge=1)
    short_baseline_windows: int = Field(default=6, ge=1)
    short_baseline_min_people: int = Field(default=8, ge=0)
    slow_chat_median_people: int = Field(default=4, ge=0)
    slow_chat_min_people: int = Field(default=5, ge=0)
    min_people_20m: int = Field(default=5, ge=0)
    clip_low: float = -3.0
    clip_high: float = 6.0
    epsilon: float = Field(default=0.1, gt=0)
    count_epsilon: float = Field(default=1.0, gt=0)
    sigmoid_center: float = 1.5
    sigmoid_scale: float = Field(default=0.75, gt=0)

    @field_validator("window_seconds")
    @classmethod
    def _multiple_of_chat_window(cls, value: int) -> int:
        if value % 10:
            raise ValueError("window_seconds must be a multiple of the 10 s chat window")
        return value


class PlatformCaptureSettings(BaseModel):
    enabled: bool = True


class ServerCaptureSettings(BaseModel):
    youtube: PlatformCaptureSettings = Field(default_factory=PlatformCaptureSettings)
    twitch: PlatformCaptureSettings = Field(default_factory=PlatformCaptureSettings)
    hls: PlatformCaptureSettings = Field(default_factory=PlatformCaptureSettings)


class CaptureSettings(BaseModel):
    server: ServerCaptureSettings = Field(default_factory=ServerCaptureSettings)


class AuthSettings(BaseModel):
    jwt_secret: SecretStr | None = None

    @field_validator("jwt_secret")
    @classmethod
    def _secret(cls, value: SecretStr | None) -> SecretStr | None:
        if not value or not value.get_secret_value():
            return None
        if len(value.get_secret_value().encode()) < 32:
            raise ValueError("must be at least 32 bytes")
        return value


class ApiSettings(BaseModel):
    cors_origins: str = "http://localhost:3000"

    @property
    def origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


# how long after an event is first said an alert for it still counts as right
LATE_S = 60.0


class TriggersSettings(BaseModel):
    # younger moments and notes may be about the event still being judged
    context_guard_s: float = Field(default=LATE_S + 30, ge=LATE_S)
    verifier_context_s: float = Field(default=30, gt=0)
    # 0 turns it off; longer than verifier_context_s leaves speech nobody checks
    sweep_s: float = Field(default=30, ge=0)
    max_per_call: int = Field(default=20, ge=1, le=20)
    fire_confidence: float = Field(default=0.85, ge=0, le=1)
    escalate_confidence: float = Field(default=0.50, ge=0, le=1)
    confirm_confidence: float = Field(default=0.70, ge=0, le=1)
    confirmer_context_s: float = Field(default=60, gt=0)
    expiry_grace_s: float = Field(default=60, ge=0)
    # speech still waiting to be checked keeps triggers alive for at most this long after the end
    expiry_max_s: float = Field(default=1800, ge=0)
    min_hype_max_age_s: float = Field(default=60, ge=0)
    # for this long after a trigger's alert, a second model has to agree that an event is new
    double_check_s: float = Field(default=300, ge=0)
    # and the trigger is judged at most this often
    check_gap_s: float = Field(default=15, ge=0)
    # a mention or excitement trigger's conversation ends after this long without its subject
    conversation_end_s: float = Field(default=120, gt=0)
    # inside a mention's conversation, even a different point alerts no sooner than this
    conversation_gap_s: float = Field(default=60, ge=0)
    # two alerts from one trigger closer than this in stream time make one
    trigger_gap_s: float = Field(default=15, ge=0)
    # past either cap an alert is saved quietly
    trigger_per_window: int = Field(default=3, ge=0)
    trigger_window_s: float = Field(default=300, gt=0)
    trigger_per_hour: int = Field(default=20, ge=0)
    hype_score: int = Field(default=80, ge=0, le=100)
    hype_quiet_score: int = Field(default=50, ge=0, le=100)
    hype_quiet_s: int = Field(default=180, gt=0)
    hype_cooldown_s: float = Field(default=900, ge=0)
    auto_score: int = Field(default=75, ge=0, le=100)
    auto_window_s: float = Field(default=600, gt=0)
    auto_cooldown_s: float = Field(default=600, ge=0)
    unprompted_gap_s: float = Field(default=120, ge=0)
    unprompted_per_hour: int = Field(default=4, ge=0)


class TelegramSettings(BaseModel):
    bot_token: SecretStr | None = None
    api_url: str = "http://localhost:8000"
    bot_username: str | None = None

    @field_validator("bot_username")
    @classmethod
    def _blank_username_is_unset(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("bot_token")
    @classmethod
    def _blank_is_unset(cls, value: SecretStr | None) -> SecretStr | None:
        return value if value and value.get_secret_value() else None


class DeliverySettings(BaseModel):
    max_alert_age_s: float = Field(default=600, gt=0)


class PushSettings(BaseModel):
    vapid_public_key: str | None = None
    vapid_private_key: SecretStr | None = None
    vapid_subject: str | None = None

    @field_validator("vapid_public_key", "vapid_private_key", "vapid_subject", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return value or None

    @field_validator("vapid_subject")
    @classmethod
    def _mailto(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("mailto:"):
            raise ValueError("must be a mailto: address")
        return value


class _FlatNamesSource(PydanticBaseSettingsSource):
    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        raise NotImplementedError

    def __call__(self) -> dict[str, Any]:
        env_file = self.settings_cls.model_config.get("env_file")
        file_values = dotenv_values(env_file) if isinstance(env_file, str | Path) else {}
        merged = {**file_values, **os.environ}
        nested: dict[str, Any] = {}
        for name, (group, field) in FLAT_ENV_NAMES.items():
            if merged.get(name) is not None:
                nested.setdefault(group, {})[field] = merged[name]
        return nested


class _EnvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_nested_delimiter="__",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            _FlatNamesSource(settings_cls),
            dotenv_settings,
            file_secret_settings,
        )


class Settings(_EnvSettings):
    database: DatabaseSettings
    redis: RedisSettings
    storage: StorageSettings
    bus: BusSettings = Field(default_factory=BusSettings)
    models: ModelsSettings = Field(default_factory=ModelsSettings)
    capture: CaptureSettings = Field(default_factory=CaptureSettings)
    chat: ChatSettings = Field(default_factory=ChatSettings)
    hype: HypeSettings = Field(default_factory=HypeSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    api: ApiSettings = Field(default_factory=ApiSettings)
    triggers: TriggersSettings = Field(default_factory=TriggersSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    delivery: DeliverySettings = Field(default_factory=DeliverySettings)
    push: PushSettings = Field(default_factory=PushSettings)


class ModelsOnlySettings(_EnvSettings):
    models: ModelsSettings = Field(default_factory=ModelsSettings)


class ReplayOnlySettings(_EnvSettings):
    replays: ReplayStorageSettings = Field(default={}, validate_default=True)


class SettingsError(Exception):
    def __init__(self, variables: list[str], problems: list[str]) -> None:
        self.variables = variables
        super().__init__(
            "Invalid or missing settings: "
            + "; ".join(
                f"{var} ({problem})" for var, problem in zip(variables, problems, strict=True)
            )
        )


def _variable_name(loc: tuple[int | str, ...]) -> str:
    for name, path in FLAT_ENV_NAMES.items():
        if tuple(loc[: len(path)]) == path:
            return name
    return "__".join(str(part).upper() for part in loc)


def get_settings() -> Settings:
    return _load(Settings)


def get_models_settings() -> ModelsSettings:
    return _load(ModelsOnlySettings).models


def get_replay_storage_settings() -> ReplayStorageSettings:
    return _load(ReplayOnlySettings).replays


def _load[S: BaseSettings](cls: type[S]) -> S:
    try:
        return cls()
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        raise SettingsError(
            [_variable_name(error["loc"]) for error in errors],
            [error["msg"] for error in errors],
        ) from None
