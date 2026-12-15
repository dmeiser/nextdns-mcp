"""Unit tests for the shared release-label policy (issue #1059)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.release_policy import (
    ERROR_MISSING_RELEASE_LABEL,
    ERROR_MULTIPLE_BUMPS,
    ERROR_NO_RELEASE_WITH_BUMP,
    PolicyDecision,
    evaluate,
    main,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
AUTO_RELEASE = REPO_ROOT / ".github" / "workflows" / "auto-release.yml"
LABEL_STEP = "Find merged PR and validate release labels"
VERSION_STEP = "Extract Project Version"
SHAPE_CHECK = (
    'jq -e \'type == "object" and (.valid | type == "boolean")'
    ' and (.errors | type == "array")'
    ' and ((.bump | type) == "string" or .bump == null)\''
)


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["bump-patch"], PolicyDecision(True, "patch", False, ())),
        (["bump-minor"], PolicyDecision(True, "minor", False, ())),
        (["bump-major"], PolicyDecision(True, "major", False, ())),
        (["no-release"], PolicyDecision(True, None, True, ())),
        (["dependencies", "bump-patch"], PolicyDecision(True, "patch", False, ())),
        (
            [],
            PolicyDecision(False, None, False, (ERROR_MISSING_RELEASE_LABEL,)),
        ),
        (
            ["dependencies"],
            PolicyDecision(False, None, False, (ERROR_MISSING_RELEASE_LABEL,)),
        ),
        (
            ["bump-patch", "bump-minor"],
            PolicyDecision(False, None, False, (ERROR_MULTIPLE_BUMPS,)),
        ),
        (
            ["bump-patch", "bump-major"],
            PolicyDecision(False, None, False, (ERROR_MULTIPLE_BUMPS,)),
        ),
        (
            ["no-release", "bump-patch"],
            PolicyDecision(False, None, True, (ERROR_NO_RELEASE_WITH_BUMP,)),
        ),
        (
            ["no-release", "bump-patch", "bump-minor"],
            PolicyDecision(
                False,
                None,
                True,
                (ERROR_NO_RELEASE_WITH_BUMP, ERROR_MULTIPLE_BUMPS),
            ),
        ),
    ],
)
def test_evaluate_decision_table(labels: list[str], expected: PolicyDecision):
    """A single bump releases, ``no-release`` alone skips, the rest are invalid."""
    assert evaluate(labels) == expected


def test_evaluate_duplicate_labels_do_not_count_twice():
    """A label listed twice is still one bump, not a multiple-bump error."""
    assert evaluate(["bump-patch", "bump-patch"]) == PolicyDecision(True, "patch", False, ())


def test_cli_evaluate_emits_the_decision_as_json(capsys):
    """The CLI prints the decision the workflows consume, always exit 0."""
    assert main(["evaluate", "--labels-json", '["bump-minor"]']) == 0
    assert json.loads(capsys.readouterr().out) == {
        "valid": True,
        "bump": "minor",
        "no_release": False,
        "errors": [],
    }


@pytest.mark.parametrize("raw", ['{"labels": []}', '["bump-patch", 1]', "not json"])
def test_cli_rejects_malformed_label_json(capsys, raw: str):
    """Bad input exits non-zero without a decision, rather than guessing."""
    assert main(["evaluate", "--labels-json", raw]) == 2
    assert capsys.readouterr().out == ""


def _steps() -> dict[str, dict]:
    """The auto-release job's steps, keyed by name."""
    doc = yaml.safe_load(AUTO_RELEASE.read_text())
    return {step["name"]: step for step in doc["jobs"]["release"]["steps"] if step.get("name")}


def _run_body(step_name: str) -> str:
    """The ``run`` body of one named auto-release step."""
    body = _steps()[step_name].get("run")
    assert isinstance(body, str), f"{step_name} is not a run step"
    return body


def test_auto_release_evaluates_labels_through_the_shared_policy():
    """Auto-release calls the one helper; no inline bump evaluation is left."""
    assert "workflow-ref/scripts/release_policy.py" in _run_body(LABEL_STEP)
    assert 'map(select(. == "bump-patch"' not in AUTO_RELEASE.read_text()


