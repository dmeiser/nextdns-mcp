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
import re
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

OWNER = "dmeiser"
REPO = "nextdns-mcp"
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

    assert "env.FLOATING_CHANNEL == 'true'" in args, f"no floating-channel gate on the base override: {args}"
    assert "env.BASE_ARG" in args and "steps.base.outputs.reference" in args, args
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
    resolve = _step(job, "Record the floating base for this variant (${{ matrix.variant }})")
    assert resolve["if"] == "env.FLOATING_CHANNEL == 'true'"
    assert resolve["env"] == {"BASE_ARG": "${{ matrix.base_arg }}", "DOCKERFILE": "${{ matrix.dockerfile }}"}
    run = resolve["run"]
    assert "^ARG ${BASE_ARG}=" in run, "the floating reference comes from the Dockerfile ARG"
    assert "[Dd]ocker-[Cc]ontent-[Dd]igest" in run and "registry-1.docker.io/v2/${scope}/manifests/${tag}" in run, (
        "the pinned digest has to be the registry's own read of the tag, the same one pin-drift makes"
    )
    assert "buildx imagetools" not in run, (
        "buildx leaves .Manifest nil for a multi-arch index, so its template resolves nothing for these bases"
    )
    assert '2>"$registry_error"' in run, "a failed resolution reports the reason, not just that it failed"
    assert 'echo "digest="' in run and "could not resolve" in run, (
        "a run that cannot read the tag records nothing, and says why"
    )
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
    assert "nightly-bases" in drift["needs"], "the drift report has to be tied to what the build legs recorded"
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
    assert "BUILT_BASES" in drift["steps"][0]["env"], "the build legs' record reaches the comparison"
    for floating in ("python:3.15-slim", "python:3.15-alpine"):
        assert floating not in script, f"the floating reference belongs in the Dockerfile ARG, not {floating}"


def test_docker_dependabot_ecosystem_is_removed_but_uv_stays() -> None:
    ecosystems = [entry["package-ecosystem"] for entry in _yaml(DEPENDABOT)["updates"]]
    # main added npm and github-actions ecosystems in WORK-334; this branch's
    # claim is narrower than the file's contents — the docker ecosystem is the
    # one the nightly pin job replaces.
    assert "docker" not in ecosystems, f"weekly docker updates must be gone: {ecosystems}"
    assert "uv" in ecosystems, f"the uv ecosystem is not this branch's to remove: {ecosystems}"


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
    assert checkout["with"]["ref"] == "${{ github.event_name == 'workflow_dispatch' && github.sha || '' }}", (
        "a non-dispatch trigger gets an explicit empty ref, not an inputs context that happens to be empty"
    )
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
    assert "no open pull request for branch" in resolve["run"], "a ref with no open PR must say so, not die in jq"
    assert "targeting 'main'" in resolve["run"], "the base filter is part of why a PR can be missing here"
    # A step output cannot cross a job boundary; check-sync reads the label
    # verdict through the job's own outputs.
    assert guard["jobs"]["check-labels"]["outputs"]["no_release"] == "${{ steps.dispatched.outputs.no_release }}"
    assert guard["jobs"]["check-labels"]["outputs"]["pr_number"] == "${{ steps.source.outputs.pr_number }}"
    assert guard["jobs"]["check-labels"]["outputs"]["labels"] == "${{ steps.validate.outputs.labels }}", (
        "the set this job accepted is the set the sync job judges"
    )
    bypass = _step(_job(guard, "check-sync"), "Check the no-release label at decision time")
    assert bypass["env"]["RESOLVED_LABELS"] == "${{ needs.check-labels.outputs.labels }}"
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
    gh_stderr: str = "gh: secondary rate limit",
    workflow: Path = GUARD,
) -> subprocess.CompletedProcess[str]:
    """Execute one workflow bash step (version-guard by default) against a stub `gh`."""
    step = _step(_job(_yaml(workflow), job_id), step_name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_gh = bin_dir / "gh"
    payload = tmp_path / "gh_payload.txt"
    payload.write_text(gh_stdout)
    body = f'cat "{payload}"' if not gh_fails else f'echo "{gh_stderr}" >&2; exit 1'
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
    assert "no open pull request for branch" in missing.stderr and "targeting 'main'" in missing.stderr, (
        "the base filter is part of why a PR can be missing here"
    )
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
    assert "base=main" in args, "a stacked PR out of the same branch would make every nightly abort here"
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
    assert "check-sync re-reads only for the" in GUARD.read_text(), (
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
          const from = params.ref === 'branch-sha' ? spec.branch_contents || {} : spec.contents;
          const source = path in from ? from : spec.contents;
          if (!(path in source)) throw new Error('unmocked contents path: ' + path);
          return {data: {content: source[path]}};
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
          const green = (spec.green_runs || {})[params.workflow_id] || [];
          return {data: {workflow_runs: green}};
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


INDEX_MEDIA = "application/vnd.oci.image.index.v1+json"
SINGLE_MEDIA = "application/vnd.docker.distribution.manifest.v2+json"


def _manifest(
    digest: str,
    down: bool | int,
    digest_header: bool = True,
    media: str = INDEX_MEDIA,
) -> dict[str, Any]:
    if down is False:
        headers: dict[str, str] = {"content-type": media}
        if digest_header:
            headers["docker-content-digest"] = _ref(digest)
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
    green_runs: dict[str, list[dict[str, Any]]] | None = None,
    built_bases: dict[str, str] | list[str] | None = None,
    extra_fetches: dict[str, Any] | None = None,
    branch_contents: dict[str, str] | None = None,
    slim_media: str = INDEX_MEDIA,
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
            "git.deleteRef": {"data": {}},
            "pulls.create": {"data": {"number": 123}},
            "pulls.update": {"data": {}},
            "issues.addLabels": {"data": []},
            "actions.createWorkflowDispatch": {"data": {}},
        },
        "fetches": {
            AUTH_URL: {"ok": True, "json": {"token": "anonymous"}},
            SLIM_URL: _manifest(slim_digest, registry_down, slim_digest_header, slim_media),
            ALPINE_URL: _manifest(alpine_digest, registry_down if alpine_down is None else alpine_down),
        },
    }
    if alpine_network_failure:
        spec["fetches"][ALPINE_URL] = {"network_failure": True}
    if extra_fetches:
        spec["fetches"].update(extra_fetches)
    if e2e_runs is not None:
        green_runs = {"e2e-container.yml": e2e_runs, **(green_runs or {})}
    if green_runs is not None:
        spec["green_runs"] = green_runs
    if head_tree is not None:
        spec["head_tree"] = head_tree
    if branch_contents:
        spec["branch_contents"] = {
            path: base64.b64encode(text.encode()).decode() for path, text in branch_contents.items()
        }
    # What the nightly's build legs published, keyed the way the script reads it.
    # Derived from the digests the registry serves unless the test overrides it:
    # drift is only reportable when the build's record agrees with this read.
    built = (
        built_bases
        if built_bases is not None
        else {"python:3.15-slim": _ref(slim_digest), "python:3.15-alpine": _ref(alpine_digest)}
    )
    (tmp_path / "script.js").write_text(script)
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    proc = subprocess.run(
        ["node", str(harness), str(tmp_path / "spec.json")],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={**os.environ, "BUILT_BASES": json.dumps(built)},
    )
    assert "__RESULT__" in proc.stdout, f"script did not finish:\n{proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout.split("__RESULT__", 1)[1].splitlines()[0])


