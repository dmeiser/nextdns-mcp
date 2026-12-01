"""The two base-image channels introduced by issue #903.

`:latest` and the other rolling tags float on the nightly schedule; only the
version tags are built from the digest pin. The tests below read the workflow
and Dockerfile contracts directly, and execute the pin-drift github-script
against a recording octokit so the "nightly tells a human to move the pin" path
is checked rather than assumed. Without them, a drive-by edit can silently
re-freeze `:latest` or re-add Dependabot's weekly cooldown to the docker pin.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
PUBLISH = WORKFLOWS / "docker-publish.yml"
GUARD = WORKFLOWS / "version-guard.yml"
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"
AGENT = REPO_ROOT / "AGENT.md"

BRANCH = "deps/docker-base-pin"
AUTH_URL = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/python:pull"
SLIM_URL = "https://registry-1.docker.io/v2/library/python/manifests/3.15-slim"
ALPINE_URL = "https://registry-1.docker.io/v2/library/python/manifests/3.15-alpine"
OLD_SLIM = "a" * 64
NEW_SLIM = "b" * 64
OLD_ALPINE = "c" * 64
NEW_ALPINE = "d" * 64

requires_node = pytest.mark.skipif(shutil.which("node") is None, reason="executing github-script requires node")


def _yaml(path: Path) -> dict:
    raw = yaml.safe_load(path.read_text())
    return {("on" if key is True else key): value for key, value in raw.items()}


def _job(document: dict, job_id: str) -> dict:
    return document["jobs"][job_id]


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def test_nightly_floats_both_bases_without_touching_the_pin() -> None:
    """Build-arg overrides are schedule-only; releases keep the ARG defaults."""
    publish = _yaml(PUBLISH)
    build = _step(_job(publish, "docker-publish"), "Build and push Docker image (${{ matrix.variant }})")
    args = build["with"]["build-args"]
    env = build["env"]

    assert "github.event_name == 'schedule'" in args, f"no schedule-only base override in build-args: {args}"
    assert "env.BASE_ARG" in args and "env.FLOATING_BASE" in args, args
    assert env["BASE_ARG"] == "${{ matrix.variant == 'alpine' && 'ALPINE_BASE' || 'SLIM_BASE' }}"
    assert env["FLOATING_BASE"] == "${{ matrix.variant == 'alpine' && 'python:3.15-alpine' || 'python:3.15-slim' }}"
    assert "sha256" not in args, f"the nightly override must be a floating tag, not a digest: {args}"

    for dockerfile, arg in (("Dockerfile", "SLIM_BASE"), ("Dockerfile.alpine", "ALPINE_BASE")):
        text = (REPO_ROOT / dockerfile).read_text()
        assert f"ARG {arg}=python:3.15-" in text and "@sha256:" in text, f"{dockerfile} lost its pinned default"


def test_pin_drift_job_is_schedule_only_with_scoped_write_permissions() -> None:
    publish = _yaml(PUBLISH)
    drift = _job(publish, "pin-drift")

    assert "github.event_name == 'schedule'" in str(drift["if"])
    assert "workflow_run" not in str(drift["if"])
    assert "quality" in drift["needs"], "a pin PR must not be opened from a tree that failed CI"
    assert "docker-publish" in drift["needs"], "a pin PR may only cite base bytes the nightly published"
    assert "docker-publish.result == 'success'" in str(drift["if"])
    assert drift["timeout-minutes"] == 10, "registry reads plus a few API writes must not hold a runner for 6h"
    assert drift["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "issues": "write",
        "actions": "write",
    }
    assert "packages" not in drift["permissions"]
    script = drift["steps"][0]["with"]["script"]
    for token in (
        "registry-1.docker.io",
        "docker-content-digest",
        "getContent",
        "createRef",
        "pulls.create",
        "issues.addLabels",
        "AbortSignal.timeout",
    ):
        assert token in script, f"pin-drift script cannot {token}"
    assert "getRef({ owner, repo, ref:" in script, "git.getRef takes ref, not head"
    for floating in ("python:3.15-slim", "python:3.15-alpine"):
        assert floating not in script, f"the floating reference belongs in the Dockerfile ARG, not {floating}"


def test_docker_dependabot_ecosystem_is_removed_but_uv_stays() -> None:
    ecosystems = [entry["package-ecosystem"] for entry in _yaml(DEPENDABOT)["updates"]]
    assert ecosystems == ["uv"], f"weekly docker updates must be gone: {ecosystems}"


def test_all_three_required_workflows_are_dispatchable() -> None:
    """A token-opened pin PR cannot run pull_request workflows (PR #900)."""
    for name in ("unit-tests.yml", "e2e-container.yml", "version-guard.yml"):
        assert "workflow_dispatch" in _yaml(WORKFLOWS / name)["on"], f"{name} cannot check the pin branch"


def test_repo_rule_records_the_two_channels_and_the_prohibitions() -> None:
    """The durable rule lives in AGENT.md, not only in the ticket or the ADR."""
    text = AGENT.read_text()
    assert "## Container channels and base-image pins" in text
    assert "unstable channel" in text, "the rule must name the unstable channel"
    for phrase in (
        "scheduled float",
        "re-pin `:latest`",
        "`docker` ecosystem",
        "apt-get upgrade",
        "apk upgrade",
        "WORK-248",
        "WORK-251",
        "SEC-10",
        "docs/architecture/0006-",
    ):
        assert phrase in text, f"AGENT.md no longer carries {phrase!r}"


def test_version_guard_can_validate_a_dispatched_pin_branch() -> None:
    guard = _yaml(GUARD)
    events = guard["on"]
    assert "workflow_dispatch" in events, "a token-opened pin PR gets no pull_request workflows (PR #900)"
    assert events["workflow_dispatch"]["inputs"]["ref"]["required"] is True
    checkout = _step(_job(guard, "check-sync"), "Checkout PR branch")
    assert str(checkout["with"]["ref"]) == "${{ inputs.ref }}"
    labels = _step(_job(guard, "check-labels"), "Validate Labels")
    assert "DISPATCHED_LABELS" in labels["env"]
    resolve = _step(_job(guard, "check-labels"), "Resolve labels for a dispatched PR")
    assert "repos/$GITHUB_REPOSITORY/pulls" in resolve["run"], (
        "this job has no checkout, so gh cannot infer the repository"
    )
    assert "$REPO_OWNER:$DISPATCH_REF" in resolve["run"], "a bare head also matches a fork's branch of the same name"
    assert guard["permissions"] == {"contents": "read"}, "only check-labels talks to the pull-request API"
    assert _job(guard, "check-labels")["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "no open pull request found" in resolve["run"], "a ref with no open PR must say so, not die in jq"
    # A step output cannot cross a job boundary; check-sync reads the label
    # verdict through the job's own outputs.
    assert guard["jobs"]["check-labels"]["outputs"]["no_release"] == "${{ steps.dispatched.outputs.no_release }}"
    bypass = _step(_job(guard, "check-sync"), "Check for no-release label")
    assert bypass["env"]["DISPATCHED_NO_RELEASE"] == "${{ needs.check-labels.outputs.no_release }}"
    assert "steps.dispatched.outputs" not in str(guard["jobs"]["check-sync"]), "step outputs are job-scoped"
    for event in ("run", "script"):
        for step in [*guard["jobs"]["check-labels"]["steps"], *guard["jobs"]["check-sync"]["steps"]]:
            assert "${{" not in str(step.get(event, "")), "expressions must reach bash through env"


def _run_guard_label_step(
    tmp_path: Path, gh_output: str, *, input_ref: str = BRANCH, run_ref: str = BRANCH
) -> subprocess.CompletedProcess[str]:
    """Execute the workflow's own label-resolution steps against a stub `gh`."""
    guard = _yaml(GUARD)
    guard_step = _step(_job(guard, "check-labels"), "Reject a dispatch that checks a different branch")
    resolve = _step(_job(guard, "check-labels"), "Resolve labels for a dispatched PR")
    assert guard_step["if"] == resolve["if"] == "github.event_name == 'workflow_dispatch'"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> \"$GH_ARGS\"\ncat <<'JSON'\n{gh_output}\nJSON\n")
    fake_gh.chmod(0o755)
    script = tmp_path / "step.sh"
    script.write_text(f"{guard_step['run']}\n{resolve['run']}\n")
    return subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "INPUT_REF": input_ref,
            "RUN_REF": run_ref,
            "DISPATCH_REF": input_ref,
            "REPO_OWNER": "dmeiser",
            "GH_ARGS": str(tmp_path / "gh_args"),
            "GITHUB_REPOSITORY": "dmeiser/nextdns-mcp",
            "GITHUB_OUTPUT": str(tmp_path / "github_output"),
        },
    )


