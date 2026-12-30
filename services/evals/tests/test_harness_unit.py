import json
import uuid
from typing import Any

import pytest

from stakeout_evals.harness import Run, prefilter, rehype, reroute, verifier_calls, walk
from stakeout_evals.labels import HypePeakLabel, Labels, Occurrence, TriggerLabel
from stakeout_evals.report import TriggerRecord
from stakeout_shared.db import HypePoint, Stream, TranscriptChunk, Trigger
from stakeout_shared.models import Structured
from stakeout_shared.settings import HypeSettings, TriggersSettings
from stakeout_triggers.cascade import VerifierOutput
from stakeout_triggers.context import Context

SETTINGS = TriggersSettings()


def chunk(seq: int, text: str) -> TranscriptChunk:
    return TranscriptChunk(
        capture_id="r",
        seq=seq,
        stream_time_start=seq * 5.0,
        stream_time_end=seq * 5.0 + 5,
        text=text,
        has_speech=bool(text),
    )


def run(*texts: str) -> Run:
    stream = Stream(id=uuid.uuid4(), stream_id="replay:x:r", url="synthetic:test", title="x")
    return Run(stream, len(texts) * 5.0, [chunk(i, t) for i, t in enumerate(texts)], [])


def record(label_id: str, keyword: str, kind: str = "one_shot") -> TriggerRecord:
    compiled = {
        "status": "ok",
        "summary": label_id,
        "keywords": [keyword],
        "verifier_question": f"{keyword}?",
        "kind": kind,
        "cooldown_s": 120,
    }
    return TriggerRecord(label_id=label_id, text=label_id, compiled=compiled)


def label(label_id: str, *at: float) -> TriggerLabel:
    return TriggerLabel(id=label_id, text=label_id, occurrences=[Occurrence(at=a) for a in at])


async def nothing_reported(_: TranscriptChunk) -> Context:
    return Context()


class Judge:
    def __init__(self, *answers: tuple[str, float]) -> None:
        self.answers = list(answers)
        self.roles: list[str] = []
        self.stream_ids: list[Any] = []
        self.prompts: list[str] = []

    async def generate_structured(self, role: str, prompt: str, *_: Any, **kwargs: Any) -> Any:
        self.roles.append(role)
        self.prompts.append(prompt)
        self.stream_ids.append(kwargs["stream_id"])
        asked = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"id"')]
        decision, confidence = self.answers.pop(0)
        results = [
            {
                "id": q["id"],
                "decision": decision,
                "confidence": confidence,
                "reason": "",
                "evidence_quote": "goal",
            }
            for q in asked
        ]
        return Structured(VerifierOutput.model_validate({"results": results}), uuid.uuid4())


def test_prefilter_reports_passes_and_the_first_pass_after_each_occurrence() -> None:
    result = prefilter(
        run("", "nothing", "a goal", "again a goal"),
        [label("score", 11)],
        [record("score", "goal")],
        SETTINGS,
    )
    assert (result["passes"], result["pass_rate"]) == (2, 0.5)
    assert result["triggers"]["score"]["occurrences"] == [{"at": 11.0, "first_pass_s": -1.0}]
    assert verifier_calls(run("a goal", "goal"), [record("score", "goal")], SETTINGS) == 2


async def test_a_one_shot_trigger_fires_once_and_is_not_asked_again() -> None:
    judge = Judge(("yes", 0.95))
    result = await walk(
        run("a goal", "a goal"),
        [label("score", 0)],
        [record("score", "goal")],
        judge,  # type: ignore[arg-type]
        SETTINGS,
        nothing_reported,
    )
    assert result.alerts == {"score": [0.0]}
    assert judge.roles == ["verifier"]
    assert judge.stream_ids == [None]
    assert len(result.call_ids) == 1


async def test_an_unsure_answer_is_confirmed_and_refusals_of_an_occurrence_are_counted() -> None:
    judge = Judge(("unsure", 0.6), ("no", 0.9), ("unsure", 0.6), ("yes", 0.9))
    result = await walk(
        run("a goal", "a goal"),
        [label("score", 1)],
        [record("score", "goal", kind="repeating")],
        judge,  # type: ignore[arg-type]
        SETTINGS,
        nothing_reported,
    )
    assert judge.roles == ["verifier", "confirmer", "verifier", "confirmer"]
    assert result.alerts == {"score": [5.0]}
    assert "<alerted" not in judge.prompts[0]
    assert (result.refused_first, result.refused_after_alert) == (1, 0)


def stored_trigger() -> Trigger:
    return Trigger(
        id=uuid.uuid4(),
        compiled=record("score", "goal").compiled,
        kind="repeating",
    )


