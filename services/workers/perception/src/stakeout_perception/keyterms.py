"""Names and terms a stream's speech is likely to hold, to tell a speech provider to expect.

A provider told to expect a word can hear it where it wasn't said, so this takes only names and
the subjects people asked to hear about, never a whole sentence or the general words around them."""

import re
from collections.abc import Iterable, Sequence
from typing import Any

MAX_TERMS = 20
MAX_TERM_WORDS = 4
MAX_TERM_LENGTH = 40

# Words that are capitalised for their place in a sentence or a title, on any kind of stream.
GENERIC = frozenset(
    "a about after all alert an and any are as at be been before breaking by can do does episode "  # noqa: SIM905
    "final finally for from full get gets has have he her his how i if in into is it its latest "
    "let live me mentioned mentions more my news no not notify now of official on one or our "
    "out over part ping reaction say says she show so someone something stream talk tell than "
    "that the their them there they this to today tonight up us versus video vs was watch "
    "watchalong we what when whenever where which who why will with you your".split()
)
WORD = re.compile(r"[^\W_]+(?:['\u2019\-][^\W_]+)*")
# Punctuation and symbols that end a name, so two names either side of one stay apart.
BREAK = re.compile(r"[^\w\s'\u2019\-&]+|\s[-&]\s|\s&\s")


def names(text: str) -> list[str]:
    """Runs of capitalised words, without the generic ones at either end."""
    found: list[str] = []
    for part in BREAK.split(text):
        run: list[str] = []
        for word in [*WORD.findall(part), ""]:
            word = re.sub(r"['\u2019]s$", "", word)
            if word[:1].isupper():
                run.append(word)
                continue
            while run and run[0].lower() in GENERIC:
                run.pop(0)
            while run and run[-1].lower() in GENERIC:
                run.pop()
            if 0 < len(run) <= MAX_TERM_WORDS:
                found.append(" ".join(run))
            run = []
    return found


def subjects(trigger_text: str, compiled: dict[str, Any]) -> list[str]:
    """The keywords of a mention trigger that its own text names, spelled as the text has them."""
    if compiled.get("mode") != "mention":
        return []
    found = []
    for keyword in compiled.get("keywords") or []:
        match = re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", trigger_text, re.IGNORECASE)
        if match and keyword.lower() not in GENERIC:
            found.append(match.group())
    return found


def keyterms(title: str | None, triggers: Iterable[tuple[str, dict[str, Any]]]) -> Sequence[str]:
    triggers = list(triggers)
    candidates = [term for text, compiled in triggers for term in subjects(text, compiled)]
    candidates += [term for text, _ in triggers for term in names(text)]
    candidates += names(title or "")
    unique: dict[str, str] = {}
    for term in candidates:
        if 1 < len(term) <= MAX_TERM_LENGTH and not term.isdigit():
            unique.setdefault(term.lower(), term)
    return tuple(unique.values())[:MAX_TERMS]
