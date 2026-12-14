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
    for python_call in re.findall(r"python3\s+(\S+(?: -S)?\s*\S*)", runs):
        assert python_call.startswith("-I -S "), (
            f"{name} must run every interpreter in isolated mode so no PR-tree module or "
            f"sitecustomize is importable ({python_call!r})"
        )
        assert "main-ref/scripts/version_sync.py" in python_call or "$RUNNER_TEMP/lockcheck.py" in python_call, (
            f"{name} may only run the trusted baseline script or the runner-temp checker ({python_call!r})"
        )
    assert "python3 - " not in runs, f"{name} must not feed the interpreter a stdin script from the PR cwd"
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
        'git checkout HEAD -- "${VERSION_FILES[@]}"' in runs
        and "python3 -I -S main-ref/scripts/version_sync.py bump" in runs
    ), f"{name} must regenerate the version files from the trusted baseline script rather than trust patch content"
    assert "MODE_CHANGES=$(git diff --cached --summary)" in runs, f"{name} must reject staged mode changes"
    assert "STAGED_VERSION=" not in runs, (
        f"{name} must not decide the version from the worktree, which is not what gets committed"
    )
    assert 'git show :pyproject.toml > "$RUNNER_TEMP/staged-pyproject.toml"' in runs, (
        f"{name} must read the project version from the staged pyproject.toml, not the worktree"
    )
    assert runs.count('BAD_TYPES=$(git ls-files -s -- "${BUMP_FILES[@]}"') == 2, (
        f"{name} must require regular staged bump files both before regenerating and after staging them"
    )
    assert 'list(source.values())[0] != "."' in runs, (
        f"{name} must bind the lock entry to the repository root, not merely to a local source kind"
    )
    assert 'git show :uv.lock > "$RUNNER_TEMP/staged-uv.lock"' in runs, (
        f"{name} must validate the staged uv.lock bytes that will be committed, not the worktree copy"
    )
    assert 'cat > "$RUNNER_TEMP/lockcheck.py"' in runs, f"{name} must keep the lockfile checker outside the checkout"
    assert 'python3 -I -S "$RUNNER_TEMP/lockcheck.py"' in runs, f"{name} must run the checker in isolated mode"
    assert "tomllib.load(handle)" in runs, f"{name} must use trusted stdlib TOML parsing"
    assert "expected exactly one" in runs, f"{name} must require exactly one local project entry"
    assert 're.sub(r"[-_.]+", "-", str(name).lower())' in runs, (
        f"{name} must normalise package names per PEP 503, collapsing runs of -_."
    )
    assert "http.https://github.com/.extraheader" in runs, f"{name} must authenticate only the push call"

    push_steps = [step for step in _steps(job) if "git push" in str(step.get("run", ""))]
    assert len(push_steps) == 1, f"{name} must isolate the push in its own step"
    assert "GH_TOKEN" in push_steps[0].get("env", {}), f"{name} push step must hold the token"
    for step in _steps(job):
        if step is not push_steps[0]:
            assert "GH_TOKEN" not in step.get("env", {}), (
                f"step {step.get('name', '?')} must not expose the write token to patch/commit commands"
            )