# Captured from Docker Hub on 2026-12-01 for the tags both Dockerfiles pin. This
# is the digest of the multi-arch OCI index — the same value the pin-drift job
# compares — so a build that pins it and a notifier that reports it name one set
# of bytes.
LIVE_SLIM_INDEX = "sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e"
INDEX_HEADERS = (
    "HTTP/2 200\r\n"
    "content-type: application/vnd.oci.image.index.v1+json\r\n"
    f"docker-content-digest: {LIVE_SLIM_INDEX}\r\n"
)
SINGLE_MANIFEST_HEADERS = (
    "HTTP/2 200\r\n"
    "content-type: application/vnd.docker.distribution.manifest.v2+json\r\n"
    f"docker-content-digest: {LIVE_SLIM_INDEX}\r\n"
)
PINNED_SLIM = "ARG SLIM_BASE=python:3.15-slim@sha256:" + "a" * 64 + "\n"

# A repository name that holds a dot but no path separator is a Docker Hub
# image (`docker.io/library/my.image`), not a host-qualified reference. Both
# sides have to read it that way, so the notifier needs its own mock URLs.
MY_IMAGE_AUTH = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/my.image:pull"
MY_IMAGE_URL = "https://registry-1.docker.io/v2/library/my.image/manifests/3.15-slim"


def _run_resolve_step(
    tmp_path: Path,
    dockerfile_text: str,
    *,
    headers: str = INDEX_HEADERS,
    fail: str = "",
) -> subprocess.CompletedProcess[str]:
    """Execute the nightly's base-resolution step against a stub `curl`.

    The stub answers with the header block Docker Hub really returns, so the
    assertion is about the digest this step ends up building from — not about
    whether a command string appears in the workflow.
    """
    step = _step(
        _job(_yaml(PUBLISH), "docker-publish"), "Record the floating base for this variant (${{ matrix.variant }})"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_curl = bin_dir / "curl"
    fake_curl.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$@" >> "$CURL_ARGS"\n'
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        "    *auth.docker.io*)\n"
        '      if [ "$CURL_FAIL" = token ]; then echo "curl: (22) returned error: 503" >&2; exit 22; fi\n'
        '      printf %s "{\\"token\\": \\"anonymous\\"}"\n'
        "      exit 0;;\n"
        "  esac\n"
        "done\n"
        'if [ "$CURL_FAIL" = manifest ]; then echo "curl: (22) returned error: 429" >&2; exit 22; fi\n'
        'printf %s "$MANIFEST_HEADERS"\n'
    )
    fake_curl.chmod(0o755)
    (tmp_path / "Dockerfile").write_text(dockerfile_text)
    script = tmp_path / "resolve-step.sh"
    script.write_text(step["run"])
    return subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "BASE_ARG": "SLIM_BASE",
            "DOCKERFILE": "Dockerfile",
            "CURL_ARGS": str(tmp_path / "curl_args"),
            "MANIFEST_HEADERS": headers,
            "CURL_FAIL": fail,
            "GITHUB_OUTPUT": str(tmp_path / "github_output"),
        },
    )


def test_the_nightly_records_the_multi_arch_index_digest(tmp_path: Path) -> None:
    """The record the whole notification path hinges on has to name a digest."""
    out = _run_resolve_step(tmp_path, PINNED_SLIM)
    assert out.returncode == 0, out.stderr
    written = (tmp_path / "github_output").read_text()
    assert "reference=python:3.15-slim" in written, written
    assert f"digest={LIVE_SLIM_INDEX}" in written, f"the record the notifier must agree with: {written}"
    assert "build_ref" not in written, "this step records the digest; the build gets the bare tag"
    assert "::warning" not in out.stdout, out.stdout
    args = (tmp_path / "curl_args").read_text()
    assert "library/python/manifests/3.15-slim" in args, "the manifest endpoint takes the tag alone"
    assert "application/vnd.oci.image.index.v1+json" in args, (
        "the request has to ask for an index: only an index digest can serve both build legs"
    )


def test_a_tagless_default_fails_before_the_registry_is_asked(tmp_path: Path) -> None:
    """`python@sha256:…` names no tag, and the registry answers :latest for it."""
    out = _run_resolve_step(tmp_path, "ARG SLIM_BASE=python@sha256:" + "a" * 64 + "\n")
    assert out.returncode != 0
    assert "names no tag" in out.stdout, out.stdout
    assert not (tmp_path / "curl_args").exists(), "nothing may be resolved for a reference nobody chose"


def test_a_host_qualified_default_is_refused(tmp_path: Path) -> None:
    out = _run_resolve_step(tmp_path, "ARG SLIM_BASE=localhost:5000/python:3.15@sha256:" + "a" * 64 + "\n")
    assert out.returncode != 0
    assert "names another registry (localhost:5000/python)" in out.stdout, out.stdout


def test_a_foreign_host_without_a_port_is_refused_too(tmp_path: Path) -> None:
    """`cgr.dev/chainguard/python:3.15` has no colon in the name, but it is not Docker Hub."""
    out = _run_resolve_step(tmp_path, "ARG SLIM_BASE=registry.example.com/python:3.15-slim@sha256:" + "a" * 64 + "\n")
    assert out.returncode != 0
    assert "names another registry (registry.example.com/python)" in out.stdout, out.stdout
    if (tmp_path / "github_output").exists():
        assert "build_ref" not in (tmp_path / "github_output").read_text(), (
            "the rolling channel may not be published from a registry nothing here resolves"
        )


