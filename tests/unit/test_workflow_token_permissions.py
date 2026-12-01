"""Least-privilege enforcement tests for .github/workflows/dependabot-auto-merge.yml.

Issue #188 (opus deep-review finding NEW-12): the workflow once granted
``contents: write`` to its ``GITHUB_TOKEN``. At the time it was believed the
job only needs ``pull-requests: write`` to approve/comment/enable
auto-merge; that belief turned out to be wrong for the enable step (see the
exception below). A token with ``contents: write`` can push to any branch,
including ``main``, so the grant is never given lightly.

These tests do not grep the workflow source. They:

1. load the workflow into a typed model and resolve the *effective* token
   permissions for the job using GitHub's documented resolution rules
   (job-level ``permissions`` replaces workflow-level; any scope that is not
   listed resolves to "none"),
2. execute every step of the workflow (``github-script`` steps through node
   with a recording octokit, ``run`` steps through bash with a recording
   ``gh`` stub) against a fake GitHub API that *enforces* the resolved token
   permissions, and
3. assert that the workflow still completes its job (approve + auto-merge,
   and the failure comment path) without ever calling a contents endpoint,
   and -- except for one documented exception -- that the token is refused
   write access to repository contents, i.e. it cannot push to ``main``.

A fake API call is rejected exactly the way GitHub rejects a token missing a
scope: HTTP 403 with a ``Resource not accessible by integration`` body, and
octokit raises a ``HttpError`` for JS callers.

Exception: GitHub's ``enablePullRequestAutoMerge`` mutation requires
``contents: write`` on the token. With ``contents: read`` the approve step
succeeds (``pull-requests: write``) but ``gh pr merge --auto --squash``
fails with ``Resource not accessible by integration
(enablePullRequestAutoMerge)`` -- observed on Dependabot PRs #353-#359. The
job therefore holds ``contents: write``, scoped to this workflow alone: it
runs on ``pull_request_target`` but never checks out or executes PR code, so
PR content cannot drive the write-capable token, and the tests below still
prove the workflow itself never calls a contents endpoint. The exception is
keyed by workflow path, so any OTHER workflow gaining ``contents: write``
must still fail this guard.

Issue #271 extends the harness to the gate's honesty about what it claims: the
fake ``actions.listWorkflowRunsForRepo`` response also includes an ``E2E
Container`` run -- one that is present and green for this head SHA, exactly as
it is for a Dependabot PR, where its live validation step is skipped. The tests
can then prove that (a) the approval body names exactly the workflows the gate
required and states that E2E was not among them, and (b) the gate does not
depend on the E2E Container run, whose conclusion proves nothing.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "dependabot-auto-merge.yml"
INVALIDATION_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "dependabot-auto-merge-invalidation.yml"

# Documented exception to the "no contents:write" rule, keyed by workflow
# path so it cannot silently widen. GitHub's enablePullRequestAutoMerge
# mutation requires contents:write on GITHUB_TOKEN: with contents:read the
# approve step succeeds (pull-requests:write) but `gh pr merge --auto` fails
# with "Resource not accessible by integration" -- observed on Dependabot
# PRs #353-#359. This workflow runs on pull_request_target but never checks
# out or executes PR code, so the write-capable token cannot be driven by
# PR content. The tests below still assert the workflow never calls a
# contents endpoint. Any workflow NOT listed here must still fail the guard
# if it gains contents:write.
CONTENTS_WRITE_EXCEPTION_PATHS = {WORKFLOW_PATH}

# The pre-fix permissions block from base commit 9218fb2 (issue #188).
# Used to prove the least-privilege check actually detects the regression.
PRE_FIX_PERMISSIONS_YAML = """
name: Dependabot Auto-Merge
on:
  pull_request_target:
    types: [opened, synchronize, reopened]
permissions:
  contents: write
  pull-requests: write
  actions: read
  checks: read
jobs:
  auto-merge:
    runs-on: ubuntu-latest
    if: github.actor == 'dependabot[bot]'
    steps: []
"""

_LEVELS = {"none": 0, "read": 1, "write": 2}

requires_node = pytest.mark.skipif(
    shutil.which("node") is None,
    reason="executing github-script steps requires node (the runner's JS runtime)",
)


# --------------------------------------------------------------------------- #
# Typed workflow model + GitHub permission resolution
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Step:
    name: str
    uses: str | None
    run: str | None
    script: str | None
    condition: str | None
    env: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    exit_code: int = 0
    stdout: str = ""
    step_id: str = ""


@dataclass(frozen=True)
class Job:
    job_id: str
    runs_on: str
    declared_permissions: dict[str, str] | None
    condition: str | None
    steps: list[Step]


@dataclass(frozen=True)
class Workflow:
    name: str
    declared_permissions: dict[str, str] | None
    jobs: dict[str, Job]
    path: Path = Path(".")

    def job(self, job_id: str) -> Job:
        return self.jobs[job_id]


def _parse_steps(raw_steps: list[dict[str, Any]]) -> list[Step]:
    return [
        Step(
            name=step.get("name", step.get("uses", "<unnamed>")),
            uses=step.get("uses"),
            run=step.get("run"),
            script=((step.get("with") or {}).get("script")),
            condition=step.get("if"),
            env=dict(step.get("env") or {}),
            step_id=str(step.get("id") or ""),
        )
        for step in raw_steps
    ]


def _reusable_job(caller_path: Path, caller_job_id: str, raw_job: dict[str, Any]) -> Job:
    """Expand a local reusable workflow as a job the harness can execute."""
    uses = str(raw_job["uses"])
    if not uses.startswith("./"):
        raise AssertionError(f"unsupported reusable workflow reference: {uses!r}")
    reusable_path = (REPO_ROOT / uses.removeprefix("./")).resolve()
    raw = yaml.safe_load(reusable_path.read_text(encoding="utf-8"))
    raw = {("on" if key is True else key): value for key, value in raw.items()}
    jobs = raw.get("jobs") or {}
    if len(jobs) != 1:
        raise AssertionError(f"expected exactly one reusable-workflow job in {reusable_path}: {list(jobs)}")
    inner_job = next(iter(jobs.values()))
    conditions = [condition for condition in (raw_job.get("if"), inner_job.get("if")) if condition]
    return Job(
        job_id=caller_job_id,
        runs_on=inner_job.get("runs-on", ""),
        declared_permissions=raw_job.get("permissions"),
        condition=" && ".join(conditions) if conditions else None,
        steps=_parse_steps(inner_job.get("steps") or []),
    )


def _local_action_steps(workflow_path: Path, uses: str, seen: tuple[Path, ...] = ()) -> list[Step]:
    """Expand a repository-relative composite action the way the runner does."""
    if not uses.startswith("./"):
        return []
    # GitHub resolves ``uses: ./path`` from the repository root, not the workflow file directory.
    action_dir = (REPO_ROOT / uses.removeprefix("./")).resolve()
    if action_dir in seen:
        raise AssertionError(f"recursive composite action: {action_dir}")
    action_path = action_dir / "action.yml"
    raw = yaml.safe_load(action_path.read_text(encoding="utf-8"))
    runs = raw.get("runs") or {}
    if runs.get("using") != "composite":
        raise AssertionError(f"unsupported local action runtime: {action_path}")
    steps = _parse_steps(runs.get("steps") or [])
    expanded: list[Step] = []
    for step in steps:
        if step.uses and step.uses.startswith("./"):
            expanded.extend(_local_action_steps(action_path, step.uses, (*seen, action_dir)))
        else:
            expanded.append(step)
    return expanded


def load_workflow(path: Path) -> Workflow:
    """Parse a workflow file into the typed model (YAML ``on:`` is a bool key)."""
    raw = yaml.safe_load(path.read_text())
    # PyYAML resolves the bare key ``on`` to ``True``.
    raw = {("on" if key is True else key): value for key, value in raw.items()}

    jobs: dict[str, Job] = {}
    for job_id, raw_job in (raw.get("jobs") or {}).items():
        if isinstance(raw_job, dict) and raw_job.get("uses"):
            jobs[job_id] = _reusable_job(path, job_id, raw_job)
            continue
        jobs[job_id] = Job(
            job_id=job_id,
            runs_on=raw_job.get("runs-on", ""),
            declared_permissions=raw_job.get("permissions"),
            condition=raw_job.get("if"),
            steps=_parse_steps(raw_job.get("steps") or []),
        )
    return Workflow(
        name=raw.get("name", ""),
        declared_permissions=raw.get("permissions"),
        jobs=jobs,
        path=path,
    )


def effective_permissions(workflow: Workflow, job: Job) -> dict[str, str]:
    """Resolve the token permissions a job's ``GITHUB_TOKEN`` actually gets.

    GitHub: job-level ``permissions`` *replaces* the workflow-level block, and
    every scope that is not named is set to "none" (no access).
    """
    declared = job.declared_permissions if job.declared_permissions is not None else workflow.declared_permissions
    if declared is None:  # no permissions anywhere: default repo permissions apply
        declared = {"contents": "read", "pull-requests": "read"}
    return {scope: str(level) for scope, level in declared.items()}


def has_scope(permissions: dict[str, str], scope: str, level: str) -> bool:
    """True when the token holds at least ``level`` on ``scope``."""
    return _LEVELS.get(permissions.get(scope, "none"), 0) >= _LEVELS[level]


# --------------------------------------------------------------------------- #
# Fake GitHub API that enforces the resolved token permissions
# --------------------------------------------------------------------------- #
# Every endpoint the workflow can reach, with the token scope GitHub requires.
ENDPOINTS: dict[str, tuple[str, str, str]] = {
    "pulls.get": ("GET", "/repos/{owner}/{repo}/pulls/{pull_number}", "pull-requests:read"),
    "pulls.listFiles": ("GET", "/repos/{owner}/{repo}/pulls/{pull_number}/files", "pull-requests:read"),
    "pulls.listReviews": ("GET", "/repos/{owner}/{repo}/pulls/{pull_number}/reviews", "pull-requests:read"),
    "actions.listWorkflowRunsForRepo": ("GET", "/repos/{owner}/{repo}/actions/runs", "actions:read"),
    "checks.listForRef": ("GET", "/repos/{owner}/{repo}/commits/{ref}/check-runs", "checks:read"),
    "dependabot.listAlertsForRepo": ("GET", "/repos/{owner}/{repo}/dependabot/alerts", "vulnerability-alerts:read"),
    "repos.getContent": ("GET", "/repos/{owner}/{repo}/contents/{path}", "contents:read"),
    "pulls.createReview": ("POST", "/repos/{owner}/{repo}/pulls/{pull_number}/reviews", "pull-requests:write"),
    "pulls.update": ("PUT", "/repos/{owner}/{repo}/pulls/{pull_number}", "pull-requests:write"),
    "pulls.merge": ("PUT", "/repos/{owner}/{repo}/pulls/{pull_number}/merge", "pull-requests:write"),
    "graphql.GetAutoMerge": ("POST", "/graphql", "pull-requests:read"),
    "graphql.deletePullRequestReview": ("POST", "/graphql", "pull-requests:write"),
    "graphql.dismissPullRequestReview": ("POST", "/graphql", "pull-requests:write"),
    "graphql.disablePullRequestAutoMerge": ("POST", "/graphql", "pull-requests:write"),
    "graphql.enablePullRequestAutoMerge": ("POST", "/graphql", "pull-requests:write"),
    "issues.createComment": ("POST", "/repos/{owner}/{repo}/issues/{issue_number}/comments", "pull-requests:write"),
    # Write paths a token with ``contents: write`` could use to push code.
    "repos.createOrUpdateFileContents": ("PUT", "/repos/{owner}/{repo}/contents/{path}", "contents:write"),
    "git.createRef": ("POST", "/repos/{owner}/{repo}/git/refs", "contents:write"),
    "git.updateRef": ("PATCH", "/repos/{owner}/{repo}/git/refs/{ref}", "contents:write"),
    "git.createCommit": ("POST", "/repos/{owner}/{repo}/git/commits", "contents:write"),
}

SCOPES_GH_CLI: list[tuple[tuple[str, ...], str | None, str | None]] = [
    (("pr", "review"), "pull-requests", "write"),
    (("pr", "merge"), "pull-requests", "write"),
    (("pr", "comment"), "pull-requests", "write"),
    (("pr", "view"), "pull-requests", "read"),
    (("run", "list"), "actions", "read"),
    (("run", "view"), "actions", "read"),
    (("api",), None, None),  # catch-all marker: resolved from the method + path below
    ((), None, None),  # no prefix match -> fall through to `gh api` handling
]


@dataclass
class ApiCall:
    source: str  # "github-script" or "gh"
    operation: str
    method: str
    path: str
    required_scope: str
    required_level: str
    status: int
    allowed: bool
    detail: str = ""


def _required_for_gh_call(argv: list[str]) -> tuple[str, str, str, str]:
    """Map a ``gh`` invocation to (operation, method, path, required-scope)."""
    for prefix, scope, level in SCOPES_GH_CLI:
        if scope is None:
            continue
        if tuple(argv[: len(prefix)]) == prefix:
            operation = "gh " + " ".join(prefix)
            return operation, "POST" if level == "write" else "GET", f"/{operation}", f"{scope}:{level}"
    # gh api ... -> derive from the requested method and path
    if argv[:1] == ["api"]:
        method = "GET"
        if "-X" in argv:
            method = argv[argv.index("-X") + 1].upper()
        path = next((a for a in argv[1:] if a.startswith("/")), "/")
        if "/pulls/" in path and "/reviews" in path:
            return "gh api review", "POST", path, "pull-requests:write"
        if "/issues/" in path and "/comments" in path:
            return "gh api comment", "POST", path, "pull-requests:write"
        if "/git/refs" in path or "/contents/" in path or "/git/commits" in path:
            return f"gh api write {path}", method, path, "contents:write"
        if "/pulls/" in path:
            return "gh api read PR", method, path, "pull-requests:read"
    raise AssertionError(f"unmapped gh invocation, refusing to silently pass it: {argv!r}")


HARNESS_JS = r"""
const fs = require('fs');
const vm = require('vm');

