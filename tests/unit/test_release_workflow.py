"""Guards for single, post-merge-gated release ownership (#986 / ARCH-3)."""

import json
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
MERGE_SHA = "ff6a6360375f462278d1231c5cc661af13f2118b"
NEW_MAIN_SHA = "1111111111111111111111111111111111111111"

GH_STUB = """#!/usr/bin/env python3
import json
import os
import signal
import sys
from pathlib import Path

state_path = Path(os.environ["GH_STATE"])
log_path = Path(os.environ["GH_CALLS_LOG"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")

if args[:2] == ["pr", "view"]:
    if "--repo" not in args:
        sys.exit(2)  # no checkout in the merge job: repo must be explicit
    print(state["merge_sha"])
elif args[:2] == ["workflow", "run"]:
    if args[2] == "e2e-container.yml":
        if state.get("fail_e2e"):
            sys.exit(1)
        if state.get("terminate_after_e2e"):
            os.kill(os.getppid(), signal.SIGTERM)
        if state.get("move_main_after_first"):
            state["main_sha"] = state["new_main_sha"]
            state_path.write_text(json.dumps(state))
    elif args[2] == "unit-tests.yml" and state.get("fail_unit"):
        sys.exit(1)
elif args[:2] == ["api", "--method"]:
    method = args[2]
    endpoint = args[3]
    if method == "POST" and endpoint.endswith("/git/refs"):
        fields = dict(arg.split("=", 1) for arg in args[5::2])
        ref = fields["ref"]
        if state.get("fail_create") or ref in state["refs"]:
            sys.exit(1)
        state["refs"][ref] = fields["sha"]
        state_path.write_text(json.dumps(state))
    elif method == "DELETE" and "/git/refs/heads/" in endpoint:
        ref = "refs/heads/" + endpoint.split("/git/refs/heads/", 1)[1]
        state["refs"].pop(ref, None)
        state_path.write_text(json.dumps(state))
    else:
        sys.exit(1)
elif args[:1] == ["api"] and "/git/ref/heads/" in args[1]:
    ref = "refs/heads/" + args[1].split("/git/ref/heads/", 1)[1]
    if ref in state["refs"]:
        print(state["refs"][ref])
    else:
        sys.exit(1)
else:
    sys.exit(1)
"""


def _workflow(name: str) -> dict[str, Any]:
    doc: dict[Any, Any] = yaml.safe_load((WORKFLOWS_DIR / name).read_text(encoding="utf-8"))
    if True in doc:
        doc["on"] = doc.pop(True)
    return doc


def _step_script(workflow: dict[str, Any], job_name: str, step_prefix: str) -> str:
    step = next(s for s in workflow["jobs"][job_name]["steps"] if str(s.get("name", "")).startswith(step_prefix))
    script: str = step["run"]
    return script


def _dispatch_env(tmp_path: Path, state: dict[str, Any]) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(GH_STUB, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    log_path = tmp_path / "calls.jsonl"
    log_path.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GH_STATE": str(state_path),
        "GH_CALLS_LOG": str(log_path),
        "GH_TOKEN": "stub-token",
        "PR_NUMBER": "1101",
        "REPO": "dmeiser/nextdns-mcp",
    }
    return env, state_path


def _base_state(merge_sha: str = MERGE_SHA, **flags: bool) -> dict[str, Any]:
    return {
        "merge_sha": merge_sha,
        "main_sha": MERGE_SHA,
        "new_main_sha": NEW_MAIN_SHA,
        "refs": {},
        **flags,
    }


def _run_dispatch(
    tmp_path: Path,
    state: dict[str, Any],
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], dict[str, Any]]:
    env, state_path = _dispatch_env(tmp_path, state)
    result = subprocess.run(
        ["bash", "-c", _step_script(_workflow("weekly-maintenance.yml"), "merge", "Dispatch post-merge checks")],
        check=False,
        env=env,
        capture_output=True,
        text=True,
    )
    log_path = tmp_path / "calls.jsonl"
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    return result, calls, json.loads(state_path.read_text(encoding="utf-8"))


def test_weekly_maintenance_does_not_create_releases() -> None:
    """Auto Release owns release creation; weekly maintenance must not bypass post-merge checks."""
    weekly = _workflow("weekly-maintenance.yml")
    assert "release" not in weekly["jobs"]
    for job in weekly["jobs"].values():
        for step in job["steps"]:
            assert "gh release create" not in step.get("run", "")