def test_docker_hub_canonical_host_is_the_same_image(tmp_path: Path) -> None:
    """`docker.io/library/python:…` is the local registry spelled out, not another one."""
    out = _run_resolve_step(tmp_path, "ARG SLIM_BASE=docker.io/library/python:3.15-slim@sha256:" + "a" * 64 + "\n")
    assert out.returncode == 0, out.stderr
    written = (tmp_path / "github_output").read_text()
    # Hub's `library/` namespace is normalized away, so one image keys one
    # record however the Dockerfile spells it; the registry call still names
    # the official namespace.
    assert "reference=python:3.15-slim" in written, written
    args = (tmp_path / "curl_args").read_text()
    assert "/v2/library/python/manifests/3.15-slim" in args, args


def test_a_registry_that_will_not_answer_records_nothing_and_says_why(tmp_path: Path) -> None:
    out = _run_resolve_step(tmp_path, PINNED_SLIM, fail="manifest")
    assert out.returncode == 0, "a rate limit is weather: the nightly still publishes"
    written = (tmp_path / "github_output").read_text()
    assert written.rstrip().endswith("digest=") and written.count("digest=") == 1, (
        f"a run that read nothing for the tag it built from records nothing: {written}"
    )
    assert "could not resolve python:3.15-slim to a digest" in out.stdout, out.stdout
    assert "429" in out.stdout, "the warning carries the cause, so an outage reads differently from a bad tag"


def test_a_broken_auth_reply_records_nothing(tmp_path: Path) -> None:
    out = _run_resolve_step(tmp_path, PINNED_SLIM, fail="token")
    assert out.returncode == 0
    assert "Docker Hub authentication failed" in out.stdout, out.stdout
    written = (tmp_path / "github_output").read_text()
    assert written.rstrip().endswith("digest=") and "build_ref" not in written, written


def test_a_single_platform_manifest_is_not_recorded_as_a_pin(tmp_path: Path) -> None:
    """linux/amd64 and linux/arm64 both build, so a one-platform digest is unusable."""
    out = _run_resolve_step(tmp_path, PINNED_SLIM, headers=SINGLE_MANIFEST_HEADERS)
    assert out.returncode == 0
    assert "instead of a multi-arch index" in out.stdout, out.stdout
    written = (tmp_path / "github_output").read_text()
    assert written.rstrip().endswith("digest=") and "build_ref" not in written, (
        "a one-platform digest cannot be a pin, so nothing is recorded"
    )


def test_the_scheduled_build_hands_buildkit_the_bare_tag() -> None:
    """`load metadata for docker.io/library/python:3.15-slim` must carry no @sha256.

    Issue #903 names that BuildKit line as the oracle that the base floats, and
    warns the FROM line is not one: BuildKit prints the resolved digest there even
    for a floating reference. Passing tag@digest would put a digest on the oracle
    line, and a reviewer checking a scheduled run would see a pinned base.
    """
    build = _step(_job(_yaml(PUBLISH), "docker-publish"), "Build and push Docker image (${{ matrix.variant }})")
    args = build["with"]["build-args"]
    assert "steps.base.outputs.reference" in args, args
    assert "build_ref" not in args and "sha256" not in args, (
        "the value handed to BuildKit is the floating reference, never tag@digest"
    )


def test_the_base_the_build_used_reaches_the_notifier(tmp_path: Path) -> None:
    """Matrix job outputs are last-leg-wins, so the record travels as an artifact."""
    publish = _yaml(PUBLISH)
    build = _job(publish, "docker-publish")
    record = _step(build, RECORD_STEP)
    assert record["if"] == "env.FLOATING_CHANNEL == 'true' && steps.base.outputs.reference != ''", (
        "a leg that never resolved a reference has nothing to record"
    )
    assert record["env"] == {
        "METADATA": "${{ steps.build.outputs.metadata }}",
        "REFERENCE": "${{ steps.base.outputs.reference }}",
        "RESOLVED": "${{ steps.base.outputs.digest }}",
        "PLATFORMS": "linux/amd64,linux/arm64",
        "RECORD_PATH": "base-record/${{ matrix.variant }}.json",
    }, "the record is what the build proved, plus what the registry offered beforehand"
    assert _step(build, BUILD_STEP)["id"] == "build", "the metadata output is only readable from a named step"
    assert record["env"]["PLATFORMS"].replace(" ", "") == _step(build, BUILD_STEP)["with"]["platforms"].replace(
        " ", ""
    ), "checking fewer platforms than the build builds lets a leg record a digest one platform proved"
    publish_record = _step(build, "Publish the base record (${{ matrix.variant }})")
    assert publish_record["uses"].startswith("actions/upload-artifact@")
    assert publish_record["with"]["name"] == "nightly-base-${{ matrix.variant }}"
    assert build["permissions"]["actions"] == "write", "upload-artifact needs the actions scope"

    fan_in = _job(publish, "nightly-bases")
    download = _step(fan_in, "Download the base records")
    assert download["uses"].startswith("actions/download-artifact@")
    assert download["with"]["pattern"] == "nightly-base-*"
    assert fan_in["permissions"] == {"actions": "read"}
    assert "no base records" in _step(fan_in, "Fold the legs into one mapping")["run"], (
        "a missing artifact is a broken link, not a quiet night"
    )
    assert (
        _step(_job(publish, "pin-drift"), "Compare floating base digests with the pins")["env"]["BUILT_BASES"]
        == "${{ needs.nightly-bases.outputs.bases }}"
    )


RECORD_STEP = "Record the base digest BuildKit used (${{ matrix.variant }})"
BUILD_STEP = "Build and push Docker image (${{ matrix.variant }})"