def test_auto_release_short_circuits_ineligible_heads_before_the_policy_helper():
    """A fork (or deleted head repo) skips without running the helper at all."""
    body = _run_body(LABEL_STEP)
    assert '.head.repo.full_name // ""' in body
    assert body.index('if [ "$head_repo" != "$REPO" ]') < body.index("release_policy.py evaluate")
    assert ".head.repo.fork" not in body


def test_auto_release_validates_the_decision_before_deriving_proceed():
    """An unreadable decision fails the job instead of recording proceed=false."""
    body = _run_body(LABEL_STEP)
    assert SHAPE_CHECK in body
    assert body.index(SHAPE_CHECK) < body.index("proceed=$(printf")


GH_STUB = """#!/bin/sh
path=""
filter=""
while [ $# -gt 0 ]; do
  case "$1" in
    api) shift; path="$1"; shift ;;
    --jq) filter="$2"; shift 2 ;;
    -X|-f) shift 2 ;;
    *) shift ;;
  esac
done
case "$path" in
  */commits/*/pulls*) payload="$STUB_COMMITS_PULLS" ;;
  */pulls/*) payload="$STUB_PR_JSON" ;;
  *) payload='[]' ;;
esac
if [ -n "$filter" ]; then printf '%s' "$payload" | jq -r "$filter"; else printf '%s' "$payload"; fi
"""


def _pr_json(head_repo: str | None, labels: list[str]) -> str:
    """A pulls API response with the given head repository and labels."""
    repo = None if head_repo is None else {"full_name": head_repo, "fork": head_repo != "dmeiser/nextdns-mcp"}
    return json.dumps({"number": 1176, "head": {"repo": repo}, "labels": [{"name": n} for n in labels]})


def _seed_helpers(workspace: Path) -> None:
    """Put the real helper where the workflow's first checkout puts it."""
    helper_dir = workspace / "workflow-ref" / "scripts"
    helper_dir.mkdir(parents=True, exist_ok=True)
    for name in ("release_policy.py", "version_sync.py"):
        (helper_dir / name).symlink_to(REPO_ROOT / "scripts" / name)


