import pytest
from pydantic import ValidationError

from stakeout_contracts import ChatWindow

WINDOW = {
    "stream_id": "yt:4t4AQ15yj1M",
    "window_start": 120,
    "window_end": 130,
    "chat_available": True,
    "message_count": 42,
    "unique_authors": 17,
    "emote_count": 9,
    "top_emotes": [{"emote": ":_pog:", "count": 5}],
    "top_tokens": [{"token": "lol", "count": 12}],
    "sample": [{"stream_time": 121.5, "text": "no way"}],
    "source": "youtube",
}


def test_a_window_parses() -> None:
    window = ChatWindow.model_validate(WINDOW)
    assert (window.window_start, window.message_count) == (120, 42)
    assert window.top_tokens[0].token == "lol"


def test_an_unknown_source_parses() -> None:
    assert ChatWindow.model_validate({**WINDOW, "source": "kick"}).source == "kick"


def test_unknown_fields_are_ignored() -> None:
    assert ChatWindow.model_validate({**WINDOW, "lag": 3}).window_end == 130


@pytest.mark.parametrize(
    "field",
    ["stream_id", "window_start", "window_end", "chat_available", "message_count", "source"],
)
def test_required_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        ChatWindow.model_validate({k: v for k, v in WINDOW.items() if k != field})


def test_counts_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        ChatWindow.model_validate({**WINDOW, "message_count": -1})


def test_people_counts_are_optional() -> None:
    assert ChatWindow.model_validate(WINDOW).people_60s is None
    window = ChatWindow.model_validate({**WINDOW, "people_60s": 12, "people_20m": 90})
    assert (window.people_60s, window.people_20m) == (12, 90)
    with pytest.raises(ValidationError):
        ChatWindow.model_validate({**WINDOW, "people_60s": -1})