const spec = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const permissions = spec.permissions;
const LEVELS = {none: 0, read: 1, write: 2};
const ENDPOINTS = spec.endpoints;
const calls = [];
const logs = [];

function requiredLevel(scope, level) {
  return (LEVELS[permissions[scope] || 'none'] || 0) >= LEVELS[level];
}

function paginateResponse(data, params) {
  if (!data || !params || !params.page) return data;
  const size = params.per_page || (Array.isArray(data) ? data.length : 100);
  const start = (params.page - 1) * size;
  if (Array.isArray(data)) return data.slice(start, start + size);
  const result = Object.assign({}, data);
  for (const key of Object.keys(result)) {
    if (Array.isArray(result[key])) result[key] = result[key].slice(start, start + size);
  }
  return result;
}

// Build a recording octokit whose every call goes through permission enforcement.
function makeClient() {
  return new Proxy({}, {
    get(_t, restKey) {
      if (restKey === 'graphql') {
        return async function (query, params) {
          const match = /\b(GetAutoMerge|deletePullRequestReview|dismissPullRequestReview|disablePullRequestAutoMerge|enablePullRequestAutoMerge)\b/.exec(query);
          if (!match) throw new Error('unmapped GitHub GraphQL operation');
          const operation = 'graphql.' + match[1];
          const ep = ENDPOINTS[operation];
          if (!ep) throw new Error('unmapped GitHub GraphQL operation: ' + match[1]);
          const [verb, path, scope] = ep;
          const [reqScope, reqLevel] = scope.split(':');
          const ok = requiredLevel(reqScope, reqLevel);
          calls.push({
            source: 'github-script', operation, method: verb, path,
            required_scope: reqScope, required_level: reqLevel,
            status: ok ? 200 : 403, allowed: ok
          });
          if (!ok) {
            const err = new Error('HttpError: GraphQL ' + match[1] + ' -> 403');
            err.status = 403;
            throw err;
          }
          let data = spec.responses[operation] ?? {data: {}};
          if (data && data.__throw__) {
            const err = new Error('GraphQLError: ' + (data.__throw_message || (match[1] + ' -> ' + data.__throw__)));
            err.status = data.__throw__;
            throw err;
          }
          if (data && data.__sequence__) {
            const queue = data.__sequence__;
            data = queue.length ? queue.shift() : undefined;
          }
          return data;
        };
      }
      if (restKey === 'paginate') {
        return async function (route, params) {
          const key = Object.keys(ENDPOINTS).find((name) => ENDPOINTS[name][0] + ' ' + ENDPOINTS[name][1] === route);
          if (!key) throw new Error('unmapped GitHub pagination route: ' + route);
          const [verb, path, scope] = ENDPOINTS[key];
          const [reqScope, reqLevel] = scope.split(':');
          const raw = spec.responses[key];
          const perPage = params?.per_page || 100;
          if (params && Object.prototype.hasOwnProperty.call(params, 'page')) {
            const err = new Error(
              'HttpError: GET /repos/{owner}/{repo}/dependabot/alerts -> 400 '
              + JSON.stringify({message: 'Pagination with page is not supported for this endpoint. Switch to page parameter based on link headers.'})
            );
            err.status = 400;
            throw err;
          }
          let pages;
          if (raw && raw.__throw__) {
            pages = [raw];
          } else if (raw && Array.isArray(raw.__pages__)) {
            pages = raw.__pages__;
          } else if (Array.isArray(raw)) {
            pages = [];
            for (let index = 0; index < raw.length; index += perPage) {
              pages.push(raw.slice(index, index + perPage));
            }
            if (pages.length === 0) pages = [[]];
          } else {
            pages = [Array.isArray(raw?.data) ? raw.data : []];
          }
          if (pages.length === 0) pages = [[]];
          const flattened = [];
          for (const page of pages) {
            const ok = requiredLevel(reqScope, reqLevel);
            calls.push({
              source: 'github-script', operation: 'paginate.' + key, method: verb, path,
              required_scope: reqScope, required_level: reqLevel,
              status: ok ? 200 : 403, allowed: ok
            });
            if (!ok) {
              const err = new Error(
                'HttpError: ' + verb + ' ' + path + ' -> 403 ' +
                JSON.stringify({message: 'Resource not accessible by integration'})
              );
              err.status = 403;
              throw err;
            }
            if (page && page.__throw__) {
              const err = new Error('HttpError: ' + verb + ' ' + path + ' -> ' + page.__throw__);
              err.status = page.__throw__;
              throw err;
            }
            if (!Array.isArray(page)) throw new Error('GitHub pagination page must be an array');
            flattened.push(...page);
            if (page.length < perPage) break;
          }
          return flattened;
        };
      }
      if (restKey !== 'rest') return undefined;
      return new Proxy({}, {
        get(_t2, group) {
          return new Proxy({}, {
            get(_t3, method) {
              return async function (params) {
                const ep = ENDPOINTS[group + '.' + method];
                if (!ep) throw new Error('unmapped octokit call: ' + group + '.' + method);
                const [verb, path, scope] = ep;
                const [reqScope, reqLevel] = scope.split(':');
                const ok = requiredLevel(reqScope, reqLevel);
                calls.push({
                  source: 'github-script', operation: group + '.' + method, method: verb,
                  path, required_scope: reqScope, required_level: reqLevel,
                  status: ok ? 200 : 403, allowed: ok
                });
                if (!ok) {
                  // This is what octokit surfaces to the step script.
                  const err = new Error(
                    'HttpError: ' + verb + ' ' + path + ' -> 403 ' +
                    JSON.stringify({message: 'Resource not accessible by integration'})
                  );
                  err.status = 403;
                  err.response = {status: 403, data: {message: 'Resource not accessible by integration'}};
                  throw err;
                }
                const key = group + '.' + method;
                let data = spec.responses[key];
                if (data && data.__throw__) {
                  const status = data.__throw__;
                  const err = new Error('HttpError: ' + verb + ' ' + path + ' -> ' + status);
                  err.status = status;
                  throw err;
                }
                if (data && data.__sequence__) {
                  const queue = data.__sequence__;
                  data = queue.length ? queue.shift() : undefined;
                }
                return {status: ok ? 200 : 403, data: paginateResponse(data, params)};
              };
            }
          });
        }
      });
    }
  });
}

const outputs = {};
let stepFailed = false;
const core = {
  setOutput: (name, value) => { outputs[name] = typeof value === 'string' ? value : JSON.stringify(value); },
  info: (m) => logs.push(String(m)),
  warning: (m) => logs.push(String(m)),
  notice: (m) => logs.push(String(m)),
  error: (m) => logs.push(String(m)),
  setFailed: (m) => { stepFailed = true; logs.push('FAILED: ' + m); },
};
const context = {
  repo: spec.context.repo,
  issue: {number: spec.context.issueNumber},
  actor: spec.context.actor,
  eventName: 'pull_request_target',
  event: {pull_request: {number: spec.context.issueNumber, node_id: spec.context.pull_request_node_id || 'PR_kwDO_test'}},
  payload: {
    pull_request: {
      number: spec.context.issueNumber,
      node_id: spec.context.pull_request_node_id || 'PR_kwDO_test',
      head: spec.context.event_head_sha ? {sha: spec.context.event_head_sha} : undefined,
    },
  },
};

const sandbox = {github: makeClient(), context, core, console, require, process, setTimeout};
sandbox.global = sandbox;

// github-script bodies are async function bodies (they use `return`), so wrap.
const wrapped = new Function(
  'github', 'context', 'core', 'console', 'require', 'process', 'setTimeout',
  'return (async () => {\n' + spec.script + '\n})();'
);

(async () => {
  let returned = null;
  let error = null;
  try {
    returned = await wrapped(sandbox.github, context, core, console, require, process, setTimeout);
  } catch (e) {
    error = String(e && e.message ? e.message : e);
  }
  // Probe: attempt to push code with the same token, as a compromised step would.
  const pushProbe = await sandbox.github.rest.repos.createOrUpdateFileContents({
    owner: spec.context.repo.owner, repo: spec.context.repo.repo,
    path: 'README.md', message: 'probe', branch: 'main', content: 'pwned'
  }).then(r => ({status: r.status, allowed: true}))
    .catch(e => ({status: (e && e.status) || 500, allowed: false, message: e.response && e.response.data.message}));
  // The probe above is a hostile "push" attempt, not workflow behaviour.
  for (let i = calls.length - 1; i >= 0; i--) {
    if (calls[i].operation === 'repos.createOrUpdateFileContents') calls.splice(i, 1);
  }

  // actions/github-script implicitly exposes the script's return value as the
  // `result` output, which later steps read via fromJSON(steps.<id>.outputs.result).
  if (returned !== undefined) {
    core.setOutput('result', returned);
  }
  console.log('__RESULT__' + JSON.stringify({returned: returned ?? null, error, outputs, calls, logs, pushProbe, failed: stepFailed}));
})();
"""


@dataclass
class WorkflowRun:
    permissions: dict[str, str]
    steps: list[Step]
    calls: list[ApiCall]
    push_probe_status: int

    @property
    def denied(self) -> list[ApiCall]:
        """Workflow-initiated operations the token was not allowed to perform."""
        return [c for c in self.calls if not c.allowed and c.source != "probe"]


def _run_github_script_step(
    step: Step, permissions: dict[str, str], context_data: dict, tmp: Path, responses: dict, label: str
) -> tuple[Step, list[ApiCall], dict]:
    spec = {
        "script": step.script,
        "permissions": permissions,
        "endpoints": {k: list(v) for k, v in ENDPOINTS.items()},
        "responses": responses,
        "context": context_data,
    }
    spec_path = tmp / f"spec-{label}.json"
    spec_path.write_text(json.dumps(spec))
    harness = tmp / "harness.js"
    harness.write_text(HARNESS_JS)
    proc = subprocess.run(
        ["node", str(harness), str(spec_path)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp,
        check=False,
    )
    assert "__RESULT__" in proc.stdout, f"node harness produced no result:\n{proc.stdout}\n{proc.stderr}"
    result = json.loads(proc.stdout.split("__RESULT__", 1)[1].splitlines()[0])
    calls = [ApiCall(**c) for c in result["calls"]]
    probe = result["pushProbe"]
    calls.append(
        ApiCall(
            source="probe",
            operation="git push to main (contents write)",
            method="PUT",
            path="/repos/{owner}/{repo}/contents/README.md",
            required_scope="contents",
            required_level="write",
            status=probe["status"],
            allowed=bool(probe.get("allowed")),
        )
    )
    return (
        Step(
            **{
                **step.__dict__,
                "outputs": result["outputs"],
                "stdout": proc.stdout,
                "exit_code": 1 if result.get("failed") else 0,
            }
        ),
        calls,
        {"probe": probe, "error": result["error"], "returned": result["returned"], "logs": result["logs"]},
    )


_GH_STUB = """#!@PYTHON@
import json, os, sys
argv = sys.argv[1:]
log = os.environ["GH_CALL_LOG"]
perms = json.loads(os.environ["GH_TOKEN_PERMISSIONS"])
endpoints = json.loads(os.environ["GH_ENDPOINTS"])
rec = {}
entry = {"source": "gh", "operation": " ".join(argv), "method": "POST", "path": "/",
         "required_scope": "pull-requests", "required_level": "write"}

