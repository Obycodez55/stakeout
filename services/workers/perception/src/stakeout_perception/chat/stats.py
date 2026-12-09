import hashlib
import re
from collections import Counter
from dataclasses import dataclass

TOP_EMOTES = 10
TOP_TOKENS = 20
SAMPLE_SIZE = 10

STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "i",
        "if",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "she",
        "so",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "who",
        "will",
        "with",
        "you",
        "your",
        "im",
        "u",
        "ur",
        "just",
    }
)

_WORD = re.compile(r"\w+")
_REPEATS = re.compile(r"(.)\1{2,}")
_CUSTOM_EMOJI = re.compile(r"(?<![\w:]):[A-Za-z_][\w-]*:(?![\w:])")
_UNICODE_EMOJI = re.compile("[\U0001f300-\U0001faff☀-➿]")


@dataclass(frozen=True)
class WindowMessage:
    stream_time: float
    author_hash: str
    text: str
    emotes: tuple[str, ...] = ()


@dataclass(frozen=True)
class WindowStats:
    message_count: int
    unique_authors: int
    emote_count: int
    top_emotes: list[dict[str, str | int]]
    top_tokens: list[dict[str, str | int]]
    sample: list[dict[str, str | float]]


def author_hash(stream_id: str, author: str) -> str:
    return hashlib.sha256(f"{stream_id}:{author}".encode()).hexdigest()[:16]


def youtube_emotes(text: str) -> list[str]:
    found = [(m.start(), m[0]) for m in _CUSTOM_EMOJI.finditer(text)]
    found += [(m.start(), m[0]) for m in _UNICODE_EMOJI.finditer(text)]
    return [emote for _, emote in sorted(found)]


def normalise_tokens(text: str, emotes: tuple[str, ...] = ()) -> list[str]:
    for emote in emotes:
        text = text.replace(emote, " ")
    tokens = (_REPEATS.sub(r"\1", word) for word in _WORD.findall(text.lower()))
    return [token for token in tokens if token not in STOPWORDS]


def _top(counts: Counter[str], limit: int, key: str) -> list[dict[str, str | int]]:
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [{key: name, "count": count} for name, count in ranked[:limit]]


def _sample(messages: list[WindowMessage]) -> list[dict[str, str | float]]:
    ordered = sorted(messages, key=lambda m: m.stream_time)
    if len(ordered) > SAMPLE_SIZE:
        ordered = [ordered[i * len(ordered) // SAMPLE_SIZE] for i in range(SAMPLE_SIZE)]
    return [{"stream_time": m.stream_time, "text": m.text} for m in ordered]


def window_stats(messages: list[WindowMessage]) -> WindowStats:
    emotes: Counter[str] = Counter()
    tokens: Counter[str] = Counter()
    for message in messages:
        emotes.update(message.emotes)
        tokens.update(normalise_tokens(message.text, message.emotes))
    return WindowStats(
        message_count=len(messages),
        unique_authors=len({m.author_hash for m in messages}),
        emote_count=sum(emotes.values()),
        top_emotes=_top(emotes, TOP_EMOTES, "emote"),
        top_tokens=_top(tokens, TOP_TOKENS, "token"),
        sample=_sample(messages),
    )
