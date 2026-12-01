"""Functional tests for the shared cleanup fixture validator."""

import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_ACTION = _ROOT / ".github" / "actions" / "validate-auto-merge-cleanup-fixture" / "action.yml"


def _script() -> str:
    action = yaml.safe_load(_ACTION.read_text(encoding="utf-8"))
    return str(action["runs"]["steps"][0]["with"]["script"])


def _pr(
    *,
    head_sha: str = "c" * 40,
    base_sha: str = "b" * 40,
    merge_sha: str | None = None,
) -> dict[str, object]:
    pull_request = {
        "number": 902,
        "node_id": "PR_fixture",
        "state": "open",
        "user": {"login": "operator"},
        "head": {"ref": "auto-merge-cleanup-fixture/test", "sha": head_sha, "repo": {"full_name": "octo/repo"}},
        "base": {"ref": "main", "sha": base_sha, "repo": {"full_name": "octo/repo"}},
        "labels": [{"name": "auto-merge-cleanup-fixture"}, {"name": "no-release"}],
    }
    if merge_sha:
        pull_request["merge_commit_sha"] = merge_sha
    return pull_request


def _check(
    conclusion: str | None,
    *,
    name: str = "unit-tests",
    app_id: int | None = 15368,
    check_id: int = 1,
    status: str = "completed",
    completed_at: str | None = "2026-01-01T00:00:00Z",
    started_at: str | None = None,
    created_at: str | None = None,
) -> dict[str, object]:
    check: dict[str, object] = {
        "id": check_id,
        "name": name,
        "status": status,
    }
    if conclusion is not None:
        check["conclusion"] = conclusion
    if completed_at is not None:
        check["completed_at"] = completed_at
    if started_at is not None:
        check["started_at"] = started_at
    if created_at is not None:
        check["created_at"] = created_at
    if app_id is not None:
        check["app"] = {"id": app_id, "slug": "github-actions"}
    return check


def _rulesets(
    *,
    enforcement: str = "active",
    patterns: list[str] | None = None,
    required_context: str = "unit-tests",
) -> dict[str, object]:
    return {
        "rulesetSummaries": [{"id": 1, "target": "branch", "enforcement": enforcement}],
        "rulesetDetails": [
            {
                "id": 1,
                "target": "branch",
                "enforcement": enforcement,
                "conditions": {"ref_name": {"include": patterns or ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {
                            "required_status_checks": [{"context": required_context, "integration_id": 15368}]
                        },
                    }
                ],
            }
        ],
    }


def _branch_rules(
    *,
    required_context: str = "unit-tests",
    integration_id: int = 15368,
) -> list[dict[str, object]]:
    return [
        {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": required_context, "integration_id": integration_id}]},
        }
    ]


def _harness_path(tmp_path: Path) -> Path:
    path = tmp_path / "harness.mjs"
    path.write_text(
        textwrap.dedent(
            """
            import fs from 'node:fs';

            const now = { value: 0 };
            Date.now = () => now.value;
            globalThis.setTimeout = (callback, delay) => {
              now.value += delay;
              callback();
              return 1;
            };
            globalThis.clearTimeout = () => {};

            const state = JSON.parse(fs.readFileSync(process.env.FIXTURE_STATE_FILE, 'utf8'));
            const script = fs.readFileSync(process.env.FIXTURE_SCRIPT_FILE, 'utf8');
            let prCall = 0;
            const outputs = {};
            let failed = false;

            function currentPullRequest() {
              const pullRequest = prCall < state.pullRequests.length ? state.pullRequests[prCall] : state.pullRequests.at(-1);
              prCall += 1;
              return pullRequest;
            }

            const core = {
              setFailed(message) {
                console.log(`FAILED: ${message}`);
                failed = true;
              },
              info(message) {
                console.log(message);
              },
              setOutput(name, value) {
                outputs[name] = value;
              },
            };
            const context = {
              repo: { owner: 'octo', repo: 'repo' },
              actor: process.env.FIXTURE_EXPECTED_PR_AUTHOR || 'operator',
            };
            const github = {
              async request(endpoint, params) {
                if (endpoint.includes('/rules/branches/')) {
                  if (state.branchRulesError) {
                    const error = new Error('branch rules unavailable');
                    error.status = state.branchRulesError.status;
                    throw error;
                  }
                  return { data: state.branchRules || [] };
                }
                if (endpoint.includes('/protection/required_status_checks')) {
                  if (state.branchProtectionError) {
                    const error = new Error('branch protection unavailable');
                    error.status = state.branchProtectionError.status;
                    throw error;
                  }
                  return {
                    data: {
                      contexts: state.branchProtectionContexts || [],
                      ...(state.branchProtectionChecks ? { checks: state.branchProtectionChecks } : {}),
                    },
                  };
                }
                if (endpoint.includes('/rulesets/')) {
                  if (state.rulesetDetailError) {
                    const error = new Error('ruleset unavailable');
                    error.status = state.rulesetDetailError.status;
                    throw error;
                  }
                  return { data: state.rulesetDetails.find((ruleset) => ruleset.id === Number(params.ruleset_id)) };
                }
                if (endpoint.includes('/rulesets')) return { data: state.rulesetSummaries };
                throw new Error(`unhandled request: ${endpoint}`);
              },
              async paginate(endpoint, params = {}) {
                if (endpoint.includes('/rulesets')) {
                  if (state.rulesetListError) {
                    const error = new Error('rulesets unavailable');
                    error.status = state.rulesetListError.status;
                    throw error;
                  }
                  return [...state.rulesetSummaries];
                }
                if (endpoint.includes('/check-runs')) {
                  const byRef = state.checkRunsByRef || {};
                  return [...(byRef[params.ref] || state.checkRuns || [])];
                }
                throw new Error(`unhandled pagination: ${endpoint}`);
              },
              rest: {
                repos: { async get() { return { data: { default_branch: state.defaultBranch || 'main' } }; } },
                pulls: {
                  async get() { return { data: currentPullRequest() }; },
                  async list() { return { data: [currentPullRequest()] }; },
                },
              },
            };

            await new Function('context', 'github', 'core', `return (async () => {${script}})();`)(context, github, core);
            console.log(`OUTPUTS: ${JSON.stringify(outputs)}`);
            if (failed) process.exitCode = 1;
            """
        ),
        encoding="utf-8",
    )
    return path