def allowed(scope, level):
    order = {"none": 0, "read": 1, "write": 2}
    return order.get(perms.get(scope, "none"), 0) >= order[level]

def graphql_fields(argv):
    fields = {}
    for index, arg in enumerate(argv):
        if arg in ("-f", "-F") and index + 1 < len(argv):
            key, separator, value = argv[index + 1].partition("=")
            if separator and key != "query":
                fields[key] = value
    return fields

for prefix, scope, level in json.loads(os.environ["GH_SCOPE_MAP"]):
    if scope is None or prefix == ["api", "graphql"]:
        continue
    if tuple(argv[:len(prefix)]) == tuple(prefix):
        entry["operation"] = "gh " + " ".join(prefix)
        entry["method"] = "POST" if level == "write" else "GET"
        entry["path"] = "/" + entry["operation"]
        entry["required_scope"], entry["required_level"] = scope, level
        break
else:
    if argv[:1] == ["api"]:
        method = "GET"
        if "-X" in argv:
            method = argv[argv.index("-X") + 1].upper()
        if len(argv) > 1 and argv[1] == "graphql":
            query_arg = next((a for a in argv[2:] if a.startswith("query=")), "")
            query = query_arg[6:]
            if "addPullRequestReview" in query:
                entry["operation"] = "gh api graphql addPullRequestReview"
            elif "enablePullRequestAutoMerge" in query:
                entry["operation"] = "gh api graphql enablePullRequestAutoMerge"
            else:
                json.dump({"unmapped": argv}, open(log, "a"))
                sys.exit(1)
            entry["method"], entry["path"] = "POST", "/graphql"
            entry["required_scope"], entry["required_level"] = "pull-requests", "write"
        else:
            path = next((a for a in argv[1:] if a.startswith("/")), "/")
            entry["path"], entry["method"] = path, method
            if "/pulls/" in path and path.endswith("/reviews"):
                if method == "GET":
                    entry["operation"], entry["required_scope"], entry["required_level"] = (
                        "gh api list reviews",
                        "pull-requests",
                        "read",
                    )
                else:
                    entry["operation"], entry["required_scope"], entry["required_level"] = (
                        "gh api review",
                        "pull-requests",
                        "write",
                    )
            elif "/git/refs" in path or "/contents/" in path or "/git/commits" in path:
                entry["operation"], entry["required_scope"], entry["required_level"] = f"gh api write {path}", "contents", "write"
            elif "/issues/" in path:
                entry["operation"], entry["required_scope"], entry["required_level"] = f"gh api comment {path}", "pull-requests", "write"
            else:
                entry["operation"], entry["required_scope"], entry["required_level"] = f"gh api read {path}", "pull-requests", "read"
    else:
        json.dump({"unmapped": argv}, open(log, "a"))
        sys.exit(1)

ok = allowed(entry["required_scope"], entry["required_level"])
entry["status"], entry["allowed"] = (200 if ok else 403), ok
with open(log, "a") as fh:
    fh.write(json.dumps(entry) + "\\n")
if not ok:
    print("HTTP 403: Resource not accessible by integration (https://api.github.com/403)", file=sys.stderr)
    sys.exit(1)
if argv[:2] == ["pr", "merge"] and "--disable-auto" in argv and os.environ.get("GH_FAIL_DISABLE_AUTO"):
    print("HTTP 500: temporary API failure while disabling auto-merge", file=sys.stderr)
    sys.exit(1)
if argv[:2] == ["pr", "view"] and any("headRefOid" in arg for arg in argv):
    fail_call = os.environ.get("GH_FAIL_PR_VIEW_CALL")
    count_file = os.environ.get("GH_FAIL_PR_VIEW_COUNT_FILE")
    if fail_call and count_file:
        count = int(open(count_file).read() or 0) + 1
        with open(count_file, "w") as fh:
            fh.write(str(count))
        if count == int(fail_call):
            print("HTTP 500: temporary failure reading PR head", file=sys.stderr)
            sys.exit(1)
    if os.environ.get("GH_FAIL_PR_VIEW"):
        print("HTTP 500: temporary failure reading PR head", file=sys.stderr)
        sys.exit(1)
    seq_file = os.environ.get("GH_HEAD_SEQUENCE_FILE")
    if seq_file and os.path.exists(seq_file):
        with open(seq_file) as fh:
            lines = fh.read().splitlines()
        head = lines[0] if lines else ""
        with open(seq_file, "w") as fh:
            fh.write("\\n".join(lines[1:]) + ("\\n" if lines[1:] else ""))
    else:
        head = os.environ.get("GH_HEAD_SHA", "")
    if any("id,headRefOid" in arg for arg in argv):
        print(f"{os.environ.get('GH_PR_NODE_ID', 'PR_kwDO_test')}\\t{head}")
    else:
        print(head)
    sys.exit(0)
if argv[:2] == ["api", "graphql"] and entry["operation"].startswith("gh api graphql "):
    query_arg = next((a for a in argv[2:] if a.startswith("query=")), "")
    query = query_arg[6:]
    fields = graphql_fields(argv)
    if os.environ.get("GH_FAIL_GRAPHQL_OPERATION") == entry["operation"]:
        print("GraphQL error: the mutation was rejected", file=sys.stderr)
        sys.exit(1)
    if "addPullRequestReview" in query:
        if fields.get("commitOID") != os.environ.get("GH_EXPECTED_HEAD_SHA"):
            print("GraphQL error: commitOID does not match the reviewed PR head", file=sys.stderr)
            sys.exit(1)
        print("https://github.com/example/nextdns-mcp/pull/42#discussion_r9  (review body follows)")
        print("---8<---")
        print(fields.get("body", "").strip())
        print("--->8---")
    else:
        if fields.get("expectedHeadOid") != os.environ.get("GH_EXPECTED_HEAD_SHA"):
            print("GraphQL error: expectedHeadOid does not match the reviewed PR head", file=sys.stderr)
            sys.exit(1)
        print("enablePullRequestAutoMerge: ok")
    sys.exit(0)
if "--body" in argv:
    body = argv[argv.index("--body") + 1]
    print("https://github.com/example/nextdns-mcp/pull/42#issuecomment-9  (comment body follows)")
    print("---8<---")
    print(body.strip())
    print("--->8---")
else:
    print(entry["operation"] + ": ok")
"""


def _run_shell_step(
    step: Step,
    permissions: dict[str, str],
    tmp: Path,
    context: dict,
    outputs: dict,
    label: str,
    shell_env: dict[str, str] | None = None,
) -> tuple[Step, list[ApiCall]]:
    body = _substitute_expressions(step.run or "", context, outputs)
    gh_log = tmp / f"gh-calls-{label}.jsonl"
    gh_log.write_text("")
    step_output_file = tmp / f"step-output-{label}.txt"
    step_output_file.write_text("")
    stub = tmp / "gh"  # the steps invoke `gh` from PATH
    stub.write_text(_GH_STUB.replace("@PYTHON@", shutil.which("python3") or "python3"))
    stub.chmod(0o755)
    head_sequence = str(context.get("head_sequence", ""))
    if head_sequence.strip():
        (tmp / "head-sequence").write_text("\n".join(head_sequence.split()) + "\n")
    env = {
        **os.environ,
        "PATH": f"{tmp}:{os.environ['PATH']}",
        "GH_CALL_LOG": str(gh_log),
        "GH_TOKEN_PERMISSIONS": json.dumps(permissions),
        "GH_ENDPOINTS": json.dumps({k: list(v) for k, v in ENDPOINTS.items()}),
        "GH_SCOPE_MAP": json.dumps([[list(prefix), scope, level] for prefix, scope, level in SCOPES_GH_CLI]),
        "GH_TOKEN": "ghs_fake_token_for_simulation",
        "GITHUB_OUTPUT": str(step_output_file),
        "GH_HEAD_SHA": str(context.get("head_sha", "")),
        "GH_EXPECTED_HEAD_SHA": str(context.get("event_head_sha", context.get("head_sha", ""))),
        "GH_PR_NODE_ID": str(context.get("pull_request_node_id", "PR_kwDO_test")),
        "GH_HEAD_SEQUENCE_FILE": str(tmp / "head-sequence"),
        # GitHub resolves expressions in a step's env block before handing the
        # environment to bash, exactly as it does for the run body above.
        **{name: _substitute_expressions(str(value), context, outputs) for name, value in step.env.items()},
        **(shell_env or {}),
    }
    proc = subprocess.run(
        ["bash", "-e", "-c", body], capture_output=True, text=True, timeout=60, env=env, cwd=tmp, check=False
    )
    calls = [ApiCall(**json.loads(line)) for line in gh_log.read_text().splitlines() if line.strip()]
    step_outputs = dict(outputs)
    for line in step_output_file.read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator:
            step_outputs[key] = value
    return Step(
        **{**step.__dict__, "stdout": proc.stdout + proc.stderr, "exit_code": proc.returncode, "outputs": step_outputs}
    ), calls


def _resolve(expression: str, context: dict, outputs: dict) -> Any:
    expression = expression.strip()
    direct_step_output = re.fullmatch(r"steps\.([\w-]+)\.outputs\.([\w-]+)", expression)
    if direct_step_output:
        output_name = direct_step_output.group(2)
        for name, value in outputs.items():
            if name == output_name:
                return json.dumps(value) if isinstance(value, (dict, list)) else value
            if isinstance(value, dict) and output_name in value:
                value = value[output_name]
                return json.dumps(value) if isinstance(value, (dict, list)) else value
        return ""
    for job_name, values in (context.get("needs_outputs") or {}).items():
        for output_name, value in values.items():
            expression = expression.replace(f"needs.{job_name}.outputs.{output_name}", json.dumps(value))
    for name, payload in outputs.items():
        expression = expression.replace(f"fromJSON(steps.{name}.outputs.result)", json.dumps(payload))
    m = re.fullmatch(r"fromJSON\(steps\.[\w-]+\.outputs\.result\)\.([\w-]+)", expression)
    if m:
        for payload in outputs.values():
            if isinstance(payload, dict) and m.group(1) in payload:
                return payload[m.group(1)]
        return None
    replacements = {
        "github.repository": context["repo"]["owner"] + "/" + context["repo"]["repo"],
        "github.actor": context["actor"],
        "github.event.pull_request.number": str(context["issueNumber"]),
        "github.event.action": context.get("event_action", "synchronize"),
        **{f"needs.{job_name}.result": json.dumps(result) for job_name, result in (context.get("needs") or {}).items()},
        "github.event.pull_request.user.login": context.get("pull_request_user_login", context["actor"]),
        "secrets.GITHUB_TOKEN": "ghs_fake_token_for_simulation",
    }
    for key, value in replacements.items():
        expression = expression.replace(key, json.dumps(value))
    expression = expression.strip()
    if len(expression) >= 2 and expression[0] == expression[-1] and expression[0] in "'\"":
        return expression[1:-1]  # single-quoted string literal
    return json.loads(expression)


def _split_condition(condition: str, separator: str) -> list[str]:
    """Split GitHub expressions at top-level boolean operators."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote: str | None = None
    i = 0
    while i < len(condition):
        char = condition[i]
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
            i += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if depth == 0 and condition.startswith(separator, i):
            parts.append("".join(current))
            current = []
            i += len(separator)
            continue
        current.append(char)
        i += 1
    parts.append("".join(current))
    return parts