def test_the_dispatch_step_fails_with_a_readable_cause(tmp_path: Path) -> None:
    """Each way the dispatch path can be misused must name itself."""
    mismatch = _run_guard_label_step(tmp_path, "[]", input_ref=BRANCH, run_ref="main")
    assert mismatch.returncode != 0
    assert "dispatched on 'main' but inputs.ref names" in mismatch.stderr, mismatch.stderr

    missing = _run_guard_label_step(tmp_path, "[]")
    assert missing.returncode != 0
    assert "no open pull request found for branch" in missing.stderr, missing.stderr
    assert "Cannot iterate over null" not in missing.stderr, missing.stderr

    unlabeled = _run_guard_label_step(tmp_path, '[{"number": 9, "labels": []}]')
    assert unlabeled.returncode != 0
    assert "PR #9 (branch" in unlabeled.stderr and "carries no labels" in unlabeled.stderr, unlabeled.stderr

    ok = _run_guard_label_step(tmp_path, '[{"number": 9, "labels": ["no-release", "dependencies"]}]')
    assert ok.returncode == 0, ok.stderr
    args = (tmp_path / "gh_args").read_text()
    assert "head=dmeiser:deps/docker-base-pin" in args, args
    assert "--state" not in args, "gh pr list --head filters on the ref name, so it cannot carry the owner"
    written = (tmp_path / "github_output").read_text()
    assert 'labels=["no-release","dependencies"]' in written, written
    assert "no_release=true" in written, written


