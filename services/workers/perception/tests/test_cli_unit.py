import pytest

from stakeout_perception.cli import parse_command


def test_no_argument_runs_the_transcriber() -> None:
    assert parse_command([]) == "stt"


def test_chat_runs_the_chat_process() -> None:
    assert parse_command(["chat"]) == "chat"


def test_an_unknown_command_is_refused() -> None:
    with pytest.raises(SystemExit):
        parse_command(["bogus"])