def _evaluate_simple_condition(expression: str, context: dict, outputs: dict) -> bool:
    expression = expression.strip()
    while expression.startswith("(") and expression.endswith(")"):
        expression = expression[1:-1].strip()
    if " || " in expression:
        return any(_evaluate_condition(part, context, outputs) for part in _split_condition(expression, " || "))
    if " && " in expression:
        return all(_evaluate_condition(part, context, outputs) for part in _split_condition(expression, " && "))
    if expression in {"always()", "!cancelled()"}:
        return True
    if expression == "failure()":
        return bool(context.get("failed"))
    step_match = re.fullmatch(
        r"steps\.([\w-]+)\.outputs\.([\w-]+)\s*(!=|==)\s*(true|false|'[^']*'|\"[^\"]*\"|[0-9]+)",
        expression,
    )
    if step_match:
        output_name = step_match.group(2)
        value = ""
        for name, payload in outputs.items():
            if name == output_name:
                value = payload
                break
            if isinstance(payload, dict) and output_name in payload:
                value = payload[output_name]
                break
        if isinstance(value, (dict, list)):
            value = json.dumps(value)
        right = _resolve(step_match.group(4), context, outputs)
        return (value != right) if step_match.group(3) == "!=" else (value == right)
    match = re.search(r"\b(fromJSON\([^)]+\)(?:\.[\w-]+)+)\s*!=\s*(true|false|'[^']*'|\"[^\"]*\")", expression)
    if match:
        left = _resolve(match.group(1), context, outputs)
        right = _resolve(match.group(2), context, outputs)
        return left != right
    if "!=" in expression:
        left, _, right = expression.partition("!=")
        return _resolve(left, context, outputs) != _resolve(right, context, outputs)
    if "==" not in expression:
        raise AssertionError(f"unsupported GitHub condition expression: {expression!r}")
    left, _, right = expression.partition("==")
    return _resolve(left, context, outputs) == _resolve(right, context, outputs)


def _evaluate_condition(condition: str | None, context: dict, outputs: dict) -> bool:
    if not condition:
        return True
    or_parts = _split_condition(condition, " || ")
    if len(or_parts) > 1:
        return any(_evaluate_condition(part, context, outputs) for part in or_parts)
    and_parts = _split_condition(condition, " && ")
    if len(and_parts) > 1:
        return all(_evaluate_condition(part, context, outputs) for part in and_parts)
    return _evaluate_simple_condition(condition, context, outputs)


def _substitute_expressions(body: str, context: dict, outputs: dict) -> str:
    def repl(match: re.Match[str]) -> str:
        value = _resolve(match.group(1), context, outputs)
        return str(value) if not isinstance(value, str) else value

    return re.sub(r"\$\{\{(.*?)\}\}", repl, body)


def probe_token(permissions: dict[str, str]) -> int:
    """Ask the enforcing fake API what this token may do to repository contents.

    Returns the HTTP status of a ``repos.createOrUpdateFileContents`` call on
    ``main`` -- i.e. 200 if the token could push code, 403 if it cannot.
    """
    probe_step = Step(name="probe", uses=None, run=None, script="return null;", condition=None)
    tmp = Path(tempfile.mkdtemp(prefix="wf-probe-"))
    try:
        _, _, extra = _run_github_script_step(
            probe_step,
            permissions,
            {"repo": {"owner": "example", "repo": "nextdns-mcp"}, "issueNumber": 1, "actor": "dependabot[bot]"},
            tmp,
            {},
            "probe",
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return int(extra["probe"]["status"])


def run_workflow(
    workflow: Workflow,
    job_id: str,
    *,
    check_conclusion: str = "success",
    context: dict | None = None,
    changed_files: list[dict[str, str]] | None = None,
    auto_merge_request: dict[str, Any] | None = None,
    response_overrides: dict[str, Any] | None = None,
    head_sha: str = "deadbeefcafe",
    shell_env: dict[str, str] | None = None,
    event_action: str = "synchronize",
    needs: dict[str, str] | None = None,
    needs_outputs: dict[str, dict[str, str]] | None = None,
) -> WorkflowRun:
    """Execute the job the way a runner would, against a permission-enforcing API.

    ``check_conclusion`` sets the conclusion of every workflow run the gate
    polls, including the ``E2E Container`` run. That run is deliberately green
    here: on a Dependabot PR the E2E Container workflow is triggered but skips
    its live validation step (no ``NEXTDNS_API_KEY``) and still concludes
    ``success``, so a green E2E Container run proves nothing about the MCP tool
    suite and the gate must not lean on it (issue #271).
    """
    job = workflow.job(job_id)
    permissions = effective_permissions(workflow, job)
    context = context or {
        "repo": {"owner": "example", "repo": "nextdns-mcp"},
        "issueNumber": 42,
        "actor": "dependabot[bot]",
        "pull_request_user_login": "dependabot[bot]",
    }
    context.setdefault("head_sha", head_sha)
    context.setdefault("failed", False)
    context.setdefault("event_action", event_action)
    if needs is not None:
        context["needs"] = needs
    if needs_outputs is not None:
        context["needs_outputs"] = needs_outputs
    graphql_auto_merge = None
    if auto_merge_request is not None:
        enabled_by = auto_merge_request.get("enabled_by")
        graphql_auto_merge = {"enabledBy": None if enabled_by is None else {"login": enabled_by["login"]}}
    responses = {
        "pulls.get": {
            "node_id": "PR_kwDO_test",
            "state": "open",
            "merged": False,
            "head": {"sha": context["head_sha"]},
            "base": {"sha": "basecafe0000000000000000000000000000000000"},
            "title": "chore(deps): bump pyyaml to 6.0.3",
            "auto_merge": auto_merge_request,
        },
        "pulls.listFiles": changed_files or [{"filename": "uv.lock"}],
        "pulls.listReviews": [],
        "actions.listWorkflowRunsForRepo": {
            "workflow_runs": [
                {
                    "name": name,
                    "head_sha": head_sha,
                    "status": "completed",
                    "conclusion": check_conclusion,
                    "created_at": "2024-01-01T00:00:00Z",
                }
                for name in (
                    "Unit Tests",
                    "CodeQL",
                    "Dependency Audit",
                    "OpenAPI Lint",
                    "Pre-merge Container Build",
                    "E2E Container",
                )
            ]
        },
        "checks.listForRef": {
            "check_runs": [
                {
                    "name": name,
                    "head_sha": head_sha,
                    "status": "completed",
                    "conclusion": check_conclusion,
                    "created_at": "2024-01-01T00:00:00Z",
                }
                for name in ("pip-audit (uv.lock)", "npm-audit (package-lock.json)")
            ]
        },
        "pulls.createReview": {"id": 1, "state": "APPROVED"},
        "dependabot.listAlertsForRepo": [],
        "repos.getContent": {"__sequence__": []},
        "pulls.merge": {"merged": True, "merge_commit_sha": "c0ffee"},
        "graphql.GetAutoMerge": {
            "node": {"autoMergeRequest": copy.deepcopy(graphql_auto_merge) if graphql_auto_merge else None}
        },
        "graphql.deletePullRequestReview": {
            "data": {"deletePullRequestReview": {"pullRequestReview": {"id": "RVRV_test"}}}
        },
        "graphql.dismissPullRequestReview": {
            "data": {"dismissPullRequestReview": {"pullRequestReview": {"id": "RVRV_test"}}}
        },
        "graphql.disablePullRequestAutoMerge": {
            "data": {"disablePullRequestAutoMerge": {"pullRequest": {"number": 42}}}
        },
        "issues.createComment": {"id": 9},
    }
    responses.update(response_overrides or {})

    calls: list[ApiCall] = []
    executed: list[Step] = []
    outputs: dict[str, Any] = {}
    tmp = Path(tempfile.mkdtemp(prefix="wf-"))
    try:
        pending = list(job.steps)
        index = 0
        while pending:
            step = pending.pop(0)
            label_index = index
            index += 1
            if not _evaluate_condition(job.condition, context, outputs):
                break
            if not _evaluate_condition(step.condition, context, outputs):
                continue
            if step.uses and step.uses.startswith("./"):
                children = _local_action_steps(workflow.path, step.uses)
                pending[:0] = [
                    Step(
                        **{
                            **child.__dict__,
                            "name": step.name if len(children) == 1 else f"{step.name}: {child.name}",
                        }
                    )
                    for child in children
                ]
                continue
            if step.uses and step.uses.startswith("actions/github-script"):
                new_step, step_calls, extra = _run_github_script_step(
                    step, permissions, context, tmp, responses, f"{job_id}-{label_index}"
                )
                calls.extend(step_calls)
                executed.append(new_step)
                for name, raw in new_step.outputs.items():
                    outputs[name] = json.loads(raw) if isinstance(raw, str) else raw
                if extra["error"] is not None:
                    context["failed"] = True
                    continue
            else:
                new_step, step_calls = _run_shell_step(
                    step, permissions, tmp, context, outputs, f"{job_id}-{label_index}", shell_env
                )
                calls.extend(step_calls)
                executed.append(new_step)
                for name, raw in new_step.outputs.items():
                    outputs[name] = raw
                if new_step.exit_code != 0:
                    context["failed"] = True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    probe_status = next((c.status for c in calls if c.source == "probe"), 0)
    return WorkflowRun(permissions=permissions, steps=executed, calls=calls, push_probe_status=probe_status)


def _gh_truthy(value: Any) -> bool:
    """GitHub's truthiness for ``||``/``&&`` operands: non-empty strings are truthy."""
    if isinstance(value, bool):
        return value
    return value is not None and str(value) != ""


def _gh_resolve_atom(expression: str, outputs: dict[str, str]) -> str:
    expression = expression.strip()
    direct = re.fullmatch(r"steps\.[\w-]+\.outputs\.([\w-]+)", expression)
    if direct:
        return outputs.get(direct.group(1), "")
    if len(expression) >= 2 and expression[0] == expression[-1] and expression[0] == "'":
        return expression[1:-1]
    if expression in {"true", "false"}:
        return expression
    raise AssertionError(f"unsupported GitHub output expression: {expression!r}")


def _gh_eval(expression: str, outputs: dict[str, str]) -> Any:
    """Evaluate the narrow output-expression grammar used by the gate."""
    expression = expression.strip()
    while expression.startswith("(") and expression.endswith(")") and expression.count("(") == expression.count(")"):
        inner = expression[1:-1].strip()
        if inner.count("(") != inner.count(")"):
            break
        expression = inner

    or_parts = _split_condition(expression, " || ")
    if len(or_parts) > 1:
        for part in or_parts:
            value = _gh_eval(part, outputs)
            if _gh_truthy(value):
                return value
        return False

    and_parts = _split_condition(expression, " && ")
    if len(and_parts) > 1:
        values = [_gh_eval(part, outputs) for part in and_parts]
        return values[-1] if all(_gh_truthy(value) for value in values) else False

    if "==" in expression:
        left, _, right = expression.partition("==")
        return _gh_resolve_atom(left, outputs) == _gh_resolve_atom(right, outputs)
    return _gh_resolve_atom(expression, outputs)


def _gate_cleanup_expression() -> str:
    raw = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    raw = {("on" if key is True else key): value for key, value in raw.items()}
    expression = str(raw["jobs"]["auto-merge"]["outputs"]["gate_cleanup"])
    return expression.strip().removeprefix("${{").removesuffix("}}").strip()


def _cleanup_required(gate: WorkflowRun, expression: str | None = None) -> bool:
    """Resolve the workflow's actual job output, preserving GitHub string truthiness."""
    if expression is None:
        expression = _gate_cleanup_expression()
    references = re.findall(r"steps\.([\w-]+)\.outputs\.([\w-]+)", expression)
    values: dict[str, str] = {}
    for step_id, output_name in references:
        step_outputs: dict[str, Any] = {}
        for step in gate.steps:
            if step.step_id == step_id:
                step_outputs = step.outputs
        value = step_outputs.get(output_name, "")
        if isinstance(value, bool):
            value = "true" if value else "false"
        values[f"{step_id}.{output_name}"] = "" if isinstance(value, (dict, list)) else str(value)

    def resolve_direct(match: re.Match[str]) -> str:
        value = values[f"{match.group(1)}.{match.group(2)}"]
        return "'" + value.replace("'", "''") + "'"

    evaluated = re.sub(r"steps\.([\w-]+)\.outputs\.([\w-]+)", resolve_direct, expression)
    return _gh_eval(evaluated, values) is True


def run_auto_merge_gate_and_cleanup(workflow: Workflow, **kwargs: Any) -> WorkflowRun:
    """Run the gate and the post-gate cleanup job the workflow dispatches from it."""
    gate = run_workflow(workflow, "auto-merge", **copy.deepcopy(kwargs))
    gate_failed = any(step.exit_code != 0 for step in gate.steps)
    cleanup_required = _cleanup_required(gate, _gate_cleanup_expression())
    cleanup_kwargs = copy.deepcopy(kwargs)
    cleanup_kwargs["needs"] = {"auto-merge": "failure" if gate_failed else "success"}
    cleanup_kwargs["needs_outputs"] = {"auto-merge": {"gate_cleanup": str(cleanup_required).lower()}}
    if cleanup_required:
        cleanup = run_workflow(workflow, "disarm-stale-auto-merge-after-gate", **cleanup_kwargs)
    else:
        cleanup = WorkflowRun(permissions={}, steps=[], calls=[], push_probe_status=0)
    return WorkflowRun(
        permissions=gate.permissions,
        steps=gate.steps + cleanup.steps,
        calls=gate.calls + cleanup.calls,
        push_probe_status=max(gate.push_probe_status, cleanup.push_probe_status),
    )


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def workflow() -> Workflow:
    return load_workflow(WORKFLOW_PATH)


@pytest.fixture(scope="module")
def invalidation_workflow() -> Workflow:
    return load_workflow(INVALIDATION_WORKFLOW_PATH)


def _report(run: WorkflowRun) -> str:
    lines = [f"effective token permissions: {run.permissions}"]
    for call in run.calls:
        mark = "OK  " if call.allowed else "403 "
        lines.append(f"  [{mark}] {call.method:6s} {call.path:52s} needs {call.required_scope}:{call.required_level}")
    return "\n".join(lines)


def test_token_cannot_write_repository_contents(workflow: Workflow) -> None:
    """The job token must not hold contents:write unless this file is the
    documented ``enablePullRequestAutoMerge`` exception."""
    permissions = effective_permissions(workflow, workflow.job("auto-merge"))
    if WORKFLOW_PATH in CONTENTS_WRITE_EXCEPTION_PATHS:
        # Documented exception: the enable-auto-merge API call requires it.
        # The run tests below prove the workflow never uses the grant
        # against a contents endpoint.
        assert has_scope(permissions, "contents", "write"), (
            f"exception listed but GITHUB_TOKEN lost contents:write "
            f"(enablePullRequestAutoMerge would fail): {permissions}"
        )
    else:
        assert not has_scope(permissions, "contents", "write"), (
            f"GITHUB_TOKEN can push to any branch including main: {permissions}"
        )
    assert has_scope(permissions, "contents", "read"), (
        f"GITHUB_TOKEN should still be able to read repository metadata: {permissions}"
    )
    assert has_scope(permissions, "pull-requests", "write"), (
        f"auto-merge needs pull-requests: write to approve/comment/merge: {permissions}"
    )


@requires_node
def test_gate_auto_merge_uses_the_preview_media_type_for_enable(workflow: Workflow) -> None:
    """All auto-merge mutations use the same documented preview media type."""
    source = (REPO_ROOT / ".github" / "workflows" / "dependabot-auto-merge.yml").read_text(encoding="utf-8")
    assert "gh api graphql --header 'Accept: application/vnd.github.merge-info-preview+json'" in source
    assert re.search(
        r"--header 'Accept: application/vnd\.github\.merge-info-preview\+json'.*enablePullRequestAutoMerge.*pullRequest \{ id \}",
        source,
        flags=re.DOTALL,
    )
    assert "enablePullRequestAutoMerge.*autoMergeRequest" not in source
    unit_tests = (REPO_ROOT / ".github" / "workflows" / "unit-tests.yml").read_text(encoding="utf-8")
    assert '__type(name: "EnablePullRequestAutoMergePayload")' in unit_tests
    assert re.search(
        r"""--header 'Accept: application/vnd\.github\.merge-info-preview\+json'.*__type\(name: "EnablePullRequestAutoMergePayload"\)""",
        unit_tests,
        flags=re.DOTALL,
    )
    assert 'if "pullRequest" not in fields' in unit_tests
    assert '"actor", "clientMutationId"' not in unit_tests
    assert "GH_TOKEN: ${{ github.token }}" in unit_tests
    assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}" not in unit_tests
    assert "for attempt in 1 2 3" in unit_tests
    assert unit_tests.index("Run unit tests with coverage") < unit_tests.index(
        "Verify the auto-merge GraphQL payload contract"
    )


