import json
import logging

import pytest
import structlog

from stakeout_shared.logging import configure_logging


def test_json_format_routes_structlog_and_stdlib(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(log_format="json")
    structlog.get_logger("app").info("hello", stream_id="s1")
    logging.getLogger("third.party").warning("from stdlib")
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert lines[0]["event"] == "hello"
    assert lines[0]["stream_id"] == "s1"
    assert lines[1]["event"] == "from stdlib"
    assert lines[1]["level"] == "warning"


def test_console_format_is_not_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(log_format="console")
    structlog.get_logger("app").info("hello")
    err = capsys.readouterr().err
    assert "hello" in err
    assert not err.lstrip().startswith("{")


async def test_http_client_request_urls_are_not_logged(capsys: pytest.CaptureFixture[str]) -> None:
    import httpx

    configure_logging(level=logging.INFO, log_format="json")
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    async with httpx.AsyncClient(transport=transport) as client:
        await client.get("https://api.example/v1/things?key=SECRET-VALUE")
    assert "SECRET-VALUE" not in capsys.readouterr().err