def _run_step(
    workspace: Path,
    step_name: str,
    *,
    pr_json: str = "",
    stub_python_output: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run one auto-release ``run`` step with ``gh`` stubbed and the helper real or stubbed."""
    bin_dir = workspace / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(GH_STUB)
    gh.chmod(0o755)
    if stub_python_output is not None:
        payload = workspace / "policy.json"
        payload.write_text(stub_python_output)
        stub = bin_dir / "python3"
        stub.write_text(f"#!/bin/sh\ncat {payload}\n")
        stub.chmod(0o755)
    script = workspace / "step.sh"
    script.write_text(_run_body(step_name))
    out_file = workspace / "out.txt"
    out_file.write_text("")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HEAD_SHA": "0" * 40,
        "REPO": "dmeiser/nextdns-mcp",
        "STUB_COMMITS_PULLS": '[{"number": 1176, "merged_at": "2026-12-13T00:00:00Z"}]',
        "STUB_PR_JSON": pr_json,
        "GITHUB_OUTPUT": str(out_file),
    }
    result = subprocess.run(
        ["bash", str(script)],
        check=False,
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, out_file.read_text()


def test_auto_release_proceeds_for_a_valid_single_bump(tmp_path: Path):
    """A same-repo merged PR with one bump label releases."""
    _seed_helpers(tmp_path)
    result, outputs = _run_step(tmp_path, LABEL_STEP, pr_json=_pr_json("dmeiser/nextdns-mcp", ["bump-minor"]))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "proceed=true" in outputs


@pytest.mark.parametrize(
    ("head_repo", "expected"),
    [("other/nextdns-mcp", "Head repository 'other/nextdns-mcp' is not"), (None, "'unavailable' is not")],
)
def test_auto_release_skips_ineligible_head_repos_without_the_helper(
    tmp_path: Path, head_repo: str | None, expected: str
):
    """A fork or deleted head repo skips before the policy helper is invoked."""
    _seed_helpers(tmp_path)
    result, outputs = _run_step(tmp_path, LABEL_STEP, pr_json=_pr_json(head_repo, ["bump-minor"]))

    assert result.returncode == 0
    assert expected in result.stdout
    assert "proceed=false" in outputs
    assert "Release policy for PR" not in result.stdout


@pytest.mark.parametrize("policy_output", ["{}", '{"bump": "minor"}', '{"valid": "yes", "errors": []}'])
def test_auto_release_errors_on_an_unreadable_decision(tmp_path: Path, policy_output: str):
    """A decision jq cannot read fails the job instead of skipping the release."""
    _seed_helpers(tmp_path)
    result, outputs = _run_step(
        tmp_path, LABEL_STEP, pr_json=_pr_json("dmeiser/nextdns-mcp", ["bump-minor"]), stub_python_output=policy_output
    )

    assert result.returncode != 0
    assert "unreadable decision" in result.stdout + result.stderr
    assert "proceed=" not in outputs


def _fixture_repo(workspace: Path, version: str) -> Path:
    """A stand-in release tree: a pyproject version plus the two shared CLIs."""
    fixture = workspace / "fixture"
    (fixture / "scripts").mkdir(parents=True)
    (fixture / "pyproject.toml").write_text(f'[project]\nname = "nextdns-mcp"\nversion = "{version}"\n')
    for name in ("release_policy.py", "version_sync.py"):
        shutil.copy2(REPO_ROOT / "scripts" / name, fixture / "scripts" / name)
    return fixture


def _apply_checkout(workspace: Path, target: str, fixture: Path, *, sparse_scripts: bool) -> None:
    """Reproduce actions/checkout's directory handling for one step.

    The action deletes the contents of its target directory when that directory
    is not a git repository, which is the runner state before the first checkout
    into a path.
    """
    dest = workspace if target == "." else workspace / target
    if dest.exists() and not (dest / ".git").exists():
        for child in dest.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    dest.mkdir(parents=True, exist_ok=True)
    sources = [fixture / "scripts"] if sparse_scripts else [fixture / "pyproject.toml", fixture / "scripts"]
    for source in sources:
        if source.is_dir():
            shutil.copytree(source, dest / source.name)
        else:
            shutil.copy2(source, dest / source.name)


def _checkout_steps() -> list[tuple[str, str, bool]]:
    """``(step name, target path, sparse scripts?)`` for each actions/checkout step."""
    found: list[tuple[str, str, bool]] = []
    for name, step in _steps().items():
        if "actions/checkout@" in str(step.get("uses", "")):
            with_ = step.get("with", {})
            found.append((name, str(with_.get("path", ".")), "sparse-checkout" in with_))
    return found


def test_no_auto_release_checkout_targets_the_workspace_root():
    """Each checkout owns a directory, so no later one can delete another's."""
    targets = {name: target for name, target, _ in _checkout_steps()}
    assert targets, "no checkout steps found in auto-release"
    assert all(target != "." for target in targets.values()), f"a checkout targets the workspace root: {targets}"
    assert len(set(targets.values())) == len(targets), f"two checkouts share a directory: {targets}"


def test_proceed_true_reaches_a_tag_after_both_configured_checkouts(tmp_path: Path):
    """Walk proceed=true through every configured checkout to tag extraction."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    fixture = _fixture_repo(tmp_path, "4.5.6")
    _seed_helpers(workspace)
    result, outputs = _run_step(workspace, LABEL_STEP, pr_json=_pr_json("dmeiser/nextdns-mcp", ["bump-minor"]))
    assert "proceed=true" in outputs, result.stdout + result.stderr

    for _name, target, sparse_scripts in _checkout_steps():
        _apply_checkout(workspace, target, fixture, sparse_scripts=sparse_scripts)

    version_result, version_outputs = _run_step(workspace, VERSION_STEP)
    assert version_result.returncode == 0, version_result.stdout + version_result.stderr
    assert "tag=v4.5.6" in version_outputs


def test_a_release_checkout_into_the_workspace_root_would_lose_the_helpers(tmp_path: Path):
    """Why the release tree is a sibling: a checkout into '.' clears the root."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    fixture = _fixture_repo(tmp_path, "4.5.6")
    _apply_checkout(workspace, "workflow-ref", fixture, sparse_scripts=True)
    _apply_checkout(workspace, ".", fixture, sparse_scripts=False)

    assert not (workspace / "workflow-ref" / "scripts" / "release_policy.py").exists()
    result = subprocess.run(
        ["bash", "-c", "python3 workflow-ref/scripts/version_sync.py get --root ."],
        check=False,
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "can't open file" in result.stderr