@requires_node
def test_auto_merge_succeeds_with_least_privilege_token(workflow: Workflow) -> None:
    """Happy path: checks pass -> the PR is approved and auto-merged, no 403s."""
    run = run_workflow(workflow, "auto-merge", check_conclusion="success")
    assert run.denied == [], "least-privilege token blocked a required operation:\n" + _report(run)
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops and "gh api graphql enablePullRequestAutoMerge" in gh_ops, (
        f"approve/auto-merge not executed: {gh_ops}"
    )
    if WORKFLOW_PATH in CONTENTS_WRITE_EXCEPTION_PATHS:
        # The documented exception: the token CAN push (probe 200), so the
        # guard is that the workflow never attempts it -- no contents call
        # may appear in the run.
        assert run.push_probe_status == 200
        contents_calls = [c for c in run.calls if c.required_scope == "contents" and c.source != "probe"]
        assert contents_calls == [], (
            "workflow called a contents endpoint; the contents:write grant is only for "
            "enablePullRequestAutoMerge:\n" + _report(run)
        )
    else:
        assert run.push_probe_status == 403, (
            f"token with contents write could push README.md to main (probe status {run.push_probe_status}): {_report(run)}"
        )


@requires_node
def test_ci_configuration_changes_are_not_auto_merged(workflow: Workflow) -> None:
    """A green CI check must not auto-approve a Dependabot CI config rewrite."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": ".github/actions/setup-python-uv/action.yml"}],
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
    )
    assert run.denied == [], "least-privilege token blocked the manual-review check:\n" + _report(run)
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    api_ops = [c.operation for c in run.calls if c.source == "github-script"]
    assert gh_ops == ["gh pr comment"], f"a rejected CI-config PR must not approve or arm auto-merge: {gh_ops}"
    assert "graphql.disablePullRequestAutoMerge" in api_ops, f"a previously armed auto-merge survived: {api_ops}"
    assert "pulls.createReview" not in gh_ops and "pulls.merge" not in gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "not a generated lockfile" in comment_step.stdout


@requires_node
def test_ci_configuration_rename_is_not_auto_merged(workflow: Workflow) -> None:
    """Renaming a workflow away from its old path still changes executable CI."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": "docs/retired-workflow.md", "previous_filename": ".github/workflows/e2e.yml"}],
    )
    assert run.denied == [], "least-privilege token blocked the manual-review check:\n" + _report(run)
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert "pulls.createReview" not in gh_ops and "pulls.merge" not in gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert ".github/workflows/e2e.yml" in comment_step.stdout, comment_step.stdout


@requires_node
def test_new_dependabot_ecosystems_are_not_auto_merged(workflow: Workflow) -> None:
    """The generated-lock fast path is an allowlist, not an extension of 'lockfile'."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": "Gemfile.lock"}],
    )
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert gh_ops == ["gh pr comment"], gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    api_ops = [c.operation for c in run.calls if c.source == "github-script"]
    assert (
        "graphql.enablePullRequestAutoMerge" not in api_ops
        and "pulls.createReview" not in gh_ops
        and "pulls.merge" not in gh_ops
    )
    assert "Gemfile.lock" in comment_step.stdout


@requires_node
def test_failure_path_comments_without_write_token(workflow: Workflow) -> None:
    """A failed check disarms a stale arm and then posts its comment."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_stale",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "old_head",
                    "user": {"login": "github-actions[bot]"},
                }
            ]
        },
    )
    assert run.denied == [], "least-privilege token blocked a required operation:\n" + _report(run)
    assert [c.operation for c in run.calls if c.source == "gh"] == ["gh pr comment"], _report(run)
    graphql_ops = [c.operation for c in run.calls if c.source == "github-script" and c.operation.startswith("graphql.")]
    assert graphql_ops == ["graphql.dismissPullRequestReview", "graphql.disablePullRequestAutoMerge"], _report(run)
    assert "pulls.createReview" not in [c.operation for c in run.calls] and "pulls.merge" not in [
        c.operation for c in run.calls
    ]
    if WORKFLOW_PATH in CONTENTS_WRITE_EXCEPTION_PATHS:
        # Same documented exception as the happy path: the grant exists, the
        # workflow must never use it.
        assert run.push_probe_status == 200
        contents_calls = [c for c in run.calls if c.required_scope == "contents" and c.source != "probe"]
        assert contents_calls == [], (
            "workflow called a contents endpoint; the contents:write grant is only for "
            "enablePullRequestAutoMerge:\n" + _report(run)
        )
    else:
        assert run.push_probe_status == 403, _report(run)


@requires_node
@requires_node
def test_gate_api_error_fails_the_check_but_preserves_prior_gate_state(workflow: Workflow) -> None:
    """A broken gate is visible, but a transient failure is not stale evidence."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={"pulls.listFiles": {"__throw__": 500}},
    )
    check_step = next(step for step in run.steps if step.name == "Wait for required workflows")
    assert check_step.exit_code == 1, _report(run)
    assert [c.operation for c in run.calls if c.source == "gh"] == ["gh pr comment"], _report(run)
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "Workflow gate error" in comment_step.stdout
    api_ops = [c.operation for c in run.calls if c.source == "github-script"]
    assert "graphql.disablePullRequestAutoMerge" not in api_ops


@requires_node
def test_package_json_dependency_change_is_not_auto_merged(workflow: Workflow) -> None:
    """npm manifests carry CI scripts, so their edits need a human."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": "package.json"}, {"filename": "package-lock.json"}],
    )
    assert run.denied == [], _report(run)
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert gh_ops == ["gh pr comment"], f"package.json script edits must not be auto-armed: {gh_ops}"
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "package.json" in comment_step.stdout


@requires_node
def test_head_moved_between_success_and_approval_is_not_auto_merged(workflow: Workflow) -> None:
    """The approve step must fail closed if the PR head moves after the final poll."""
    base = {
        "node_id": "PR_kwDO_test",
        "title": "chore(deps): bump pyyaml",
        "auto_merge": {"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
    }
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        head_sha="aaaa",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dependabot[bot]",
            "head_sha": "bbbb",
        },
        response_overrides={
            "pulls.get": {
                "__sequence__": [
                    {**base, "head": {"sha": "aaaa"}},
                    {**base, "head": {"sha": "aaaa"}},
                    {**base, "head": {"sha": "aaaa"}},
                ]
            }
        },
    )
    assert run.denied == [], _report(run)
    approve_step = next(step for step in run.steps if step.name == "Approve and enable auto-merge")
    assert "PR head moved" in approve_step.stdout, approve_step.stdout
    assert "gh pr review" not in [c.operation for c in run.calls]
    assert "gh pr merge" not in [c.operation for c in run.calls]
    assert "graphql.disablePullRequestAutoMerge" in [c.operation for c in run.calls]


