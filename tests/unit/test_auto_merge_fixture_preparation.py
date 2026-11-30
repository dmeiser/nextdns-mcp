"""Functional tests for the privileged cleanup fixture preparation script."""

import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_ACTION = _ROOT / ".github" / "actions" / "prepare-auto-merge-cleanup-fixture" / "action.yml"


def _script() -> str:
    action = yaml.safe_load(_ACTION.read_text(encoding="utf-8"))
    return str(action["runs"]["steps"][0]["with"]["script"])


def _pr(*, base_sha: str = "b" * 40, head_sha: str = "c" * 40, base_ref: str = "main") -> dict[str, object]:
    return {
        "number": 902,
        "node_id": "PR_fixture",
        "state": "open",
        "user": {"login": "operator"},
        "head": {
            "ref": "auto-merge-cleanup-fixture/test",
            "sha": head_sha,
            "repo": {"full_name": "octo/repo"},
        },
        "base": {"ref": base_ref, "sha": base_sha, "repo": {"full_name": "octo/repo"}},
        "labels": [{"name": "auto-merge-cleanup-fixture"}, {"name": "no-release"}],
    }


def _rulesets(*, applies: bool = True, required_context: str = "unit-tests") -> dict[str, object]:
    conditions = {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}
    if not applies:
        conditions = {"ref_name": {"include": ["feature"], "exclude": []}}
    return {
        "rulesetSummaries": [{"id": 1, "target": "branch", "enforcement": "active"}],
        "rulesetDetails": [
            {
                "id": 1,
                "target": "branch",
                "enforcement": "active",
                "conditions": conditions,
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": required_context}]},
                    }
                ],
            }
        ],
    }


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
            let checkRuns = [...state.checkRuns];
            let prCall = 0;
            let graphqlCall = 0;
            const calls = [];

            function currentPullRequest() {
              const pullRequest = prCall < state.pullRequests.length ? state.pullRequests[prCall] : state.pullRequests.at(-1);
              prCall += 1;
              return pullRequest;
            }

            const core = {
              setFailed(message) {
                console.log(`FAILED: ${message}`);
                process.exitCode = 1;
              },
              info(message) {
                console.log(message);
              },
            };
            const context = {
              repo: { owner: 'octo', repo: 'repo' },
              actor: process.env.FIXTURE_EXPECTED_PR_AUTHOR || 'operator',
            };
            const github = {
              async request(endpoint, params) {
                if (endpoint.includes('/protection/required_status_checks')) {
                  if (state.branchProtectionError) {
                    const error = new Error('branch protection unavailable');
                    error.status = state.branchProtectionError.status;
                    throw error;
                  }
                  return { data: { contexts: state.branchProtectionContexts || [] } };
                }
                if (endpoint.includes('/rulesets/')) {
                  return { data: state.rulesetDetails.find((ruleset) => ruleset.id === Number(params.ruleset_id)) };
                }
                if (endpoint.includes('/rulesets')) {
                  return { data: state.rulesetSummaries };
                }
                throw new Error(`unhandled request: ${endpoint}`);
              },
              async paginate(endpoint) {
                if (endpoint.includes('/rulesets')) return [...state.rulesetSummaries];
                if (endpoint.includes('/check-runs')) return [...checkRuns];
                throw new Error(`unhandled pagination: ${endpoint}`);
              },
              async graphql(query, variables) {
                const mutation = /mutation\\(([^)]*)\\)[^]*?([A-Za-z]+)\\(input/.exec(query);
                calls.push({ operation: mutation?.[2] || 'unknown', variables });
                graphqlCall += 1;
                if (state.approveChangesCheck && graphqlCall === 1) checkRuns = [...state.checkRunsAfterApprove];
                return {};
              },
              rest: {
                repos: { async get() { return { data: { default_branch: state.defaultBranch || 'main' } }; } },
                pulls: {
                  async get() {
                    return { data: currentPullRequest() };
                  },
                  async list() {
                    return { data: [currentPullRequest()] };
                  },
                },
              },
            };

            await new Function('context', 'github', 'core', `return (async () => {${script}})();`)(context, github, core);
            console.log(`CALLS: ${JSON.stringify(calls)}`);
            """
        ),
        encoding="utf-8",
    )
    return path


def _run_action(tmp_path: Path, state: dict[str, object]) -> subprocess.CompletedProcess[str]:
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
            "FIXTURE_HEAD_REF": "auto-merge-cleanup-fixture/test",
            "FIXTURE_EXPECTED_HEAD_SHA": "c" * 40,
            "FIXTURE_EXPECTED_PR_AUTHOR": "operator",
            "FIXTURE_EXPECTED_BASE_REF": "main",
            "FIXTURE_EXPECTED_BASE_SHA": "b" * 40,
            "FIXTURE_REQUIRED_CHECK_NAME": "unit-tests",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    "check_runs, rules, expected_message",
    [
        (
            [{"name": "Unit Tests", "status": "completed", "conclusion": "failure"}],
            _rulesets(),
            "not blocked",
        ),
        (
            [{"name": "unit-tests", "status": "completed", "conclusion": "failure"}],
            _rulesets(applies=False),
            "not blocked",
        ),
    ],
)
def test_prepare_refuses_when_required_check_is_not_failing(
    tmp_path: Path,
    check_runs: list[dict[str, object]],
    rules: dict[str, object],
    expected_message: str,
) -> None:
    result = _run_action(tmp_path, {**rules, "checkRuns": check_runs, "pullRequests": [_pr()]})
    assert result.returncode == 1, result.stdout + result.stderr
    assert expected_message in result.stdout
    assert "CALLS: []" in result.stdout


def test_prepare_approves_only_when_active_required_check_is_failing(tmp_path: Path) -> None:
    result = _run_action(
        tmp_path,
        {
            **_rulesets(),
            "checkRuns": [
                {"name": "Unit Tests", "status": "completed", "conclusion": "failure"},
                {
                    "name": "unit-tests",
                    "status": "completed",
                    "conclusion": "failure",
                    "completed_at": "2026-01-01T00:00:00Z",
                },
            ],
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"operation":"addPullRequestReview"' in result.stdout
    assert '"operation":"enablePullRequestAutoMerge"' in result.stdout
    assert '"commitOID":"c" * 40' not in result.stdout
    assert f'"commitOID":"{"c" * 40}"' in result.stdout


def test_prepare_rechecks_required_check_before_arm(tmp_path: Path) -> None:
    result = _run_action(
        tmp_path,
        {
            **_rulesets(),
            "checkRuns": [{"name": "unit-tests", "status": "completed", "conclusion": "failure"}],
            "checkRunsAfterApprove": [{"name": "unit-tests", "status": "completed", "conclusion": "success"}],
            "approveChangesCheck": True,
            "pullRequests": [_pr()],
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "no longer failing before the auto-merge arm" in result.stdout
    assert '"operation":"addPullRequestReview"' in result.stdout
    assert '"operation":"enablePullRequestAutoMerge"' not in result.stdout
