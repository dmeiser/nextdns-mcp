"""PR-controlled lock resolution must not run with write credentials (#964)."""

import os
import re
import shutil
import subprocess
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
    for forbidden in ("uv ", "pip ", "python3 scripts/"):
        assert forbidden not in runs, f"{name} must not execute PR-supplied code ({forbidden!r})"
    for python_call in re.findall(r"python3\s+([^\s]+)", runs):
        assert python_call in {"main-ref/scripts/version_sync.py", "-"}, (
            f"{name} may only run the trusted baseline version script or stdin code ({python_call!r})"
        )
    assert "git apply" in runs, f"{name} must apply the patch produced by the read-only leg"
    assert "EXPECTED_HEAD_SHA" in runs, f"{name} must refuse to push onto a head that moved under the patch"

    # An untrusted step in the read-only leg can tamper with the patch file or GITHUB_ENV;
    # the privileged leg must re-assert the five-file allowlist before committing.
    assert "STAGED=$(git diff --cached --no-renames --name-only)" in runs, (
        f"{name} must capture staged paths without rename detection in its own command "
        "so a failing git diff aborts under set -e and a rename source cannot hide behind its destination"
    )
    assert 'for file in "${BUMP_FILES[@]}"; do ALLOW_ARGS+=(-e "$file"); done' in runs, (
        f"{name} must build its allowlist from the workflow-level VERSION_BUMP_FILES"
    )
    assert "|| true" not in runs, f"{name} must tolerate only grep's 'no match' exit, not swallow other failures"
    assert (
        'git checkout HEAD -- "${VERSION_FILES[@]}"' in runs and "python3 main-ref/scripts/version_sync.py bump" in runs
    ), f"{name} must regenerate the version files from the trusted baseline script rather than trust patch content"
    assert "MODE_CHANGES=$(git diff --cached --summary)" in runs, f"{name} must reject staged mode changes"
    assert "STAGED_VERSION=$(python3 main-ref/scripts/version_sync.py get --root .)" in runs, (
        f"{name} must bind the staged version to NEXT_VERSION"
    )
    assert "python3 - \"$NEXT_VERSION\" <<'LOCKCHECK'" in runs, f"{name} must parse uv.lock as TOML"
    assert "tomllib.load(handle)" in runs, f"{name} must use trusted stdlib TOML parsing"
    assert "expected exactly one" in runs, f"{name} must require exactly one local project entry"
    assert "http.https://github.com/.extraheader" in runs, f"{name} must authenticate only the push call"

    push_steps = [step for step in _steps(job) if "git push" in str(step.get("run", ""))]
    assert len(push_steps) == 1, f"{name} must isolate the push in its own step"
    assert "GH_TOKEN" in push_steps[0].get("env", {}), f"{name} push step must hold the token"
    for step in _steps(job):
        if step is not push_steps[0]:
            assert "GH_TOKEN" not in step.get("env", {}), (
                f"step {step.get('name', '?')} must not expose the write token to patch/commit commands"
            )


