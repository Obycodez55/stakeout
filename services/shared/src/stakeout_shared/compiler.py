import re
import uuid
from html import escape
from importlib.resources import files
from typing import Any, Literal

import re2  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from stakeout_shared.models import Models, ModelUnavailableError

COMPILER_ROLE = "compiler"
COOLDOWN_MIN_S = 120
COOLDOWN_MAX_S = 1800
COOLDOWN_DEFAULT_S = 300
MENTION_COOLDOWN_S = 120
BARE_NUMBER = re.compile(
    r"\d+|nil|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
)
MAX_KEYWORDS = 30
MAX_PATTERNS = 5
MAX_PATTERN_LENGTH = 200
MAX_QUESTION_LENGTH = 200
COMPILER_TOKENS = 1500


def _load_prompt() -> tuple[str, str]:
    text = files("stakeout_shared").joinpath("compiler.md").read_text()
    match = re.fullmatch(r"---\nversion: (\S+)\n---\n(.*)", text, re.DOTALL)
    if match is None:
        raise ValueError("compiler.md has no version front matter")
    return match.group(1), match.group(2).strip()


COMPILER_VERSION, COMPILER_PROMPT = _load_prompt()


def _require_every_field(schema: dict[str, Any]) -> None:
    schema["required"] = list(schema["properties"])


class CompilerOutput(BaseModel):
    # A model may leave out any field its schema calls optional, even one validate_compiled needs.
    model_config = ConfigDict(json_schema_extra=_require_every_field)

    status: Literal["ok", "unsupported"]
    reason: str | None = None
    summary: str | None = None
    keywords: list[str] = Field(default_factory=list)
    patterns: list[str] = Field(default_factory=list)
    mode: str | None = None
    verifier_question: str | None = None
    kind: str | None = None
    cooldown_s: int | None = None
    min_hype: int | None = None


class CompiledTrigger(BaseModel):
    status: Literal["ok", "unsupported"]
    reason: str | None = None
    summary: str | None = None
    keywords: list[str] = Field(default_factory=list)
    patterns: list[str] = Field(default_factory=list)
    mode: Literal["event", "mention"] = "event"
    verifier_question: str | None = None
    kind: Literal["one_shot", "repeating"] = "repeating"
    cooldown_s: int = COOLDOWN_DEFAULT_S
    min_hype: int | None = None


class CompileValidationError(Exception):
    pass


class CompilerFailedError(Exception):
    pass


def _clean_keywords(keywords: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for keyword in keywords:
        cleaned = " ".join(keyword.lower().split())
        if cleaned:
            seen.setdefault(cleaned)
    return list(seen)[:MAX_KEYWORDS]


def _drop_bare_numbers(keywords: list[str]) -> list[str]:
    worded = [keyword for keyword in keywords if not BARE_NUMBER.fullmatch(keyword)]
    return worded or keywords


def _check_patterns(patterns: list[str]) -> list[str]:
    if len(patterns) > MAX_PATTERNS:
        raise CompileValidationError(f"patterns: at most {MAX_PATTERNS}, got {len(patterns)}")
    for pattern in patterns:
        if not pattern.strip() or len(pattern) > MAX_PATTERN_LENGTH:
            raise CompileValidationError(
                f"pattern {pattern!r} is empty or over {MAX_PATTERN_LENGTH} characters"
            )
        try:
            re2.compile(pattern)
        except re2.error as exc:
            raise CompileValidationError(f"pattern {pattern!r} isn't valid RE2: {exc}") from exc
    return patterns


def validate_compiled(raw: CompilerOutput | dict[str, Any]) -> CompiledTrigger:
    try:
        out = raw if isinstance(raw, CompilerOutput) else CompilerOutput.model_validate(raw)
    except ValidationError as exc:
        raise CompileValidationError(str(exc)) from exc
    if out.status == "unsupported":
        reason = (out.reason or "").strip()
        if not reason:
            raise CompileValidationError("reason: an unsupported answer needs a reason")
        return CompiledTrigger(status="unsupported", reason=reason)
    summary = (out.summary or "").strip()
    question = (out.verifier_question or "").strip()
    if not summary:
        raise CompileValidationError("summary: required")
    if not question or len(question) > MAX_QUESTION_LENGTH:
        raise CompileValidationError(
            f"verifier_question: required, at most {MAX_QUESTION_LENGTH} characters"
        )
    mode = out.mode or "event"
    if mode not in ("event", "mention"):
        raise CompileValidationError(f"mode: {mode!r} isn't event or mention")
    kind = out.kind or "repeating"
    if kind not in ("one_shot", "repeating"):
        raise CompileValidationError(f"kind: {kind!r} isn't one_shot or repeating")
    if out.min_hype is not None and not 0 <= out.min_hype <= 100:
        raise CompileValidationError("min_hype: must be 0 to 100")
    keywords = _clean_keywords(out.keywords)
    if mode == "event":
        keywords = _drop_bare_numbers(keywords)
    if not keywords and out.min_hype is None:
        raise CompileValidationError("keywords: empty, and there is no min_hype to rely on")
    cooldown = COOLDOWN_DEFAULT_S if out.cooldown_s is None else out.cooldown_s
    # The model answers 300 unprompted, which hides most repeat talk of a subject.
    if mode == "mention" and cooldown == COOLDOWN_DEFAULT_S:
        cooldown = MENTION_COOLDOWN_S
    return CompiledTrigger(
        status="ok",
        summary=summary,
        keywords=keywords,
        patterns=_check_patterns(out.patterns),
        mode=mode,
        verifier_question=question,
        kind=kind,
        cooldown_s=min(max(cooldown, COOLDOWN_MIN_S), COOLDOWN_MAX_S),
        min_hype=out.min_hype,
    )


def _prompt(text: str, title: str | None, error: str | None) -> str:
    prompt = f"<trigger>{escape(text, quote=False)}</trigger>"
    if title:
        prompt = f'<title untrusted="true">{escape(title, quote=False)}</title>\n{prompt}'
    if error:
        prompt += f"\n\nYour previous answer was rejected: {error}\nAnswer again, fixing that."
    return prompt


async def compile_trigger(
    models: Models,
    text: str,
    *,
    title: str | None = None,
    stream_id: uuid.UUID | None = None,
) -> CompiledTrigger:
    error: str | None = None
    for _ in range(2):
        try:
            answer = await models.generate_structured(
                COMPILER_ROLE,
                _prompt(text, title, error),
                CompilerOutput,
                system=COMPILER_PROMPT,
                prompt_version=COMPILER_VERSION,
                stream_id=stream_id,
                max_tokens=COMPILER_TOKENS,
            )
        except ModelUnavailableError as exc:
            raise CompilerFailedError(str(exc)) from exc
        try:
            return validate_compiled(answer.value)
        except CompileValidationError as exc:
            error = str(exc)
    raise CompilerFailedError(f"the compiled form failed validation twice: {error}")
