"""Guardrails for the npm/OpenAPI toolchain's local and CI supply-chain posture."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_npm_installs_ignore_third_party_install_scripts() -> None:
    """The repo-root npm config must make local installs match CI."""
    lines = {line.strip() for line in (REPO_ROOT / ".npmrc").read_text().splitlines() if line.strip()}
    assert "ignore-scripts=true" in lines
    assert "engine-strict=true" in lines


def test_tracked_npm_config_does_not_carry_registry_credentials() -> None:
    """The committed ``.npmrc`` is build configuration, not a secret store."""
    text = (REPO_ROOT / ".npmrc").read_text(encoding="utf-8")
    assert ":_auth" not in text and "//" not in text and "_password" not in text

    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", ".npmrc"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tracked.returncode == 0, "the audited npm client settings must remain tracked"

    ignored = subprocess.run(
        ["git", "check-ignore", "-q", ".npmrc"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    assert ignored.returncode != 0, ".npmrc is the source of record and cannot be gitignored"

    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".npmrc" in gitignore
    assert "!/.npmrc" in gitignore
    assert "\n!.npmrc\n" not in gitignore, "the tracked npm config exception must remain root-anchored"

    for credential_candidate in (".npmrc.local", "web/.npmrc.local", "web/.npmrc", "services/api/.npmrc"):
        local_ignored = subprocess.run(
            ["git", "check-ignore", "-q", credential_candidate],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        )
        assert local_ignored.returncode == 0, f"{credential_candidate} may contain credentials and must be ignored"


def test_openapi_lint_uses_the_exact_packed_toolchain_contract() -> None:
    """SEC-10 requires Spectral to come from a tracked lockfile, not a floating install."""
    package = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
    spectral = package["devDependencies"]["@stoplight/spectral-cli"]
    assert json.dumps(spectral) == json.dumps("6.17.1"), "Spectral must remain exactly pinned"

    lockfile = REPO_ROOT / "package-lock.json"
    assert lockfile.is_file(), "the exact Spectral graph has no committed lockfile"
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "package-lock.json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tracked.returncode == 0, "package-lock.json must be tracked for npm ci"
    lock = json.loads(lockfile.read_text(encoding="utf-8"))
    assert lock["lockfileVersion"] >= 3
    assert lock["packages"][""]["engines"]["node"] == package["engines"]["node"], (
        "package-lock must record the same engine contract as package.json"
    )

    workflow_text = (REPO_ROOT / ".github/workflows/openapi-lint.yml").read_text(encoding="utf-8")
    assert "npm ci --ignore-scripts --no-audit --no-fund" in workflow_text
    assert "npm run lint:openapi" in workflow_text
    assert json.dumps(package["engines"]["node"]) == json.dumps("^22.0 || >=24.0"), (
        "engine-strict must admit every supported Node line used by the toolchain"
    )
    for forbidden in ("npm install", "npx "):
        assert forbidden not in workflow_text, f"the lockfile contract reintroduced {forbidden!r}"


def test_node_jobs_are_timeboxed_and_superseded_runs_cancel() -> None:
    """Network-bound toolchain checks cannot occupy a runner for six hours."""
    for path in (
        REPO_ROOT / ".github/workflows/openapi-lint.yml",
        REPO_ROOT / ".github/workflows/dependency-audit.yml",
    ):
        workflow = yaml.safe_load(path.read_text())
        concurrency = workflow.get("concurrency")
        assert isinstance(concurrency, dict), f"{path.name} has no concurrency group"
        expected_cancel = {
            "openapi-lint.yml": "${{ github.event_name == 'pull_request' }}",
            "dependency-audit.yml": "${{ github.event_name == 'pull_request' }}",
        }[path.name]
        assert concurrency.get("cancel-in-progress") == expected_cancel, f"{path.name} can cancel a non-PR run"
        assert "github.ref" in concurrency["group"], f"{path.name} concurrency is not scoped to the ref"

        for job_id, job in workflow["jobs"].items():
            assert job.get("timeout-minutes") == 10, f"{path.name}:{job_id} has no 10-minute cap"


def test_npm_toolchain_versions_are_explicit() -> None:
    """A required audit check must not depend on whichever npm floats in latest 22.x."""
    for path in (
        REPO_ROOT / ".github/workflows/openapi-lint.yml",
        REPO_ROOT / ".github/workflows/dependency-audit.yml",
    ):
        for job in yaml.safe_load(path.read_text())["jobs"].values():
            setup_steps = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/setup-node@")]
            for setup in setup_steps:
                node_version = setup["with"]["node-version"]
                assert node_version == "22.20.0", f"{path.name} uses floating Node version {node_version!r}"


def test_npm_audit_reads_the_lockfile_without_installing_toolchain() -> None:
    """Lockfile auditing should not add a full dependency install failure mode."""
    job = yaml.safe_load((REPO_ROOT / ".github/workflows/dependency-audit.yml").read_text())["jobs"]["npm-audit"]
    setup_steps = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/setup-node@")]
    assert all(step["with"].get("cache") is None for step in setup_steps), "npm-audit caches a nonexistent install"
    runs = [str(step.get("run", "")) for step in job["steps"]]
    assert not any("npm ci" in run for run in runs)
    assert any(run.strip() == "npm audit --audit-level=high" for run in runs), (
        "the dev-only lint toolchain must block on high/critical advisories"
    )


def test_dependabot_auto_merge_serializes_per_pr_and_disarms_after_any_unarmed_head() -> None:
    """One PR's gate cannot queue or cancel another PR's gate."""
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/dependabot-auto-merge.yml").read_text())
    group = workflow["concurrency"]["group"]
    assert "github.event.pull_request.number" in group
    assert "github.ref" not in group
    assert "prune-stale-auto-merge" not in workflow["jobs"]

    disarm_job = workflow["jobs"]["disarm-stale-auto-merge-after-gate"]
    needs = disarm_job["needs"]
    assert needs == "auto-merge" or needs == ["auto-merge"]
    assert "always()" in disarm_job["if"]
    assert "needs.auto-merge.outputs.gate_cleanup == 'true'" in disarm_job["if"]
    assert disarm_job["uses"] == "./.github/workflows/disarm-stale-auto-merge.yml"

    invalidation = yaml.safe_load((REPO_ROOT / ".github/workflows/dependabot-auto-merge-invalidation.yml").read_text())
    assert "number" in invalidation["concurrency"]["group"]
    assert "github.ref" not in invalidation["concurrency"]["group"]
    assert invalidation["jobs"]["prune-stale-auto-merge"]["uses"] == "./.github/workflows/disarm-stale-auto-merge.yml"


def test_dependabot_queues_are_bounded_and_grouped() -> None:
    """Every ecosystem has an explicit queue limit; npm minor/patch updates coalesce."""
    config = yaml.safe_load((REPO_ROOT / ".github/dependabot.yml").read_text())
    ecosystems = {entry["package-ecosystem"]: entry for entry in config["updates"]}

    for name, entry in ecosystems.items():
        assert entry.get("open-pull-requests-limit") == 5, f"{name} relies on Dependabot's implicit queue limit"
        assert entry.get("cooldown") == {"default-days": 7}, f"{name} adopts newly published inputs without a cooldown"

    groups = ecosystems["npm"].get("groups", {})
    npm_group = groups.get("npm-minor-patch", {})
    assert npm_group.get("update-types") == ["minor", "patch"]