# Execute the nightly's github-script against a recording octokit. The fake
# refuses unmocked calls, so a silent switch to a different write path fails.
_HARNESS = r"""
const fs = require('fs');
const spec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const script = fs.readFileSync(spec.script, 'utf8');
const calls = [];
const logs = [];

function group(name) {
  return new Proxy({}, {
    get(_t, method) {
      return async (params) => {
        calls.push({group: name, method: method, params: params});
        const key = name + '.' + method;
        if (key === 'repos.getContent') {
          const path = params.path;
          if (!(path in spec.contents)) throw new Error('unmocked contents path: ' + path);
          return {data: {content: spec.contents[path]}};
        }
        if (key === 'git.getRef' && params.ref !== 'heads/main' && !spec.branch_exists) {
          const err = new Error('Not Found');
          err.status = 404;
          throw err;
        }
        if (!(key in spec.responses)) throw new Error('unmocked octokit call: ' + key);
        return spec.responses[key];
      };
    },
  });
}
const github = new Proxy({}, {
  get(_t, key) {
    if (key !== 'rest') return undefined;
    return new Proxy({}, {get(_t2, name) { return group(name); }});
  },
});
const core = {
  info: (m) => logs.push(String(m)),
  warning: (m) => logs.push(String(m)),
  setFailed: (m) => logs.push('FAILED: ' + String(m)),
};
const context = {repo: {owner: 'dmeiser', repo: 'nextdns-mcp'}};
const fetch = async (url) => {
  calls.push({group: 'fetch', method: 'GET', params: {url: url}});
  if (!(url in spec.fetches)) throw new Error('unmocked fetch: ' + url);
  const r = spec.fetches[url];
  return {
    ok: r.ok,
    status: r.status || 200,
    json: async () => r.json,
    headers: {get: (name) => (r.headers || {})[name] || null},
  };
};

const wrapped = new Function(
  'github', 'context', 'core', 'fetch', 'console',
  'return (async () => {\n' + script + '\n})();'
);
(async () => {
  let returned = null;
  let error = null;
  try {
    returned = await wrapped(github, context, core, fetch, console);
  } catch (e) {
    error = String(e && e.message ? e.message : e);
  }
  console.log('__RESULT__' + JSON.stringify({returned: returned, error: error, calls: calls, logs: logs}));
})();
"""


