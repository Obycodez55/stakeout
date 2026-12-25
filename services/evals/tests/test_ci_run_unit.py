import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from stakeout_evals.ci_run import PlanError, format_run_summary, plan_sets, wait_until_ready
from stakeout_evals.cli import main
from stakeout_evals.collect import NotReadyError
from stakeout_evals.report import ModelUsage
from stakeout_shared.replays import (
    AudioInfo,
    BuildParameters,
    Provenance,
    ReplayManifest,
    write_manifest,
)

TRIGGERS = [{"id": "price", "text": "tell me the price", "occurrences": []}]


def write_set(
    replays_dir: Path, name: str, duration: float, triggers: list[Any] = TRIGGERS
) -> None:
    write_manifest(
        replays_dir / name,
        ReplayManifest(
            name=name,
            duration=duration,
            audio=AudioInfo(chunk_count=1, total_samples=1),
            frames=[],
            sha256={},
            provenance=Provenance(origin="x", end_offset=duration, ffmpeg_version="7.1"),
            build=BuildParameters(scheduled_interval=20.0),
        ),
    )
    (replays_dir / name / "labels.json").write_text(
        json.dumps({"format_version": 1, "triggers": triggers})
    )


@pytest.mark.parametrize("raw", ["one two", "one,two", " one ,\n two, ", "one two one"])
def test_sets_may_be_separated_by_spaces_or_commas(raw: str, tmp_path: Path) -> None:
    write_set(tmp_path, "one", 60)
    write_set(tmp_path, "two", 60)
    assert plan_sets(raw, tmp_path, allow_long=False) == ["one", "two"]


@pytest.mark.parametrize("raw", ["$(id)", "one;rm", "../one", "-h", "", " , "])
def test_anything_but_plain_set_names_is_refused(raw: str, tmp_path: Path) -> None:
    write_set(tmp_path, "one", 60)
    with pytest.raises(PlanError):
        plan_sets(raw, tmp_path, allow_long=False)


def test_an_hour_in_total_runs_without_asking(tmp_path: Path) -> None:
    write_set(tmp_path, "one", 1800)
    write_set(tmp_path, "two", 1800)
    assert plan_sets("one two", tmp_path, allow_long=False) == ["one", "two"]


def test_over_an_hour_in_total_needs_allow_long(tmp_path: Path) -> None:
    write_set(tmp_path, "one", 1800)
    write_set(tmp_path, "two", 1801)
    with pytest.raises(PlanError, match="allow_long"):
        plan_sets("one two", tmp_path, allow_long=False)
    assert plan_sets("one two", tmp_path, allow_long=True) == ["one", "two"]


def test_a_set_that_isnt_in_the_repo_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PlanError, match="nope"):
        plan_sets("nope", tmp_path, allow_long=False)


def test_a_set_without_trigger_labels_is_refused(tmp_path: Path) -> None:
    write_set(tmp_path, "one", 60, triggers=[])
    with pytest.raises(PlanError, match="labels no triggers"):
        plan_sets("one", tmp_path, allow_long=False)


def test_the_plan_command_prints_a_step_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_set(tmp_path, "one", 3601)
    args = ["--replays-dir", str(tmp_path), "plan", "--sets=one"]

    assert main(args) == 1
    assert capsys.readouterr().out == ""

    assert main([*args, "--allow-long"]) == 0
    assert capsys.readouterr().out == "sets=one\n"


def _usage(role: str, calls: int, cost: str, unpriced: int = 0) -> ModelUsage:
    return ModelUsage(
        role=role,
        provider="anthropic",
        model="m",
        calls=calls,
        errors=0,
        cost_usd=cost,
        unpriced_calls=unpriced,
        input_tokens=10,
        output_tokens=2,
    )


def _report(results_dir: Path, name: str, status: str, failures: list[str]) -> None:
    path = results_dir / name / "r1.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "collected": {"status": status, "failure": None},
                "scores": {"triggers": {"precision": 0.5, "recall": 1.0, "failures": failures}},
            }
        )
    )


def test_the_summary_totals_the_cost_and_names_each_sets_result(tmp_path: Path) -> None:
    _report(tmp_path, "good", "complete", [])
    _report(tmp_path, "bad", "complete", ["trigger precision 50% is below 80%"])

    text = format_run_summary(
        [_usage("compiler", 3, "0.0120"), _usage("verifier", 40, "0.0050")],
        ["good", "bad", "never"],
        tmp_path,
    )

    assert "**Total: $0.0170** across 43 model calls" in text
    assert "| compiler | anthropic:m | 3 | 0 | $0.0120 |" in text
    assert "| good | passed |" in text
    assert "| bad | FAILED |" in text
    assert "trigger precision 50% is below 80%" in text
    assert "| never | no report |" in text


def test_the_summary_says_when_the_total_is_missing_prices(tmp_path: Path) -> None:
    text = format_run_summary([_usage("verifier", 2, "0", unpriced=2)], [], tmp_path)
    assert "2 calls have no price" in text


class _Consumers:
    def __init__(self, idle_ms: int) -> None:
        self.idle_ms = idle_ms

    async def xinfo_consumers(self, stream: str, group: str) -> list[dict[str, int]]:
        return [{"idle": self.idle_ms}]


def _api(statuses: list[int]) -> httpx.AsyncClient:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(statuses.pop(0) if len(statuses) > 1 else statuses[0], json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://api")


async def test_waiting_ends_once_the_api_and_workers_are_up() -> None:
    async with _api([503, 503, 200]) as http:
        await wait_until_ready(http, _Consumers(0), timeout_s=5, poll_s=0)  # type: ignore[arg-type]


async def test_waiting_gives_up_and_says_what_is_missing() -> None:
    async with _api([200]) as http:
        with pytest.raises(NotReadyError, match="no live consumer"):
            await wait_until_ready(http, _Consumers(60_000), timeout_s=0, poll_s=0)  # type: ignore[arg-type]