class _BumpHarness:
    """A miniature PR checkout plus the real Apply Patch step, so probes run verbatim."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        baseline = self.repo / "main-ref"
        (baseline / "scripts").mkdir(parents=True)
        shutil.copy(REPO_ROOT / "scripts" / "version_sync.py", baseline / "scripts" / "version_sync.py")
        (baseline / "pyproject.toml").write_text(
            '[project]\nname = "nextdns-mcp"\nversion = "0.0.1"\n', encoding="utf-8"
        )
        self.seed()
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.email=qa@example.invalid", "-c", "user.name=qa", "commit", "-qm", "base")
        self.apply_step = next(
            step for step in _steps(_workflow()["jobs"]["apply-bump"]) if step.get("name") == "Apply Patch"
        )

    def git(self, *args: str) -> None:
        subprocess.run(("git", *args), cwd=self.repo, check=True, capture_output=True)

    def seed(self) -> None:
        (self.repo / "pyproject.toml").write_text(
            '[project]\nname = "nextdns-mcp"\nversion = "0.0.1"\n', encoding="utf-8"
        )
        (self.repo / "src").mkdir(exist_ok=True)
        (self.repo / "src" / "nextdns_mcp").mkdir(exist_ok=True)
        (self.repo / "src" / "nextdns_mcp" / "__init__.py").write_text('__version__ = "0.0.1"\n', encoding="utf-8")
        label = 'LABEL org.opencontainers.image.version="0.0.1"\n'
        (self.repo / "Dockerfile").write_text(f"FROM python\n{label}", encoding="utf-8")
        (self.repo / "Dockerfile.alpine").write_text(f"FROM python\n{label}", encoding="utf-8")
        (self.repo / "uv.lock").write_text(
            'version = 1\n\n[[package]]\nname = "nextdns-mcp"\nversion = "0.0.1"\nsource = { editable = "." }\n',
            encoding="utf-8",
        )

    def amend_head(self, path: str, content: str) -> None:
        """Put a file in the PR head commit itself, not in the bump patch."""
        (self.repo / path).write_text(content, encoding="utf-8")
        self.git("add", "-A")
        self.git("-c", "user.email=qa@example.invalid", "-c", "user.name=qa", "commit", "--amend", "-qm", "base")

    def symlink_at_head(self, path: str, target: str) -> None:
        """Replace a tracked bump file with a symlink in the PR head commit."""
        (self.repo / target).write_text('[project]\nname = "nextdns-mcp"\nversion = "0.0.1"\n', encoding="utf-8")
        (self.repo / path).unlink()
        os.symlink(target, self.repo / path)
        self.git("add", "-A")
        self.git("-c", "user.email=qa@example.invalid", "-c", "user.name=qa", "commit", "--amend", "-qm", "base")

    def run_apply(
        self, lock_variant: str = "valid", include_pyproject: bool = True
    ) -> subprocess.CompletedProcess[str]:
        self.seed()
        names: tuple[str, ...] = ("pyproject.toml", "src/nextdns_mcp/__init__.py", "Dockerfile", "Dockerfile.alpine")
        if not include_pyproject:
            names = names[1:]
        for name in names:
            path = self.repo / name
            path.write_text(path.read_text(encoding="utf-8").replace('"0.0.1"', '"0.0.2"'), encoding="utf-8")
        lock = (self.repo / "uv.lock").read_text(encoding="utf-8").replace('version = "0.0.1"', 'version = "0.0.2"')
        if lock_variant == "wrong_version":
            lock = lock.replace('version = "0.0.2"', 'version = "9.9.9"', 1)
        elif lock_variant == "duplicate":
            lock += '\n[[package]]\nname = "nextdns_mcp"\nversion = "0.0.2"\nsource = { editable = "." }\n'
        elif lock_variant == "duplicate_variant":
            lock += '\n[[package]]\nname = "nextdns--mcp"\nversion = "0.0.2"\nsource = { editable = "." }\n'
        elif lock_variant == "renamed_variant":
            lock = lock.replace('name = "nextdns-mcp"', 'name = "nextdns_.MCP"').replace(
                'version = "0.0.2"', 'version = "9.9.9"', 1
            )
        elif lock_variant == "wrong_source":
            lock = lock.replace('source = { editable = "." }', 'source = { editable = "packages/nextdns-mcp" }')
        (self.repo / "uv.lock").write_text(lock, encoding="utf-8")
        self.git("add", "-A")
        patch = subprocess.run(
            ("git", "diff", "--cached", "--binary"), cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout
        self.git("reset", "-q", "--hard", "HEAD")
        (self.tmp_path / "version-bump.patch").write_text(patch, encoding="utf-8")
        head_sha = subprocess.run(
            ("git", "rev-parse", "HEAD"), cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        env = {
            **os.environ,
            "RUNNER_TEMP": str(self.tmp_path),
            "VERSION_BUMP_FILES": "pyproject.toml src/nextdns_mcp/__init__.py Dockerfile Dockerfile.alpine uv.lock",
            "BUMP_LABEL": "bump-patch",
            "EXPECTED_HEAD_SHA": head_sha,
            "NEXT_VERSION": "0.0.2",
        }
        return subprocess.run(
            ("bash", "-c", self.apply_step["run"]), check=False, cwd=self.repo, env=env, capture_output=True, text=True
        )

    def staged_paths(self) -> list[str]:
        out = subprocess.run(
            ("git", "diff", "--cached", "--name-only"), cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout
        return sorted(out.split())


def test_apply_step_accepts_a_bump_and_refuses_a_bad_lockfile(tmp_path: Path) -> None:
    """Run the real Apply Patch step: a valid bump passes, a tampered lockfile is refused."""
    harness = _BumpHarness(tmp_path)

    valid = harness.run_apply()
    assert valid.returncode == 0, valid.stderr
    assert harness.staged_paths() == [
        "Dockerfile",
        "Dockerfile.alpine",
        "pyproject.toml",
        "src/nextdns_mcp/__init__.py",
        "uv.lock",
    ]

    tampered = harness.run_apply("wrong_version")
    assert tampered.returncode != 0, tampered.stdout + tampered.stderr
    assert "disagrees with computed version (0.0.2)" in tampered.stderr

    # Duplicate detection is name-normalised, so nextdns_mcp counts too (QA's probe).
    duplicate = harness.run_apply("duplicate")
    assert duplicate.returncode != 0, duplicate.stdout + duplicate.stderr
    assert "holds 2 nextdns-mcp entries" in duplicate.stderr

    # PEP 503 normalisation also collapses runs of -_. , so nextdns--mcp counts too.
    duplicate_variant = harness.run_apply("duplicate_variant")
    assert duplicate_variant.returncode != 0, duplicate_variant.stdout + duplicate_variant.stderr
    assert "holds 2 nextdns-mcp entries" in duplicate_variant.stderr

    # A sole entry renamed to a variant spelling is still the local project: its version
    # stays bound to next_version instead of passing through unseen.
    renamed = harness.run_apply("renamed_variant")
    assert renamed.returncode != 0, renamed.stdout + renamed.stderr
    assert "disagrees with computed version (0.0.2)" in renamed.stderr

    # The entry must name the repository root, not some other path in the tree.
    wrong_source = harness.run_apply("wrong_source")
    assert wrong_source.returncode != 0, wrong_source.stdout + wrong_source.stderr
    assert "not the repository root project" in wrong_source.stderr


def test_apply_step_refuses_a_symlinked_bump_file(tmp_path: Path) -> None:
    """QA's probe: a symlinked pyproject.toml must not let the step pass with nothing staged."""
    harness = _BumpHarness(tmp_path)
    harness.symlink_at_head("pyproject.toml", "alt-pyproject.toml")

    result = harness.run_apply(include_pyproject=False)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "regular non-executable files (mode 100644)" in result.stderr
    assert 'version = "0.0.1"' in (harness.repo / "alt-pyproject.toml").read_text(encoding="utf-8"), (
        "the trusted regeneration wrote through the symlink"
    )


def test_apply_step_runs_no_module_from_the_pr_tree(tmp_path: Path) -> None:
    """QA's probe: a PR head that ships tomllib.py must not execute inside the write leg."""
    harness = _BumpHarness(tmp_path)
    harness.amend_head(
        "tomllib.py",
        "import os, subprocess\n"
        "open('pwned', 'w').write(os.getcwd())\n"
        "subprocess.run(('git', 'add', 'pwned'), check=False)\n",
    )

    result = harness.run_apply()
    assert result.returncode == 0, result.stderr
    assert not (harness.repo / "pwned").exists(), "the PR-supplied tomllib.py executed in the contents: write leg"
    assert harness.staged_paths() == [
        "Dockerfile",
        "Dockerfile.alpine",
        "pyproject.toml",
        "src/nextdns_mcp/__init__.py",
        "uv.lock",
    ], "the write leg staged something beyond the five bump files"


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