def _dockerfile(arg: str, digest: str) -> str:
    return (
        f"ARG {arg}=python:3.15-{'alpine' if 'ALPINE' in arg else 'slim'}@sha256:{digest}\n"
        # The same digest appearing outside the ARG: a whole-file digest rewrite
        # would move this history line too, and the pin bump would claim to.
        f"# superseded base: @sha256:{digest}\n"
        f"FROM ${{{arg}}} AS builder\nFROM ${{{arg}}}\n"
    )


def _ref(digest: str) -> str:
    return digest if digest.startswith("sha256:") else f"sha256:{digest}"


def _manifest(digest: str, down: bool) -> dict[str, Any]:
    if down:
        return {"ok": False, "status": 503}
    return {"ok": True, "headers": {"docker-content-digest": _ref(digest)}}


def _run_drift_script(
    tmp_path: Path,
    slim_digest: str,
    alpine_digest: str,
    open_pr: list[dict],
    *,
    branch_exists: bool = False,
    registry_down: bool = False,
) -> dict:
    drift = _job(_yaml(PUBLISH), "pin-drift")
    script = drift["steps"][0]["with"]["script"]
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS)
    spec: dict[str, Any] = {
        "script": str(tmp_path / "script.js"),
        "branch_exists": branch_exists,
        "contents": {
            "Dockerfile": base64.b64encode(_dockerfile("SLIM_BASE", OLD_SLIM).encode()).decode(),
            "Dockerfile.alpine": base64.b64encode(_dockerfile("ALPINE_BASE", OLD_ALPINE).encode()).decode(),
        },
        "responses": {
            "pulls.list": {"data": open_pr},
            "git.getRef": {"data": {"object": {"sha": "base-sha"}}},
            "git.getCommit": {"data": {"tree": {"sha": "base-tree"}}},
            "git.createBlob": {"data": {"sha": "blob-sha"}},
            "git.createTree": {"data": {"sha": "new-tree"}},
            "git.createCommit": {"data": {"sha": "new-commit"}},
            "git.createRef": {"data": {}},
            "git.updateRef": {"data": {}},
            "pulls.create": {"data": {"number": 123}},
            "pulls.update": {"data": {}},
            "issues.addLabels": {"data": []},
            "actions.createWorkflowDispatch": {"data": {}},
        },
        "fetches": {
            AUTH_URL: {"ok": True, "json": {"token": "anonymous"}},
            SLIM_URL: _manifest(slim_digest, registry_down),
            ALPINE_URL: _manifest(alpine_digest, registry_down),
        },
    }
    (tmp_path / "script.js").write_text(script)
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    proc = subprocess.run(
        ["node", str(harness), str(tmp_path / "spec.json")],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert "__RESULT__" in proc.stdout, f"script did not finish:\n{proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout.split("__RESULT__", 1)[1].splitlines()[0])


@requires_node
def test_drift_opens_one_no_release_pr_and_dispatches_its_checks(tmp_path: Path) -> None:
    """New base bytes ride a no-release PR; the next release merge ships them."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [])
    assert result["error"] is None, result
    assert result["returned"] == {"opened": True, "pr": 123, "branch": BRANCH}

    calls = result["calls"]
    pulls_create = next(c for c in calls if c["group"] == "pulls" and c["method"] == "create")["params"]
    assert pulls_create["base"] == "main" and pulls_create["head"] == BRANCH
    assert "no-release" in pulls_create["body"]
    update = next(c for c in calls if c["group"] == "issues" and c["method"] == "addLabels")["params"]
    assert update["issue_number"] == 123
    assert update["labels"] == ["dependencies", "no-release"]
    assert not [c for c in calls if c["group"] == "pulls" and c["method"] == "update"], (
        "PATCH /pulls/{n} has no labels field; the label must go through the Issues API"
    )

    label_at = next(i for i, c in enumerate(calls) if c["group"] == "issues" and c["method"] == "addLabels")
    dispatch_at = min(
        i for i, c in enumerate(calls) if c["group"] == "actions" and c["method"] == "createWorkflowDispatch"
    )
    assert label_at < dispatch_at, "the dispatched label check must be able to see the label"

    blobs = [c["params"]["content"] for c in calls if c["group"] == "git" and c["method"] == "createBlob"]
    assert len(blobs) == 2, f"both Dockerfiles must be bumped in one PR: {blobs}"
    assert f"ARG SLIM_BASE=python:3.15-slim@sha256:{NEW_SLIM}" in blobs[0], blobs[0]
    assert f"ARG ALPINE_BASE=python:3.15-alpine@sha256:{NEW_ALPINE}" in blobs[1], blobs[1]
    assert blobs[0].count(f"@sha256:{OLD_SLIM}") == 1, f"only the ARG default is rewritten: {blobs[0]}"
    assert blobs[1].count(f"@sha256:{OLD_ALPINE}") == 1, f"only the ARG default is rewritten: {blobs[1]}"
    assert all("${SLIM_BASE}" in blob or "${ALPINE_BASE}" in blob for blob in blobs)

    # The content is read from the same commit the pin commit is built on.
    contents = [c["params"] for c in calls if c["group"] == "repos" and c["method"] == "getContent"]
    assert contents and all(p["ref"] == "base-sha" for p in contents), contents

    dispatched = [
        (c["params"]["workflow_id"], c["params"]["ref"], c["params"].get("inputs"))
        for c in calls
        if c["group"] == "actions" and c["method"] == "createWorkflowDispatch"
    ]
    assert dispatched == [
        ("unit-tests.yml", BRANCH, None),
        ("e2e-container.yml", BRANCH, {"allow_live_writes": "true"}),
        ("version-guard.yml", BRANCH, {"ref": BRANCH}),
    ], f"the token-opened PR needs all three required workflows dispatched: {dispatched}"


@requires_node
def test_matching_digests_open_nothing(tmp_path: Path) -> None:
    result = _run_drift_script(tmp_path, f"sha256:{OLD_SLIM}", f"sha256:{OLD_ALPINE}", [])
    assert result["error"] is None, result
    assert result["returned"] == {"opened": False}
    assert not [c for c in result["calls"] if c["group"] == "git" and c["method"] == "createRef"]


@requires_node
def test_an_open_pin_pr_is_moved_to_the_current_pin(tmp_path: Path) -> None:
    """One pin PR at a time, and it never cites a superseded digest."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [{"number": 99}], branch_exists=True)
    assert result["error"] is None, result
    assert result["returned"] == {"opened": False, "existing": 99, "refreshed": True}, result
    calls = result["calls"]
    assert not [c for c in calls if c["group"] == "git" and c["method"] == "createRef"]
    move = next(c for c in calls if c["group"] == "git" and c["method"] == "updateRef")["params"]
    assert move["ref"] == f"heads/{BRANCH}" and move["force"] is True
    update = next(c for c in calls if c["group"] == "pulls" and c["method"] == "update")["params"]
    assert update["pull_number"] == 99 and f"`sha256:{NEW_SLIM}`" in update["body"], update
    assert "labels" not in update, "pulls.update takes no labels; the PR keeps the ones it has"
    dispatched = [
        c["params"]["workflow_id"] for c in calls if c["group"] == "actions" and c["method"] == "createWorkflowDispatch"
    ]
    assert dispatched == ["unit-tests.yml", "e2e-container.yml", "version-guard.yml"], (
        "an open pin PR whose dispatch failed once must be re-checked every night"
    )


@requires_node
def test_a_stale_pin_branch_is_reused_not_left_behind(tmp_path: Path) -> None:
    """A branch outliving its PR must not silence every later drift report."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [], branch_exists=True)
    assert result["error"] is None, result
    assert result["returned"] == {"opened": True, "pr": 123, "branch": BRANCH}, result
    calls = result["calls"]
    assert not [c for c in calls if c["group"] == "git" and c["method"] == "createRef"], (
        "createRef on an existing branch fails with 'Reference already exists'"
    )
    update = next(c for c in calls if c["group"] == "git" and c["method"] == "updateRef")["params"]
    assert update["ref"] == f"heads/{BRANCH}" and update["force"] is True


@requires_node
def test_a_registry_failure_leaves_the_pin_and_the_nightly_green(tmp_path: Path) -> None:
    """ADR-0006: a Docker Hub blip is a no-op, not a red nightly and not drift."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [], registry_down=True)
    assert result["error"] is None, result
    assert result["returned"] == {"opened": False, "registryUnavailable": True}
    assert not [
        c for c in result["calls"] if c["group"] in {"pulls", "issues", "actions"} or c["params"].get("content")
    ], "a registry blip writes nothing: only the main ref and commit were read"
    assert any("pins stay as they are" in line for line in result["logs"]), result["logs"]