@requires_node
def test_head_moved_after_file_scan_is_not_auto_merged(workflow: Workflow) -> None:
    """The head approved by the gate must be the head whose files were scanned."""
    base = {"title": "chore(deps): bump pyyaml", "auto_merge": None}
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        response_overrides={
            "pulls.get": {
                "__sequence__": [
                    {**base, "head": {"sha": "aaaa"}},
                    {**base, "head": {"sha": "bbbb"}},
                    {**base, "head": {"sha": "bbbb"}},
                ]
            }
        },
    )
    assert run.denied == [], _report(run)
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert gh_ops == ["gh pr comment"], f"moved head must not be approved or auto-merged: {gh_ops}"
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "PR head changed" in comment_step.stdout


@requires_node
def test_rerun_against_moved_head_does_not_approve(workflow: Workflow) -> None:
    """A rerun keeps the original actor, so the event head must bound the gate."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dependabot[bot]",
            "head_sha": "deadbeefcafe",
            "event_head_sha": "aaaa",
        },
    )
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert gh_ops == ["gh pr comment"], gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "moved since this gate run was triggered" in comment_step.stdout


@requires_node
def test_transient_head_read_after_arm_withdraws_state_this_run_wrote(workflow: Workflow, tmp_path: Any) -> None:
    """A failed post-write check cannot leave this run's approval and arm behind."""
    counter = tmp_path / "pr-view-count"
    counter.write_text("0", encoding="utf-8")
    approve_body = next(
        step.run
        for step in workflow.job("auto-merge").steps
        if step.name == "Approve and enable auto-merge" and step.run is not None
    )
    assert "commitOID: $commitOID" in approve_body
    assert "expectedHeadOid: $expectedHeadOid" in approve_body

    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        head_sha="deadbeefcafe",
        shell_env={
            "GH_FAIL_PR_VIEW_CALL": "3",
            "GH_FAIL_PR_VIEW_COUNT_FILE": str(counter),
        },
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_gate",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "deadbeefcafe",
                    "user": {"login": "github-actions[bot]"},
                }
            ]
        },
    )
    approve_step = next(step for step in run.steps if step.name == "Approve and enable auto-merge")
    assert approve_step.exit_code != 0
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "withdrawing the gate state written by this run" in comment_step.stdout
    assert "Could not read the PR head" in approve_step.stdout
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops, gh_ops
    assert "gh api graphql enablePullRequestAutoMerge" in gh_ops, gh_ops
    assert "gh pr merge" in gh_ops, gh_ops
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.dismissPullRequestReview" in api_ops, api_ops
    assert "graphql.disablePullRequestAutoMerge" in api_ops, api_ops


@requires_node
def test_bot_approval_is_removed_when_head_moves_after_review(workflow: Workflow) -> None:
    """A review and arm written for a reviewed head cannot remain after it moves."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        head_sha="aaaa",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dependabot[bot]",
            "head_sha": "aaaa",
            "head_sequence": "aaaa bbbb",
        },
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_gate",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "aaaa",
                    "user": {"login": "github-actions[bot]"},
                }
            ]
        },
    )
    approve_step = next(step for step in run.steps if step.name == "Approve and enable auto-merge")
    assert "PR head moved" in approve_step.stdout, approve_step.stdout
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops, gh_ops
    assert "gh api graphql enablePullRequestAutoMerge" not in gh_ops, gh_ops
    assert "gh pr merge" not in gh_ops, gh_ops
    assert approve_step.exit_code == 1

    cleanup_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert cleanup_ops.count("pulls.listReviews") == 1
    assert cleanup_ops.count("graphql.dismissPullRequestReview") == 1
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "Superseded by a newer push" in comment_step.stdout
    assert "PR head moved after the reviewed head was checked" in comment_step.stdout


@requires_node
def test_arm_cleanup_runs_even_when_disabling_auto_merge_fails(workflow: Workflow) -> None:
    """A failed head check cannot stop at its disarm attempt and leave the approval."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        head_sha="aaaa",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dependabot[bot]",
            "head_sha": "aaaa",
            "head_sequence": "aaaa aaaa bbbb",
        },
        shell_env={"GH_FAIL_DISABLE_AUTO": "1"},
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_gate",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "aaaa",
                    "user": {"login": "github-actions[bot]"},
                }
            ]
        },
    )
    approve_step = next(step for step in run.steps if step.name == "Approve and enable auto-merge")
    assert approve_step.exit_code == 1, approve_step.stdout
    assert "could not be disarmed" in approve_step.stdout, approve_step.stdout
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert gh_ops.count("gh pr merge") == 1
    cleanup_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert cleanup_ops.count("graphql.dismissPullRequestReview") == 1
    assert cleanup_ops.count("graphql.disablePullRequestAutoMerge") == 1


@requires_node
def test_review_is_withdrawn_when_expected_head_arm_is_rejected(workflow: Workflow) -> None:
    """A rejected expected-head arm cannot leave the matching review behind."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        head_sha="aaaa",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dependabot[bot]",
            "head_sha": "aaaa",
        },
        shell_env={"GH_FAIL_GRAPHQL_OPERATION": "gh api graphql enablePullRequestAutoMerge"},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_gate",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "aaaa",
                    "user": {"login": "github-actions[bot]"},
                }
            ]
        },
    )
    approve_step = next(step for step in run.steps if step.name == "Approve and enable auto-merge")
    assert approve_step.exit_code != 0
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops, gh_ops
    assert "gh api graphql enablePullRequestAutoMerge" in gh_ops, gh_ops
    cleanup_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.dismissPullRequestReview" in cleanup_ops, cleanup_ops


@requires_node
@pytest.mark.parametrize(
    "filename",
    [
        ".npmrc",
        ".dockerignore",
        "Dockerfile",
        "Dockerfile.alpine",
        "pyproject.toml",
        ".dvmrc",
        ".deno-release.json",
        "scripts/deno_release_metadata.py",
        ".uv-release.json",
        "scripts/uv_release_sync.py",
    ],
)
def test_trusted_build_inputs_require_manual_review(workflow: Workflow, filename: str) -> None:
    """Dependencies must not auto-merge edits to build credentials, contexts, images, or installs."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": filename}],
    )
    assert run.denied == [], _report(run)
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert gh_ops == ["gh pr comment"], f"{filename} must not be auto-armed: {gh_ops}"
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "Manual review required" in comment_step.stdout
    assert filename in comment_step.stdout


@requires_node
def test_labeled_security_update_requires_manual_review(workflow: Workflow) -> None:
    """An explicitly labeled security update still takes the manual gate."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        response_overrides={
            "pulls.get": {
                "node_id": "PR_kwDO_test",
                "head": {"sha": "deadbeefcafe"},
                "base": {"sha": "basecafe"},
                "title": "chore(deps): bump vulnerable dependency",
                "body": "Bumps the vulnerable dependency. Fixes GHSA-xxxx-xxxx-xxxx.",
                "labels": [{"name": "dependencies"}, {"name": "security"}],
                "auto_merge": None,
            }
        },
    )
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert gh_ops == ["gh pr comment"], gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "security update" in comment_step.stdout


@requires_node
def test_dependabot_alert_security_update_requires_manual_review(workflow: Workflow) -> None:
    """A changed package with an open Dependabot alert is a security update.

    Dependabot does not add a "security" label to these PRs. Detect them by
    comparing the package versions that changed in the lockfile with the
    repository's open Dependabot alerts.
    """
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        response_overrides={
            "pulls.get": {
                "node_id": "PR_kwDO_test",
                "head": {"sha": "deadbeefcafe"},
                "base": {"sha": "basecafe"},
                "title": "deps(uv)(deps): bump fastmcp from 4.2.0 to 4.2.1",
                "body": "Bumps fastmcp from 4.2.0 to 4.2.1.",
                "labels": [{"name": "dependencies"}],
                "auto_merge": None,
            },
            "dependabot.listAlertsForRepo": [
                {
                    "number": 7,
                    "dependency": {"package": {"name": "fastmcp", "ecosystem": "pip"}},
                    "security_advisory": {"cve_id": "CVE-2026-12345", "ghsa_id": "GHSA-aaaa-bbbb-cccc"},
                }
            ],
            "repos.getContent": {
                "__sequence__": [
                    _content_response('[[package]]\nname = "fastmcp"\nversion = "4.2.0"\n'),
                    _content_response('[[package]]\nname = "fastmcp"\nversion = "4.2.1"\n'),
                ]
            },
        },
    )
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert gh_ops == ["gh pr comment"], gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "security alert" in comment_step.stdout
    assert "fastmcp" in comment_step.stdout


@requires_node
def test_unreadable_dependabot_alerts_require_manual_review(workflow: Workflow) -> None:
    """A security-evidence read failure must fail toward review, not auto-merge."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        response_overrides={"dependabot.listAlertsForRepo": {"__throw__": 403}},
    )
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert gh_ops == ["gh pr comment"], gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "could not evaluate Dependabot security alerts" in comment_step.stdout


@requires_node
def test_unrelated_dependabot_alert_does_not_block_update(workflow: Workflow) -> None:
    """An open alert for an unchanged package must not block an ordinary update."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        response_overrides={
            "pulls.get": {
                "node_id": "PR_kwDO_test",
                "head": {"sha": "deadbeefcafe"},
                "base": {"sha": "basecafe"},
                "title": "deps(uv)(deps): bump anyio from 4.16.0 to 4.17.0",
                "body": "Bumps anyio from 4.16.0 to 4.17.0.",
                "labels": [{"name": "dependencies"}],
                "auto_merge": None,
            },
            "dependabot.listAlertsForRepo": [
                {
                    "number": 7,
                    "dependency": {"package": {"name": "fastmcp", "ecosystem": "pip"}},
                    "security_advisory": {"cve_id": "CVE-2026-12345"},
                }
            ],
            "repos.getContent": {
                "__sequence__": [
                    _content_response(
                        '[[package]]\nname = "fastmcp"\nversion = "4.2.1"\n'
                        '[[package]]\nname = "anyio"\nversion = "4.16.0"\n'
                    ),
                    _content_response(
                        '[[package]]\nname = "fastmcp"\nversion = "4.2.1"\n'
                        '[[package]]\nname = "anyio"\nversion = "4.17.0"\n'
                    ),
                ]
            },
        },
    )
    assert run.denied == [], _report(run)
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops, _report(run)
    assert "gh api graphql enablePullRequestAutoMerge" in gh_ops, _report(run)


@requires_node
def test_dependabot_alert_lookup_follows_pagination(workflow: Workflow) -> None:
    """GitHub alerts use cursor pagination; an alert after the first page still blocks."""
    alerts = [
        {
            "number": index + 1,
            "dependency": {"package": {"name": f"pkg-{index}", "ecosystem": "pip"}},
        }
        for index in range(100)
    ]
    alerts.append(
        {
            "number": 101,
            "dependency": {"package": {"name": "fastmcp", "ecosystem": "pip"}},
            "security_advisory": {"cve_id": "CVE-2026-12345"},
        }
    )
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        response_overrides={
            "pulls.get": {
                "node_id": "PR_kwDO_test",
                "head": {"sha": "deadbeefcafe"},
                "base": {"sha": "basecafe"},
                "title": "deps(uv)(deps): bump fastmcp from 4.2.0 to 4.2.1",
                "body": "Bumps fastmcp from 4.2.0 to 4.2.1.",
                "labels": [{"name": "dependencies"}],
                "auto_merge": None,
            },
            "dependabot.listAlertsForRepo": alerts,
            "repos.getContent": {
                "__sequence__": [
                    _content_response('[[package]]\nname = "fastmcp"\nversion = "4.2.0"\n'),
                    _content_response('[[package]]\nname = "fastmcp"\nversion = "4.2.1"\n'),
                ]
            },
        },
    )
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "paginate.dependabot.listAlertsForRepo" in api_ops, api_ops
    assert "dependabot.listAlertsForRepo" not in api_ops, api_ops
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert gh_ops == ["gh pr comment"], gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "security alert" in comment_step.stdout


@requires_node
def test_dependabot_alert_nested_npm_package_requires_manual_review(workflow: Workflow) -> None:
    """Nested lockfile entries without a name still resolve to the alert package."""
    base_lock = json.dumps(
        {
            "packages": {
                "node_modules/yargs": {"name": "yargs", "version": "17.0.0"},
                "node_modules/yargs/node_modules/cliui": {"version": "8.0.0"},
            }
        }
    )
    head_lock = json.dumps(
        {
            "packages": {
                "node_modules/yargs": {"name": "yargs", "version": "17.0.0"},
                "node_modules/yargs/node_modules/cliui": {"version": "8.0.1"},
            }
        }
    )
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": "package-lock.json"}],
        response_overrides={
            "pulls.get": {
                "node_id": "PR_kwDO_test",
                "head": {"sha": "deadbeefcafe"},
                "base": {"sha": "basecafe"},
                "title": "deps(npm)(deps): bump cliui in / in node_modules/yargs",
                "body": "Bumps cliui from 8.0.0 to 8.0.1.",
                "labels": [{"name": "dependencies"}],
                "auto_merge": None,
            },
            "dependabot.listAlertsForRepo": [
                {
                    "number": 8,
                    "dependency": {"package": {"name": "cliui", "ecosystem": "npm"}},
                    "security_advisory": {"cve_id": "CVE-2026-54321"},
                }
            ],
            "repos.getContent": {"__sequence__": [_content_response(base_lock), _content_response(head_lock)]},
        },
    )
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert gh_ops == ["gh pr comment"], gh_ops
    comment_step = next(step for step in run.steps if step.name == "Comment on failed workflows")
    assert "security alert" in comment_step.stdout
    assert "cliui" in comment_step.stdout


@requires_node
def test_manual_review_disarms_a_previous_bot_arm_without_red_gate(workflow: Workflow) -> None:
    """A neutral manual-review gate still clears an arm from an earlier gate run."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": ".github/workflows/unit-tests.yml"}],
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
    )
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.disablePullRequestAutoMerge" in api_ops


