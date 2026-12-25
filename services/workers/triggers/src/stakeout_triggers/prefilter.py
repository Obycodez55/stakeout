import re
from collections.abc import Iterator, Sequence

import re2  # type: ignore[import-untyped]
import structlog

log = structlog.get_logger("stakeout.triggers.prefilter")


def _match_ends(text: str, keywords: Sequence[str], patterns: Sequence[str]) -> Iterator[int]:
    for keyword in keywords:
        words = r"\s+".join(re.escape(word) for word in keyword.split())
        if words:
            for match in re.finditer(rf"(?<!\w){words}(?!\w)", text, re.IGNORECASE):
                yield match.end()
    for pattern in patterns:
        try:
            compiled = re2.compile(f"(?i){pattern}")
        except re2.error:
            log.warning("prefilter.bad_pattern", pattern=pattern)
            continue
        for match in compiled.finditer(text):
            yield match.end()


def matches_new_text(
    earlier: str, new: str, keywords: Sequence[str], patterns: Sequence[str]
) -> bool:
    if not new:
        return False
    # The earlier text is only there to complete a phrase that straddles the boundary.
    text = f"{earlier} {new}"
    boundary = len(earlier) + 1
    return any(end > boundary for end in _match_ends(text, keywords, patterns))
