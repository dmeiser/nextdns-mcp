"""All third-party Actions must resolve to immutable commit SHAs.

A mutable branch or major tag can move to different code without a repository
change. Pinning the exact commit makes the runner's code review target clear;
the trailing tag is human-facing provenance, not the resolution source.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GITHUB_CONFIG_ROOT = REPO_ROOT / ".github"

_USES_RE = re.compile(r"^\s*(?:-\s+)?uses:\s+(?P<ref>[^\s#]+)(?:\s+#\s*(?P<tag>[^\s#]+))?\s*$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def test_third_party_github_actions_use_pinned_commit_shas() -> None:
    failures: list[str] = []

    for path in sorted(GITHUB_CONFIG_ROOT.rglob("*.yml")):
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = _USES_RE.match(line)
            if match is None:
                continue

            uses = match.group("ref")
            if uses.startswith(("./", "../", "docker://")):
                continue

            action_name, separator, ref = uses.partition("@")
            if not separator or not action_name:
                failures.append(f"{path.relative_to(REPO_ROOT)}:{line_number}: {uses!r} has no action reference")
                continue

            location = f"{path.relative_to(REPO_ROOT)}:{line_number}"
            if not _SHA_RE.fullmatch(ref):
                failures.append(f"{location}: {ref!r} is not a full commit SHA")
                continue

            tag = match.group("tag")
            if tag is None:
                failures.append(f"{location}: pinned SHA {ref} has no human-readable release comment")

    assert failures == [], "Unpinned or unannotated third-party Actions:\n" + "\n".join(failures)


def test_automation_jobs_that_wait_for_ci_are_timeboxed() -> None:
    """A polling check must fail and release its runner instead of hanging indefinitely."""
    workflow = yaml.safe_load(
        (GITHUB_CONFIG_ROOT / "workflows" / "dependabot-auto-merge.yml").read_text(encoding="utf-8")
    )
    source = (GITHUB_CONFIG_ROOT / "workflows" / "dependabot-auto-merge.yml").read_text(encoding="utf-8")
    max_wait = re.search(r"const max_wait_minutes = (\d+);", source)
    interval = re.search(r"const check_interval_seconds = (\d+);", source)
    assert max_wait is not None
    assert interval is not None
    assert int(max_wait.group(1)) <= 90
    assert 60 <= int(interval.group(1)) <= 120
    assert workflow["jobs"]["auto-merge"]["timeout-minutes"] > int(max_wait.group(1))
    assert "timeout-minutes" not in workflow["jobs"]["disarm-stale-auto-merge-after-gate"]

    invalidation = yaml.safe_load(
        (GITHUB_CONFIG_ROOT / "workflows" / "dependabot-auto-merge-invalidation.yml").read_text(encoding="utf-8")
    )
    assert "timeout-minutes" not in invalidation["jobs"]["prune-stale-auto-merge"]
    reusable = yaml.safe_load(
        (GITHUB_CONFIG_ROOT / "workflows" / "disarm-stale-auto-merge.yml").read_text(encoding="utf-8")
    )
    assert next(iter(reusable["jobs"].values()))["timeout-minutes"] == 10

    publish = yaml.safe_load((GITHUB_CONFIG_ROOT / "workflows" / "docker-publish.yml").read_text(encoding="utf-8"))
    assert publish["jobs"]["gate"]["timeout-minutes"] == 10
    assert publish["jobs"]["docker-publish"]["timeout-minutes"] == 90

    weekly = yaml.safe_load((GITHUB_CONFIG_ROOT / "workflows" / "weekly-maintenance.yml").read_text(encoding="utf-8"))
    assert {name: job["timeout-minutes"] for name, job in weekly["jobs"].items()} == {
        "check": 20,
        "prepare": 60,
        "wait-checks": 100,
        "review": 10,
        "merge": 15,
        "release": 15,
    }

    premerge = yaml.safe_load(
        (GITHUB_CONFIG_ROOT / "workflows" / "premerge-container-build.yml").read_text(encoding="utf-8")
    )
    assert premerge["jobs"]["container-build"]["timeout-minutes"] == 60

    unit_workflow = yaml.safe_load((GITHUB_CONFIG_ROOT / "workflows" / "unit-tests.yml").read_text(encoding="utf-8"))
    assert unit_workflow["jobs"]["unit-tests"]["timeout-minutes"] == 20
    unit_source = (GITHUB_CONFIG_ROOT / "workflows" / "unit-tests.yml").read_text(encoding="utf-8")
    assert unit_source.count("uv run pytest tests/unit --cov=src/nextdns_mcp") == 1, (
        "the full suite must produce terminal, HTML, and JSON reports in one run"
    )

    codeql = yaml.safe_load((GITHUB_CONFIG_ROOT / "workflows" / "codeql.yml").read_text(encoding="utf-8"))
    assert codeql["jobs"]["analyze"]["timeout-minutes"] == 30
    assert "github.workflow" in codeql["concurrency"]["group"]
    assert codeql["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"

    poll_step = next(step for step in weekly["jobs"]["wait-checks"]["steps"] if step.get("id") == "poll")
    poll_script = str(poll_step["run"])
    assert "POLL_TIMEOUT_SECONDS=5400" in poll_script
    assert 'while [ "$(date +%s)" -lt "$DEADLINE_SECONDS" ]; do' in poll_script
    assert '"$NOW_SECONDS" -ge "$DEADLINE_SECONDS"' not in poll_script
    assert "DEADLINE_SECONDS=$((START_SECONDS + POLL_TIMEOUT_SECONDS))" in poll_script


def test_dependabot_required_workflow_names_exist() -> None:
    """The gate's polling strings cannot silently point at renamed workflows."""
    source = (GITHUB_CONFIG_ROOT / "workflows" / "dependabot-auto-merge.yml").read_text(encoding="utf-8")
    declaration = re.search(r"const required_workflows = \[([^]]*)\];", source, flags=re.DOTALL)
    assert declaration is not None, "the Dependabot gate lost its required-workflow declaration"
    required_names = re.findall(r"'([^']+)'", declaration.group(1))
    assert required_names == ["Unit Tests", "CodeQL", "OpenAPI Lint", "Pre-merge Container Build"]

    workflow_names = {
        yaml.safe_load(path.read_text(encoding="utf-8")).get("name")
        for path in (GITHUB_CONFIG_ROOT / "workflows").glob("*.yml")
    }
    missing = [name for name in required_names if name not in workflow_names]
    assert missing == [], f"Dependabot polls workflows that no longer exist: {missing}"