@requires_node
def test_human_push_to_dependabot_pr_disarms_stale_gate_approval(invalidation_workflow: Workflow) -> None:
    """A maintainer push cannot retain either the bot's arm or its stale approval."""
    job = invalidation_workflow.job("prune-stale-auto-merge")
    condition = job.condition
    assert condition is not None
    assert "github.event.action == 'synchronize'" in condition
    assert "github.event.pull_request.user.login == 'dependabot[bot]'" in condition
    assert "github.actor != 'dependabot[bot]'" in condition

    run = run_workflow(
        invalidation_workflow,
        "prune-stale-auto-merge",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dmeiser",
            "pull_request_user_login": "dependabot[bot]",
        },
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_stale",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "old_head",
                    "user": {"login": "github-actions[bot]"},
                },
                {
                    "node_id": "RVRV_current",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "deadbeefcafe",
                    "user": {"login": "github-actions[bot]"},
                },
            ]
        },
    )

    assert effective_permissions(invalidation_workflow, job) == {"contents": "write", "pull-requests": "write"}
    assert run.denied == [], _report(run)
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "pulls.listReviews" in api_ops
    assert api_ops.count("graphql.dismissPullRequestReview") == 2, (
        "the gate must withdraw current-head bot approvals that raced its verification, not only older ones"
    )
    assert "graphql.disablePullRequestAutoMerge" in api_ops


@requires_node
def test_reopening_dependabot_pr_does_not_discard_valid_gate_state(invalidation_workflow: Workflow) -> None:
    """A reopened PR has no new head, so its prior gate review remains valid."""
    run = run_workflow(
        invalidation_workflow,
        "prune-stale-auto-merge",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dmeiser",
            "pull_request_user_login": "dependabot[bot]",
            "event_action": "reopened",
        },
    )
    assert run.steps == []
    assert run.calls == []


@requires_node
def test_gate_disarm_logic_has_one_implementation(workflow: Workflow, invalidation_workflow: Workflow) -> None:
    """Both invalidation paths must share one checkout-free reusable workflow."""
    reusable_call = "./.github/workflows/disarm-stale-auto-merge.yml"
    cleanup_job = workflow.job("disarm-stale-auto-merge-after-gate")
    prune_job = invalidation_workflow.job("prune-stale-auto-merge")
    assert cleanup_job.condition is not None
    assert "always()" in cleanup_job.condition
    assert "needs.auto-merge.outputs.gate_cleanup == 'true'" in cleanup_job.condition
    assert effective_permissions(workflow, cleanup_job) == {"contents": "write", "pull-requests": "write"}
    assert effective_permissions(invalidation_workflow, prune_job) == {"contents": "write", "pull-requests": "write"}

    auto_merge_source = (REPO_ROOT / ".github" / "workflows" / "dependabot-auto-merge.yml").read_text(encoding="utf-8")
    invalidation_source = (REPO_ROOT / ".github" / "workflows" / "dependabot-auto-merge-invalidation.yml").read_text(
        encoding="utf-8"
    )
    assert auto_merge_source.count(f"uses: {reusable_call}") == 1
    assert invalidation_source.count(f"uses: {reusable_call}") == 1
    assert "timeout-minutes" not in auto_merge_source.split("disarm-stale-auto-merge-after-gate:", 1)[1]
    assert "timeout-minutes" not in invalidation_source.split("prune-stale-auto-merge:", 1)[1]
    assert "./.github/actions/disarm-stale-auto-merge" not in auto_merge_source
    assert "group: dependabot-auto-merge-" in auto_merge_source
    assert invalidation_source.count("group: dependabot-auto-merge-invalidation-") == 1
    assert "group: dependabot-cleanup-${{ github.event.pull_request.number }}" in auto_merge_source
    assert "group: dependabot-cleanup-${{ github.event.pull_request.number }}" in invalidation_source
    assert "gate_result:" not in auto_merge_source
    expected_gate_cleanup = (
        "gate_cleanup: ${{ steps.check-workflows.outputs.cleanup_required == 'true' || "
        "steps.approve-and-arm.outputs.cleanup_required == 'true' }}"
    )
    assert expected_gate_cleanup in auto_merge_source
    assert "cleanup_required == ''" not in auto_merge_source
    assert "gate_failure_reason" in auto_merge_source
    assert "steps.approve-and-arm.outputs.gate_failure_reason != ''" in auto_merge_source
    assert 'elif [[ "$REASON" == PR\\ head\\ changed* || "$REASON" == PR\\ head\\ moved* ]]; then' in auto_merge_source
    cleanup_job = workflow.job("disarm-stale-auto-merge-after-gate")
    assert cleanup_job.condition is not None
    assert "needs.auto-merge.outputs.gate_cleanup == 'true'" in cleanup_job.condition

    reusable = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "disarm-stale-auto-merge.yml").read_text())
    inner_job = next(iter(reusable["jobs"].values()))
    scripts = [str(step.get("with", {}).get("script", "")) for step in inner_job["steps"]]
    joined = "\n".join(scripts)
    assert joined.count("dismissPullRequestReview") >= 1
    assert joined.count("disablePullRequestAutoMerge") == 1
    assert "GATE_APPROVAL_MARKER" in joined
    assert "autoMerge.enabledBy?.login !== GATE_IDENTITY" in joined
    assert "query GetAutoMerge" in joined
    assert "alreadyCleared" in joined
    assert "let prNode = pr?.node_id ?? context.payload?.pull_request?.node_id ?? null;" in joined
    assert "{ pullRequestId: prNode }," in joined
    assert "prNode ?? pr?.node_id" not in joined
    assert "{ headers: { accept: 'application/vnd.github.merge-info-preview+json' } }," in joined
    assert "deletePullRequestReview" not in joined
    assert "Could not fully withdraw a stale gate approval" in joined
    assert "auto-merge disable failed" in joined
    assert "auto-merge lookup failed" in joined
    assert "PR lookup failed" in joined
    assert "core.setFailed" in joined


@requires_node
def test_failed_gate_removes_current_head_bot_approval(workflow: Workflow) -> None:
    """A review can be bound to the current head after that head moved."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_current",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "deadbeefcafe",
                    "user": {"login": "github-actions[bot]"},
                }
            ]
        },
    )
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert api_ops.count("graphql.dismissPullRequestReview") == 1, run.calls


@requires_node
def test_approval_dismissal_failure_does_not_stop_auto_merge_disarm(workflow: Workflow) -> None:
    """A submitted review that cannot be withdrawn must not strand a bot-owned arm."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_current",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "deadbeefcafe",
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            "graphql.dismissPullRequestReview": {"__throw__": 500},
        },
    )
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.dismissPullRequestReview" in api_ops
    assert "graphql.disablePullRequestAutoMerge" in api_ops
    assert disarm_step.exit_code == 1
    assert "approval dismissal failed" in disarm_step.stdout


@requires_node
def test_unknown_auto_merge_owner_is_not_disarmed(workflow: Workflow) -> None:
    """An absent owner is not proof that the gate owns the auto-merge."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": None},
    )
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.disablePullRequestAutoMerge" not in api_ops
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    assert disarm_step.exit_code == 0


@requires_node
def test_already_cleared_cleanup_is_not_a_failure(workflow: Workflow) -> None:
    """A concurrent cleanup that already removed state is a successful no-op."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_stale",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "old_head",
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            "graphql.dismissPullRequestReview": {"__throw__": 422, "__throw_message": "Review is already dismissed"},
            "graphql.disablePullRequestAutoMerge": {"__throw__": 422, "__throw_message": "Auto-merge is not enabled"},
        },
    )
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    assert disarm_step.exit_code == 0
    assert "already withdrawn" in disarm_step.stdout
    assert "already disabled" in disarm_step.stdout


@requires_node
def test_cleanup_rejects_a_review_github_cannot_dismiss(workflow: Workflow) -> None:
    """GitHub refusing the dismissal means the stale approval remains."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_protected",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "old_head",
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            "graphql.dismissPullRequestReview": {"__throw__": 422, "__throw_message": "Review cannot be dismissed"},
        },
    )
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    assert disarm_step.exit_code == 1
    assert "approval dismissal failed" in disarm_step.stdout
    assert "already withdrawn" not in disarm_step.stdout


@requires_node
def test_cleanup_fails_when_fallback_node_does_not_resolve(invalidation_workflow: Workflow) -> None:
    """A null GraphQL node is a lookup failure, not proof that no arm exists."""
    run = run_workflow(
        invalidation_workflow,
        "prune-stale-auto-merge",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dmeiser",
            "pull_request_user_login": "dependabot[bot]",
        },
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={"pulls.get": {"__throw__": 500}, "graphql.GetAutoMerge": {"node": None}},
    )
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.GetAutoMerge" in api_ops
    assert "graphql.disablePullRequestAutoMerge" not in api_ops
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    assert disarm_step.exit_code == 1
    assert "PullRequest node did not resolve" in disarm_step.stdout


def _approval_body(run: WorkflowRun) -> str:
    """Extract the review body the workflow posted via ``gh pr review --body``."""
    approve_step = next(s for s in run.steps if s.name == "Approve and enable auto-merge")
    match = re.search(r"---8<---\s*(.*?)\s*--->8---", approve_step.stdout, re.DOTALL)
    assert match, f"approve step printed no review body:\n{approve_step.stdout}"
    return match.group(1)


def _content_response(text: str) -> dict[str, str]:
    return {"content": base64.b64encode(text.encode("utf-8")).decode("ascii"), "encoding": "base64"}


def _required_workflows(workflow_path: Path = WORKFLOW_PATH) -> list[str]:
    """The gate's ``required_workflows`` list, read from the workflow source.

    Read independently of the gate's own execution so a test can compare what
    the gate *declared* against what the approval body *claimed* (issue #271).
    """
    source = workflow_path.read_text()
    match = re.search(r"const required_workflows = \[(.*?)\];", source, re.DOTALL)
    assert match, f"no required_workflows list found in {workflow_path}"
    return re.findall(r"'([^']+)'", match.group(1))


def _required_gate_checks(
    changed_paths: list[str],
    workflow_path: Path = WORKFLOW_PATH,
) -> list[str]:
    """The gate's workflow and audit-check names for one changed-file set."""
    gate_checks = _required_workflows(workflow_path)
    audit_by_lockfile = {
        "uv.lock": "pip-audit (uv.lock)",
        "package-lock.json": "npm-audit (package-lock.json)",
    }
    audit_checks = [name for lockfile, name in audit_by_lockfile.items() if lockfile in changed_paths]
    if not audit_checks:
        gate_checks.append("Dependency Audit")
    return gate_checks + audit_checks


def _claimed_checks(body: str) -> list[str]:
    """The workflow names the body claims passed (``- <name>: ✅ Passed``)."""
    return re.findall(r"^- (.+?): ✅ Passed$", body, re.MULTILINE)


@requires_node
@requires_node
@pytest.mark.parametrize("lockfile", ["package-lock.json", "uv.lock"])
def test_generated_lockfile_only_change_is_auto_merged(workflow: Workflow, lockfile: str) -> None:
    """A Dependabot-generated lockfile is the resolved graph validated by CI."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": lockfile}],
    )
    assert run.denied == [], _report(run)
    gh_ops = [c.operation for c in run.calls if c.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops and "gh api graphql enablePullRequestAutoMerge" in gh_ops, (
        f"{lockfile} should remain eligible for the gate: {gh_ops}"
    )
    body = _approval_body(run)
    assert _claimed_checks(body) == _required_gate_checks([lockfile]), body
    assert "Dependency Audit: ✅ Passed" not in body, body


def _audit_check_run(name: str, conclusion: str, head_sha: str = "deadbeefcafe") -> dict[str, object]:
    return {
        "name": name,
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": conclusion,
        "started_at": "2024-01-01T00:00:00Z",
        "completed_at": "2024-01-01T00:00:00Z",
    }


@requires_node
@pytest.mark.parametrize(
    ("changed_lockfile", "relevant_audit", "unrelated_audit"),
    [
        ("uv.lock", "pip-audit (uv.lock)", "npm-audit (package-lock.json)"),
        ("package-lock.json", "npm-audit (package-lock.json)", "pip-audit (uv.lock)"),
    ],
)
def test_audit_gate_only_requires_the_changed_lockfile(
    workflow: Workflow,
    changed_lockfile: str,
    relevant_audit: str,
    unrelated_audit: str,
) -> None:
    """An advisory in an ecosystem the PR did not touch cannot halt this bump."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": changed_lockfile}],
        response_overrides={
            "checks.listForRef": {
                "check_runs": [
                    _audit_check_run(relevant_audit, "success"),
                    _audit_check_run(unrelated_audit, "failure"),
                ]
            }
        },
    )
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops and "gh api graphql enablePullRequestAutoMerge" in gh_ops, (
        _report(run)
    )