def _build_metadata(reference: str, per_platform: dict[str, str], *, qualified: bool = True) -> str:
    """Spell the build-push-action `metadata` output the way buildx spells it.

    A build that targets several platforms writes one provenance blob per
    platform, keyed `buildx.build.provenance/<platform>`, and no bare key at all;
    a one-platform build writes a bare `buildx.build.provenance`. Both shapes
    carry the same material: the pulled reference as a purl, the platform it was
    resolved for, and the digest BuildKit named.
    """
    name, _, tag = reference.partition(":")
    materials = [
        {
            "uri": f"pkg:docker/{name}@{tag}?platform={platform.replace('/', '%2F')}",
            "digest": {"sha256": digest.removeprefix("sha256:")},
        }
        for platform, digest in per_platform.items()
    ]
    if not qualified:
        document = {"buildx.build.provenance": {"materials": materials}, "buildx.build.ref": "buildx/1"}
    else:
        document = {
            **{
                f"buildx.build.provenance/{platform}": {"materials": [material]}
                for platform, material in zip(per_platform, materials)
            },
            "buildx.build.ref": "buildx/1",
        }
    return json.dumps(document)


def _run_record_step(
    tmp_path: Path,
    metadata: str,
    *,
    reference: str = "python:3.15-slim",
    resolved: str = "sha256:" + "f" * 64,
    platforms: str = "linux/amd64,linux/arm64",
) -> tuple[subprocess.CompletedProcess[str], Path]:
    record_path = tmp_path / "record.json"
    process = _run_bash_step(
        tmp_path,
        "docker-publish",
        RECORD_STEP,
        {
            "METADATA": metadata,
            "REFERENCE": reference,
            "RESOLVED": resolved,
            "PLATFORMS": platforms,
            "RECORD_PATH": str(record_path),
        },
        workflow=PUBLISH,
    )
    return process, record_path


def test_the_leg_records_the_digest_buildkit_named_not_the_one_it_read_earlier(tmp_path: Path) -> None:
    """Two registry reads can agree while BuildKit built against something else.

    The resolve step reads the tag before the build and pin-drift reads it again
    afterwards; both can return one digest while the float moved underneath the
    build in between. What the build pulled is in its own provenance, so the leg
    records that, and only when every platform it built names the same digest.
    """
    used = "sha256:" + "e" * 64
    metadata = _build_metadata("python:3.15-slim", {"linux/amd64": used, "linux/arm64": used})

    agreed, record_path = _run_record_step(tmp_path, metadata, resolved=used)
    assert agreed.returncode == 0, agreed.stderr
    record = json.loads(record_path.read_text())
    assert record["digest"] == used, "the record is BuildKit's digest, not the earlier registry read"
    assert record["reference"] == "python:3.15-slim"
    assert record["platforms"] == ["linux/amd64", "linux/arm64"]
    assert record["source"] == "buildx.build.provenance.materials"

    single = _build_metadata("python:3.15-slim", {"linux/amd64": used}, qualified=False)
    one_leg, one_path = _run_record_step(tmp_path, single, resolved=used, platforms="linux/amd64")
    assert one_leg.returncode == 0, one_leg.stderr
    assert json.loads(one_path.read_text())["digest"] == used, "the one-platform provenance shape also records"


def test_a_build_and_a_registry_that_disagree_produce_no_record(tmp_path: Path) -> None:
    """The leg fails rather than recording a digest either side might not have built."""
    used = "sha256:" + "e" * 64
    metadata = _build_metadata("python:3.15-slim", {"linux/amd64": used, "linux/arm64": used})

    moved, path = _run_record_step(tmp_path, metadata, resolved="sha256:" + "9" * 64)
    assert moved.returncode != 0
    assert "the float moved underneath this run" in moved.stderr, moved.stderr
    assert "sha256:" + "9" * 64 in moved.stderr and used in moved.stderr, "both observations have to be named"
    assert not path.exists()

    split = _run_record_step(
        tmp_path,
        _build_metadata("python:3.15-slim", {"linux/amd64": used, "linux/arm64": "sha256:" + "1" * 64}),
        resolved=used,
    )
    assert split[0].returncode != 0 and "different digest per platform" in split[0].stderr, split[0].stderr
    assert not split[1].exists(), "a record that names no single digest cannot become a pin"


def test_a_leg_that_proved_nothing_says_so(tmp_path: Path) -> None:
    """A missing or unrelated material is a defect, not a night with no drift."""
    used = "sha256:" + "e" * 64
    half = _run_record_step(tmp_path, _build_metadata("python:3.15-slim", {"linux/amd64": used}), resolved=used)
    assert half[0].returncode != 0 and "no base digest for python:3.15-slim on linux/arm64" in half[0].stderr, half[
        0
    ].stderr
    assert not half[1].exists()

    blind = _run_record_step(tmp_path, json.dumps({"buildx.build.ref": "buildx/1"}), resolved=used)
    assert blind[0].returncode != 0 and "no provenance at all" in blind[0].stderr, blind[0].stderr
    assert not blind[1].exists()

    unrelated = json.dumps(
        {
            f"buildx.build.provenance/{platform}": {
                "materials": [
                    {
                        "uri": "pkg:docker/ghcr.io/astral-sh/uv@0.11.24?digest=sha256:" + "2" * 64,
                        "digest": {"sha256": "2" * 64},
                    }
                ]
            }
            for platform in ("linux/amd64", "linux/arm64")
        }
    )
    other = _run_record_step(tmp_path, unrelated, resolved=used)
    assert other[0].returncode != 0 and "no base digest for python:3.15-slim" in other[0].stderr, (
        "the toolchain image is not the base this pin is about"
    )
    assert not other[1].exists()


def test_a_leg_with_no_pre_build_read_records_buildkit_alone_and_says_so(tmp_path: Path) -> None:
    """Registry weather before the build must not silence the record afterwards."""
    used = "sha256:" + "e" * 64
    metadata = _build_metadata("python:3.15-slim", {"linux/amd64": used, "linux/arm64": used})
    blind_read, record_path = _run_record_step(tmp_path, metadata, resolved="")
    assert blind_read.returncode == 0, blind_read.stderr
    assert "::warning::" in blind_read.stdout, "the record is thinner than usual and has to say so"
    assert json.loads(record_path.read_text())["digest"] == used


def test_the_variant_lists_in_the_build_and_the_notifier_agree() -> None:
    """The matrix row and the pin-drift pair list are two spellings of one fact."""
    publish = _yaml(PUBLISH)
    rows = _job(publish, "docker-publish")["strategy"]["matrix"]["include"]
    script = _step(_job(publish, "pin-drift"), "Compare floating base digests with the pins")["with"]["script"]
    start = script.index("const variants = [")
    block = script[start : script.index("];", start)]
    pairs = [(m.group(1), m.group(2)) for m in re.finditer(r"\{ dockerfile: '([^']+)', arg: '([^']+)' \}", block)]
    assert [(row["dockerfile"], row["base_arg"]) for row in rows] == pairs, (
        "a variant in the matrix that pin-drift does not know floats in the nightly while its pin is never compared"
    )