def test_every_checkout_less_gh_call_names_the_repo() -> None:
    """A job with no actions/checkout has no repo context: gh needs --repo (or GH_REPO).

    One job-at-a-time fix let the next one down the graph stay broken, so the
    invariant is asserted across the whole workflow: every logical `gh` command
    in a job without a checkout must carry --repo. `gh api` calls name the
    repo in their endpoint path and are exempt.
    """
    weekly = _workflow("weekly-maintenance.yml")
    offenders: list[str] = []

    def logical_lines(script: str) -> list[str]:
        out: list[str] = []
        buf = ""
        for line in script.splitlines():
            buf = f"{buf} {line.strip()}" if buf else line.strip()
            if not buf.endswith("\\"):
                out.append(buf)
                buf = ""
        if buf:
            out.append(buf)
        return out

    for job_name, job in weekly["jobs"].items():
        steps = job.get("steps") or []
        if any("actions/checkout" in str(step.get("uses", "")) for step in steps):
            continue
        for step in steps:
            offenders.extend(
                f"{job_name} / {step.get('name')}: {command[:90]}"
                for command in logical_lines(str(step.get("run", "")))
                if re.search(r"\bgh (pr|issue|release|workflow|run)\b", command) and "--repo" not in command
            )
    assert not offenders, "checkout-less gh calls missing --repo: " + "; ".join(offenders)


def test_merge_job_gh_calls_name_the_repo_without_a_checkout() -> None:
    """The merge job has no checkout, so every gh call there must pass --repo."""
    merge = _workflow("weekly-maintenance.yml")["jobs"]["merge"]
    merge_step = next(s for s in merge["steps"] if "gh pr merge" in s.get("run", ""))
    assert merge_step["env"]["REPO"] == "${{ github.repository }}"
    assert 'gh pr merge "$PR_NUMBER" --repo "$REPO"' in merge_step["run"]
    assert 'gh pr view "$PR_NUMBER" --repo "$REPO" --json state' in merge_step["run"]


def test_weekly_maintenance_dispatches_post_merge_checks_after_token_merge() -> None:
    """A GITHUB_TOKEN merge emits no push event, so the merge job must dispatch both post-merge gates."""
    merge = _workflow("weekly-maintenance.yml")["jobs"]["merge"]
    assert merge["permissions"].get("actions") == "write"

    merge_step_index = next(
        i for i, step in enumerate(merge["steps"]) if 'gh pr merge "$PR_NUMBER"' in step.get("run", "")
    )
    dispatch_scripts = [step.get("run", "") for step in merge["steps"][merge_step_index + 1 :]]
    script = "\n".join(dispatch_scripts)
    assert 'gh pr view "$PR_NUMBER" --repo "$REPO"' in script
    assert 'VALIDATE_REF="post-merge-validate/${MERGE_SHA}"' in script
    assert 'gh workflow run e2e-container.yml --repo "$REPO" --ref "$VALIDATE_REF" -f allow_live_writes=true' in script
    assert 'gh workflow run unit-tests.yml --repo "$REPO" --ref "$VALIDATE_REF"' in script
    assert "--ref main" not in script


@pytest.mark.parametrize("move_main_after_first", [False, True], ids=["main-stays", "main-moves-between-dispatches"])
def test_dispatch_pins_both_checks_to_the_merge_sha_even_if_main_moves(
    tmp_path: Path, move_main_after_first: bool
) -> None:
    """Both dispatches must target the immutable merge ref, never the moving main tip."""
    result, calls, state = _run_dispatch(tmp_path, _base_state(move_main_after_first=move_main_after_first))
    assert result.returncode == 0, result.stderr

    expected_ref = f"post-merge-validate/{MERGE_SHA}"
    dispatches = [call for call in calls if call[:2] == ["workflow", "run"]]
    assert [call[2] for call in dispatches] == ["e2e-container.yml", "unit-tests.yml"]
    for call in dispatches:
        assert call[call.index("--ref") + 1] == expected_ref
    if move_main_after_first:
        assert state["main_sha"] == NEW_MAIN_SHA
    assert state["refs"][f"refs/heads/{expected_ref}"] == MERGE_SHA


