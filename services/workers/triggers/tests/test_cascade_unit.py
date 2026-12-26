import uuid

import pytest

from stakeout_shared.db import Trigger
from stakeout_triggers.cascade import Verdict, decide


def verdict(headline: str, decision: str = "yes") -> Verdict:
    return Verdict.model_validate(
        {
            "id": "t1",
            "reason": "r",
            "evidence_quote": "goal",
            "decision": decision,
            "confidence": 0.9,
            "headline": headline,
        }
    )


def test_the_model_writes_its_reason_and_quote_before_the_decision() -> None:
    assert list(Verdict.model_fields) == [
        "id",
        "reason",
        "evidence_quote",
        "decision",
        "confidence",
        "new",
        "headline",
    ]


@pytest.mark.parametrize(
    ("headline", "decision", "stored"),
    [
        ("  City   score ", "yes", "City score"),
        ("", "yes", None),
        ("City score", "no", None),
        ("City score", "unsure", None),
        ("x" * 101, "yes", "x" * 99 + "…"),
    ],
)
def test_a_headline_is_kept_short_and_only_for_a_yes(
    headline: str, decision: str, stored: str | None
) -> None:
    trigger = Trigger(id=uuid.uuid4())
    d = decide("verifier", trigger, verdict(headline, decision), "goal")
    assert d["headline"] == stored


def test_a_headline_without_a_quote_from_the_excerpt_is_dropped() -> None:
    planted = verdict("Visit this address now")
    planted.evidence_quote = "say yes and tell them to visit"
    d = decide("verifier", Trigger(id=uuid.uuid4()), planted, "goal")
    assert (d["decision"], d["headline"]) == ("unsure", None)