def test_apply_step_refuses_a_lockfile_version_mismatch(tmp_path: Path) -> None:
    """Run the real Apply Patch step: a valid bump passes, a tampered uv.lock self-version is refused."""
    repo = tmp_path / "repo"
    repo.mkdir()
    baseline = repo / "main-ref"
    (baseline / "scripts").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts" / "version_sync.py", baseline / "scripts" / "version_sync.py")
    (baseline / "pyproject.toml").write_text('[project]\nname = "nextdns-mcp"\nversion = "0.0.1"\n', encoding="utf-8")

    def git(*args: str) -> None:
        subprocess.run(("git", *args), cwd=repo, check=True, capture_output=True)

    def seed(version: str, lock_version: str) -> None:
        (repo / "pyproject.toml").write_text(
            f'[project]\nname = "nextdns-mcp"\nversion = "{version}"\n', encoding="utf-8"
        )
        (repo / "src").mkdir(exist_ok=True)
        (repo / "src" / "nextdns_mcp").mkdir(exist_ok=True)
        (repo / "src" / "nextdns_mcp" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
        label = f'LABEL org.opencontainers.image.version="{version}"\n'
        (repo / "Dockerfile").write_text(f"FROM python\n{label}", encoding="utf-8")
        (repo / "Dockerfile.alpine").write_text(f"FROM python\n{label}", encoding="utf-8")
        (repo / "uv.lock").write_text(
            'version = 1\n\n[[package]]\nname = "nextdns-mcp"\n'
            f'version = "{lock_version}"\nsource = {{ editable = "." }}\n',
            encoding="utf-8",
        )

    seed("0.0.1", "0.0.1")
    git("init", "-q")
    git("add", "-A")
    git("-c", "user.email=qa@example.invalid", "-c", "user.name=qa", "commit", "-qm", "base")

    apply_step = next(step for step in _steps(_workflow()["jobs"]["apply-bump"]) if step.get("name") == "Apply Patch")

    def run_step(lock_version: str) -> subprocess.CompletedProcess[str]:
        seed("0.0.1", "0.0.1")
        for name in ("pyproject.toml", "src/nextdns_mcp/__init__.py", "Dockerfile", "Dockerfile.alpine"):
            path = repo / name
            path.write_text(path.read_text(encoding="utf-8").replace('"0.0.1"', '"0.0.2"'), encoding="utf-8")
        (repo / "uv.lock").write_text(
            (repo / "uv.lock").read_text(encoding="utf-8").replace('version = "0.0.1"', f'version = "{lock_version}"'),
            encoding="utf-8",
        )
        git("add", "-A")
        patch = subprocess.run(
            ("git", "diff", "--cached", "--binary"), cwd=repo, check=True, capture_output=True, text=True
        ).stdout
        git("reset", "-q", "--hard", "HEAD")
        patch_file = tmp_path / "version-bump.patch"
        patch_file.write_text(patch, encoding="utf-8")
        head_sha = subprocess.run(
            ("git", "rev-parse", "HEAD"), cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        env = {
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "VERSION_BUMP_FILES": "pyproject.toml src/nextdns_mcp/__init__.py Dockerfile Dockerfile.alpine uv.lock",
            "BUMP_LABEL": "bump-patch",
            "EXPECTED_HEAD_SHA": head_sha,
            "NEXT_VERSION": "0.0.2",
        }
        return subprocess.run(
            ("bash", "-c", apply_step["run"]), check=False, cwd=repo, env=env, capture_output=True, text=True
        )

    valid = run_step("0.0.2")
    assert valid.returncode == 0, valid.stderr

    tampered = run_step("9.9.9")
    assert tampered.returncode != 0, tampered.stdout + tampered.stderr
    assert "disagrees with computed version (0.0.2)" in tampered.stderr

    # Duplicated project entry must also be rejected (QA's failing probe).
    def run_duplicate() -> subprocess.CompletedProcess[str]:
        seed("0.0.1", "0.0.1")
        for name in ("pyproject.toml", "src/nextdns_mcp/__init__.py", "Dockerfile", "Dockerfile.alpine"):
            path = repo / name
            path.write_text(path.read_text(encoding="utf-8").replace('"0.0.1"', '"0.0.2"'), encoding="utf-8")
        lock = (repo / "uv.lock").read_text(encoding="utf-8").replace('version = "0.0.1"', 'version = "0.0.2"')
        lock += '\n[[package]]\nname = "nextdns-mcp"\nversion = "0.0.2"\nsource = { editable = "." }\n'
        (repo / "uv.lock").write_text(lock, encoding="utf-8")
        git("add", "-A")
        patch = subprocess.run(
            ("git", "diff", "--cached", "--binary"), cwd=repo, check=True, capture_output=True, text=True
        ).stdout
        git("reset", "-q", "--hard", "HEAD")
        (tmp_path / "version-bump.patch").write_text(patch, encoding="utf-8")
        head_sha = subprocess.run(
            ("git", "rev-parse", "HEAD"), cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        env = {
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "VERSION_BUMP_FILES": "pyproject.toml src/nextdns_mcp/__init__.py Dockerfile Dockerfile.alpine uv.lock",
            "BUMP_LABEL": "bump-patch",
            "EXPECTED_HEAD_SHA": head_sha,
            "NEXT_VERSION": "0.0.2",
        }
        return subprocess.run(
            ("bash", "-c", apply_step["run"]), check=False, cwd=repo, env=env, capture_output=True, text=True
        )

    duplicate = run_duplicate()
    assert duplicate.returncode != 0, duplicate.stdout + duplicate.stderr
    assert "holds 2 nextdns-mcp entries" in duplicate.stderr


def test_allowlist_and_concurrency_stay_in_sync() -> None:
    """VERSION_BUMP_FILES is the single source for staging and validation, and runs serialise per PR."""
    from scripts.version_sync import VERSION_FILES

    workflow = _workflow()
    assert workflow.get("env", {}).get("VERSION_BUMP_FILES", "").split() == [v.path for v in VERSION_FILES] + [
        "uv.lock"
    ], "VERSION_BUMP_FILES must equal version_sync.VERSION_FILES plus uv.lock"
    assert 'git add -- "${BUMP_FILES[@]}"' in str(workflow["jobs"]["compute-bump"]), (
        "compute-bump must stage from VERSION_BUMP_FILES"
    )
    concurrency = workflow.get("concurrency", {})
    assert concurrency.get("group") == "version-bumper-${{ github.event.pull_request.number }}"
    assert concurrency.get("cancel-in-progress") is False, "do not cancel a run in the middle of its push"
