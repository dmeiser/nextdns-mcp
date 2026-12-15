"""The weekly maintenance gate must audit upgrades, name the checks it waits on, and bind the merge."""

import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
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
    # The CodeQL results check is reported by github-advanced-security after the
    # two analysis jobs, and both Version Guard checks are required on main.
    "CodeQL",
    "Verify Release Labels",
    "Verify Version Sync",
    # Referenced by name from dependabot-auto-merge.yml required_workflows.
    "openapi-lint",
    # Sibling of pip-audit (uv.lock) in dependency-audit.yml; runs on every PR.
    "npm-audit (package-lock.json)",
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


def _dependency_audit_script() -> str:
    audit_workflow: dict[str, Any] = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "dependency-audit.yml").read_text(encoding="utf-8")
    )
    return "\n".join(step["run"] for step in audit_workflow["jobs"]["pip-audit"]["steps"] if "run" in step)


def test_prepare_audits_the_upgraded_lock() -> None:
    """An upgraded dependency with a known advisory must fail before a PR exists to merge."""
    scripts = _step_scripts("prepare")
    assert any("uv lock --upgrade" in script for script in scripts), "prepare still upgrades dependencies"
    audit_steps = [script for script in scripts if "pip-audit" in script]
    assert audit_steps, "prepare must run pip-audit against the upgraded lock"
    assert any("uv export" in script for script in audit_steps), "the audit must read the locked graph"


def test_prepare_audits_the_same_graph_with_the_same_pinned_scanner() -> None:
    """The prepare gate and the PR's pip-audit check must be comparable, not two different scans."""
    reference = _dependency_audit_script()
    pins = [token.strip("'\"") for token in reference.split() if "pip-audit==" in token]
    assert pins, "dependency-audit.yml no longer pins pip-audit"
    audit_steps = [script for script in _step_scripts("prepare") if "pip-audit" in script]
    assert audit_steps, "prepare must run pip-audit"
    script = "\n".join(audit_steps)
    assert pins[0] in script, "the scanner pin must match dependency-audit.yml"
    for flag in ("--frozen", "--all-extras", "--no-emit-project", "--no-hashes"):
        assert flag in reference, f"dependency-audit.yml changed its export flags; update {flag}"
        assert flag in script, f"the exported requirement set must match dependency-audit.yml on {flag}"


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


def _jq_program(variable: str) -> str:
    poll = _step_scripts("wait-checks")[0]
    marker = f'{variable}=$(echo "$CHECKS_JSON" | jq -r --argjson required "$REQUIRED_CHECKS_JSON" \''
    assert marker in poll, f"the {variable} jq program was not found in the poll"
    remainder = poll.split(marker, 1)[1]
    return remainder[: remainder.index("')")]


