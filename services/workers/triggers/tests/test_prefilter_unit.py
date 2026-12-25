import pytest

from stakeout_triggers.prefilter import matches_new_text


@pytest.mark.parametrize(
    ("earlier", "new", "keywords", "patterns", "expected"),
    [
        ("", "the price is out", ["price"], [], True),
        ("", "THE Price, finally", ["price"], [], True),
        ("", "priceless moments", ["price"], [], False),
        ("they named the price", "and moved on", ["price"], [], False),
        ("all of this is brought to", "you by acme", ["brought to you by"], [], True),
        ("brought to you by acme", "thanks everyone", ["brought to you by"], [], False),
        ("price price", "what a price", ["price"], [], True),
        ("", "use Code SAVE20 today", [], ["code [a-z0-9]{3,}"], True),
        ("use code SAVE20", "today", [], ["code [a-z0-9]{3,}"], False),
        ("it costs", "$499 at launch", [], [r"\$\d+"], True),
        ("", "", ["price"], [r"\$\d+"], False),
    ],
)
def test_only_a_match_ending_in_the_new_text_counts(
    earlier: str, new: str, keywords: list[str], patterns: list[str], expected: bool
) -> None:
    assert matches_new_text(earlier, new, keywords, patterns) is expected