def test_only_the_scheduled_run_floats_the_base() -> None:
    """Issue #903 authorizes the override on `schedule` only; a rebuild ships the pin."""
    job = _job(_yaml(PUBLISH), "docker-publish")
    condition = job["env"]["FLOATING_CHANNEL"]
    assert condition == "${{ github.event_name == 'schedule' }}", (
        "a wider condition floats the base on a run this decision did not authorize"
    )
    assert _step(job, "Record the floating base for this variant (${{ matrix.variant }})")["if"] == (
        "env.FLOATING_CHANNEL == 'true'"
    )
    build_args = _step(job, "Build and push Docker image (${{ matrix.variant }})")["with"]["build-args"]
    assert "env.FLOATING_CHANNEL == 'true'" in build_args
    assert "FLOATING_CHANNEL=${{ env.FLOATING_CHANNEL }}" in build_args, (
        "ADR-0007: the rolling gate reaches the build on every trigger; only the job env sets its value"
    )
    assert "github.event_name == 'schedule' && format" not in str(job), "one spelling of the condition, not two"


def test_the_pull_request_path_still_decides_from_its_own_payload(tmp_path: Path) -> None:
    """Labels are trigger types: the payload belongs to this run, and reading live would not."""
    step = _step(_job(_yaml(GUARD), "check-sync"), "Check the no-release label at decision time")
    assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    assert step["env"]["PAYLOAD_LABELS"] == "${{ toJson(github.event.pull_request.labels.*.name) }}"
    out = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {
            "EVENT_NAME": "pull_request",
            "PR_NUMBER": "904",
            "HAS_NO_RELEASE_LABEL": "true",
            "PAYLOAD_LABELS": '["no-release"]',
        },
    )
    assert out.returncode == 0, out.stderr
    assert not (tmp_path / "gh_args").exists(), "no live read on the path that already carries a payload"
    assert "has_label=true" in (tmp_path / "github_output").read_text(), out.stdout


def test_the_sync_job_decides_from_the_set_the_label_job_accepted(tmp_path: Path) -> None:
    """Rehearsal #921: an empty opening payload ran the version check on a no-release PR.

    GitHub snapshots the PR when it creates the run, and a workflow-opened PR is
    labelled in a later call, so the first pull_request run can hold an empty
    label list for a PR that carries `no-release`. The set to decide from is the
    one Verify Release Labels settled on after its bounded wait — not a second
    read at a second moment, which is how round 16's run validated a bump label
    and waived the version check in one breath.
    """
    out = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {
            "EVENT_NAME": "pull_request",
            "PR_NUMBER": "921",
            "HAS_NO_RELEASE_LABEL": "false",
            "PAYLOAD_LABELS": "[]",
            "RESOLVED_LABELS": '["dependencies", "no-release"]',
        },
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "has_label=true" in (tmp_path / "github_output").read_text(), out.stdout
    assert not (tmp_path / "gh_args").exists(), "one run, one label set: no second read here"


def test_a_bump_label_accepted_upstream_keeps_the_version_check(tmp_path: Path) -> None:
    """The label job accepting `bump-*` means the version check applies, always."""
    out = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {
            "EVENT_NAME": "pull_request",
            "PR_NUMBER": "921",
            "HAS_NO_RELEASE_LABEL": "true",
            "PAYLOAD_LABELS": "[]",
            "RESOLVED_LABELS": '["bump-minor"]',
        },
        gh_stdout='["no-release"]',
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "has_label=false" in (tmp_path / "github_output").read_text(), out.stdout
    assert not (tmp_path / "gh_args").exists(), out.stdout


def test_a_missing_label_set_falls_back_to_a_live_read(tmp_path: Path) -> None:
    """If the upstream set did not arrive, the defensive live read still decides."""
    out = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {
            "EVENT_NAME": "pull_request",
            "PR_NUMBER": "921",
            "HAS_NO_RELEASE_LABEL": "false",
            "PAYLOAD_LABELS": "[]",
            "RESOLVED_LABELS": "",
        },
        gh_stdout="dependencies\nno-release",
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "has_label=true" in (tmp_path / "github_output").read_text(), out.stdout
    assert "repos/dmeiser/nextdns-mcp/pulls/921" in (tmp_path / "gh_args").read_text()


def test_an_unreadable_label_set_does_not_eject_a_merge_queue_entry(tmp_path: Path) -> None:
    """version_sync rejects a version equal to main's, so a queued no-release PR must skip."""
    out = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {"EVENT_NAME": "merge_group", "PR_NUMBER": "9"},
        gh_fails=True,
    )
    assert out.returncode == 0, out.stderr
    assert "could not read the labels of PR #9" in out.stdout, out.stdout
    written = (tmp_path / "github_output").read_text()
    assert "has_label=true" in written, (
        "falling back to false here runs the version check the bypass exists to skip: " + written
    )


