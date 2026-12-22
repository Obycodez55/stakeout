import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from stakeout_shared.compiler import CompiledTrigger, CompilerFailedError

PASS_THRESHOLD = 18


class Expect(BaseModel):
    status: Literal["ok", "unsupported"]
    kind: Literal["one_shot", "repeating"] | None = None
    mode: Literal["event", "mention"] | None = None
    keyword_sets: list[list[str]] = Field(default_factory=list)
    absent_keywords: list[str] = Field(default_factory=list)
    min_hype: bool = False


class Sample(BaseModel):
    id: str
    text: str
    title: str | None = None
    expect: Expect


class SampleResult(BaseModel):
    id: str
    text: str
    passed: bool
    problems: list[str]
    compiled: CompiledTrigger | None


class CompilerEval(BaseModel):
    total: int
    passed: int
    results: list[SampleResult]


def load_samples(path: Path) -> list[Sample]:
    return [Sample.model_validate(item) for item in json.loads(path.read_text(encoding="utf-8"))]


def check_sample(sample: Sample, compiled: CompiledTrigger) -> list[str]:
    expect = sample.expect
    if compiled.status != expect.status:
        return [f"status is {compiled.status}, expected {expect.status}"]
    if expect.status == "unsupported":
        return []
    problems = []
    if expect.kind and compiled.kind != expect.kind:
        problems.append(f"kind is {compiled.kind}, expected {expect.kind}")
    if expect.mode and compiled.mode != expect.mode:
        problems.append(f"mode is {compiled.mode}, expected {expect.mode}")
    for term in expect.absent_keywords:
        if any(term in keyword for keyword in compiled.keywords):
            problems.append(f"a keyword has a name it wasn't given: {term}")
    for terms in expect.keyword_sets:
        if not any(term in keyword for term in terms for keyword in compiled.keywords):
            problems.append(f"no keyword matches any of: {', '.join(terms)}")
    if expect.min_hype and compiled.min_hype is None:
        problems.append("min_hype is not set")
    return problems


async def run_samples(
    samples: list[Sample], compile_one: Callable[[str, str | None], Awaitable[CompiledTrigger]]
) -> CompilerEval:
    results = []
    for sample in samples:
        try:
            compiled = await compile_one(sample.text, sample.title)
        except CompilerFailedError as exc:
            results.append(
                SampleResult(
                    id=sample.id,
                    text=sample.text,
                    passed=False,
                    problems=[f"compile failed: {exc}"],
                    compiled=None,
                )
            )
            continue
        problems = check_sample(sample, compiled)
        results.append(
            SampleResult(
                id=sample.id,
                text=sample.text,
                passed=not problems,
                problems=problems,
                compiled=compiled,
            )
        )
    return CompilerEval(total=len(results), passed=sum(r.passed for r in results), results=results)


def format_compiler_summary(result: CompilerEval, threshold: int) -> str:
    lines = [f"compiler samples passing: {result.passed}/{result.total} (need {threshold})"]
    for item in result.results:
        if not item.passed:
            lines.append(f"  FAIL {item.id}: {'; '.join(item.problems)}")
    return "\n".join(lines)


def write_compiler_report(results_dir: Path, result: CompilerEval, *, profile: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = results_dir / "compiler" / f"{stamp}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {"profile": profile, **result.model_dump(mode="json")}
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return path
