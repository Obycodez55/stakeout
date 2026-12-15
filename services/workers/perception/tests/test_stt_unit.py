import pytest

from stakeout_perception.common import parse_s3_uri
from stakeout_perception.stt import prompt_tail, transcript_message_id


def test_the_message_id_extends_the_segment_id() -> None:
    assert transcript_message_id("yt:abc", "cap-1", 7) == "yt:abc:cap-1:7:transcript"


@pytest.mark.parametrize(
    ("text", "tail"),
    [
        ("", None),
        ("   ", None),
        (" short and sweet ", "short and sweet"),
        ("word " * 60, ("word " * 40).strip()),
        ("x" * 250, "x" * 200),
    ],
)
def test_the_prompt_is_the_last_200_characters_from_a_word_start(
    text: str, tail: str | None
) -> None:
    assert prompt_tail(text) == tail


def test_the_prompt_never_starts_mid_word() -> None:
    tail = prompt_tail("abcdefghij " * 30)
    assert tail is not None
    assert len(tail) <= 200
    assert tail.startswith("abcdefghij")


def test_s3_uris() -> None:
    assert parse_s3_uri("s3://media/live/a/b/audio/3.wav") == ("media", "live/a/b/audio/3.wav")
    for bad in ("http://media/x", "s3://media", "s3:///x"):
        with pytest.raises(ValueError):
            parse_s3_uri(bad)
