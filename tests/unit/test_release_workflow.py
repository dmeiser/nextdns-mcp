"""Guards for single, post-merge-gated release ownership (#986 / ARCH-3)."""

import json
import os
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
import sys
from pathlib import Path

state_path = Path(os.environ["GH_STATE"])
log_path = Path(os.environ["GH_CALLS_LOG"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")

if args[:2] == ["pr", "view"]:
    print(state["merge_sha"])
elif args[:2] == ["workflow", "run"]:
    if args[2] == "unit-tests.yml" and state.get("move_main_after_first"):
        state["main_sha"] = state["new_main_sha"]
        state_path.write_text(json.dumps(state))
    if args[2] == "e2e-container.yml" and state.get("fail_e2e"):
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


def _dispatch_step_script() -> str:
    merge = _workflow("weekly-maintenance.yml")["jobs"]["merge"]
    step = next(s for s in merge["steps"] if s.get("name", "").startswith("Dispatch post-merge checks"))
    script: str = step["run"]
    return script


def _run_dispatch(
    tmp_path: Path,
    merge_sha: str = MERGE_SHA,
    *,
    move_main_after_first: bool = False,
    fail_e2e: bool = False,
    existing_ref: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], dict[str, Any]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(GH_STUB, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)

    ref = f"refs/heads/post-merge-validate/{MERGE_SHA}"
    state = {
        "merge_sha": merge_sha,
        "main_sha": MERGE_SHA,
        "new_main_sha": NEW_MAIN_SHA,
        "refs": {ref: MERGE_SHA} if existing_ref else {},
        "move_main_after_first": move_main_after_first,
        "fail_e2e": fail_e2e,
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    log_path = tmp_path / "calls.jsonl"
    log_path.write_text("", encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GH_STATE": str(state_path),
        "GH_CALLS_LOG": str(log_path),
        "GH_TOKEN": "stub-token",
        "PR_NUMBER": "1101",
        "REPO": "dmeiser/nextdns-mcp",
    }
    result = subprocess.run(
        ["bash", "-c", _dispatch_step_script()], check=False, env=env, capture_output=True, text=True
    )
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    return result, calls, json.loads(state_path.read_text(encoding="utf-8"))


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
    script = "\n".join(dispatch_scripts)
    assert 'VALIDATE_REF="post-merge-validate/${MERGE_SHA}"' in script
    assert 'gh workflow run unit-tests.yml --repo "$REPO" --ref "$VALIDATE_REF"' in script
    assert 'gh workflow run e2e-container.yml --repo "$REPO" --ref "$VALIDATE_REF" -f allow_live_writes=true' in script
    assert "--ref main" not in script


@pytest.mark.parametrize("move_main_after_first", [False, True], ids=["main-stays", "main-moves-between-dispatches"])
def test_dispatch_pins_both_checks_to_the_merge_sha_even_if_main_moves(
    tmp_path: Path, move_main_after_first: bool
) -> None:
    """Both dispatches must target the immutable merge ref, never the moving main tip."""
    result, calls, state = _run_dispatch(tmp_path, move_main_after_first=move_main_after_first)
    assert result.returncode == 0, result.stderr

    expected_ref = f"post-merge-validate/{MERGE_SHA}"
    dispatches = [call for call in calls if call[:2] == ["workflow", "run"]]
    assert [call[2] for call in dispatches] == ["unit-tests.yml", "e2e-container.yml"]
    for call in dispatches:
        assert call[call.index("--ref") + 1] == expected_ref
    if move_main_after_first:
        assert state["main_sha"] == NEW_MAIN_SHA
    assert state["refs"][f"refs/heads/{expected_ref}"] == MERGE_SHA


def test_dispatch_fails_closed_on_invalid_merge_sha(tmp_path: Path) -> None:
    result, calls, state = _run_dispatch(tmp_path, merge_sha="not-a-sha")
    assert result.returncode != 0
    assert "Could not resolve merge commit SHA" in result.stderr
    assert not any(call[:2] == ["workflow", "run"] for call in calls)
    assert state["refs"] == {}


def test_dispatch_reuses_existing_merge_ref_on_retry(tmp_path: Path) -> None:
    result, calls, _ = _run_dispatch(tmp_path, existing_ref=True)
    assert result.returncode == 0, result.stderr
    dispatches = [call for call in calls if call[:2] == ["workflow", "run"]]
    assert len(dispatches) == 2


def test_dispatch_cleans_up_validation_ref_when_a_dispatch_fails(tmp_path: Path) -> None:
    result, _, state = _run_dispatch(tmp_path, fail_e2e=True)
    assert result.returncode != 0
    assert state["refs"] == {}


def test_auto_release_accepts_main_and_validation_branch_e2e_runs() -> None:
    """Main pushes/dispatches and weekly-maintenance validation refs reach the release gate."""
    auto = _workflow("auto-release.yml")
    trigger = auto["on"]["workflow_run"]["branches"]
    assert "main" in trigger
    assert "post-merge-validate/*" in trigger

    job = auto["jobs"]["release"]
    condition = job["if"]
    assert "github.event.workflow_run.event == 'push'" in condition
    assert "github.event.workflow_run.event == 'workflow_dispatch'" in condition
    assert "startsWith(github.event.workflow_run.head_branch, 'post-merge-validate/')" in condition

    gate_script = job["steps"][0]["run"]
    assert "compare/${HEAD_SHA}...main" in gate_script
    cleanup = next(s for s in job["steps"] if s.get("name") == "Delete post-merge validation ref")
    assert "always()" in cleanup["if"]
    assert "post-merge-validate/" in cleanup["if"]


def test_auto_release_is_the_single_idempotent_sha_targeted_creator() -> None:
    """Release creation lives only in auto-release and targets the tested head SHA, never floating main."""
    steps = _workflow("auto-release.yml")["jobs"]["release"]["steps"]
    create_step = next(s for s in steps if s.get("name") == "Generate Release Notes and Create Release")
    script = create_step["with"]["script"]
    create_call = script.split("createRelease", 1)[1]

    assert "getReleaseByTag" in script
    assert "target_commitish: headSha" in create_call
    assert "target_commitish: 'main'" not in create_call