@requires_node
def test_the_label_check_rereads_labels_when_the_opening_snapshot_is_empty(tmp_path: Path) -> None:
    """A workflow-opened PR is labelled a call after it exists.

    POST /pulls has no labels field, so the pin job labels through the Issues
    API; the `pull_request` payload that fires at opening is a snapshot taken
    before that call. Rehearsal #918 at `eb19dc8` printed `Current labels: []`
    and failed with "No release label found!" on a PR that did carry
    `dependencies` and `no-release`. The step re-reads the PR's labels at
    decision time instead of deciding from that snapshot.
    """
    ok = _run_bash_step(
        tmp_path,
        "check-labels",
        "Validate Labels",
        {
            "PR_LABELS": "[]",
            "DISPATCHED_LABELS": "",
            "PR_NUMBER": "918",
            "LABEL_READ_ATTEMPTS": "3",
            "LABEL_READ_INTERVAL": "0",
        },
        gh_stdout='["dependencies", "no-release"]',
        workflow=GUARD,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    args = (tmp_path / "gh_args").read_text()
    assert "repos/dmeiser/nextdns-mcp/pulls/918" in args, args


def test_a_pr_that_stays_unlabelled_still_fails_after_the_window(tmp_path: Path) -> None:
    """Waiting out the labelling call must not become a free pass."""
    empty = _run_bash_step(
        tmp_path,
        "check-labels",
        "Validate Labels",
        {
            "PR_LABELS": "[]",
            "DISPATCHED_LABELS": "",
            "PR_NUMBER": "918",
            "LABEL_READ_ATTEMPTS": "3",
            "LABEL_READ_INTERVAL": "0",
        },
        gh_stdout="[]",
        workflow=GUARD,
    )
    assert empty.returncode != 0
    assert "No release label found!" in empty.stdout, empty.stdout
    reads = (tmp_path / "gh_args").read_text().count("repos/dmeiser/nextdns-mcp/pulls/918")
    assert reads == 3, f"the window is three reads, saw {reads}"


def test_a_failed_label_read_is_weather_not_a_red_required_check(tmp_path: Path) -> None:
    """A payload that carries labels decides on its own; no live read is attempted."""
    weather = _run_bash_step(
        tmp_path,
        "check-labels",
        "Validate Labels",
        {
            "PR_LABELS": '["no-release"]',
            "DISPATCHED_LABELS": "",
            "PR_NUMBER": "918",
            "LABEL_READ_ATTEMPTS": "2",
            "LABEL_READ_INTERVAL": "0",
        },
        gh_stderr="gh: HTTP 502 https://api.github.com/...: bad gateway",
        gh_fails=True,
        workflow=GUARD,
    )
    assert weather.returncode == 0, weather.stdout + weather.stderr
    assert 'Current labels: ["no-release"]' in weather.stdout, weather.stdout
    assert not (tmp_path / "gh_args").exists(), "the payload is the label state; nothing to re-read"


def test_a_label_edit_while_the_job_is_queued_cannot_split_the_two_verdicts(tmp_path: Path) -> None:
    """Round 16: a live read over a populated payload validated a bump and waived the bump.

    The event carried `no-release` + `bump-patch` — mutually exclusive, rejected
    before this change — and the live API answer carried only `bump-patch`. The
    label job accepted that set, and the sync job, still reading the payload,
    found `no-release` and skipped version validation. One run ruled on the same
    PR by two label sets.
    """
    conflict = _run_bash_step(
        tmp_path,
        "check-labels",
        "Validate Labels",
        {
            "PR_LABELS": '["no-release", "bump-patch"]',
            "DISPATCHED_LABELS": "",
            "PR_NUMBER": "918",
            "LABEL_READ_ATTEMPTS": "1",
            "LABEL_READ_INTERVAL": "0",
        },
        gh_stdout='["bump-patch"]',
        workflow=GUARD,
    )
    assert conflict.returncode != 0, conflict.stdout
    assert "mutually exclusive" in conflict.stdout, conflict.stdout
    assert not (tmp_path / "gh_args").exists(), "a payload that carries labels is the state this run was created for"


def test_the_label_set_the_job_accepted_reaches_the_sync_job(tmp_path: Path) -> None:
    """The set survives the step boundary so the sync job judges the same labels.

    On one line: `toJson` hands the payload over pretty-printed, and a workflow
    output value cannot span lines. PR #904 at afa3262 failed `Verify Release
    Labels` with "Unable to process file command 'output'" the moment the set was
    published verbatim.
    """
    pretty = _run_bash_step(
        tmp_path,
        "check-labels",
        "Validate Labels",
        {
            "PR_LABELS": '[\n  "no-release"\n]',
            "DISPATCHED_LABELS": "",
            "PR_NUMBER": "904",
            "LABEL_READ_ATTEMPTS": "1",
            "LABEL_READ_INTERVAL": "0",
        },
        workflow=GUARD,
    )
    assert pretty.returncode == 0, pretty.stdout + pretty.stderr
    assert 'labels=["no-release"]' in (tmp_path / "github_output").read_text(), pretty.stdout

    ok = _run_bash_step(
        tmp_path,
        "check-labels",
        "Validate Labels",
        {
            "PR_LABELS": "[]",
            "DISPATCHED_LABELS": "",
            "PR_NUMBER": "922",
            "LABEL_READ_ATTEMPTS": "1",
            "LABEL_READ_INTERVAL": "0",
        },
        gh_stdout='["dependencies", "no-release"]',
        workflow=GUARD,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    out = (tmp_path / "github_output").read_text()
    # jq compacts it, which is also what makes the value legal in the output file.
    assert 'labels=["dependencies","no-release"]' in out, out


def test_the_pin_pr_names_the_approvals_a_human_still_owes_it(tmp_path: Path) -> None:
    """A token-opened PR cannot run its own workflows; the hold has to be stated.

    Rehearsal #918, opened by `github-actions[bot]` through this same data-API
    path, came up with all five ruleset-required contexts green from the job's
    dispatches and the merge box still BLOCKED: the PR's `pull_request` suites —
    CodeQL included — were created at `action_required` and wait for a maintainer
    to approve them. A PR that looks green and sits unmerged with no explanation
    is how a nightly notification stops being acted on.
    """
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [])
    assert result["error"] is None, result
    body = next(c for c in result["calls"] if c["group"] == "pulls" and c["method"] == "create")["params"]["body"]
    assert "action_required" in body and "approve" in body, "the PR has to name the click a human still owes it"
    assert "CodeQL" in body, "the held suite that satisfies main's code-scanning rule"
    assert "already green" not in body, (
        "the body is written before the dispatched runs finish, so it cannot report them as done"
    )


def test_drift_opens_one_no_release_pr_and_dispatches_its_checks(tmp_path: Path) -> None:
    """New base bytes ride a no-release PR; the next release merge ships them."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [])
    assert result["error"] is None, result
    assert result["returned"] == {"opened": True, "pr": 123, "branch": BRANCH}

    calls = result["calls"]
    pulls_create = next(c for c in calls if c["group"] == "pulls" and c["method"] == "create")["params"]
    assert pulls_create["base"] == "main" and pulls_create["head"] == BRANCH
    assert "no-release" in pulls_create["body"]
    assert "labels" not in pulls_create, (
        "POST /pulls documents title, head, base, body, draft and issue — no labels field. Passing one "
        "is an unsupported request, and round 14 read its echoed value off an already-labelled PR "
        "(#918 at eb19dc8), which proved nothing about the first open."
    )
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
def test_a_single_platform_manifest_is_not_a_pin(tmp_path: Path) -> None:
    """Both legs build from one digest, so a one-platform reply cannot become the pin."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [], slim_media=SINGLE_MEDIA)
    assert result["error"] is not None, result
    assert "instead of a multi-arch index" in result["error"], result["error"]
    assert not [c for c in result["calls"] if c["group"] in {"pulls", "issues", "actions"}], result["calls"]


@requires_node
def test_an_unreadable_tag_keeps_the_bump_the_branch_already_reported(tmp_path: Path) -> None:
    """A quiet night for one variant must not delete the other variant's reported bump."""
    branch_alpine = _dockerfile("ALPINE_BASE", NEW_ALPINE)
    result = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        OLD_ALPINE,
        [{"number": 99}],
        branch_exists=True,
        alpine_down=True,
        branch_contents={"Dockerfile.alpine": branch_alpine},
    )
    assert result["error"] is None, result
    blobs = [c["params"]["content"] for c in result["calls"] if c["method"] == "createBlob"]
    assert len(blobs) == 2, blobs
    assert any(f"python:3.15-alpine@sha256:{NEW_ALPINE}" in text for text in blobs), (
        "the carried bump must survive the tree rebuild, not fall back to main's pin"
    )
    tree = next(c for c in result["calls"] if c["method"] == "createTree")["params"]["tree"]
    assert sorted(e["path"] for e in tree) == ["Dockerfile", "Dockerfile.alpine"], tree
    body = next(c for c in result["calls"] if c["method"] == "update")["params"]["body"]
    assert f"kept at `sha256:{NEW_ALPINE}`" in body, (
        "the body has to name the digest that was carried, not just that something was carried"
    )
    assert "did not answer for library/python:3.15-alpine tonight" in body, body
    assert "carried forward unchanged" in body, body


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
    assert any("already passed on this commit; it is not re-dispatched" in line for line in result["logs"]), result[
        "logs"
    ]
    listed = [c["params"] for c in result["calls"] if c["method"] == "listWorkflowRuns"]
    assert {p["workflow_id"] for p in listed} == {"unit-tests.yml", "e2e-container.yml", "version-guard.yml"}, listed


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
    deleted = [c["params"] for c in result["calls"] if c["group"] == "git" and c["method"] == "deleteRef"]
    assert deleted == [{"owner": OWNER, "repo": REPO, "ref": f"heads/{BRANCH}"}], (
        "a branch left at the superseded bump would be offered again as a kept pin"
    )


