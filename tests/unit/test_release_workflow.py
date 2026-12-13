"""Guards for single, post-merge-gated release ownership (#986 / ARCH-3)."""

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _workflow(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((WORKFLOWS_DIR / name).read_text(encoding="utf-8"))
    return doc


def test_weekly_maintenance_does_not_create_releases() -> None:
    """Auto Release owns release creation; weekly maintenance must not bypass post-merge checks."""
    weekly = _workflow("weekly-maintenance.yml")
    assert "release" not in weekly["jobs"]
    for job in weekly["jobs"].values():
        for step in job["steps"]:
            assert "gh release create" not in step.get("run", "")


def test_weekly_maintenance_dispatches_post_merge_checks_after_token_merge() -> None:
    """A GITHUB_TOKEN merge emits no push event, so the merge job must dispatch both post-merge gates."""
    merge = _workflow("weekly-maintenance.yml")["jobs"]["merge"]
    assert merge["permissions"].get("actions") == "write"

    merge_step_index = next(
        i for i, step in enumerate(merge["steps"]) if 'gh pr merge "$PR_NUMBER"' in step.get("run", "")
    )
    dispatch_scripts = [step.get("run", "") for step in merge["steps"][merge_step_index + 1 :]]
    assert any("gh workflow run unit-tests.yml" in script and "--ref main" in script for script in dispatch_scripts)
    assert any(
        "gh workflow run e2e-container.yml" in script and "--ref main" in script and "allow_live_writes=true" in script
        for script in dispatch_scripts
    )


def test_auto_release_accepts_push_and_dispatched_main_e2e_runs() -> None:
    """Both a normal main push and the weekly-maintenance dispatch must reach the release gate."""
    condition = _workflow("auto-release.yml")["jobs"]["release"]["if"]
    assert "github.event.workflow_run.event == 'push'" in condition
    assert "github.event.workflow_run.event == 'workflow_dispatch'" in condition
    assert "github.event.workflow_run.head_branch == 'main'" in condition
    assert "github.event.workflow_run.conclusion == 'success'" in condition


def test_auto_release_is_the_single_idempotent_sha_targeted_creator() -> None:
    """Release creation lives only in auto-release and targets the tested head SHA, never floating main."""
    steps = _workflow("auto-release.yml")["jobs"]["release"]["steps"]
    create_step = next(s for s in steps if s.get("name") == "Generate Release Notes and Create Release")
    script = create_step["with"]["script"]
    create_call = script.split("createRelease", 1)[1]

    assert "getReleaseByTag" in script
    assert "target_commitish: headSha" in create_call
    assert "target_commitish: 'main'" not in create_call