def _run_gate_jq(variable: str, required: Sequence[str], omitted: dict[str, Any] | None = None) -> str:
    """Evaluate one of the poll's jq filters over synthetic check-run data.

    Every required name is succeeded except Verify Version Sync, which carries
    the `omitted` replacement instance; when `omitted` is given, a completed
    `skipped` instance of that name is added alongside it.
    """
    checks = [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in REQUIRED_CHECK_NAMES
        if name != "Verify Version Sync"
    ]
    if omitted is None:
        replacement: dict[str, Any] = {
            "name": "Verify Version Sync",
            "status": "completed",
            "conclusion": "success",
        }
    else:
        replacement = {"name": "Verify Version Sync", **omitted}
    checks.append(replacement)
    if omitted is not None:
        checks.append({"name": "Verify Version Sync", "status": "completed", "conclusion": "skipped"})
    result = subprocess.run(
        ["jq", "-r", "--argjson", "required", json.dumps(required), _jq_program(variable)],
        input=json.dumps(checks),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_wait_checks_keeps_polling_while_a_replacement_required_check_runs() -> None:
    """A skipped instance must not fast-fail while a replacement run for the same name is live."""
    # Version Guard re-runs on a label edit without changing the head, so a
    # completed skipped instance can sit next to an active queued/in-progress
    # replacement. NON_SUCCESS must stay empty until no active instance remains.
    assert _run_gate_jq("NON_SUCCESS", REQUIRED_CHECK_NAMES, {"status": "in_progress", "conclusion": None}) == ""
    assert _run_gate_jq("NON_SUCCESS", REQUIRED_CHECK_NAMES, {"status": "queued", "conclusion": None}) == ""
    # MISSING keeps polling for the same reason: the name is still outstanding.
    assert "Verify Version Sync" in _run_gate_jq(
        "MISSING", REQUIRED_CHECK_NAMES, {"status": "in_progress", "conclusion": None}
    )
    # With a live replacement that later succeeds, neither set reports the name.
    assert _run_gate_jq("NON_SUCCESS", REQUIRED_CHECK_NAMES) == ""
    assert _run_gate_jq("MISSING", REQUIRED_CHECK_NAMES) == ""
    # A succeeded replacement clears both sets even alongside the skipped instance.
    succeeded = _run_gate_jq("NON_SUCCESS", REQUIRED_CHECK_NAMES, {"status": "completed", "conclusion": "success"})
    assert succeeded == ""
    # When no active instance remains, a concluded-without-success name reports.
    completed_skipped = _run_gate_jq(
        "NON_SUCCESS", REQUIRED_CHECK_NAMES, {"status": "completed", "conclusion": "skipped"}
    )
    assert completed_skipped.startswith("Verify Version Sync: skipped"), completed_skipped
    # Other names missing at the same time are still reported by MISSING.
    assert "Verify Version Sync" in _run_gate_jq(
        "MISSING", REQUIRED_CHECK_NAMES, {"status": "completed", "conclusion": "skipped"}
    )


# Check-runs produced outside a workflow file (reported by GitHub apps).
RESULTS_CHECK_RUNS = {"CodeQL"}


def _produced_check_run_names() -> set[str]:
    """Check-run names derivable from the workflows that produce the gate's checks.

    Job display names are templates; matrix values are expanded so a rename in
    any defining workflow (or a new job) surfaces here instead of silently
    timing out the 90-minute poll.
    """
    names: set[str] = set()
    for filename in (
        "unit-tests.yml",
        "dependency-audit.yml",
        "codeql.yml",
        "premerge-container-build.yml",
        "e2e-container.yml",
        "version-guard.yml",
        "openapi-lint.yml",
    ):
        workflow: dict[str, Any] = yaml.safe_load(
            (REPO_ROOT / ".github" / "workflows" / filename).read_text(encoding="utf-8")
        )
        for job_id, job in workflow["jobs"].items():
            template = str(job.get("name") or job_id)
            matrix = job.get("strategy", {}).get("matrix", {})
            combos: list[dict[str, Any]] = [{}]
            for axis, values in matrix.items():
                if axis == "include":
                    combos = values  # type: ignore[assignment]
                    continue
                combos = [{**combo, axis: value} for combo in combos for value in values]
            for combo in combos:
                rendered = template
                for key, value in combo.items():
                    rendered = rendered.replace(f"${{{{ matrix.{key} }}}}", str(value))
                if "${{" not in rendered:  # could not expand the template; see the gap below
                    names.add(rendered)
    return names


def test_required_checks_cover_what_the_defining_workflows_produce() -> None:
    """A rename or a new job in any defining workflow must not silently orphan the gate.

    REQUIRED_CHECKS must cover every check-run name the workflows produce for a
    pull_request, including main's required contexts (openapi-lint,
    Verify Release Labels, Verify Version Sync)."""
    produced = _produced_check_run_names()
    declared = set(REQUIRED_CHECK_NAMES)
    missing = produced - declared
    assert not missing, f"required gate misses checks produced by the defining workflows: {sorted(missing)}"
    # The CodeQL results check-run is reported by github-advanced-security
    # after the two Analyze jobs, not by any job in codeql.yml, so it cannot be
    # derived from the workflow files above (verified via the Checks API).
    stray = declared - produced - RESULTS_CHECK_RUNS
    assert not stray, f"required gate names checks no workflow produces: {sorted(stray)}"


def test_wait_checks_fails_visibly_when_a_required_check_is_unsatisfiable() -> None:
    """Every non-pass outcome must red the job, and an empty check set fails fast."""
    poll = "\n".join(_step_scripts("wait-checks"))
    timeout_tail = poll.split("Timed out after")[-1]
    assert "exit 1" in timeout_tail, "a timed-out required-check gate must fail the job, not exit 0"
    assert "NON_SUCCESS" in poll, "a required check that concluded without success must fail fast, not poll 90 min"
    failed_branch = poll.split("check(s) failed:", 1)[1].split("fi", 1)[0]
    assert "exit 1" in failed_branch, "a failed check set must red the job like the other non-pass paths"
    # A GITHUB_TOKEN-opened PR can sit in "awaiting workflow approval" for
    # hours (weekly PR #932's run was created 07:12 UTC and started 20:00 UTC),
    # so an empty check-run set is NOT evidence that CI will never start; empty
    # polls stay in the normal bounded polling path and the 90-minute deadline
    # fails closed. The invariants below pin that contract.
    assert "EMPTY_POLLS" not in poll, "an empty check-run set must not cap the polling window"
    assert "No check runs for $HEAD_SHA yet" in poll, "empty polls must be diagnosable while polling continues"


def test_poll_keeps_waiting_when_check_runs_register_late(tmp_path: Path) -> None:
    """Regression probe: the same head returns empty check sets, then passes.

    A PR opened with GITHUB_TOKEN can await workflow approval for a long time
    (weekly PR #932's run was created 07:12 UTC and started 20:00 UTC), so three
    empty responses must not end the poll. Runs the real poll script against a
    stub `gh` that answers empty for the first three check-run fetches and green
    afterwards, on one unchanged head."""
    if subprocess.run(["bash", "--version"], check=False, capture_output=True).returncode != 0:
        pytest.skip("bash required")
    if shutil.which("jq") is None:
        pytest.skip("jq required")

    poll_script = next(script for script in _step_scripts("wait-checks") if "POLL_TIMEOUT_SECONDS" in script)
    # Keep the loop's own deadline logic, shrink the budget and no-op the sleeps.
    poll_script = poll_script.replace("POLL_TIMEOUT_SECONDS=5400", "POLL_TIMEOUT_SECONDS=120")

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    counter = tmp_path / "api_calls"
    head_sha = "a" * 40
    green = json.dumps(
        {
            "total": len(REQUIRED_CHECK_NAMES),
            "check_runs": [{"name": n, "status": "completed", "conclusion": "success"} for n in REQUIRED_CHECK_NAMES],
        }
    )
    (stub_dir / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (stub_dir / "gh").write_text(
        "#!/bin/sh\n"
        f"state={counter}\n"
        'case "$*" in\n'
        "  *check-runs*)\n"
        '    n=$(cat "$state" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$state"\n'
        '    if [ "$n" -le 3 ]; then printf \'{"total":0,"check_runs":[]}\'; else printf %s \'<GREEN>\'; fi\n'
        "    ;;\n"
        f"  *headRefOid*) printf '{head_sha}' ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    (stub_dir / "gh").write_text(
        (stub_dir / "gh").read_text(encoding="utf-8").replace("<GREEN>", green.replace("'", "'\"'\"'")),
        encoding="utf-8",
    )
    for tool in ("sleep", "gh"):
        (stub_dir / tool).chmod(0o755)

    script_path = tmp_path / "poll.sh"
    script_path.write_text(poll_script, encoding="utf-8")
    output_file = tmp_path / "github_output"
    env = {**os.environ, "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}"}
    env.update({"PR_NUMBER": "932", "REPO": "dmeiser/nextdns-mcp", "GITHUB_OUTPUT": str(output_file)})

    result = subprocess.run(
        ["bash", str(script_path)], env=env, capture_output=True, text=True, timeout=180, check=False
    )

    assert result.returncode == 0, f"late-registered checks must still pass the gate:\n{result.stdout}\n{result.stderr}"
    assert result.stdout.count("No check runs for") >= 3, "empty polls must be reported while polling continues"
    outputs = output_file.read_text(encoding="utf-8")
    assert "checks_passed=true" in outputs
    assert f"head_sha={head_sha}" in outputs


def test_merge_binds_to_the_verified_head() -> None:
    """Without --match-head-commit a push after the poll merges an unreviewed commit."""
    merge_steps = _workflow()["jobs"]["merge"]["steps"]
    merge_script = next(step["run"] for step in merge_steps if "gh pr merge" in str(step.get("run", "")))
    assert '--match-head-commit "$HEAD_SHA"' in merge_script
    env = next(step["env"] for step in merge_steps if "gh pr merge" in str(step.get("run", "")))
    assert env["HEAD_SHA"] == "${{ needs.wait-checks.outputs.head_sha }}"
    assert 'if [ -z "$HEAD_SHA" ]' in merge_script, "a missing verified head must fail the merge, not widen it"


def test_pr_api_calls_supply_the_repository() -> None:
    """Scheduled jobs run without a checkout, so bare `gh pr` calls have no remote to resolve."""
    for job_name in ("wait-checks", "merge"):
        scripts = [s for s in _step_scripts(job_name) if "gh pr " in s]
        assert scripts, f"{job_name} must query the pull request"
        for script in scripts:
            for line in script.splitlines():
                if "gh pr " in line and not line.lstrip().startswith("#"):
                    assert "--repo" in line or "GH_REPO" in line, (
                        f"{job_name} calls gh pr without repository context: {line.strip()}"
                    )


def test_check_run_fetch_discards_partial_pages_on_failure() -> None:
    """bash -e without pipefail lets jq succeed on a truncated --paginate stream."""
    poll = "\n".join(_step_scripts("wait-checks"))
    fetch_lines = [line for line in poll.splitlines() if "gh api --paginate" in line]
    assert fetch_lines, "wait-checks must read check runs"
    assert "if CHECK_RUN_PAGES=$(gh api --paginate" in poll, "the fetch must check gh's exit status before parsing"
    assert 'CHECKS_JSON="[]"' in poll, "a failed fetch must discard partial pages"
    assert '|| echo "[]"' not in poll, "a failed fetch must not rely on pipeline || echo under bash -e"
