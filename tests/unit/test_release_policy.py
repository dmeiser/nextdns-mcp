"""Unit tests for the shared release-label policy (issue #1059)."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.release_policy import (
    ERROR_MISSING_RELEASE_LABEL,
    ERROR_MULTIPLE_BUMPS,
    ERROR_NO_RELEASE_WITH_BUMP,
    PolicyDecision,
    evaluate,
    main,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
VERSION_GUARD = REPO_ROOT / ".github" / "workflows" / "version-guard.yml"
AUTO_RELEASE = REPO_ROOT / ".github" / "workflows" / "auto-release.yml"


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["bump-patch"], PolicyDecision(True, "patch", False, ())),
        (["bump-minor"], PolicyDecision(True, "minor", False, ())),
        (["bump-major"], PolicyDecision(True, "major", False, ())),
        (["no-release"], PolicyDecision(True, None, True, ())),
        (["dependencies", "bump-patch"], PolicyDecision(True, "patch", False, ())),
        (
            [],
            PolicyDecision(False, None, False, (ERROR_MISSING_RELEASE_LABEL,)),
        ),
        (
            ["dependencies"],
            PolicyDecision(False, None, False, (ERROR_MISSING_RELEASE_LABEL,)),
        ),
        (
            ["bump-patch", "bump-minor"],
            PolicyDecision(False, None, False, (ERROR_MULTIPLE_BUMPS,)),
        ),
        (
            ["bump-patch", "bump-major"],
            PolicyDecision(False, None, False, (ERROR_MULTIPLE_BUMPS,)),
        ),
        (
            ["no-release", "bump-patch"],
            PolicyDecision(False, None, True, (ERROR_NO_RELEASE_WITH_BUMP,)),
        ),
        (
            ["no-release", "bump-patch", "bump-minor"],
            PolicyDecision(
                False,
                None,
                True,
                (ERROR_NO_RELEASE_WITH_BUMP, ERROR_MULTIPLE_BUMPS),
            ),
        ),
    ],
)
def test_evaluate_decision_table(labels: list[str], expected: PolicyDecision):
    """A single bump releases, ``no-release`` alone skips, the rest are invalid."""
    assert evaluate(labels) == expected


def test_evaluate_duplicate_labels_do_not_count_twice():
    """A label listed twice is still one bump, not a multiple-bump error."""
    assert evaluate(["bump-patch", "bump-patch"]) == PolicyDecision(True, "patch", False, ())


def test_cli_evaluate_emits_the_decision_as_json(capsys):
    """The CLI prints the decision the workflows consume, always exit 0."""
    assert main(["evaluate", "--labels-json", '["bump-minor"]']) == 0
    assert json.loads(capsys.readouterr().out) == {
        "valid": True,
        "bump": "minor",
        "no_release": False,
        "errors": [],
    }


@pytest.mark.parametrize("raw", ['{"labels": []}', '["bump-patch", 1]', "not json"])
def test_cli_rejects_malformed_label_json(capsys, raw: str):
    """Bad input exits non-zero without a decision, rather than guessing."""
    assert main(["evaluate", "--labels-json", raw]) == 2
    assert capsys.readouterr().out == ""


def _run_body(workflow: Path, job: str, step_name: str) -> str:
    """The ``run`` body of one named step in one workflow job."""
    doc = yaml.safe_load(workflow.read_text())
    for step in doc["jobs"][job]["steps"]:
        if step.get("name") == step_name:
            assert isinstance(step.get("run"), str)
            return step["run"]
    raise AssertionError(f"{workflow.name}:{job}:{step_name} not found")


def test_both_workflows_route_label_decisions_through_the_shared_policy():
    """The guard and auto-release call the one helper; neither re-implements it."""
    version_guard = VERSION_GUARD.read_text()
    auto_release = AUTO_RELEASE.read_text()
    assert "scripts/release_policy.py" in version_guard
    assert "workflow-ref/scripts/release_policy.py" in auto_release
    assert "HAS_BUMP_PATCH" not in version_guard
    assert 'map(select(. == "bump-patch"' not in auto_release


def test_guard_case_labels_match_the_helpers_error_codes():
    """A rename of an ERROR_* constant fails here, not as an unknown guard error."""
    body = _run_body(VERSION_GUARD, "check-labels", "Validate Labels")
    for code in (ERROR_NO_RELEASE_WITH_BUMP, ERROR_MULTIPLE_BUMPS, ERROR_MISSING_RELEASE_LABEL):
        assert re.search(rf"^\s*{re.escape(code)}\)", body, re.MULTILINE), (
            f"Validate Labels has no case branch for {code}"
        )


def test_auto_release_short_circuits_forks_before_the_policy_helper():
    """A fork (or deleted head repo) skips without running the helper at all."""
    body = _run_body(AUTO_RELEASE, "release", "Find merged PR and validate release labels")
    assert '.head.repo.full_name // ""' in body
    assert body.index('if [ "$head_repo" != "$REPO" ]') < body.index("release_policy.py evaluate")
    assert ".head.repo.fork" not in body


def test_guard_prefers_the_baseline_copy_of_the_helper():
    """The guard runs main's copy, falling back only during the bootstrap window."""
    body = _run_body(VERSION_GUARD, "check-labels", "Validate Labels")
    assert 'SCRIPT="main-ref/scripts/release_policy.py"' in body
    assert 'SCRIPT="workflow-ref/scripts/release_policy.py"' in body