def stored(trigger: Trigger, seq: int, stage: str, confidence: float) -> Any:
    decision = {"decision": "yes", "confidence": confidence}
    return {("r", seq, trigger.id, stage): decision}


def test_reroute_re_decides_from_the_stored_answers_and_names_what_it_cannot() -> None:
    trigger = stored_trigger()
    decisions = stored(trigger, 0, "verifier", 0.6)
    decisions |= stored(trigger, 0, "confirmer", 0.75)
    decisions |= stored(trigger, 1, "verifier", 0.6)
    labels = [label("score", 0.0)]
    a_run = run("goal", "goal", "goal")

    loose = reroute(a_run, labels, {"score": trigger}, decisions, SETTINGS)
    assert loose["alerts"] == {"score": [0.0]}
    # the match at 10 s waited, and the run ended before the stored worker judged it
    assert loose["unknown"] == {"score": [10.0]}

    strict = TriggersSettings(confirm_confidence=0.8)
    result = reroute(a_run, labels, {"score": trigger}, decisions, strict)
    assert result["alerts"] == {"score": []}
    assert result["unknown"] == {"score": [5.0, 10.0]}


def test_rehype_scores_the_stored_signals_with_the_weights_given() -> None:
    a_run = run("x")
    a_run.hype.extend(
        HypePoint(
            window_start=start,
            window_end=start + 10,
            score=0,
            components={"chat_rate": {"raw": 1.0, "z": z, "weight": 1.0}},
        )
        for start, z in ((0, 0.0), (10, 6.0), (20, 0.0))
    )
    labels = Labels(format_version=1, hype_peaks=[HypePeakLabel(at=10.0, size="big")])

    result = rehype(a_run, labels, HypeSettings())

    assert result["recall"] == 1.0


async def test_a_re_run_checks_without_a_keyword_every_30_seconds_as_the_worker_does() -> None:
    played = run("uh-oh", "that goal net fell", "hm", "right", "so", "moving on")
    labels, records = [label("fail", 0.0)], [record("fail", "technical difficulties")]
    judge = Judge(("yes", 0.95))

    result = await walk(played, labels, records, judge, SETTINGS, nothing_reported)  # type: ignore[arg-type]

    assert result.alerts == {"fail": [25.0]}
    assert verifier_calls(played, records, TriggersSettings(sweep_s=0)) == 0


class Saying(Judge):
    """Answers yes to every question, taking each call's `new` from a list."""

    def __init__(self, *new: bool | None) -> None:
        super().__init__()
        self.new = list(new)

    async def generate_structured(self, role: str, prompt: str, *_: Any, **kwargs: Any) -> Any:
        self.roles.append(role)
        self.prompts.append(prompt)
        asked = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"id"')]
        new = self.new.pop(0)
        results = [
            {
                "id": q["id"],
                "decision": "yes",
                "confidence": 0.95,
                "reason": "",
                "evidence_quote": "goal",
                "new": new,
            }
            for q in asked
        ]
        return Structured(VerifierOutput.model_validate({"results": results}), uuid.uuid4())


async def replayed(played: Run, judge: Judge, settings: TriggersSettings = SETTINGS) -> Any:
    labels, records = [label("score", 0.0)], [record("score", "goal", kind="repeating")]
    return await walk(played, labels, records, judge, settings, nothing_reported)  # type: ignore[arg-type]


async def test_a_re_run_judges_every_30_seconds_after_an_alert_and_takes_both_models_word() -> None:
    judge = Saying(None, True, True, True, False)

    result = await replayed(run(*["a goal"] * 13), judge)

    # judged at 0, 30 and 60 s; the later two go to the confirmer
    assert judge.roles == ["verifier", "verifier", "confirmer", "verifier", "confirmer"]
    assert result.alerts == {"score": [0.0, 30.0]}
    assert "<alerted" in judge.prompts[1]


async def test_a_re_run_judges_a_match_left_waiting_at_the_end_as_the_worker_does() -> None:
    judge = Saying(None, True, True)

    result = await replayed(run("a goal", "a goal", "hm"), judge, TriggersSettings(sweep_s=0))

    assert judge.roles == ["verifier", "verifier", "confirmer"]
    assert [d["at"] for d in result.decisions] == [0.0, 5.0, 5.0]


async def test_a_re_run_saves_alerts_past_the_cap_as_quiet() -> None:
    settings = TriggersSettings(double_check_s=0, trigger_per_window=2)

    result = await replayed(run(*["a goal"] * 10), Saying(*[True] * 10), settings)

    assert result.alerts == {"score": [0.0, 15.0, 30.0, 45.0]}
    assert result.quiet == {"score": [30.0, 45.0]}


