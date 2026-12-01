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
    job = _job(publish, "docker-publish")
    build = _step(job, "Build and push Docker image (${{ matrix.variant }})")
    args = build["with"]["build-args"]

    assert "github.event_name == 'schedule'" in args, f"no schedule-only base override in build-args: {args}"
    assert "env.BASE_ARG" in args and "steps.base.outputs.build_ref" in args, args
    assert build["env"]["BASE_ARG"] == "${{ matrix.base_arg }}"
    assert build["with"]["file"] == "${{ matrix.dockerfile }}"
    assert "python:3.15" not in args, f"the floating tag has one home, the Dockerfile ARG: {args}"
    assert "sha256" not in args, f"the build-arg line must not repeat a digest: {args}"

    # One matrix row per variant carries the Dockerfile and the ARG name. A job
    # that spells them out per step can build one variant's Dockerfile while
    # floating the other's ARG, and the rolling channel keeps pinned bytes.
    rows = job["strategy"]["matrix"]["include"]
    assert [(r["variant"], r["dockerfile"], r["base_arg"]) for r in rows] == [
        ("slim", "Dockerfile", "SLIM_BASE"),
        ("alpine", "Dockerfile.alpine", "ALPINE_BASE"),
    ], rows
    for ternary in ("&& 'ALPINE_BASE'", "&& 'SLIM_BASE'", "'Dockerfile.alpine' || 'Dockerfile'"):
        assert ternary not in str(job), f"the matrix row is the only spelling of {ternary}"

    # The reference is read out of the variant's Dockerfile — the same line the
    # pin-drift job compares — and resolved to a digest, so a tag-line bump
    # moves the build and the notifier together and the published rolling tag is
    # built from the bytes the comparison is about.
    resolve = _step(job, "Resolve the floating base for this variant (${{ matrix.variant }})")
    assert resolve["if"] == "github.event_name == 'schedule'"
    assert resolve["env"] == {"BASE_ARG": "${{ matrix.base_arg }}", "DOCKERFILE": "${{ matrix.dockerfile }}"}
    run = resolve["run"]
    assert "^ARG ${BASE_ARG}=" in run, "the floating reference comes from the Dockerfile ARG"
    assert "docker buildx imagetools inspect" in run, "the build must pin the digest it resolved"
    assert '2>"$inspect_error"' in run, "a failed resolution reports the reason, not just that it failed"
    assert "build_ref=" in run and "could not resolve" in run, "a registry that will not answer falls back to the tag"
    assert "FLOATING_BASE" not in str(publish), "the tag must not be repeated as a workflow literal"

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
    # A dispatch names a branch the nightly force-moves; the status lands on the
    # commit the run was created for, so that commit is what gets checked out.
    assert checkout["with"]["ref"] == "${{ github.event_name == 'workflow_dispatch' && github.sha || inputs.ref }}"
    labels = _step(_job(guard, "check-labels"), "Validate Labels")
    assert "DISPATCHED_LABELS" in labels["env"]
    resolve = _step(_job(guard, "check-labels"), "Resolve labels for a dispatched PR")
    assert "repos/$GITHUB_REPOSITORY/pulls" in resolve["run"], (
        "this job has no checkout, so gh cannot infer the repository"
    )
    assert "$REPO_OWNER:$DISPATCH_REF" in resolve["run"], "a bare head also matches a fork's branch of the same name"
    assert '$PR_HEAD" != "$RUN_SHA' in resolve["run"], "the labels must belong to the commit this run reports on"
    assert "more than one open pull request shares branch" in resolve["run"], (
        "two PRs on one head must not be guessed between"
    )
    assert guard["permissions"] == {"contents": "read"}, "only the two deciding jobs talk to the pull-request API"
    assert _job(guard, "check-labels")["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert _job(guard, "check-sync")["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "no open pull request found" in resolve["run"], "a ref with no open PR must say so, not die in jq"
    # A step output cannot cross a job boundary; check-sync reads the label
    # verdict through the job's own outputs.
    assert guard["jobs"]["check-labels"]["outputs"]["no_release"] == "${{ steps.dispatched.outputs.no_release }}"
    assert guard["jobs"]["check-labels"]["outputs"]["pr_number"] == "${{ steps.source.outputs.pr_number }}"
    bypass = _step(_job(guard, "check-sync"), "Check the no-release label at decision time")
    assert bypass["env"]["PR_NUMBER"] == "${{ needs.check-labels.outputs.pr_number }}"
    assert bypass["env"]["DISPATCHED_NO_RELEASE"] == "${{ needs.check-labels.outputs.no_release }}"
    assert "repos/$GITHUB_REPOSITORY/pulls/$PR_NUMBER" in bypass["run"], (
        "the bypass decision reads the labels carried at check time, not a snapshot"
    )
    assert "steps.dispatched.outputs" not in str(guard["jobs"]["check-sync"]), "step outputs are job-scoped"
    for event in ("run", "script"):
        for step in [*guard["jobs"]["check-labels"]["steps"], *guard["jobs"]["check-sync"]["steps"]]:
            assert "${{" not in str(step.get(event, "")), "expressions must reach bash through env"


def _run_guard_label_step(
    tmp_path: Path, gh_output: str, *, input_ref: str = BRANCH, run_ref: str = BRANCH, run_sha: str = "run-sha"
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
            "RUN_SHA": run_sha,
            "DISPATCH_REF": input_ref,
            "REPO_OWNER": "dmeiser",
            "GH_ARGS": str(tmp_path / "gh_args"),
            "GITHUB_REPOSITORY": "dmeiser/nextdns-mcp",
            "GITHUB_OUTPUT": str(tmp_path / "github_output"),
        },
    )


