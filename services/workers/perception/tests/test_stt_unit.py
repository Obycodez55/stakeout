import pytest

from stakeout_perception.common import parse_s3_uri
from stakeout_perception.keyterms import MAX_TERMS, keyterms, names
from stakeout_perception.stt import owned_words, prompt_tail, transcript_message_id
from stakeout_shared.models.base import Word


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


def at(*starts: float) -> list[Word]:
    return [Word(f"w{s}", s, s + 0.2) for s in starts]


def test_every_word_belongs_to_exactly_one_of_two_adjacent_segments() -> None:
    starts = [3.9, 4.4, 4.5, 4.6, 4.9]
    first = owned_words(at(*starts), 5.0, has_context=False)
    second = owned_words(at(*(s - 5.0 for s in starts)), 5.0, has_context=True)
    assert [w.text for w in first] == ["w3.9", "w4.4"]
    assert len(first) + len(second) == len(starts)


def test_a_first_segment_keeps_its_first_word_and_a_short_one_its_last() -> None:
    assert len(owned_words(at(0.0, 2.9), 3.0, has_context=False)) == 2
    assert len(owned_words(at(-1.0, -0.5, 2.9), 3.0, has_context=True)) == 2


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Tell me when Ada Obi's budget is mentioned", ["Ada Obi"]),
        ("Acme vs Globex Cup FINAL Watchalong 2026!! *LIVE*", ["Acme", "Globex Cup"]),
        ("PBAT SCORECARD: Progress, Delivery & Impact | LIVE", ["PBAT SCORECARD", "Progress"]),
        ("tell me when something happens", []),
    ],
)
def test_names_are_runs_of_capitalised_words(text: str, found: list[str]) -> None:
    assert names(text)[: len(found) or None] == found


def test_terms_are_names_and_named_subjects_only() -> None:
    triggers = [
        (
            "Tell me when they talk about fuel prices",
            {"mode": "mention", "keywords": ["fuel prices", "petrol", "price"]},
        ),
        ("Tell me when Ada scores", {"mode": "event", "keywords": ["scores", "goal"]}),
        ("Tell me about ADA", {"mode": "mention", "keywords": ["ada"]}),
    ]
    assert keyterms("Morning Brief with Sam", triggers) == (
        "fuel prices",
        "ADA",
        "Morning Brief",
        "Sam",
    )


def test_the_terms_are_capped() -> None:
    title = ", ".join(f"Name{i}" for i in range(50))
    assert len(keyterms(title, [])) == MAX_TERMS
    assert keyterms(None, []) == ()