def _run_validate_labels(
    tmp_path: Path,
    *,
    policy_output: str | None,
    policy_exit: int = 0,
    use_real_helper: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the guard's ``Validate Labels`` shell with the helper stubbed or real."""
    validate = tmp_path / "validate.sh"
    validate.write_text(_run_body(VERSION_GUARD, "check-labels", "Validate Labels"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if use_real_helper:
        script_dir = tmp_path / "main-ref" / "scripts"
        script_dir.mkdir(parents=True)
        (script_dir / "release_policy.py").symlink_to(REPO_ROOT / "scripts" / "release_policy.py")
    else:
        (tmp_path / "main-ref" / "scripts").mkdir(parents=True)
        (tmp_path / "main-ref" / "scripts" / "release_policy.py").write_text("")
        payload = tmp_path / "policy.json"
        payload.write_text(policy_output or "")
        stub = bin_dir / "python3"
        stub.write_text(f"#!/bin/sh\ncat {payload} 2>/dev/null\nexit {policy_exit}\n")
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PR_LABELS": '["bump-patch"]',
        "DISPATCHED_LABELS": "",
        "PR_NUMBER": "1176",
        "LABEL_READ_ATTEMPTS": "1",
        "LABEL_READ_INTERVAL": "0",
        "GITHUB_OUTPUT": str(tmp_path / "out.txt"),
        "GITHUB_REPOSITORY": "dmeiser/nextdns-mcp",
    }
    return subprocess.run(
        ["bash", str(validate)],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_guard_accepts_a_valid_decision(tmp_path: Path):
    """A real helper's valid decision passes and publishes the label set."""
    result = _run_validate_labels(tmp_path, policy_output=None, use_real_helper=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "✅ Valid release label configuration found." in result.stdout
    assert 'labels=["bump-patch"]' in (tmp_path / "out.txt").read_text()


@pytest.mark.parametrize(
    "policy_output",
    ["{}", '{"valid": false, "errors": []}', '{"valid": false}'],
)
def test_guard_fails_closed_on_a_malformed_decision(tmp_path: Path, policy_output: str):
    """A helper that emits no readable error still rejects the label set."""
    result = _run_validate_labels(tmp_path, policy_output=policy_output)

    assert result.returncode != 0
    assert "✅ Valid release label" not in result.stdout


def test_guard_fails_closed_when_the_helper_errors(tmp_path: Path):
    """A non-zero helper exit refuses the label set with a named cause."""
    result = _run_validate_labels(tmp_path, policy_output="", policy_exit=1)

    assert result.returncode != 0
    assert "refusing to accept the label set" in result.stdout + result.stderr
    assert "✅ Valid release label" not in result.stdout
