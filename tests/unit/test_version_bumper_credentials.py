"""PR-controlled lock resolution must not run with write credentials (#964)."""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _workflow() -> dict:
    return yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "version-bumper.yml").read_text(encoding="utf-8"))


def _steps(job: dict) -> list[dict]:
    return list(job.get("steps", []))


def test_leg_running_pr_code_is_read_only() -> None:
    """The leg that resolves PR metadata holds no write permission and no persisted credential."""
    jobs = _workflow()["jobs"]
    pr_code_jobs = [
        (name, job) for name, job in jobs.items() if any("uv lock" in str(step.get("run", "")) for step in _steps(job))
    ]

    assert pr_code_jobs, "the version bumper lost the leg that re-locks after a version bump"
    for name, job in pr_code_jobs:
        assert job.get("permissions", {}).get("contents") == "read", (
            f"{name} runs PR-controlled metadata resolution and must not hold contents: write"
        )
        assert job.get("timeout-minutes"), f"{name} must bound a hung dependency index or runner"
        checkouts = [step for step in _steps(job) if str(step.get("uses", "")).startswith("actions/checkout@")]
        assert checkouts, f"{name} lost its checkout"
        for step in checkouts:
            assert step.get("with", {}).get("persist-credentials") is False, (
                f"{name} must not leave a Git authorization in a tree PR build backends execute against"
            )


def test_write_leg_applies_a_patch_and_runs_no_pr_code() -> None:
    """The pushing leg is separate, trusted, and applies only the bumper's own files."""
    workflow = _workflow()
    assert workflow.get("permissions", {}).get("contents") == "read", (
        "workflow-level permissions stay read-only; only the push leg asks for write"
    )

    write_jobs = [
        (name, job) for name, job in workflow["jobs"].items() if job.get("permissions", {}).get("contents") == "write"
    ]
    assert len(write_jobs) == 1, "exactly one leg may hold contents: write"
    name, job = write_jobs[0]

    assert job.get("timeout-minutes"), f"{name} must bound credential exposure on a hung runner"
    for step in _steps(job):
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert step.get("with", {}).get("persist-credentials") is False, (
                f"{name} must not persist the write token into .git/config"
            )

    runs = "\n".join(str(step.get("run", "")) for step in _steps(job))
    for forbidden in ("uv ", "pip ", "python3 scripts/", "./main-ref/"):
        assert forbidden not in runs, f"{name} must not execute PR-supplied code ({forbidden!r})"
    assert "git apply" in runs, f"{name} must apply the patch produced by the read-only leg"
    assert "EXPECTED_HEAD_SHA" in runs, f"{name} must refuse to push onto a head that moved under the patch"

    # An untrusted step in the read-only leg can tamper with the patch file or GITHUB_ENV;
    # the privileged leg must re-assert the five-file allowlist before committing.
    assert "STAGED=$(git diff --cached --no-renames --name-only)" in runs, (
        f"{name} must capture staged paths without rename detection in its own command "
        "so a failing git diff aborts under set -e and a rename source cannot hide behind its destination"
    )
    for allowed in ("pyproject", "src/nextdns_mcp/__init__", "Dockerfile", "Dockerfile.alpine", "uv.lock"):
        assert allowed in runs, f"{name} lost {allowed} from the version-bump allowlist"
    assert "http.https://github.com/.extraheader" in runs, f"{name} must authenticate only the push call"

    push_steps = [step for step in _steps(job) if "git push" in str(step.get("run", ""))]
    assert len(push_steps) == 1, f"{name} must isolate the push in its own step"
    assert "GH_TOKEN" in push_steps[0].get("env", {}), f"{name} push step must hold the token"
    for step in _steps(job):
        if step is not push_steps[0]:
            assert "GH_TOKEN" not in step.get("env", {}), (
                f"step {step.get('name', '?')} must not expose the write token to patch/commit commands"
            )
