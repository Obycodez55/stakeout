from pathlib import Path

import pytest

from stakeout_shared.logging import configure_logging
from stakeout_shared.settings import (
    PushSettings,
    Settings,
    SettingsError,
    TelegramSettings,
    get_models_settings,
    get_settings,
)

FLAT_ENV = {
    "DATABASE_URL": "postgresql://u:db-pass-123@localhost:5432/stakeout",
    "REDIS_URL": "redis://localhost:6379/0",
    "S3_ENDPOINT": "http://localhost:9000",
    "S3_ACCESS_KEY": "access",
    "S3_SECRET_KEY": "s3-secret-456",
    "S3_BUCKET": "bucket",
}


@pytest.fixture
def flat_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for name, value in FLAT_ENV.items():
        monkeypatch.setenv(name, value)


@pytest.mark.usefixtures("flat_env")
def test_flat_names_map_onto_groups() -> None:
    settings = get_settings()
    assert settings.database.url.get_secret_value() == FLAT_ENV["DATABASE_URL"]
    assert settings.redis.url.get_secret_value() == FLAT_ENV["REDIS_URL"]
    assert settings.storage.endpoint == "http://localhost:9000"
    assert settings.storage.access_key == "access"
    assert settings.storage.secret_key.get_secret_value() == "s3-secret-456"
    assert settings.storage.bucket == "bucket"


@pytest.mark.usefixtures("flat_env")
def test_group_style_name_overrides_flat_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORAGE__BUCKET", "other")
    assert get_settings().storage.bucket == "other"


def test_reads_dotenv_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in FLAT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("\n".join(f"{k}={v}" for k, v in FLAT_ENV.items()))
    assert get_settings().storage.bucket == "bucket"


@pytest.mark.usefixtures("flat_env")
def test_secrets_do_not_leak(capsys: pytest.CaptureFixture[str]) -> None:
    settings = get_settings()
    rendered = repr(settings) + str(settings) + settings.model_dump_json()
    assert "db-pass-123" not in rendered
    assert "s3-secret-456" not in rendered

    configure_logging(log_format="json")
    import structlog

    structlog.get_logger().info("loaded", settings=settings)
    captured = capsys.readouterr()
    assert "loaded" in captured.err
    assert "db-pass-123" not in captured.err
    assert "s3-secret-456" not in captured.err


@pytest.mark.usefixtures("flat_env")
def test_missing_variable_names_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("S3_SECRET_KEY")
    with pytest.raises(SettingsError, match="S3_SECRET_KEY"):
        get_settings()


@pytest.mark.usefixtures("flat_env")
def test_invalid_variable_names_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "mysql://localhost/db")
    with pytest.raises(SettingsError, match="DATABASE_URL"):
        get_settings()


def test_settings_construct_directly() -> None:
    settings = Settings(
        database={"url": "postgresql://localhost/db"},
        redis={"url": "redis://localhost"},
        storage={
            "endpoint": "http://localhost:9000",
            "access_key": "a",
            "secret_key": "b",
            "bucket": "c",
        },
    )
    assert settings.storage.bucket == "c"


@pytest.mark.usefixtures("flat_env")
def test_bus_group_has_defaults_and_reads_double_underscore_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert get_settings().bus.retention_hours == 48
    monkeypatch.setenv("BUS__RETENTION_HOURS", "6")
    monkeypatch.setenv("BUS__MAX_DELIVERIES", "2")
    bus = get_settings().bus
    assert (bus.retention_hours, bus.max_deliveries) == (6, 2)


@pytest.mark.usefixtures("flat_env")
def test_capture_switch_defaults_come_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert get_settings().capture.server.youtube.enabled is True
    monkeypatch.setenv("CAPTURE__SERVER__YOUTUBE__ENABLED", "false")
    settings = get_settings()
    assert settings.capture.server.youtube.enabled is False
    assert settings.capture.server.twitch.enabled is True


@pytest.mark.usefixtures("flat_env")
def test_the_youtube_api_key_is_optional_and_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    assert get_settings().chat.youtube_api_key is None
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    assert get_settings().chat.youtube_api_key is None
    monkeypatch.setenv("YOUTUBE_API_KEY", "yt-key-789")
    key = get_settings().chat.youtube_api_key
    assert key is not None
    assert key.get_secret_value() == "yt-key-789"
    assert "yt-key-789" not in repr(get_settings())


def test_models_settings_load_without_the_infrastructure_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("DATABASE_URL", "REDIS_URL", "DATABASE__URL", "REDIS__URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MODELS__PROFILE", "cloud")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    loaded = get_models_settings()
    assert loaded.profile == "cloud"
    assert loaded.anthropic_api_key is not None


def test_telegram_settings() -> None:
    empty = TelegramSettings.model_validate({"bot_token": ""})
    assert empty.bot_token is None
    assert empty.api_url == "http://localhost:8000"
    token = TelegramSettings.model_validate({"bot_token": "42:abc"}).bot_token
    assert token is not None
    assert "42:abc" not in repr(token)


@pytest.mark.usefixtures("flat_env")
def test_push_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    assert PushSettings().vapid_private_key is None
    assert PushSettings().dev_page is False
    blank = PushSettings(vapid_public_key="", vapid_private_key="", vapid_subject="")
    assert blank.model_dump(exclude={"dev_page"}) == {
        "vapid_public_key": None,
        "vapid_private_key": None,
        "vapid_subject": None,
    }

    monkeypatch.setenv("PUSH__VAPID_PRIVATE_KEY", "very-private")
    monkeypatch.setenv("PUSH__DEV_PAGE", "true")
    settings = get_settings()

    assert settings.push.dev_page is True
    assert "very-private" not in repr(settings)
    with pytest.raises(ValueError, match="mailto:"):
        PushSettings(vapid_subject="someone@example.com")


@pytest.mark.usefixtures("flat_env")
def test_cors_origins_are_a_comma_separated_list(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().api.origins == ["http://localhost:3000"]
    monkeypatch.setenv("API__CORS_ORIGINS", "https://a.example, https://b.example")

    assert Settings().api.origins == ["https://a.example", "https://b.example"]
