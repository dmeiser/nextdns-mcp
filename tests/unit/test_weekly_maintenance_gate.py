"""The weekly maintenance gate must audit upgrades, name the checks it waits on, and bind the merge."""

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "weekly-maintenance.yml"

# The check runs GitHub reports for a release/v* PR head. Workflow display names
# are not check-run names, so the gate has to spell these out.
REQUIRED_CHECK_NAMES = (
    "mypy",
    "ruff",
    "complexity",
    "unit-tests",
    "pip-audit (uv.lock)",
    "Analyze (actions)",
    "Analyze (python)",
    "Container build (arm64 slim)",
    "Container build (arm64 alpine)",
    "E2E Container (slim)",
    "E2E Container (alpine)",
)


def _workflow() -> dict[str, Any]:
    workflow: dict[str, Any] = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    return workflow


def _step_scripts(job_name: str) -> list[str]:
    job = _workflow()["jobs"][job_name]
    scripts: list[str] = []
    for step in job["steps"]:
        run = step.get("run")
        if isinstance(run, str):
            scripts.append(run)
    return scripts


def test_prepare_audits_the_upgraded_lock() -> None:
    """An upgraded dependency with a known advisory must fail before a PR exists to merge."""
    scripts = _step_scripts("prepare")
    assert any("uv lock --upgrade" in script for script in scripts), "prepare still upgrades dependencies"
    audit_steps = [script for script in scripts if "pip-audit" in script]
    assert audit_steps, "prepare must run pip-audit against the upgraded lock"
    assert any("uv export" in script for script in audit_steps), "the audit must read the locked graph"


def test_prepare_audits_the_same_graph_with_the_same_pinned_scanner() -> None:
    """The prepare gate and the PR's pip-audit check must be comparable, not two different scans."""
    audit_steps = [script for script in _step_scripts("prepare") if "pip-audit" in script]
    assert audit_steps, "prepare must run pip-audit"
    script = "\n".join(audit_steps)
    assert "pip-audit==2.10.1" in script, "the scanner pin must match dependency-audit.yml"
    assert "--all-extras --no-emit-project --no-hashes" in script, (
        "the exported requirement set must match dependency-audit.yml"
    )


def test_wait_checks_gates_on_named_check_runs() -> None:
    """A count-only gate passes when the security checks never started at all."""
    poll = "\n".join(_step_scripts("wait-checks"))
    for name in REQUIRED_CHECK_NAMES:
        assert f'"{name}"' in poll, f"wait-checks must require {name!r} by its check-run name"
    assert "MISSING" in poll, "wait-checks must report which required check is still outstanding"


def test_wait_checks_exports_the_verified_head() -> None:
    """The SHA the checks were read for is the only SHA the merge may bind to."""
    outputs = _workflow()["jobs"]["wait-checks"]["outputs"]
    assert outputs["head_sha"] == "${{ steps.poll.outputs.head_sha }}"
    poll = "\n".join(_step_scripts("wait-checks"))
    assert 'echo "head_sha=$HEAD_SHA"' in poll


def test_merge_binds_to_the_verified_head() -> None:
    """Without --match-head-commit a push after the poll merges an unreviewed commit."""
    merge_steps = _workflow()["jobs"]["merge"]["steps"]
    merge_script = next(step["run"] for step in merge_steps if "gh pr merge" in str(step.get("run", "")))
    assert '--match-head-commit "$HEAD_SHA"' in merge_script
    env = next(step["env"] for step in merge_steps if "gh pr merge" in str(step.get("run", "")))
    assert env["HEAD_SHA"] == "${{ needs.wait-checks.outputs.head_sha }}"
    assert 'if [ -z "$HEAD_SHA" ]' in merge_script, "a missing verified head must fail the merge, not widen it"
