import json
from pathlib import Path

import pytest

from stakeout_evals.cli import main
from stakeout_evals.labels import Labels, MomentLabel
from stakeout_evals.report import (
    Collected,
    HypeCollected,
    MomentRecord,
    build_report,
    read_report,
    write_report,
)
from stakeout_evals.runner import replay_args, timeout_seconds
from stakeout_shared.replays import (
    AudioInfo,
    BuildParameters,
    Provenance,
    ReplayManifest,
    write_manifest,
)


def write_set(replays: Path, labels: dict[str, object] | None) -> Path:
    set_dir = replays / "_synthetic"
    write_manifest(
        set_dir,
        ReplayManifest(
            name="_synthetic",
            duration=60.0,
            audio=AudioInfo(chunk_count=12, total_samples=960_000),
            frames=[],
            sha256={},
            provenance=Provenance(origin="synthetic:lavfi", end_offset=60.0, ffmpeg_version="x"),
            build=BuildParameters(scheduled_interval=10.0),
        ),
    )
    if labels is not None:
        (set_dir / "labels.json").write_text(json.dumps(labels))
    return set_dir


def stored_run(results: Path) -> None:
    collected = Collected(
        set_name="_synthetic",
        run_id="r1",
        stream_id="replay:_synthetic:r1",
        duration_s=60.0,
        status="complete",
        profile="local",
        moments=[
            MomentRecord(
                id="m", start=19.0, end=24.0, kind="scene", title="Cut", detail="", quotes=[]
            )
        ],
        hype=HypeCollected(available=False, reason="no hype"),
    )
    labels = Labels(format_version=1, moments=[MomentLabel(id="old", at=500.0)])
    write_report(results, build_report(collected, labels))


def test_score_rescores_a_stored_run_against_the_current_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    replays, results = tmp_path / "replays", tmp_path / "results"
    write_set(
        replays,
        {"format_version": 1, "moments": [{"id": "cut", "at": "00:00:19", "keywords": ["cut"]}]},
    )
    stored_run(results)

    code = main(["--replays-dir", str(replays), "--results-dir", str(results), "score", "r1"])

    assert code == 0
    assert "hit   cut" in capsys.readouterr().out
    assert read_report(results / "_synthetic" / "r1.json")["scores"]["moments"]["recall"] == 1.0


def test_score_of_an_unknown_run_fails_with_a_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["--results-dir", str(tmp_path), "score", "nope"])
    assert code == 1
    assert "nope" in capsys.readouterr().err


def test_run_refuses_a_set_without_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:1/db")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:1/0")
    for name, value in {
        "S3_ENDPOINT": "http://localhost:1",
        "S3_ACCESS_KEY": "k",
        "S3_SECRET_KEY": "s",
        "S3_BUCKET": "b",
    }.items():
        monkeypatch.setenv(name, value)
    write_set(tmp_path / "replays", None)

    code = main(["--replays-dir", str(tmp_path / "replays"), "run", "_synthetic"])

    assert code == 1
    assert "labels.json" in capsys.readouterr().err


def test_run_refuses_when_the_stack_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:1/db")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:1/0")
    for name, value in {
        "S3_ENDPOINT": "http://localhost:1",
        "S3_ACCESS_KEY": "k",
        "S3_SECRET_KEY": "s",
        "S3_BUCKET": "b",
    }.items():
        monkeypatch.setenv(name, value)
    write_set(tmp_path / "replays", {"format_version": 1})

    code = main(
        [
            "--replays-dir",
            str(tmp_path / "replays"),
            "--results-dir",
            str(tmp_path / "results"),
            "run",
            "_synthetic",
            "--api-url",
            "http://127.0.0.1:1",
        ]
    )

    assert code == 1
    assert "just dev" in capsys.readouterr().err
    assert not (tmp_path / "results").exists()


def test_the_replay_is_played_at_the_requested_pace() -> None:
    for pace in ("realtime", "fast"):
        args = replay_args(Path("replays/set"), "r1", pace)
        assert args[args.index("--pace") + 1] == pace


def test_a_realtime_run_gets_the_playback_time_on_top_of_the_drain_allowance() -> None:
    assert timeout_seconds(300.0, "fast") == 3 * 300.0 + 120.0
    assert timeout_seconds(300.0, "realtime") == 4 * 300.0 + 120.0
    assert timeout_seconds(300.0) == timeout_seconds(300.0, "realtime")