def _run_bash_step(
    tmp_path: Path,
    job_id: str,
    step_name: str,
    env: dict[str, str],
    gh_stdout: str = "",
    gh_fails: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute one version-guard bash step against a stub `gh`."""
    step = _step(_job(_yaml(GUARD), job_id), step_name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_gh = bin_dir / "gh"
    payload = tmp_path / "gh_payload.txt"
    payload.write_text(gh_stdout)
    body = f'cat "{payload}"' if not gh_fails else 'echo "gh: secondary rate limit" >&2; exit 1'
    fake_gh.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$@" >> "$GH_ARGS"\n{body}\n')
    fake_gh.chmod(0o755)
    script = tmp_path / f"{job_id}-{step_name}.sh"
    script.write_text(step["run"])
    return subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GH_ARGS": str(tmp_path / "gh_args"),
            "GITHUB_REPOSITORY": "dmeiser/nextdns-mcp",
            "GITHUB_OUTPUT": str(tmp_path / "github_output"),
            **env,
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

    unlabeled = _run_guard_label_step(tmp_path, '[{"number": 9, "head_sha": "run-sha", "base": "main", "labels": []}]')
    assert unlabeled.returncode != 0
    assert "PR #9 (branch" in unlabeled.stderr and "carries no labels" in unlabeled.stderr, unlabeled.stderr

    ambiguous = _run_guard_label_step(
        tmp_path,
        '[{"number": 9, "head_sha": "run-sha", "base": "main", "labels": ["no-release"]}, '
        '{"number": 10, "head_sha": "run-sha", "base": "fm/x", "labels": ["bump-minor"]}]',
    )
    assert ambiguous.returncode != 0
    assert "more than one open pull request shares branch" in ambiguous.stderr, ambiguous.stderr

    moved = _run_guard_label_step(
        tmp_path, '[{"number": 9, "head_sha": "other-sha", "base": "main", "labels": ["no-release"]}]'
    )
    assert moved.returncode != 0
    assert "is at other-sha but this run reports on run-sha" in moved.stderr, moved.stderr

    ok = _run_guard_label_step(
        tmp_path, '[{"number": 9, "head_sha": "run-sha", "base": "main", "labels": ["no-release", "dependencies"]}]'
    )
    assert ok.returncode == 0, ok.stderr
    args = (tmp_path / "gh_args").read_text()
    assert "head=dmeiser:deps/docker-base-pin" in args, args
    assert "--state" not in args, "gh pr list --head filters on the ref name, so it cannot carry the owner"
    written = (tmp_path / "github_output").read_text()
    assert 'labels=["no-release","dependencies"]' in written, written
    assert "no_release=true" in written and "pr_number=9" in written, written


@requires_node
def test_every_trigger_names_the_pull_request_it_answers_for(tmp_path: Path) -> None:
    """A merge_group payload carries no pull_request object at all."""
    queue = _run_bash_step(
        tmp_path,
        "check-labels",
        "Record the pull request this run answers for",
        {
            "EVENT_NAME": "merge_group",
            "EVENT_PR_NUMBER": "",
            "QUEUE_REF": "gh-readonly-queue/main/pr-904-abc1234",
            "DISPATCHED_PR_NUMBER": "",
        },
    )
    assert queue.returncode == 0, queue.stderr
    assert "pr_number=904" in (tmp_path / "github_output").read_text(), queue.stdout

    (tmp_path / "github_output").unlink()
    unparsed = _run_bash_step(
        tmp_path,
        "check-labels",
        "Record the pull request this run answers for",
        {
            "EVENT_NAME": "merge_group",
            "EVENT_PR_NUMBER": "",
            "QUEUE_REF": "refs/heads/other",
            "DISPATCHED_PR_NUMBER": "",
        },
    )
    assert unparsed.returncode != 0, unparsed.stdout
    assert "names no pull request" in unparsed.stderr, unparsed.stderr
    assert "no labels to fall back to" in unparsed.stderr, unparsed.stderr


def test_a_failed_label_reread_does_not_block_every_pr(tmp_path: Path) -> None:
    """This is a required check on every PR; the API being unhappy is not a version failure."""
    step = _step(_job(_yaml(GUARD), "check-sync"), "Check the no-release label at decision time")
    assert step["env"]["DISPATCHED_NO_RELEASE"] == "${{ needs.check-labels.outputs.no_release }}"
    fallback = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {"PR_NUMBER": "9", "DISPATCHED_NO_RELEASE": "true"},
        gh_fails=True,
    )
    assert fallback.returncode == 0, fallback.stderr
    assert "could not re-read the labels" in fallback.stdout, fallback.stdout
    assert "has_label=true" in (tmp_path / "github_output").read_text(), fallback.stdout


def test_the_version_guard_jobs_cannot_hold_a_required_check_for_hours(tmp_path: Path) -> None:
    """Both jobs now make blocking API calls; neither may sit on the 6h default."""
    guard = _yaml(GUARD)
    for job_id in ("check-labels", "check-sync"):
        assert guard["jobs"][job_id]["timeout-minutes"] > 0, f"{job_id} can hang a required check"
    assert "check-sync re-reads them at decision time" in GUARD.read_text(), (
        "the permission comment must name both jobs that query the pull-request API"
    )


def test_the_version_bypass_reads_the_labels_at_decision_time(tmp_path: Path) -> None:
    """A label swapped after the run started must not keep the bypass alive."""
    released = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {"PR_NUMBER": "9"},
        gh_stdout="no-release\n",
    )
    assert released.returncode == 0, released.stderr
    assert "has_label=true" in (tmp_path / "github_output").read_text(), released.stdout

    (tmp_path / "github_output").unlink()
    relabeled = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {"PR_NUMBER": "9"},
        gh_stdout="bump-minor\n",
    )
    assert relabeled.returncode == 0, relabeled.stderr
    written = (tmp_path / "github_output").read_text()
    assert "has_label=false" in written, written
    assert "repos/dmeiser/nextdns-mcp/pulls/9" in (tmp_path / "gh_args").read_text(), "labels are re-read, not cached"

    (tmp_path / "github_output").unlink()
    fallback = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {"PR_NUMBER": "", "HAS_NO_RELEASE_LABEL": "true", "DISPATCHED_NO_RELEASE": ""},
    )
    assert fallback.returncode == 0, fallback.stderr
    assert "has_label=true" in (tmp_path / "github_output").read_text(), fallback.stdout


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
        if (key === 'git.getRef' && params.ref !== 'heads/main') {
          if (!spec.branch_exists) {
            const err = new Error('Not Found');
            err.status = 404;
            throw err;
          }
          return {data: {object: {sha: 'branch-sha'}}};
        }
        if (key === 'git.getCommit' && params.commit_sha !== 'base-sha') {
          return {data: {tree: {sha: spec.head_tree || 'base-tree'}}};
        }
        if (key === 'actions.listWorkflowRuns') {
          return {data: {workflow_runs: spec.e2e_runs || []}};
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
  if (r.network_failure) throw new Error('fetch failed');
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


def _manifest(digest: str, down: bool | int, digest_header: bool = True) -> dict[str, Any]:
    if down is False:
        headers = {"docker-content-digest": _ref(digest)} if digest_header else {}
        return {"ok": True, "headers": headers}
    if down is True:
        return {"ok": False, "status": 503}
    return {"ok": False, "status": down}


def _run_drift_script(
    tmp_path: Path,
    slim_digest: str,
    alpine_digest: str,
    open_pr: list[dict],
    *,
    branch_exists: bool = False,
    registry_down: bool | int = False,
    alpine_down: bool | int | None = None,
    head_tree: str | None = None,
    contents: dict[str, str] | None = None,
    alpine_network_failure: bool = False,
    slim_digest_header: bool = True,
    e2e_runs: list[dict[str, Any]] | None = None,
) -> dict:
    drift = _job(_yaml(PUBLISH), "pin-drift")
    script = drift["steps"][0]["with"]["script"]
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS)
    raw = {
        "Dockerfile": _dockerfile("SLIM_BASE", OLD_SLIM),
        "Dockerfile.alpine": _dockerfile("ALPINE_BASE", OLD_ALPINE),
    }
    if contents:
        raw.update(contents)
    spec: dict[str, Any] = {
        "script": str(tmp_path / "script.js"),
        "branch_exists": branch_exists,
        "contents": {path: base64.b64encode(text.encode()).decode() for path, text in raw.items()},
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
            "actions.listWorkflowRuns": {"data": {"workflow_runs": e2e_runs or []}},
        },
        "fetches": {
            AUTH_URL: {"ok": True, "json": {"token": "anonymous"}},
            SLIM_URL: _manifest(slim_digest, registry_down, slim_digest_header),
            ALPINE_URL: _manifest(alpine_digest, registry_down if alpine_down is None else alpine_down),
        },
    }
    if alpine_network_failure:
        spec["fetches"][ALPINE_URL] = {"network_failure": True}
    if head_tree is not None:
        spec["head_tree"] = head_tree
    if e2e_runs is not None:
        spec["e2e_runs"] = e2e_runs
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
    assert result["returned"] == {"opened": False, "existing": 99, "refreshed": True, "branchMoved": True}, result
    calls = result["calls"]
    assert not [c for c in calls if c["group"] == "git" and c["method"] == "createRef"]
    move = next(c for c in calls if c["group"] == "git" and c["method"] == "updateRef")["params"]
    assert move["ref"] == f"heads/{BRANCH}" and move["force"] is True
    update = next(c for c in calls if c["group"] == "pulls" and c["method"] == "update")["params"]
    assert update["pull_number"] == 99 and f"`sha256:{NEW_SLIM}`" in update["body"], update
    assert "labels" not in update, "pulls.update takes no labels; they go through the Issues API"
    listed = [c["params"] for c in calls if c["group"] == "pulls" and c["method"] == "list"]
    assert listed and all(p["base"] == "main" for p in listed), (
        "a PR from this branch into an fm/* stack is not the pin PR"
    )
    relabeled = [c["params"] for c in calls if c["group"] == "issues" and c["method"] == "addLabels"]
    assert relabeled == [
        {"owner": "dmeiser", "repo": "nextdns-mcp", "issue_number": 99, "labels": ["dependencies", "no-release"]}
    ], "a PR that lost a label once would otherwise stay uncheckable forever"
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


@requires_node
def test_a_structural_registry_error_fails_instead_of_quietly_disabling_the_notifier(tmp_path: Path) -> None:
    """A 4xx will not fix itself overnight, so it must not look like a bad night."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [], registry_down=404)
    assert result["error"] is not None and "resolving library/python:3.15-slim failed: 404" in result["error"], result
    assert not [c for c in result["calls"] if c["group"] in {"pulls", "issues", "actions"}], result["calls"]


@requires_node
def test_one_variants_failure_does_not_hide_the_others_drift(tmp_path: Path) -> None:
    """The pin that did resolve still gets its PR; the other retries tomorrow."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [], alpine_down=503)
    assert result["error"] is None, result
    assert result["returned"] == {"opened": True, "pr": 123, "branch": BRANCH}, result
    blobs = [c["params"]["content"] for c in result["calls"] if c["group"] == "git" and c["method"] == "createBlob"]
    assert len(blobs) == 1 and f"ARG SLIM_BASE=python:3.15-slim@sha256:{NEW_SLIM}" in blobs[0], blobs
    assert any("unresolved: library/python:3.15-alpine" in line for line in result["logs"]), result["logs"]


@requires_node
def test_an_incomplete_comparison_opens_and_closes_nothing(tmp_path: Path) -> None:
    """ "No drift" has to mean every pin was actually compared."""
    result = _run_drift_script(
        tmp_path, f"sha256:{OLD_SLIM}", NEW_ALPINE, [{"number": 99}], branch_exists=True, alpine_down=True
    )
    assert result["error"] is None, result
    assert result["returned"] == {"opened": False, "comparisonIncomplete": True}, result
    assert not [c for c in result["calls"] if c["group"] in {"pulls", "issues"}], result["calls"]
    assert any("did not resolve; nothing opened or closed" in line for line in result["logs"]), result["logs"]


@requires_node
def test_a_network_failure_is_weather_and_a_headless_manifest_is_not(tmp_path: Path) -> None:
    """The distinction is made at the call site, not inferred from a missing status."""
    weather = _run_drift_script(tmp_path, f"sha256:{OLD_SLIM}", NEW_ALPINE, [], alpine_network_failure=True)
    assert weather["error"] is None, weather
    assert weather["returned"] == {"opened": False, "comparisonIncomplete": True}, weather
    assert any("fetch failed" in line for line in weather["logs"]), weather["logs"]

    headless = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [], slim_digest_header=False)
    assert headless["error"] is not None, headless
    assert "resolved without a sha256 content digest" in headless["error"], headless
    assert not [c for c in headless["calls"] if c["group"] in {"pulls", "issues", "actions"}], headless["calls"]


@requires_node
def test_an_unaddressable_pin_names_the_defect(tmp_path: Path) -> None:
    """A digest-only or foreign-registry default must not become a 404 from the registry."""
    no_tag = _run_drift_script(
        tmp_path, NEW_SLIM, NEW_ALPINE, [], contents={"Dockerfile": "ARG SLIM_BASE=python@sha256:" + OLD_SLIM + "\n"}
    )
    assert no_tag["error"] is not None and "is not a name:tag reference: python" in no_tag["error"], no_tag

    foreign = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        NEW_ALPINE,
        [],
        contents={"Dockerfile": "ARG SLIM_BASE=localhost:5000/python:3.15@sha256:" + OLD_SLIM + "\n"},
    )
    assert foreign["error"] is not None and "names another registry (localhost:5000/python)" in foreign["error"], (
        foreign
    )


@requires_node
def test_the_live_suite_is_not_re_run_on_a_commit_that_already_passed(tmp_path: Path) -> None:
    """allow_live_writes spends real NextDNS profiles; a green commit stays green."""
    result = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        NEW_ALPINE,
        [{"number": 99}],
        branch_exists=True,
        e2e_runs=[{"head_sha": "new-commit", "status": "completed", "conclusion": "success"}],
    )
    assert result["error"] is None, result
    dispatched = [
        c["params"]["workflow_id"]
        for c in result["calls"]
        if c["group"] == "actions" and c["method"] == "createWorkflowDispatch"
    ]
    assert dispatched == ["unit-tests.yml", "version-guard.yml"], dispatched
    assert any("the live suite is not re-dispatched" in line for line in result["logs"]), result["logs"]
    listed = [c["params"] for c in result["calls"] if c["method"] == "listWorkflowRuns"]
    assert listed and listed[0]["workflow_id"] == "e2e-container.yml", listed


@requires_node
def test_a_pin_pr_that_already_carries_the_tree_is_left_alone(tmp_path: Path) -> None:
    """A nightly that changes nothing must not rewrite the open PR's head."""
    result = _run_drift_script(
        tmp_path, NEW_SLIM, NEW_ALPINE, [{"number": 99}], branch_exists=True, head_tree="new-tree"
    )
    assert result["error"] is None, result
    assert result["returned"] == {"opened": False, "existing": 99, "refreshed": True, "branchMoved": False}, result
    calls = result["calls"]
    assert not [
        c for c in calls if c["group"] == "git" and c["method"] in {"createCommit", "createRef", "updateRef"}
    ], "rewriting an unchanged head churns the timeline and re-runs the live E2E suite"
    assert any("already carries this tree" in line for line in result["logs"]), result["logs"]
    assert [c for c in calls if c["group"] == "pulls" and c["method"] == "update"], (
        "the body still cites the current pin"
    )
    assert [c for c in calls if c["group"] == "issues" and c["method"] == "addLabels"], "labels are re-applied"
    dispatched = [
        c["params"]["workflow_id"] for c in calls if c["group"] == "actions" and c["method"] == "createWorkflowDispatch"
    ]
    assert dispatched == ["unit-tests.yml", "e2e-container.yml", "version-guard.yml"], (
        "the checks are still re-dispatched when the live suite has not passed on this commit"
    )


@requires_node
def test_the_float_rolling_back_closes_a_stale_pin_pr(tmp_path: Path) -> None:
    """A pin PR must not outlive the drift it reported and then be mergeable."""
    result = _run_drift_script(
        tmp_path, f"sha256:{OLD_SLIM}", f"sha256:{OLD_ALPINE}", [{"number": 99}], branch_exists=True
    )
    assert result["error"] is None, result
    assert result["returned"] == {"opened": False, "closedStalePr": 99}, result
    update = next(c for c in result["calls"] if c["group"] == "pulls" and c["method"] == "update")["params"]
    assert update["pull_number"] == 99 and update["state"] == "closed", update
    listed = [c["params"] for c in result["calls"] if c["method"] == "list"]
    assert listed and all(p["base"] == "main" for p in listed), (
        "two open PRs can share one head branch; only the one into main is ours to close"
    )
    assert not [
        c for c in result["calls"] if c["group"] == "git" and c["method"] in {"createCommit", "createRef", "updateRef"}
    ]
