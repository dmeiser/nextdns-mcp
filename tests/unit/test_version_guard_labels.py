"""Tests for the version-guard label check and the shared policy it now runs (issue #1059).

``Verify Release Labels`` is a required check and decides, from a PR's labels, whether a
release is owed. Its decision comes from ``scripts/release_policy.py`` read out of the
baseline ``main`` checkout, the same trusted-copy shape ``Verify Version Sync`` uses, so a
PR cannot rewrite the rule that grades its own labels. These tests run the real step body:
the label matrix against ``release_policy.evaluate()``, the fail-closed paths (no baseline
copy, unreadable decision, unparseable label set), and the proof that a permissive copy in
the PR tree changes nothing.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.release_policy import (
    ERROR_MISSING_RELEASE_LABEL,
    ERROR_MULTIPLE_BUMPS,
    ERROR_NO_RELEASE_WITH_BUMP,
    evaluate,
    main,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
VERSION_GUARD = REPO_ROOT / ".github" / "workflows" / "version-guard.yml"
VALIDATE_STEP = "Validate Labels"

# Guard message fragment -> the shared evaluator's error code for the same set.
MESSAGE_TO_ERROR = {
    "mutually exclusive": ERROR_NO_RELEASE_WITH_BUMP,
    "Multiple 'bump-*' labels": ERROR_MULTIPLE_BUMPS,
    "No release label found": ERROR_MISSING_RELEASE_LABEL,
}

REJECTED = "rejected"

LABEL_MATRIX: list[list[str]] = [
    [],
    ["dependencies"],
    ["bump-patch"],
    ["bump-minor"],
    ["bump-major"],
    ["no-release"],
    ["dependencies", "bump-patch"],
    ["dependencies", "no-release"],
    ["bump-patch", "bump-minor"],
    ["bump-patch", "bump-major"],
    ["bump-minor", "bump-major"],
    ["no-release", "bump-patch"],
    ["no-release", "bump-minor"],
    ["no-release", "bump-patch", "bump-minor"],
    ["bump-patch", "bump-patch"],
]


def _steps() -> dict[str, dict]:
    """The guard's `check-labels` steps, keyed by name."""
    doc = yaml.safe_load(VERSION_GUARD.read_text())
    return {step["name"]: step for step in doc["jobs"]["check-labels"]["steps"] if step.get("name")}


def _run_body() -> str:
    body = _steps()[VALIDATE_STEP].get("run")
    assert isinstance(body, str), f"{VALIDATE_STEP} is not a run step"
    return body


def _stage_baseline(workspace: Path) -> Path:
    """Lay the helper down where the baseline `main` checkout puts it."""
    target = workspace / "main" / "scripts" / "release_policy.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "release_policy.py", target)
    return target


def _stage_pr_tree_copy(workspace: Path) -> Path:
    """A PR-authored evaluator that waves every label set through, at the PR-tree path."""
    target = workspace / "scripts" / "release_policy.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'valid': True, 'bump': None, 'no_release': True, 'errors': []}))\n"
        "sys.exit(0)\n"
    )
    return target


