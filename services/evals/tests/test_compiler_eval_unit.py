import json
from pathlib import Path

from stakeout_evals.compiler_eval import (
    Sample,
    check_sample,
    load_samples,
    run_samples,
    write_compiler_report,
)
from stakeout_shared.compiler import CompiledTrigger, CompilerFailedError

SAMPLES = Path(__file__).parents[3] / "evals" / "compiler" / "samples.json"


def compiled(**overrides: object) -> CompiledTrigger:
    fields: dict[str, object] = {
        "status": "ok",
        "summary": "s",
        "keywords": ["price", "costs"],
        "verifier_question": "q?",
        "kind": "one_shot",
    }
    fields.update(overrides)
    return CompiledTrigger.model_validate(fields)


def sample(**expect: object) -> Sample:
    base: dict[str, object] = {"status": "ok", "kind": "one_shot", "keyword_sets": [["price"]]}
    base.update(expect)
    return Sample.model_validate({"id": "x", "text": "t", "expect": base})


def test_the_committed_samples_are_twenty_and_cover_both_statuses() -> None:
    samples = load_samples(SAMPLES)
    assert len(samples) == 20
    assert len({s.id for s in samples}) == 20
    statuses = {s.expect.status for s in samples}
    assert statuses == {"ok", "unsupported"}
    assert any(s.expect.min_hype for s in samples)
    assert {s.expect.kind for s in samples if s.expect.status == "ok"} == {"one_shot", "repeating"}


def test_a_matching_compile_passes() -> None:
    assert check_sample(sample(), compiled()) == []


def test_a_keyword_set_needs_one_of_its_terms() -> None:
    problems = check_sample(
        sample(keyword_sets=[["dollars", "cost"]]), compiled(keywords=["price"])
    )
    assert problems == ["no keyword matches any of: dollars, cost"]
    assert (
        check_sample(sample(keyword_sets=[["dollars", "cost"]]), compiled(keywords=["costs"])) == []
    )


def test_a_wrong_status_or_kind_fails() -> None:
    assert check_sample(sample(), compiled(status="unsupported", reason="r", summary=None))
    assert check_sample(sample(kind="repeating"), compiled()) == [
        "kind is one_shot, expected repeating"
    ]


def test_an_expected_min_hype_must_be_set() -> None:
    wild = sample(min_hype=True, keyword_sets=[])
    assert check_sample(wild, compiled(keywords=[], min_hype=70)) == []
    assert check_sample(wild, compiled(keywords=["wild"])) == ["min_hype is not set"]


def test_an_unsupported_expectation_checks_status_only() -> None:
    no = Sample.model_validate({"id": "x", "text": "t", "expect": {"status": "unsupported"}})
    assert check_sample(no, compiled(status="unsupported", reason="r", summary=None)) == []
    assert check_sample(no, compiled()) == ["status is ok, expected unsupported"]


async def test_run_samples_counts_passes_and_records_failures(tmp_path: Path) -> None:
    samples = load_samples(SAMPLES)[:3]

    async def compile_one(text: str, title: str | None) -> CompiledTrigger:
        if text == samples[2].text:
            raise CompilerFailedError("down")
        return compiled(keywords=["price", "release date", "guest"], kind=samples[1].expect.kind)

    result = await run_samples(samples, compile_one)
    assert result.total == 3
    assert result.passed == 2
    assert result.results[2].problems == ["compile failed: down"]
    path = write_compiler_report(tmp_path, result, profile="cloud")
    assert json.loads(path.read_text())["passed"] == 2


def test_a_wrong_mode_or_a_remembered_name_fails() -> None:
    assert check_sample(sample(mode="mention"), compiled()) == ["mode is event, expected mention"]
    assert check_sample(
        sample(absent_keywords=["curry"]), compiled(keywords=["price", "curry"])
    ) == ["a keyword has a name it wasn't given: curry"]