# --- round 10: the reported drift has to be the bytes the build published ---


@requires_node
def test_drift_is_not_reported_for_bytes_the_build_did_not_publish(tmp_path: Path) -> None:
    """The tag can be re-pushed between the build and this comparison."""
    result = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        OLD_ALPINE,
        [],
        built_bases={"python:3.15-slim": f"sha256:{'e' * 64}", "python:3.15-alpine": f"sha256:{OLD_ALPINE}"},
    )
    assert result["error"] is None, result
    assert result["returned"] == {"opened": False, "comparisonIncomplete": True}, result
    assert not [c for c in result["calls"] if c["group"] in {"pulls", "issues"}], result["calls"]
    assert any(
        f"the float moved between the build (sha256:{'e' * 64}) and this comparison (sha256:{NEW_SLIM})" in line
        for line in result["logs"]
    ), result["logs"]


@requires_node
def test_a_leg_that_resolved_no_digest_reports_no_drift(tmp_path: Path) -> None:
    """A run that read nothing for the tag it built from cannot substantiate a pin."""
    result = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        OLD_ALPINE,
        [],
        built_bases={"python:3.15-slim": "", "python:3.15-alpine": f"sha256:{OLD_ALPINE}"},
    )
    assert result["error"] is None, result
    assert result["returned"] == {"opened": False, "comparisonIncomplete": True}, result
    assert any("resolved no digest for it" in line for line in result["logs"]), result["logs"]


@requires_node
def test_a_missing_build_record_fails_instead_of_silencing_the_notifier(tmp_path: Path) -> None:
    """An empty mapping means the artifact or the fan-in job broke, not a quiet night."""
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [], built_bases={})
    assert result["error"] is not None, result
    assert "recorded no base digests" in result["error"], result["error"]
    assert not [c for c in result["calls"] if c["group"] in {"pulls", "issues"}], result["calls"]


@requires_node
def test_docker_hub_canonical_host_drifts_like_any_other_spelling(tmp_path: Path) -> None:
    """`docker.io/library/python` is one image, and a repository name may hold a dot."""
    result = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        NEW_ALPINE,
        [],
        contents={"Dockerfile": "ARG SLIM_BASE=docker.io/library/python:3.15-slim@sha256:" + OLD_SLIM + "\n"},
    )
    assert result["error"] is None, result
    assert result["returned"] == {"opened": True, "pr": 123, "branch": BRANCH}, result
    assert any(c["params"]["url"] == SLIM_URL for c in result["calls"] if c["group"] == "fetch"), result["calls"]


@requires_node
def test_a_foreign_host_without_a_port_is_not_a_docker_hub_pin(tmp_path: Path) -> None:
    """The build step refuses this reference; the notifier must not quietly differ."""
    result = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        NEW_ALPINE,
        [],
        contents={"Dockerfile": "ARG SLIM_BASE=registry.example.com/python:3.15-slim@sha256:" + OLD_SLIM + "\n"},
    )
    assert result["error"] is not None and "names another registry (registry.example.com/python)" in result["error"], (
        result
    )


# --- round 10: a carried bump moves one line, not a whole file ---


@requires_node
def test_a_carried_bump_does_not_revert_a_change_main_made_since_the_branch_was_cut(tmp_path: Path) -> None:
    """The branch is old; lifting its file would undo main's edit inside the pin PR."""
    edited_main = _dockerfile("ALPINE_BASE", OLD_ALPINE) + "COPY permissions.json /etc/permissions.json\n"
    result = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        OLD_ALPINE,
        [{"number": 99}],
        branch_exists=True,
        alpine_down=True,
        contents={"Dockerfile.alpine": edited_main},
        branch_contents={"Dockerfile.alpine": _dockerfile("ALPINE_BASE", NEW_ALPINE)},
    )
    assert result["error"] is None, result
    carried = next(
        text
        for text in (c["params"]["content"] for c in result["calls"] if c["method"] == "createBlob")
        if "ALPINE_BASE" in text
    )
    assert f"ARG ALPINE_BASE=python:3.15-alpine@sha256:{NEW_ALPINE}" in carried, carried
    assert "COPY permissions.json /etc/permissions.json" in carried, (
        "the pin PR may not undo a main-side edit made after the branch was cut"
    )
    assert f"# superseded base: @sha256:{OLD_ALPINE}" in carried, (
        "only the matched ARG assignment moves, so an unrelated digest elsewhere is untouched"
    )


