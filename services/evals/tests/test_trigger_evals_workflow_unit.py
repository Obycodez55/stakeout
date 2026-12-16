import re
from pathlib import Path
from typing import Any

import yaml

from stakeout_shared.models.config import load_models_file, resolve_roles

WORKFLOW = Path(__file__).parents[3] / ".github" / "workflows" / "trigger-evals.yml"
PROVIDER_KEYS = ("ANTHROPIC_API_KEY", "GROQ_API_KEY")


def workflow() -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text())
    return loaded


def jobs() -> list[dict[str, Any]]:
    return list(workflow()["jobs"].values())


def steps() -> list[dict[str, Any]]:
    return [step for job in jobs() for step in job["steps"]]


def test_it_only_starts_by_hand() -> None:
    # YAML 1.1 reads the key `on` as true
    assert list(workflow()[True]) == ["workflow_dispatch"]


def test_no_expression_is_pasted_into_a_script() -> None:
    scripts = [step["run"] for step in steps() if "run" in step]
    assert scripts
    assert not [script for script in scripts if "${{" in script]


def test_actions_are_pinned_to_a_commit() -> None:
    used = [step["uses"] for step in steps() if "uses" in step]
    assert used
    assert all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", action) for action in used)


def test_nothing_is_uploaded_from_the_runner() -> None:
    assert not [step for step in steps() if "upload" in step.get("uses", "")]


def test_every_job_has_a_timeout() -> None:
    assert all("timeout-minutes" in job for job in jobs())


def test_provider_keys_are_only_given_to_the_steps_that_need_them() -> None:
    for job in jobs():
        job_env = job.get("env", {})
        assert not [name for name in job_env if name in PROVIDER_KEYS]
        assert "secrets." not in str(job_env)


def test_every_model_in_the_run_is_one_a_linux_runner_can_call() -> None:
    env = jobs()[0]["env"]
    overrides = {
        name.removeprefix("MODELS__ROLES__").lower(): value
        for name, value in env.items()
        if name.startswith("MODELS__ROLES__")
    }
    models = load_models_file()
    profile = env["MODELS__PROFILE"]
    chains = resolve_roles(models, profile, overrides, list(models.profiles[profile]))

    providers = {ref.provider for chain in chains.values() for ref in chain.models}

    assert providers == {"anthropic", "groq"}