def _run_validator(
    tmp_path: Path,
    state: dict[str, object],
    *,
    poll_timeout_seconds: str = "30",
) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if node is None:
        assert os.environ.get("CI") is None, "GitHub-hosted runners provide Node, but this test skipped locally"
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    script_file = tmp_path / "script.js"
    script_file.write_text(_script(), encoding="utf-8")
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    harness = _harness_path(tmp_path)
    return subprocess.run(
        [node, str(harness)],
        env={
            **os.environ,
            "FIXTURE_STATE_FILE": str(state_file),
            "FIXTURE_SCRIPT_FILE": str(script_file),
            "FIXTURE_PR_NUMBER": "902",
            "FIXTURE_BRANCH": "auto-merge-cleanup-fixture/test",
            "FIXTURE_SHA": "c" * 40,
            "EXPECTED_BASE_REF": "main",
            "REQUIRED_CHECK_NAME": "unit-tests",
            "POLL_TIMEOUT_SECONDS": poll_timeout_seconds,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    "state",
    [
        {
            **_rulesets(),
            "checkRuns": [_check("failure", name="Unit Tests")],
            "pullRequests": [_pr()],
        },
        {
            **_rulesets(enforcement="evaluate"),
            "checkRuns": [_check("failure")],
            "pullRequests": [_pr()],
        },
        {
            **_rulesets(patterns=["feature"]),
            "checkRuns": [_check("failure")],
            "pullRequests": [_pr()],
        },
        {
            "branchProtectionError": {"status": 403},
            "rulesetListError": {"status": 403},
            "rulesetSummaries": [],
            "rulesetDetails": [],
            "checkRuns": [_check("failure")],
            "pullRequests": [_pr()],
        },
    ],
)
def test_validator_refuses_without_an_active_failing_required_check(tmp_path: Path, state: dict[str, object]) -> None:
    result = _run_validator(tmp_path, state)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is not failing" in result.stdout
    assert "OUTPUTS: {}" in result.stdout


def test_validator_accepts_all_branch_rulesets_and_emits_current_identity(tmp_path: Path) -> None:
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(patterns=["~ALL"]),
            "checkRuns": [
                _check("failure", name="Unit Tests", check_id=1),
                _check("failure", check_id=2),
            ],
            "pullRequests": [_pr(base_sha="d" * 40)],
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = json.loads(result.stdout.splitlines()[-1].removeprefix("OUTPUTS: "))
    assert outputs["pull_request_node_id"] == "PR_fixture"
    assert outputs["validated_base_sha"] == "d" * 40


def test_validator_uses_branch_protection_when_rulesets_are_unreadable(tmp_path: Path) -> None:
    result = _run_validator(
        tmp_path,
        {
            "branchProtectionContexts": ["unit-tests"],
            "rulesetListError": {"status": 403},
            "rulesetSummaries": [],
            "rulesetDetails": [],
            "checkRuns": [_check("failure")],
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"pull_request_number":"902"' in result.stdout


def test_validator_runs_one_poll_when_timeout_is_zero(tmp_path: Path) -> None:
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(),
            "checkRuns": [_check("failure")],
            "pullRequests": [_pr()],
        },
        poll_timeout_seconds="0",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"validated_head_sha":"' + "c" * 40 + '"' in result.stdout


def test_validator_refuses_a_same_name_failure_from_another_source(tmp_path: Path) -> None:
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(),
            "checkRuns": [_check("failure", app_id=999, check_id=2), _check("success", app_id=15368, check_id=1)],
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is not failing" in result.stdout


def test_validator_refuses_a_failure_superseded_on_the_head_commit(tmp_path: Path) -> None:
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(),
            "checkRuns": [
                _check("failure", check_id=1, completed_at="2026-01-01T00:00:00Z"),
                _check("success", check_id=2, completed_at="2026-01-01T00:01:00Z"),
            ],
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is not failing" in result.stdout


def test_validator_refuses_a_head_failure_superseded_by_a_merge_commit_success(tmp_path: Path) -> None:
    merge_sha = "d" * 40
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(),
            "checkRunsByRef": {
                "c" * 40: [_check("failure", check_id=1, completed_at="2026-01-01T00:00:00Z")],
                merge_sha: [_check("success", check_id=2, completed_at="2026-01-01T00:01:00Z")],
            },
            "pullRequests": [_pr(merge_sha=merge_sha)],
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is not failing" in result.stdout


def test_validator_accepts_the_current_required_check_source_on_either_commit(tmp_path: Path) -> None:
    merge_sha = "d" * 40
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(),
            "checkRunsByRef": {
                merge_sha: [_check("failure", check_id=3, completed_at="2026-01-01T00:02:00Z")],
                "c" * 40: [_check("success", check_id=2, completed_at="2026-01-01T00:01:00Z")],
            },
            "pullRequests": [_pr(merge_sha=merge_sha)],
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"required_check_name":"unit-tests"' in result.stdout


def test_validator_refuses_a_head_failure_when_the_test_merge_result_is_current(tmp_path: Path) -> None:
    merge_sha = "d" * 40
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(),
            "checkRunsByRef": {
                merge_sha: [_check("success", check_id=1, completed_at="2026-01-01T00:00:00Z")],
                "c" * 40: [_check("failure", check_id=2, completed_at="2026-01-01T00:10:00Z")],
            },
            "pullRequests": [_pr(merge_sha=merge_sha)],
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is not failing" in result.stdout


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_validator_refuses_a_stale_failure_behind_a_current_pending_check(
    tmp_path: Path,
    status: str,
) -> None:
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(),
            "checkRunsByRef": {
                "c" * 40: [
                    _check("failure", check_id=1, completed_at="2026-01-01T00:00:00Z"),
                    _check(None, check_id=2, status=status, created_at="2026-01-01T00:10:00Z", completed_at=None),
                ],
            },
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is not failing" in result.stdout


@pytest.mark.parametrize(
    ("app_id", "expected_exit"),
    [(15368, 0), (999, 1)],
)
def test_validator_honors_app_bound_branch_protection_checks(
    tmp_path: Path,
    app_id: int,
    expected_exit: int,
) -> None:
    result = _run_validator(
        tmp_path,
        {
            "branchProtectionChecks": [{"context": "unit-tests", "app_id": 15368}],
            "rulesetListError": {"status": 403},
            "rulesetSummaries": [],
            "rulesetDetails": [],
            "checkRuns": [_check("failure", app_id=app_id, check_id=1)],
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == expected_exit, result.stdout + result.stderr


def test_validator_uses_metadata_readable_branch_rules_and_app_source(tmp_path: Path) -> None:
    result = _run_validator(
        tmp_path,
        {
            "branchRules": _branch_rules(),
            "branchProtectionError": {"status": 403},
            "rulesetListError": {"status": 403},
            "rulesetSummaries": [],
            "rulesetDetails": [],
            "checkRuns": [_check("failure", app_id=15368)],
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_validator_refuses_branch_rules_failure_from_another_source(tmp_path: Path) -> None:
    result = _run_validator(
        tmp_path,
        {
            "branchRules": _branch_rules(),
            "branchProtectionError": {"status": 403},
            "rulesetListError": {"status": 403},
            "rulesetSummaries": [],
            "rulesetDetails": [],
            "checkRuns": [_check("failure", app_id=999)],
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is not failing" in result.stdout


def test_validator_fails_when_fixture_head_moves(tmp_path: Path) -> None:
    result = _run_validator(
        tmp_path,
        {
            **_rulesets(),
            "checkRuns": [_check("failure")],
            "pullRequests": [_pr(), _pr(head_sha="e" * 40)],
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Fixture identity changed while its required check was completing" in result.stdout
