import pytest

from stakeout_perception.chat.stats import (
    TOP_EMOTES,
    TOP_TOKENS,
    WindowMessage,
    author_hash,
    normalise_tokens,
    window_stats,
    youtube_emotes,
)


def msg(
    text: str, author: str = "a", at: float = 0.0, emotes: tuple[str, ...] = ()
) -> WindowMessage:
    return WindowMessage(at, author_hash("yt:x", author), text, emotes)


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("LOOOOOL", ["lol"]),
        ("lmaooo that was GOOD", ["lmao", "good"]),
        ("wooow", ["wow"]),
        ("the cool cool play", ["cool", "cool", "play"]),
        ("is it a 100 or what", ["100"]),
        ("", []),
        ("!!! ???", []),
    ],
)
def test_tokens_are_lowercased_collapsed_and_stripped_of_stopwords(
    text: str, tokens: list[str]
) -> None:
    assert normalise_tokens(text) == tokens


def test_emotes_are_not_counted_as_tokens() -> None:
    assert normalise_tokens("Kappa nice Kappa", emotes=("Kappa",)) == ["nice"]


def test_youtube_emotes_are_custom_shortcodes_and_unicode_emoji() -> None:
    assert youtube_emotes("gg :_pog: nice 🔥🔥 and :hand-pink-waving: ok") == [
        ":_pog:",
        "🔥",
        "🔥",
        ":hand-pink-waving:",
    ]


def test_a_text_without_emotes_has_none() -> None:
    assert youtube_emotes("it is 10:30 or 11:45 now") == []


def test_an_empty_window_has_zero_everything() -> None:
    stats = window_stats([])
    assert (stats.message_count, stats.unique_authors, stats.emote_count) == (0, 0, 0)
    assert (stats.top_emotes, stats.top_tokens, stats.sample) == ([], [], [])


def test_counts_authors_and_emotes() -> None:
    stats = window_stats(
        [
            msg("lol", "a", 1, (":_pog:",)),
            msg("LOOOL", "a", 2, (":_pog:", "🔥")),
            msg("wow", "b", 3),
        ]
    )
    assert stats.message_count == 3
    assert stats.unique_authors == 2
    assert stats.emote_count == 3
    assert stats.top_emotes == [
        {"emote": ":_pog:", "count": 2},
        {"emote": "🔥", "count": 1},
    ]
    assert stats.top_tokens == [{"token": "lol", "count": 2}, {"token": "wow", "count": 1}]


def test_the_top_lists_are_capped_and_ties_break_alphabetically() -> None:
    words = " ".join(f"w{i:02d}" for i in range(TOP_TOKENS + 5))
    emotes = tuple(f":e{i:02d}:" for i in range(TOP_EMOTES + 3))
    stats = window_stats([msg(words, emotes=emotes)])
    assert len(stats.top_tokens) == TOP_TOKENS
    assert stats.top_tokens[0] == {"token": "w00", "count": 1}
    assert len(stats.top_emotes) == TOP_EMOTES
    assert stats.emote_count == TOP_EMOTES + 3


def test_the_sample_keeps_up_to_ten_messages_spread_across_the_window_without_authors() -> None:
    stats = window_stats([msg(f"m{i}", at=i * 0.1) for i in range(30)])
    assert len(stats.sample) == 10
    assert stats.sample[0] == {"stream_time": 0.0, "text": "m0"}
    assert stats.sample[-1]["text"] == "m27"
    assert all(set(item) == {"stream_time", "text"} for item in stats.sample)


def test_a_short_window_samples_every_message_in_order() -> None:
    stats = window_stats([msg("b", at=2), msg("a", at=1)])
    assert [s["text"] for s in stats.sample] == ["a", "b"]


def test_the_author_hash_is_stable_and_hides_the_author() -> None:
    assert author_hash("yt:x", "UC123") == author_hash("yt:x", "UC123")
    assert author_hash("yt:x", "UC123") != author_hash("yt:y", "UC123")
    assert "UC123" not in author_hash("yt:x", "UC123")