@requires_node
def test_ci_gate_paginates_workflow_runs_beyond_first_page(workflow: Workflow) -> None:
    """Re-runs cannot hide a required workflow past the 100-item API page."""
    required = _required_gate_checks(["README.md"])
    filler = [_audit_check_run(f"filler-{index}", "success") for index in range(100)]
    matching = [_audit_check_run(name, "success") for name in required]
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        response_overrides={"actions.listWorkflowRunsForRepo": {"workflow_runs": filler + matching}},
    )
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops and "gh api graphql enablePullRequestAutoMerge" in gh_ops, (
        _report(run)
    )


@requires_node
def test_ci_gate_paginates_audit_check_runs_beyond_first_page(workflow: Workflow) -> None:
    """The scoped audit check must be found when prior check runs crowd page 1."""
    filler = [_audit_check_run(f"filler-{index}", "success") for index in range(100)]
    matching = _audit_check_run("pip-audit (uv.lock)", "success")
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        changed_files=[{"filename": "uv.lock"}],
        response_overrides={"checks.listForRef": {"check_runs": filler + [matching]}},
    )
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert "gh api graphql addPullRequestReview" in gh_ops and "gh api graphql enablePullRequestAutoMerge" in gh_ops, (
        _report(run)
    )


@requires_node
@pytest.mark.parametrize(
    "closed_pr",
    [
        {"state": "closed", "merged": False},
        {"state": "open", "merged": True},
    ],
)
def test_gate_stops_polling_and_does_not_comment_when_pr_is_not_open(
    workflow: Workflow,
    closed_pr: dict[str, object],
) -> None:
    """A closed or merged PR cannot approve, arm, or receive a cancellation comment."""
    base_pr = {
        "node_id": "PR_kwDO_test",
        "state": "open",
        "merged": False,
        "head": {"sha": "deadbeefcafe"},
        "title": "chore(deps): bump pyyaml to 6.0.3",
        "auto_merge": None,
    }
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="success",
        response_overrides={
            "pulls.get": {"__sequence__": [base_pr, dict(base_pr, **closed_pr)]},
        },
    )
    gh_ops = [call.operation for call in run.calls if call.source == "gh"]
    assert gh_ops == [], gh_ops
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.dismissPullRequestReview" not in api_ops
    assert "graphql.disablePullRequestAutoMerge" not in api_ops


def test_gate_does_not_guard_an_untracked_python_version_file() -> None:
    """The manual-path denylist must name a real build input, not a phantom path."""
    source = (REPO_ROOT / ".github" / "workflows" / "dependabot-auto-merge.yml").read_text(encoding="utf-8")
    assert "'.python-version'" not in source


@requires_node
def test_human_enabled_auto_merge_is_not_disarmed_by_the_gate(workflow: Workflow) -> None:
    """A rejected Dependabot gate must not silently revoke a human's explicit arm."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "dmeiser"}},
    )
    api_ops = [c.operation for c in run.calls if c.source == "github-script"]
    assert "graphql.disablePullRequestAutoMerge" not in api_ops
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    assert disarm_step.exit_code == 0


@requires_node
def test_auto_merge_disarm_failure_fails_the_check(workflow: Workflow) -> None:
    """A stale arm that cannot be removed must be visible, not merely logged."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={"graphql.disablePullRequestAutoMerge": {"__throw__": 500}},
    )
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    assert disarm_step.exit_code == 1
    assert "auto-merge disable failed" in disarm_step.stdout


@requires_node
def test_stale_review_lookup_failure_fails_closed(workflow: Workflow) -> None:
    """The gate cannot claim safety when it cannot inspect approvals."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={"pulls.listReviews": {"__throw__": 500}},
    )
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.disablePullRequestAutoMerge" in api_ops
    assert disarm_step.exit_code == 1
    assert "approval lookup failed" in disarm_step.stdout


@requires_node
def test_cleanup_disarms_arm_when_rest_pr_lookup_fails(invalidation_workflow: Workflow) -> None:
    """A transient REST read is recoverable when the event carries its PR node."""
    run = run_workflow(
        invalidation_workflow,
        "prune-stale-auto-merge",
        context={
            "repo": {"owner": "example", "repo": "nextdns-mcp"},
            "issueNumber": 42,
            "actor": "dmeiser",
            "pull_request_user_login": "dependabot[bot]",
        },
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "github-actions[bot]"}},
        response_overrides={"pulls.get": {"__throw__": 500}},
    )
    api_ops = [call.operation for call in run.calls if call.source == "github-script"]
    assert "graphql.GetAutoMerge" in api_ops
    assert "graphql.disablePullRequestAutoMerge" in api_ops
    disarm_step = next(step for step in run.steps if step.name == "Withdraw gate approvals and disable its auto-merge")
    assert disarm_step.exit_code == 0
    assert "PR lookup failed" in disarm_step.stdout
    assert "Could not fully withdraw" not in disarm_step.stdout


@requires_node
def test_human_enabled_auto_merge_retains_arm_but_still_removes_stale_bot_approval(workflow: Workflow) -> None:
    """Ownership of the arm and ownership of the approval are separate facts."""
    run = run_auto_merge_gate_and_cleanup(
        workflow,
        check_conclusion="failure",
        auto_merge_request={"merge_method": "squash", "enabled_by": {"login": "dmeiser"}},
        response_overrides={
            "pulls.listReviews": [
                {
                    "node_id": "RVRV_stale",
                    "state": "APPROVED",
                    "body": "✅ Auto-approved: every required check passed",
                    "commit_id": "old_head",
                    "user": {"login": "github-actions[bot]"},
                }
            ]
        },
    )
    api_ops = [c.operation for c in run.calls if c.source == "github-script"]
    assert "graphql.dismissPullRequestReview" in api_ops
    assert "graphql.disablePullRequestAutoMerge" not in api_ops


@requires_node
def test_approval_body_claims_exactly_the_required_workflows(workflow: Workflow) -> None:
    """The approval comment may claim only the workflows the gate required.

    Issue #271: the body used to hardcode an ``E2E Tests`` line the gate never
    required, with parentheticals (``100% of tools tested``) the gate could not
    back. The body is now written by the gate from its own
    ``required_workflows`` list, so the claimed checks and the gated checks are
    the same set.
    """
    run = run_auto_merge_gate_and_cleanup(workflow, check_conclusion="success")
    assert run.denied == [], "least-privilege token blocked a required operation:\n" + _report(run)
    body = _approval_body(run)
    required = _required_gate_checks(["uv.lock"])
    claimed = _claimed_checks(body)
    assert claimed == required, f"approval body claims {claimed} but the gate required {required}:\n{body}"
    for unbacked in ("100% of tools tested", "coverage", "E2E Tests"):
        assert unbacked not in body, f"approval body keeps the unbacked claim {unbacked!r}:\n{body}"


@requires_node
def test_approval_body_states_that_e2e_did_not_run(workflow: Workflow) -> None:
    """The body must say the E2E workflow is not among the checks that ran.

    Issue #271: the gate cannot run the E2E Container workflow for a fork or
    Dependabot PR, so claiming an E2E pass claims a check that did not run.
    The body must name the omission instead of hiding it.
    """
    run = run_auto_merge_gate_and_cleanup(workflow, check_conclusion="success")
    assert run.denied == [], "least-privilege token blocked a required operation:\n" + _report(run)
    body = _approval_body(run)
    e2e_lines = [line for line in body.splitlines() if "E2E" in line]
    assert len(e2e_lines) == 1, f"the body must carry exactly one E2E line, stating the omission:\n{body}"
    e2e_line = e2e_lines[0]
    assert "E2E Container" in e2e_line, f"the E2E line must name the workflow that did not run:\n{body}"
    assert "not among the checks that ran" in e2e_line, f"the E2E line must not claim a pass:\n{body}"
    assert "✅ Passed" not in e2e_line, f"the E2E line claims a pass for a check that did not run:\n{body}"
    assert "Dependabot" in e2e_line and "fork" in e2e_line, (
        f"the E2E line must say why the workflow is absent for these PRs:\n{body}"
    )


def test_e2e_is_not_a_required_workflow() -> None:
    """The gate must not require a workflow that cannot run for these PRs.

    Issue #271: 'E2E Container' cannot run for a fork or Dependabot PR -- the
    NEXTDNS_API_KEY secret is unavailable, so its live validation step is
    skipped -- yet its run still concludes 'success'. Requiring it would make
    the gate unsatisfiable by design, so the gate leaves it out and the
    approval body discloses the omission.
    """
    required = _required_workflows()
    assert "Pre-merge Container Build" in required, (
        f"architecture-pinned images must be gated before auto-merge: {required}"
    )
    assert "E2E Container" not in required, (
        f"the gate requires a workflow that cannot run for fork/Dependabot PRs: {required}"
    )


@requires_node
def test_pre_fix_permissions_are_detected_as_regression(tmp_path: Path) -> None:
    """Regression guard: the pre-fix ``contents: write`` spec must fail this check."""
    spec = tmp_path / "pre-fix.yml"
    spec.write_text(PRE_FIX_PERMISSIONS_YAML)
    pre_fix = load_workflow(spec)
    pre_run = run_workflow(pre_fix, "auto-merge", check_conclusion="success")
    assert pre_run.push_probe_status != 403, (
        "regression not reproduced: the pre-fix token was still refused a push to main"
    )
    assert has_scope(pre_run.permissions, "contents", "write")
    # ... and the fixed workflow's own permissions are what the tests above assert.
    fixed = load_workflow(WORKFLOW_PATH)
    if WORKFLOW_PATH not in CONTENTS_WRITE_EXCEPTION_PATHS:
        assert not has_scope(effective_permissions(fixed, fixed.job("auto-merge")), "contents", "write")
    else:
        # The documented exception holds contents:write by design. The
        # pre-fix spec above still proves this check detects the grant, and
        # the run tests keep the exception honest about never using it.
        assert has_scope(effective_permissions(fixed, fixed.job("auto-merge")), "contents", "write")