def test_dispatch_fails_closed_on_invalid_merge_sha(tmp_path: Path) -> None:
    result, calls, state = _run_dispatch(tmp_path, _base_state(merge_sha="not-a-sha"))
    assert result.returncode != 0
    assert "Could not resolve merge commit SHA" in result.stderr
    assert not any(call[:2] == ["workflow", "run"] for call in calls)
    assert state["refs"] == {}


def test_dispatch_reuses_existing_merge_ref_on_retry(tmp_path: Path) -> None:
    state = _base_state()
    state["refs"][f"refs/heads/post-merge-validate/{MERGE_SHA}"] = MERGE_SHA
    result, calls, _ = _run_dispatch(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert len([call for call in calls if call[:2] == ["workflow", "run"]]) == 2


def test_dispatch_cleans_up_ref_when_the_gate_dispatch_fails(tmp_path: Path) -> None:
    result, _, state = _run_dispatch(tmp_path, _base_state(fail_e2e=True))
    assert result.returncode != 0
    assert state["refs"] == {}


def test_dispatch_keeps_ref_when_unit_tests_dispatch_fails_after_e2e(tmp_path: Path) -> None:
    """Auto Release owns the ref once the release-gating E2E run is in flight."""
    result, calls, state = _run_dispatch(tmp_path, _base_state(fail_unit=True))
    assert result.returncode != 0
    dispatches = [call for call in calls if call[:2] == ["workflow", "run"]]
    assert [call[2] for call in dispatches] == ["e2e-container.yml", "unit-tests.yml"]
    assert state["refs"] == {f"refs/heads/post-merge-validate/{MERGE_SHA}": MERGE_SHA}


def test_dispatch_cleans_up_ref_when_cancelled(tmp_path: Path) -> None:
    env, state_path = _dispatch_env(tmp_path, _base_state(terminate_after_e2e=True))
    process = subprocess.Popen(
        ["bash", "-c", _step_script(_workflow("weekly-maintenance.yml"), "merge", "Dispatch post-merge checks")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    process.wait(timeout=30)
    assert process.returncode != 0
    assert json.loads(state_path.read_text(encoding="utf-8"))["refs"] == {}


def test_auto_release_main_gate_stays_push_only() -> None:
    """Main releases stay gated on push runs; workflow_dispatch is only for validation refs."""
    auto = _workflow("auto-release.yml")
    trigger = auto["on"]["workflow_run"]["branches"]
    assert "main" in trigger
    assert "post-merge-validate/*" in trigger

    condition = auto["jobs"]["release"]["if"]
    main_clause, validation_clause = condition.split("||", 1)
    assert "github.event.workflow_run.event == 'push'" in main_clause
    assert "workflow_dispatch" not in main_clause
    assert "github.event.workflow_run.event == 'workflow_dispatch'" in validation_clause
    assert "startsWith(github.event.workflow_run.head_branch, 'post-merge-validate/')" in validation_clause


def test_auto_release_fails_on_failed_validation_and_tolerates_missing_ref() -> None:
    """A failed post-merge validation must surface as red; cleanup must not 404 the job."""
    job = _workflow("auto-release.yml")["jobs"]["release"]
    gate_script = job["steps"][0]["run"]
    assert "refusing to release" in gate_script
    assert "compare/${HEAD_SHA}...main" in gate_script

    cleanup = next(s for s in job["steps"] if s.get("name") == "Delete post-merge validation ref")
    assert "always()" in cleanup["if"]
    # Tolerate only the not-found case; a genuine delete failure must be logged.
    assert "Reference does not exist" in cleanup["run"]
    assert "Not Found" in cleanup["run"]
    assert "|| true" not in cleanup["run"]


def test_auto_release_is_the_single_idempotent_sha_targeted_creator() -> None:
    """Release creation lives only in auto-release and targets the tested head SHA, never floating main."""
    steps = _workflow("auto-release.yml")["jobs"]["release"]["steps"]
    create_step = next(s for s in steps if s.get("name") == "Generate Release Notes and Create Release")
    script = create_step["with"]["script"]

    assert "getReleaseByTag" in script
    assert "target_commitish: headSha" in script
    assert "target_commitish: 'main'" not in script