@requires_node
def test_a_bump_for_a_tag_main_no_longer_names_is_not_carried(tmp_path: Path) -> None:
    """A 3.15 digest kept under a 3.16 ARG line would pin bytes the float never served."""
    result = _run_drift_script(
        tmp_path,
        NEW_SLIM,
        OLD_ALPINE,
        [{"number": 99}],
        branch_exists=True,
        alpine_down=True,
        branch_contents={
            "Dockerfile.alpine": "ARG ALPINE_BASE=python:3.16-slim@sha256:" + NEW_ALPINE + "\nFROM ${{ALPINE_BASE}}\n"
        },
    )
    assert result["error"] is None, result
    blobs = [c["params"]["content"] for c in result["calls"] if c["method"] == "createBlob"]
    assert len(blobs) == 1 and "SLIM_BASE" in blobs[0], blobs
    body = next(c for c in result["calls"] if c["method"] == "update")["params"]["body"]
    assert "kept at" not in body, body


# --- round 10: a required check does not stop comparing on a permanent API failure ---


def test_a_permanent_label_api_failure_fails_the_check(tmp_path: Path) -> None:
    """A 403 that is not a rate limit will repeat forever; skipping it would be silent."""
    out = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {"PR_NUMBER": "9", "DISPATCHED_NO_RELEASE": "true"},
        gh_fails=True,
        gh_stderr="gh: Resource not accessible by integration (HTTP 403)",
    )
    assert out.returncode != 0, out.stdout
    assert "That is not a rate limit" in out.stderr, out.stderr


def test_a_merge_queue_entry_falls_back_only_for_weather_and_says_why(tmp_path: Path) -> None:
    """Its payload has no labels, so the cause has to appear in the warning."""
    out = _run_bash_step(
        tmp_path,
        "check-sync",
        "Check the no-release label at decision time",
        {"EVENT_NAME": "merge_group", "PR_NUMBER": "9"},
        gh_fails=True,
        gh_stderr="gh: API rate limit exceeded for user ID 1 (HTTP 403)",
    )
    assert out.returncode == 0, out.stderr
    assert "already ran on the pull request" in out.stdout, out.stdout
    assert "API rate limit exceeded" in out.stdout, "the warning names the failure it worked around"
    assert "has_label=true" in (tmp_path / "github_output").read_text(), out.stdout


# --- round 12: one host rule, and the record has to be a mapping ---


@requires_node
def test_the_build_step_and_the_notifier_share_one_host_rule(tmp_path: Path) -> None:
    """Every reference is the same image on both sides, or refused on both.

    Round 12 found the build step deriving a host from the first path segment
    even when the reference carried no separator: `my.image:3.15-slim` failed
    the build while the notifier resolved `docker.io/library/my.image` —
    opposite decisions about one Dockerfile line, with the rolling channel
    published on one side and the pin refused on the other. ADR-0006 claims one
    rule; this table is the check that the claim holds, not the prose.
    """
    cases = [
        ("python:3.15-slim", "library/python"),
        ("docker.io/library/python:3.15-slim", "library/python"),
        ("index.docker.io/library/python:3.15-slim", "library/python"),
        ("my.image:3.15-slim", "library/my.image"),
        ("my.image.io/python:3.15-slim", None),
        ("registry.example.com/python:3.15-slim", None),
        ("localhost:5000/python:3.15-slim", None),
    ]
    for index, (reference, scope) in enumerate(cases):
        line = f"ARG SLIM_BASE={reference}@sha256:{OLD_SLIM}\n"
        build_dir, drift_dir = tmp_path / f"build{index}", tmp_path / f"drift{index}"
        build_dir.mkdir()
        drift_dir.mkdir()
        extra: dict[str, Any] = {}
        built: dict[str, str] | None = None
        if scope == "library/my.image":
            extra = {
                MY_IMAGE_AUTH: {"ok": True, "json": {"token": "anonymous"}},
                MY_IMAGE_URL: _manifest(NEW_SLIM, False),
            }
            built = {"my.image:3.15-slim": _ref(NEW_SLIM), "python:3.15-alpine": _ref(NEW_ALPINE)}

        build = _run_resolve_step(build_dir, line)
        drift = _run_drift_script(
            drift_dir, NEW_SLIM, NEW_ALPINE, [], contents={"Dockerfile": line}, extra_fetches=extra, built_bases=built
        )

        if scope is None:
            refused = f"names another registry ({reference.removesuffix(':3.15-slim')})"
            assert build.returncode != 0, f"{reference} must fail the build step: {build.stdout}"
            assert refused in build.stdout, f"build step disagrees about {reference}: {build.stdout}"
            assert drift["error"] is not None and refused in drift["error"], (
                f"notifier disagrees about {reference}: {drift}"
            )
            continue

        assert build.returncode == 0, f"{reference} must build: {build.stdout}"
        name = scope.removeprefix("library/")
        assert f"reference={name}:3.15-slim" in (build_dir / "github_output").read_text(), (reference, build.stdout)
        assert drift["error"] is None, f"notifier disagrees about {reference}: {drift}"
        urls = [c["params"]["url"] for c in drift["calls"] if c["group"] == "fetch"]
        assert f"https://registry-1.docker.io/v2/{scope}/manifests/3.15-slim" in urls, (reference, urls)


@requires_node
def test_a_record_that_is_not_a_mapping_fails_loudly(tmp_path: Path) -> None:
    """An array is an object with keys, so `typeof` alone would accept it.

    The notifier would then find no digest under any reference and report
    nothing — the quiet half of a broken fan-in job, when the absent-mapping
    path already says so out loud.
    """
    result = _run_drift_script(tmp_path, NEW_SLIM, NEW_ALPINE, [], built_bases=["python:3.15-slim"])
    assert result["error"] is not None, result
    assert "the nightly recorded no base digests for this run" in result["error"], result
    writes = [
        c
        for c in result["calls"]
        if c["group"] in {"pulls", "issues"} or c["method"].startswith(("create", "update", "delete"))
    ]
    assert not writes, writes