def mention(label_id: str, keyword: str) -> TriggerRecord:
    made = record(label_id, keyword, kind="repeating")
    assert made.compiled is not None
    return made.model_copy(update={"compiled": {**made.compiled, "mode": "mention"}})


# talk at 0 s and again at 90 s, with silence between
TWICE = ("a goal", *[""] * 17, "a goal")


@pytest.mark.parametrize(("end_s", "alerts"), [(60, [0.0, 90.0]), (120, [0.0])])
async def test_a_re_run_ends_a_conversation_as_the_worker_does(
    end_s: float, alerts: list[float]
) -> None:
    settings = TriggersSettings(sweep_s=0, conversation_end_s=end_s)

    result = await walk(
        run(*TWICE),
        [label("score", 0.0)],
        [mention("score", "goal")],
        Saying(False, False),  # type: ignore[arg-type]
        settings,
        nothing_reported,
    )

    assert result.alerts == {"score": alerts}


@pytest.mark.parametrize(("end_s", "alerts"), [(60, [0.0, 90.0]), (120, [0.0])])
def test_reroute_compares_conversation_lengths_from_the_stored_answers(
    end_s: float, alerts: list[float]
) -> None:
    trigger = stored_trigger()
    trigger.compiled = {**trigger.compiled, "mode": "mention"}
    decisions = {}
    for seq in (0, 18):
        verdict = {"decision": "yes", "confidence": 0.95, "new": False}
        decisions[("r", seq, trigger.id, "verifier")] = verdict
    settings = TriggersSettings(sweep_s=0, conversation_end_s=end_s)

    result = reroute(run(*TWICE), [label("score", 0.0)], {"score": trigger}, decisions, settings)

    assert result["alerts"] == {"score": alerts}
    assert result["unknown"] == {"score": []}


@pytest.mark.parametrize(("gap_s", "alerts"), [(60, [0.0]), (15, [0.0, 50.0])])
def test_reroute_holds_a_different_point_back_as_the_worker_does(
    gap_s: float, alerts: list[float]
) -> None:
    trigger = stored_trigger()
    trigger.compiled = {**trigger.compiled, "mode": "mention"}
    new = {"decision": "yes", "confidence": 0.95, "new": True}
    decisions = {
        ("r", seq, trigger.id, stage): new for seq in (0, 10) for stage in ("verifier", "confirmer")
    }
    settings = TriggersSettings(sweep_s=0, conversation_gap_s=gap_s)

    played = run("a goal", *[""] * 9, "a goal")
    result = reroute(played, [label("score", 0.0)], {"score": trigger}, decisions, settings)

    assert result["alerts"] == {"score": alerts}


def test_reroute_keeps_a_conversation_open_on_the_confirmers_yes() -> None:
    trigger = stored_trigger()
    trigger.compiled = {**trigger.compiled, "mode": "mention"}
    decisions = {}
    for seq in (0, 18, 36):
        unsure = {"decision": "unsure", "confidence": 0.8, "new": None}
        decisions[("r", seq, trigger.id, "verifier")] = unsure
        yes = {"decision": "yes", "confidence": 0.95, "new": False}
        decisions[("r", seq, trigger.id, "confirmer")] = yes
    played = run(*TWICE, *[""] * 17, "a goal")

    settings = TriggersSettings(sweep_s=0)
    result = reroute(played, [label("score", 0.0)], {"score": trigger}, decisions, settings)

    assert result["alerts"] == {"score": [0.0]}


@pytest.mark.parametrize(
    ("level", "newly", "alerts"),
    [(90, True, [0.0]), (95, True, [0.0, 90.0]), (95, False, [0.0])],
)
def test_reroute_reads_an_exciting_stretch_from_the_stored_hype(
    level: int, newly: bool, alerts: list[float]
) -> None:
    trigger = stored_trigger()
    trigger.compiled = {**trigger.compiled, "min_hype": level}
    decisions = {}
    for seq in (0, 18):
        verdict = {"decision": "yes", "confidence": 0.95}
        decisions[("r", seq, trigger.id, "verifier")] = {**verdict, "new": newly}
        decisions[("r", seq, trigger.id, "confirmer")] = {**verdict, "new": False}
    played = run(*TWICE)
    played.hype.extend(
        HypePoint(window_start=start, window_end=start + 10, score=90, components={})
        for start in range(0, 100, 10)
    )
    settings = TriggersSettings(sweep_s=0, conversation_end_s=60, double_check_s=0)

    result = reroute(played, [label("score", 0.0)], {"score": trigger}, decisions, settings)

    assert result["alerts"] == {"score": alerts}