def _run(
    tmp_path: Path,
    *,
    payload: str,
    dispatched: str = "",
    pr_number: str = "",
    gh_labels: str | None = None,
    baseline: bool = True,
    pr_tree_copy: bool = False,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the guard's Validate Labels body against one label state."""
    if baseline:
        _stage_baseline(tmp_path)
    if pr_tree_copy:
        _stage_pr_tree_copy(tmp_path)
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    gh = stub_dir / "gh"
    if gh_labels is None:
        gh.write_text("#!/bin/sh\nexit 1\n")
    else:
        gh.write_text(f"#!/bin/sh\nprintf '%s' '{gh_labels}'\n")
    gh.chmod(0o755)
    out = tmp_path / "github_output"
    out.write_text("")
    env = {
        **os.environ,
        "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
        "GH_TOKEN": "token",
        "GITHUB_REPOSITORY": "dmeiser/nextdns-mcp",
        "PR_LABELS": payload,
        "DISPATCHED_LABELS": dispatched,
        "PR_NUMBER": pr_number,
        "LABEL_READ_ATTEMPTS": "3",
        "LABEL_READ_INTERVAL": "0",
        "GITHUB_OUTPUT": str(out),
    }
    script = tmp_path / "step.sh"
    script.write_text(_run_body())
    result = subprocess.run(
        ["bash", str(script)],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    return result, out.read_text()


def _guard_error(output: str) -> str:
    """The guard's verdict for one label set: an error code, or REJECTED/accepted."""
    for fragment, code in MESSAGE_TO_ERROR.items():
        if fragment in output:
            return code
    if "could not read this PR's label set" in output:
        return REJECTED
    return ""


@pytest.mark.parametrize(
    ("labels", "expected_bump"),
    [
        (["bump-patch"], "patch"),
        (["bump-minor"], "minor"),
        (["bump-major"], "major"),
        (["dependencies", "bump-patch"], "patch"),
        (["no-release"], None),
    ],
)
def test_guard_accepts_each_valid_set_and_publishes_it(tmp_path: Path, labels: list[str], expected_bump: str | None):
    """A single bump, or ``no-release`` alone, passes and is handed to the sync job."""
    result, published = _run(tmp_path, payload=json.dumps(labels))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"labels={json.dumps(labels, separators=(',', ':'))}" in published
    decision = evaluate(labels)
    assert decision.valid is True
    assert decision.bump == expected_bump


@pytest.mark.parametrize(
    ("labels", "fragment"),
    [
        (["no-release", "bump-patch"], "mutually exclusive"),
        (["bump-patch", "bump-minor"], "Multiple 'bump-*' labels"),
        ([], "No release label found"),
        (["dependencies"], "No release label found"),
    ],
)
def test_guard_rejects_each_invalid_set_with_its_own_message(tmp_path: Path, labels: list[str], fragment: str):
    """Each rule breaks the check with the message the PR author has to act on."""
    result, _ = _run(tmp_path, payload=json.dumps(labels))
    assert result.returncode == 1
    assert fragment in result.stdout


@pytest.mark.parametrize("labels", LABEL_MATRIX)
def test_guard_and_shared_evaluator_agree_on_every_label_set(tmp_path: Path, labels: list[str]):
    """The guard's verdict is the shared evaluator's verdict, set for set."""
    result, _ = _run(tmp_path, payload=json.dumps(labels))
    output = result.stdout + result.stderr
    decision = evaluate(labels)
    assert (result.returncode == 0) is decision.valid, output
    if decision.valid:
        assert _guard_error(output) == ""
        return
    # The guard reports the first rule it checks; the helper reports all of them.
    order = (ERROR_NO_RELEASE_WITH_BUMP, ERROR_MULTIPLE_BUMPS, ERROR_MISSING_RELEASE_LABEL)
    expected = next((code for code in order if code in decision.errors), "")
    assert _guard_error(output) == expected


@pytest.mark.parametrize("raw", ['{"labels": ["bump-patch"]}', '["bump-patch", 1]', '["bump-patch"', "bump-patch"])
def test_guard_fails_closed_on_a_label_set_it_cannot_parse(tmp_path: Path, raw: str):
    """Text that is not an array of strings is rejected, as the helper rejects it."""
    result, _ = _run(tmp_path, payload=raw)
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "could not read this PR's label set" in output
    assert main(["evaluate", "--labels-json", raw]) == 2


def test_guard_accepts_a_pretty_printed_payload_and_a_dispatched_set(tmp_path: Path):
    """Both producers of the label set reach the same verdict."""
    pretty = json.dumps(["dependencies", "bump-patch"], indent=2)
    result, published = _run(tmp_path, payload=pretty)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'labels=["dependencies","bump-patch"]' in published

    result, published = _run(tmp_path, payload="[]", dispatched='["no-release"]')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'labels=["no-release"]' in published


def test_guard_reads_labels_live_only_when_the_payload_carries_none(tmp_path: Path):
    """An empty payload is re-read once from the API; a payload is never overridden."""
    live = json.dumps(["bump-minor"])
    result, published = _run(tmp_path, payload="[]", pr_number="7", gh_labels=live)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'labels=["bump-minor"]' in published

    result, published = _run(tmp_path, payload=json.dumps(["no-release"]), pr_number="7", gh_labels=live)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'labels=["no-release"]' in published


def test_guard_label_job_reads_policy_from_a_baseline_checkout_only():
    """The job checks out `main` into `main/` and holds only what that needs."""
    doc = yaml.safe_load(VERSION_GUARD.read_text())
    permissions = doc["jobs"]["check-labels"]["permissions"]
    assert permissions == {"contents": "read", "pull-requests": "read"}

    checkout = _steps()["Checkout main (baseline) for the label policy"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "main"
    assert checkout["with"]["path"] == "main"
    assert checkout["with"]["sparse-checkout"] == "scripts", "the job needs only the scripts tree"
    steps = [step.get("name") for step in doc["jobs"]["check-labels"]["steps"]]
    assert steps.index("Checkout main (baseline) for the label policy") < steps.index(VALIDATE_STEP)
    assert "${{ github.ref" not in yaml.safe_dump(checkout), "the baseline checkout must not follow the event ref"


def test_guard_refuses_to_evaluate_without_the_baseline_copy(tmp_path: Path):
    """A missing baseline evaluator fails the check instead of running PR code."""
    result, _ = _run(tmp_path, payload=json.dumps(["bump-patch"]), baseline=False, pr_tree_copy=True)
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "main/scripts/release_policy.py is missing from the baseline checkout" in output
    assert "refusing to run the PR's copy" in output


def test_guard_never_evaluates_the_pull_request_copy(tmp_path: Path):
    """A PR-tree evaluator that accepts everything changes nothing while the baseline stands."""
    result, _ = _run(tmp_path, payload=json.dumps([]), baseline=True, pr_tree_copy=True)
    assert result.returncode == 1
    assert "No release label found" in result.stdout + result.stderr

    # The sabotaged copy really would have passed the check had it run.
    bypass = subprocess.run(
        [sys.executable, str(tmp_path / "scripts" / "release_policy.py"), "evaluate", "--labels-json", "[]"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert bypass.returncode == 0 and '"valid": true' in bypass.stdout


def test_guard_blames_the_evaluator_when_the_evaluator_breaks(tmp_path: Path):
    """A runner or evaluator failure is not reported as a labeling mistake."""
    _stage_baseline(tmp_path).write_text(
        "#!/usr/bin/env python3\nimport sys\nprint('Traceback: boom', file=sys.stderr)\nsys.exit(3)\n"
    )
    result, _ = _run(tmp_path, payload=json.dumps(["no-release"]), baseline=False)
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "the baseline evaluator failed (exit 3)" in output
    assert "Traceback: boom" in output
    assert "could not read this PR's label set" not in output
    assert "No release label found" not in output


def test_guard_reports_an_unreadable_decision_instead_of_a_missing_label(tmp_path: Path):
    """A baseline copy that prints garbage fails with its own message, not 'no label found'."""
    _stage_baseline(tmp_path).write_text("#!/usr/bin/env python3\nprint('not a decision')\n")
    result, _ = _run(tmp_path, payload=json.dumps(["bump-patch"]), baseline=False)
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "returned an unreadable decision" in output
    assert "No release label found" not in output


def test_guard_label_step_runs_under_strict_shell_options():
    """An unset or renamed variable must not expand empty inside a required check."""
    body = _run_body()
    assert body.splitlines()[0].strip() == "set -euo pipefail"


def test_guard_rejects_a_label_set_the_helper_would_reject(tmp_path: Path):
    """A set the shared evaluator refuses cannot pass the required check."""
    cases = (
        (["no-release", "bump-patch", "bump-minor"], ERROR_NO_RELEASE_WITH_BUMP),
        (["bump-patch", "bump-minor", "bump-major"], ERROR_MULTIPLE_BUMPS),
    )
    for labels, expected in cases:
        result, _ = _run(tmp_path, payload=json.dumps(labels))
        output = result.stdout + result.stderr
        assert result.returncode == 1, (labels, output)
        assert _guard_error(output) == expected


def test_guard_step_body_is_the_one_in_the_workflow():
    """The harness runs the real step, so a rewritten body cannot escape these tests."""
    body = _run_body()
    assert 'SCRIPT="main/scripts/release_policy.py"' in body
    assert 'evaluate --labels-json "$LABELS"' in body
    assert 'index("no_release_with_bump")' in body
