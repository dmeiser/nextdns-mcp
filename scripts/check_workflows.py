#!/usr/bin/env python3
"""Validate GitHub Actions workflow security invariants and repo hygiene pins.

Two scans run together:

* the ``.github`` tree (the default ``--root``): every workflow's pinned uses
  and permission shape, plus the per-workflow contracts the release pipeline
  depends on — checkout credentials (WORK-476), the weekly gate's required
  checks and merge binding, the version bumper's read/write leg split (#964),
  the version guard's baseline-only label policy (#1059), Auto Release's
  single SHA-targeted release (#986) and its checkout-directory, label-policy,
  and step-structure contracts (#1059), the E2E workflow's repo-wide
  live-API queue (WORK-381), its secret handling (SEC-5/SEC-7), and its
  shared container-start delegation (WORK-508);
* the repository root (``--root``'s parent): the shipped images' ENV block,
  the Deno-layer-before-``COPY src/`` ordering (WORK-645), the ignore-file
  hygiene rules (#416/#594/#1023), and the ruff exclude that keeps stale
  worktrees out of the linter's view.

Every rule fails closed. The rules are exercised in
``tests/unit/test_check_scripts.py`` against synthetic fixtures; no test
reads the live repository, so a workflow edit cannot pass CI by being
"tested" against whatever happens to be on disk.
"""

from __future__ import annotations

import argparse
import importlib.util
import posixpath
import re
import shlex
import sys
import tomllib
from pathlib import Path
from typing import Any

import yaml

PINNED_USES = re.compile(r"^(?:\./\S+|[^@\s]+@[0-9a-fA-F]{40})$")

EXPECTED_GATE_CONDITION = (
    "github.event_name == 'workflow_run' && "
    "github.event.workflow_run.event == 'push' && "
    "github.event.workflow_run.head_repository.full_name == github.repository"
)

EXPECTED_PUBLISH_CONDITION = (
    "always() && needs.variants.result == 'success' && needs.variants.outputs.publish == 'true' && "
    "!contains(github.event.workflow_run.head_commit.message || '', '[skip-docker]') && "
    "((github.event_name == 'workflow_run' && "
    "github.event.workflow_run.conclusion == 'success' && "
    "github.event.workflow_run.event == 'push' && "
    "github.event.workflow_run.head_repository.full_name == github.repository && "
    "github.event.workflow_run.head_branch == 'main' && "
    "needs.gate.outputs.is_release == 'true') || "
    "((github.event_name == 'workflow_dispatch' || github.event_name == 'schedule') && "
    "needs.quality.result == 'success'))"
)

# WORK-476: a job that pushes may keep its checkout credential; every other
# job's checkout must drop it, so a later PR-controlled step never executes
# against a .git/config holding a write token.
PUSH_RE = re.compile(
    r"\bgit\s+push\b|\bgh\s+pr\s+create\b|create-pull-request|stefanzweifel/git-auto-commit",
    re.IGNORECASE,
)

# Dockerfile instruction parsing is whitespace-, case-, and comment-tolerant:
# indentation, tabs, and lowercase spellings are the same instruction, a
# ``USER`` argument's principal ends at any ``:group`` suffix, and a ``#`` line
# is documentation, never a directive. A directive matches only at the start of
# a *logical* instruction, because Docker joins backslash continuations before
# it reads one: a continued ``RUN echo \`` is a RUN, and the ``COPY``, ``USER``,
# or ``ENV`` it spells out is an argument, never an instruction. The same
# comment rule serves the shell guards: a commented-out statement is not a
# statement.
COMMENT_LINE_RE = re.compile(r"^\s*#")
FROM_DIRECTIVE_RE = re.compile(r"^FROM\s+", re.IGNORECASE)
ENV_DIRECTIVE_RE = re.compile(r"^ENV\s+", re.IGNORECASE)
# A USER instruction is recognized by its keyword alone so its argument can be
# judged separately: the principal ends at any ``:group`` suffix and a `` #``
# comment is documentation, but an argument Docker cannot read — a ``#`` glued
# mid-token (Dockerfile comments start a line, never a token), a second word,
# or no argument at all — is an invalid principal that overrides an earlier
# valid USER switch instead of being silently skipped and failing open.
USER_INSTRUCTION_RE = re.compile(r"^USER(?:\s+(.*))?$", re.IGNORECASE)
USER_ARGUMENT_RE = re.compile(r"^([^\s#]+)(?:\s+#.*|\s*)$")

# The E2E suite serializes repo-wide on one queue (WORK-381): a constant group,
# queued rather than cancelled, and no other workflow may borrow the group.
LIVE_API_GROUP = "nextdns-live-api"

# The workflows whose check-runs the weekly gate waits on. The CodeQL results
# check-run is reported by github-advanced-security outside any workflow file,
# so it is the one declared name that no producer file can derive.
GATE_PRODUCERS = (
    "unit-tests.yml",
    "dependency-audit.yml",
    "codeql.yml",
    "premerge-container-build.yml",
    "e2e-container.yml",
    "version-guard.yml",
    "openapi-lint.yml",
)
RESULTS_CHECK_RUNS = {"CodeQL"}

# PR-check workflows must never hold a repo-wide concurrency lock: a constant
# group would supersede other refs' pending required checks. Any group they do
# carry must be ref-scoped, and only PR runs may cancel superseded ones.
PR_CHECK_WORKFLOWS = ("unit-tests.yml", "codeql.yml", "openapi-lint.yml", "version-guard.yml", "dependency-audit.yml")
PULL_REQUEST_ONLY_CANCEL = "${{ github.event_name == 'pull_request' }}"

# The shipped images' own environment: the HTTP origin guard and the bundled
# renderer are image contract, not operator opt-in.
IMAGE_ENV_REQUIRED = {
    "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION": "auto",
    "PREFAB_BUNDLED_RENDERER": "1",
}

# WORK-645: the Deno layer must be installed before COPY src/ so src edits
# keep the Deno layer's cache, and both must precede the unprivileged USER
# switch: the root build steps come first, the runtime user last. The markers
# are the literal lines each image uses to install Deno and create that user.
DENO_LAYER_MARKER = {
    "Dockerfile": "COPY --from=builder /deno/deno",
    "Dockerfile.alpine": "RUN --mount=type=bind",
}
USER_SWITCH_MARKER = {
    "Dockerfile": "RUN useradd",
    "Dockerfile.alpine": "RUN adduser",
}
SRC_COPY_MARKER = "COPY src/ /app/src/"

# The runtime image's own user contract: the runtime stage — everything after
# the final FROM — must declare USER directives, and its effective final
# directive must be the unprivileged appuser, so a later USER root or a
# dropped directive fails closed and the switch comes after the Deno layer and
# the src copy.
RUNTIME_USER = "appuser"

# Workflows with a contract pinned below; every one must exist.
CONTRACT_WORKFLOWS = (
    "docker-publish.yml",
    "weekly-maintenance.yml",
    "version-bumper.yml",
    "auto-release.yml",
    "version-guard.yml",
    "e2e-container.yml",
)
REQUIRED_WORKFLOWS = tuple(sorted(set(CONTRACT_WORKFLOWS) | set(GATE_PRODUCERS)))

# The weekly gate's jq programs read the declared required names through this
# exact argument shape; a refactor that drops it silently changes the gate.
JQ_MARKER = '{name}=$(echo "$CHECKS_JSON" | jq -r --argjson required "$REQUIRED_CHECKS_JSON" \''

# A required check that concluded without success must not fast-fail while a
# queued or in-progress replacement for the same name is still live.
LIVE_REPLACEMENT_GUARD = 'select(.name == $name and .status != "completed")'

# A scheduled job runs without a checkout, so a bare gh call has no remote to
# resolve: gh needs --repo (or GH_REPO). ``gh api`` names the repo in its
# endpoint path and is exempt.
GH_CALL_RE = re.compile(r"\bgh (pr|issue|release|workflow|run)\b")

# The gate's required names are declared as a bash array of quoted strings.
REQUIRED_BLOCK_RE = re.compile(r"REQUIRED_CHECKS=\(\n(.*?)\n\s*\)", re.DOTALL)
REQUIRED_NAME_RE = re.compile(r'^[ \t]*"([^"]+)"[ \t]*$', re.MULTILINE)

# #964: the write leg applies only the bumper's own patch, re-asserts the
# allowlist, and regenerates from the trusted baseline — it runs no PR code.
WRITE_LEG_REQUIRED = (
    "git apply",
    "EXPECTED_HEAD_SHA",
    "STAGED=$(git diff --cached --no-renames --name-only)",
    'for file in "${BUMP_FILES[@]}"; do ALLOW_ARGS+=(-e "$file"); done',
    'git checkout HEAD -- "${VERSION_FILES[@]}"',
    "python3 -I -S main-ref/scripts/version_sync.py bump",
    "MODE_CHANGES=$(git diff --cached --summary)",
    'git show :pyproject.toml > "$RUNNER_TEMP/staged-pyproject.toml"',
    'git show :uv.lock > "$RUNNER_TEMP/staged-uv.lock"',
    'cat > "$RUNNER_TEMP/lockcheck.py"',
    'python3 -I -S "$RUNNER_TEMP/lockcheck.py"',
    "tomllib.load(handle)",
    "expected exactly one",
    're.sub(r"[-_.]+", "-", str(name).lower())',
    "http.https://github.com/.extraheader",
)
WRITE_LEG_FORBIDDEN = (
    "uv ",
    "pip ",
    "python3 scripts/",
    "python3 - ",
    "|| true",
    "STAGED_VERSION=",
)
# Any python/python3/python3.x invocation: the isolation probe splits the line
# into shell tokens and judges the interpreter and its flags, never a substring.
INTERPRETER_CALL_RE = re.compile(r"\bpython3?(?:\.\d+)?\b")
# The only scripts the write leg's interpreters may run, by exact path.
TRUSTED_SCRIPTS = ("main-ref/scripts/version_sync.py", "$RUNNER_TEMP/lockcheck.py")
BAD_TYPES_PREFIX = 'BAD_TYPES=$(git ls-files -s -- "${BUMP_FILES[@]}"'

# The merge job dispatches both post-merge gates on the immutable merge ref.
POST_MERGE_DISPATCH_REQUIRED = (
    'gh pr view "$PR_NUMBER" --repo "$REPO"',
    'VALIDATE_REF="post-merge-validate/${MERGE_SHA}"',
    'gh workflow run e2e-container.yml --repo "$REPO" --ref "$VALIDATE_REF" -f allow_live_writes=true',
    'gh workflow run unit-tests.yml --repo "$REPO" --ref "$VALIDATE_REF"',
)
POST_MERGE_DISPATCH_FORBIDDEN = "--ref main"
MERGE_REQUIRED = (
    '--match-head-commit "$HEAD_SHA"',
    'if [ -z "$HEAD_SHA" ]',
    'gh pr merge "$PR_NUMBER" --repo "$REPO"',
    'gh pr view "$PR_NUMBER" --repo "$REPO" --json state',
)
# The merge job is the third leg of the weekly chain: it may run only after the
# Copilot review gate clears the same PR, and it merges on the verified head.
MERGE_JOB_NEEDS = ("wait-checks", "review")
MERGE_JOB_CONDITION = "needs.review.outputs.safe_to_merge == 'true'"

# Auto Release owns release creation: weekly maintenance must not bypass it
# through ``gh release create``, a POST to the releases API, or any
# ``actions/github-script`` step (its script could call createRelease).
GITHUB_SCRIPT_RE = re.compile(r"\bactions/github-script\b")
RELEASE_CREATE_MARKERS = ("gh release create", "createRelease")
# The timeout report and the failed-check report are each judged only between
# their marker and the next control-flow close, so an ``exit 1`` belonging to
# some other branch never stands in for this one's.
TIMEOUT_BRANCH_END_RE = re.compile(r"\n[ \t]*(?:fi|done)\b")
# The auto-release script's createRelease call and its target_commitish entry:
# the release must target the tested head variable, never floating main.
CREATE_RELEASE_CALL_RE = re.compile(r"createRelease\s*\((.*?)\)", re.DOTALL)
CREATE_RELEASE_TARGET_RE = re.compile(r"target_commitish\s*:\s*([^\s,}\n]+)")

# The version guard's label steps run for PR events only: a pinned ``if`` keeps
# ``if: false`` (or a dropped condition) from silently disabling the guard.
GUARD_STEP_CONDITION = "github.event_name != 'merge_group'"

# The version guard's label policy is read from the baseline main checkout.
BASELINE_CHECKOUT_STEP = "Checkout main (baseline) for the label policy"
LABEL_POLICY_REQUIRED = (
    'SCRIPT="main/scripts/release_policy.py"',
    'evaluate --labels-json "$LABELS"',
    'index("no_release_with_bump")',
)

# Auto Release: the first step is the release gate; cleanup tolerates only the
# not-found case; creation stays idempotent and targets the tested head.
RELEASE_GATE_REQUIRED = ("refusing to release", "compare/${HEAD_SHA}...main")

# The version-bump allowlist lives in scripts/version_sync.py next to this
# script; load it by path so the check works however the script is invoked.
_VERSION_SYNC_SPEC = importlib.util.spec_from_file_location("version_sync", Path(__file__).with_name("version_sync.py"))
assert _VERSION_SYNC_SPEC is not None and _VERSION_SYNC_SPEC.loader is not None, (
    "version_sync.py must ship next to check_workflows.py"
)
version_sync = importlib.util.module_from_spec(_VERSION_SYNC_SPEC)
# Python 3.14's dataclasses resolves ``cls.__module__`` through ``sys.modules``
# while exec_module runs; an unregistered module crashes the dataclass machinery
# with ``AttributeError: 'NoneType' object has no attribute '__dict__'``.
sys.modules[_VERSION_SYNC_SPEC.name] = version_sync
_VERSION_SYNC_SPEC.loader.exec_module(version_sync)


def _as_map(node: yaml.Node | None) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {key.value: value for key, value in node.value}


def _normalize_condition(expression: str) -> str:
    """Normalize whitespace shape only so genuine condition edits fail closed."""
    collapsed = " ".join(expression.split())
    collapsed = re.sub(r"\(\s+", "(", collapsed)
    return re.sub(r"\s+\)", ")", collapsed)


def _walk_yaml(current: yaml.Node, path: Path, errors: list[str]) -> None:
    if isinstance(current, yaml.MappingNode):
        for key, value in current.value:
            if key.value == "uses" and not PINNED_USES.match(value.value):
                errors.append(f"{path}:{value.start_mark.line + 1}: unpinned uses: {value.value!r}")
            if key.value == "permissions" and value.value == "write-all":
                errors.append(f"{path}:{value.start_mark.line + 1}: write-all permissions: {value.value!r}")
            _walk_yaml(value, path, errors)
    elif isinstance(current, yaml.SequenceNode):
        for item in current.value:
            _walk_yaml(item, path, errors)


def _extract_needs(publish_needs: yaml.Node | None) -> tuple[set[str], str]:
    if isinstance(publish_needs, yaml.SequenceNode):
        values: set[str] = {n.value for n in publish_needs.value if isinstance(n, yaml.ScalarNode)}
        return values, ", ".join(sorted(values)) or "empty needs"
    if isinstance(publish_needs, yaml.ScalarNode):
        return {publish_needs.value}, str(publish_needs.value)
    return set(), "missing needs" if publish_needs is None else repr(publish_needs.value)


def _check_docker_publish(path: Path, top: dict[str, yaml.Node], errors: list[str]) -> None:
    perms = _as_map(top.get("permissions"))
    contents = perms.get("contents")
    if contents is None or contents.value != "read":
        line = top["permissions"].start_mark.line + 1 if "permissions" in top else 1
        actual = contents.value if contents is not None else "missing contents: read"
        errors.append(f"{path}:{line}: docker-publish top-level permissions.contents: {actual!r}")

    gate = _as_map(_as_map(top.get("jobs")).get("gate"))
    condition = gate.get("if")
    normalized = _normalize_condition(condition.value) if condition is not None else ""
    if normalized != EXPECTED_GATE_CONDITION:
        line = condition.start_mark.line + 1 if condition is not None else 1
        actual = condition.value if condition is not None else "missing gate if"
        errors.append(
            f"{path}:{line}: docker-publish gate if changed; it must stay the "
            f"mandatory conjunction {EXPECTED_GATE_CONDITION} (got {actual or 'missing if'!r})"
        )

    publish = _as_map(_as_map(top.get("jobs")).get("docker-publish"))
    publish_needs = publish.get("needs")
    needs_values, rendered_needs = _extract_needs(publish_needs)
    if not {"quality", "gate"} <= needs_values:
        line = publish_needs.start_mark.line + 1 if publish_needs is not None else 1
        errors.append(f"{path}:{line}: docker-publish job needs must include quality and gate: {rendered_needs!r}")

    publish_if = publish.get("if")
    publish_condition = _normalize_condition(publish_if.value) if publish_if is not None else ""
    if publish_condition != EXPECTED_PUBLISH_CONDITION:
        line = publish_if.start_mark.line + 1 if publish_if is not None else 1
        errors.append(
            f"{path}:{line}: docker-publish job if changed; the workflow_run branch "
            f"must keep requiring needs.gate.outputs.is_release == 'true' "
            f"(got {publish_condition or 'missing if'!r})"
        )


# --- semantic helpers -------------------------------------------------------


def _load_workflow(path: Path) -> dict[Any, Any]:
    """Parse one workflow file into a mapping; a missing or empty file yields {}."""
    if not path.is_file():
        return {}
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return doc if isinstance(doc, dict) else {}


def _read_text(path: Path) -> str:
    """Read a repo-root file; a missing file reads as empty so checks fail closed."""
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return ""


def _steps(job: dict[Any, Any]) -> list[dict[Any, Any]]:
    """The job's step mappings, skipping anything that is not a mapping."""
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _checkout_steps(job: dict[Any, Any]) -> list[dict[Any, Any]]:
    return [step for step in _steps(job) if str(step.get("uses", "")).startswith("actions/checkout")]


def _step_scripts(job: dict[Any, Any]) -> list[str]:
    """The job's run scripts, in order."""
    return [str(step["run"]) for step in _steps(job) if isinstance(step.get("run"), str)]


def _job(doc: dict[Any, Any], name: str, path: Path, errors: list[str]) -> dict[Any, Any]:
    """One job mapping; report and return {} when the workflow does not define it."""
    job = (doc.get("jobs") or {}).get(name)
    if not isinstance(job, dict):
        errors.append(f"{path}:1: {name} job is missing or is not a mapping")
        return {}
    return job


def _triggers(doc: dict[Any, Any]) -> dict[Any, Any]:
    """The ``on:`` mapping; YAML 1.1 parses a bare ``on`` key as ``True``."""
    for key in ("on", True):
        value = doc.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _logical_lines(script: str) -> list[str]:
    """Join backslash continuations so a wrapped gh call is checked as one line.
    A comment or blank line is not a continuation: bash would splice the next
    command onto the open ``\\``, so the open line is flushed as it stands and
    the comment is dropped. Carrying the ``\\`` across the comment instead would
    hand the *next* command's text to the open line, which is how a comment
    could smuggle a command past a check that judges whole lines."""
    out: list[str] = []
    buf = ""
    for line in script.splitlines():
        if COMMENT_LINE_RE.match(line):
            if buf:
                out.append(buf[:-1].rstrip())
                buf = ""
            continue
        buf = f"{buf} {line.strip()}" if buf else line.strip()
        if not buf.endswith("\\"):
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return out


def _splice_continuations(script: str) -> str:
    """The script as bash reads its command lines: every ``\\<newline>`` is
    removed with *no* whitespace at all, even inside a word or a quote. A
    continuation-joined line keeps the wrap's backslash, which shlex then reads
    as an escaped space and glues to the next argument — so anything judged on
    real shell tokens is judged on this splice instead."""
    return re.sub(r"\\\r?\n", "", script)


def _code_text(text: str) -> str:
    """The text with comment lines blanked out line-for-line: a commented-out
    statement is documentation, not code, and must not anchor a contract while
    every code line keeps its position."""
    return "\n".join("" if COMMENT_LINE_RE.match(line) else line for line in text.splitlines())


def _workflow_files(workflows_dir: Path) -> list[Path]:
    """Every workflow file in the directory: both ``.yml`` and ``.yaml`` ship
    here, and a scan that sees only one extension can be evaded by renaming."""
    return sorted({*workflows_dir.glob("*.yml"), *workflows_dir.glob("*.yaml")})


def _concurrency_group(node: dict[Any, Any]) -> str:
    """The concurrency group of a job or workflow, whatever YAML shape it has:
    a mapping's ``group`` key, the bare string shorthand, or nothing."""
    concurrency = node.get("concurrency")
    if isinstance(concurrency, str):
        return concurrency
    if isinstance(concurrency, dict):
        return str(concurrency.get("group", ""))
    return ""


def _needs_values(needs: Any) -> set[str]:
    """The job's needs names, whatever YAML shape they arrive in."""
    if isinstance(needs, str):
        return {needs}
    if isinstance(needs, list):
        return {item for item in needs if isinstance(item, str)}
    return set()


def _job_pushes(job: dict[Any, Any]) -> bool:
    """Whether any of the job's steps actually pushes. Shell comment lines are
    dropped first: a ``# git push is not used`` note must not exempt the job's
    checkouts from the credential rule (WORK-476)."""
    for step in _steps(job):
        code = "\n".join(line for line in str(step.get("run", "")).splitlines() if not line.lstrip().startswith("#"))
        if PUSH_RE.search(code) or PUSH_RE.search(str(step.get("uses", ""))):
            return True
    return False


# --- fleet rules -------------------------------------------------------------


def _check_required_workflows(workflows_dir: Path, errors: list[str]) -> None:
    """Every workflow with a pinned contract (or producing a gated check-run) must exist."""
    missing = [name for name in REQUIRED_WORKFLOWS if not (workflows_dir / name).is_file()]
    if missing:
        errors.append(f"{workflows_dir}: missing contract workflows: {missing}")


def _check_checkout_credentials(workflows_dir: Path, errors: list[str]) -> None:
    """Every checkout in a non-pushing job drops its credential (WORK-476).

    The E2E container build consumes the checked-out tree with Docker, so its
    checkouts drop the credential unconditionally, and the fleet must contain
    at least one checkout for the rule to mean anything.
    """
    total = 0
    e2e_checkouts = 0
    for path in _workflow_files(workflows_dir):
        doc = _load_workflow(path)
        for name, job in (doc.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            pushing = _job_pushes(job)
            for step in _checkout_steps(job):
                total += 1
                if path.stem == "e2e-container":
                    e2e_checkouts += 1
                persist = (step.get("with") or {}).get("persist-credentials")
                if (path.stem == "e2e-container" or not pushing) and persist is not False:
                    errors.append(f"{path}: job {name!r}: checkout must set persist-credentials: false")
    if total == 0:
        errors.append(f"{workflows_dir}: no workflow checks out the repository; the credential rule is untested")
    if e2e_checkouts == 0:
        errors.append(f"{workflows_dir / 'e2e-container.yml'}: the E2E workflow lost its container-build checkout")


def _apply_includes(combos: list[dict[Any, Any]], values: Any) -> None:
    """GitHub's ``include`` semantics: an entry merges into the first combo
    whose shared axes already carry these values; otherwise it joins the
    product as its own combo. Non-list values and non-dict entries are
    ignored."""
    if not isinstance(values, list):
        return
    for extra in values:
        if not isinstance(extra, dict):
            continue
        target = next(
            (
                combo
                for combo in combos
                if any(k in combo for k in extra) and all(combo.get(k) == v for k, v in extra.items() if k in combo)
            ),
            None,
        )
        if target is None:
            combos.append(dict(extra))
        else:
            target.update(extra)


def _matrix_combos(matrix: dict[Any, Any]) -> list[dict[Any, Any]]:
    """The expanded matrix product: every axis multiplies the combos, an
    ``exclude`` list prunes the product, and an ``include`` list merges over
    or joins it. A non-list axis value contributes nothing."""
    combos: list[dict[Any, Any]] = [{}]
    for axis, values in matrix.items():
        if axis == "include":
            _apply_includes(combos, values)
            continue
        if axis == "exclude":
            if isinstance(values, list):
                combos = [
                    combo
                    for combo in combos
                    if not any(
                        all(combo.get(k) == v for k, v in entry.items()) for entry in values if isinstance(entry, dict)
                    )
                ]
            continue
        if isinstance(values, list):
            combos = [{**combo, axis: value} for combo in combos for value in values]
    return combos


def _expand_template(template: str, combo: dict[Any, Any]) -> str | None:
    """The rendered check-run name, or None when the combo could not expand
    every placeholder: a dynamic value is not a check-run name."""
    rendered = template
    for key, value in combo.items():
        rendered = rendered.replace(f"${{{{ matrix.{key} }}}}", str(value))
    return None if "${{" in rendered else rendered


def _produced_check_run_names(workflows_dir: Path) -> set[str]:
    """Check-run names the producer workflows report for a pull request head.

    Job display names are templates; matrix values are expanded so a rename in
    any defining workflow (or a new job) surfaces here instead of silently
    timing out the weekly gate's 90-minute poll. The expansion mirrors GitHub's
    matrix semantics; a non-mapping matrix (a dynamic ``${{ }}`` string)
    expands to nothing.
    """
    names: set[str] = set()
    for filename in GATE_PRODUCERS:
        doc = _load_workflow(workflows_dir / filename)
        for job_id, job in (doc.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            template = str(job.get("name") or job_id)
            strategy = job.get("strategy")
            if not isinstance(strategy, dict):
                strategy = {}
            matrix = strategy.get("matrix")
            if not isinstance(matrix, dict):
                matrix = {}
            for combo in _matrix_combos(matrix):
                rendered = _expand_template(template, combo)
                if rendered is not None:
                    names.add(rendered)
    return names


def _declared_required_checks(poll: str, path: Path, errors: list[str]) -> set[str]:
    """The names the gate's REQUIRED_CHECKS array declares."""
    match = REQUIRED_BLOCK_RE.search(poll)
    if match is None:
        errors.append(f"{path}: wait-checks must declare the REQUIRED_CHECKS array")
        return set()
    return set(REQUIRED_NAME_RE.findall(match.group(1)))


def _poll_script(job: dict[Any, Any], path: Path, errors: list[str]) -> str:
    """The run script of wait-checks' unique ``id: poll`` step.

    A missing or duplicated poll step fails closed with an empty script, so
    every fragment, deadline, and required-name check below reports the gap
    instead of silently scanning some other step's run block.
    """
    polls = [step for step in _steps(job) if step.get("id") == "poll"]
    if len(polls) != 1:
        errors.append(f"{path}: wait-checks must define exactly one poll step (found {len(polls)})")
        return ""
    script = polls[0].get("run")
    if not isinstance(script, str):
        errors.append(f"{path}: the wait-checks poll step must run a script")
        return ""
    return str(script)


def _check_gate_coverage(weekly_path: Path, poll: str, workflows_dir: Path, errors: list[str]) -> None:
    """REQUIRED_CHECKS must cover every check-run the producers make, and name
    nothing no workflow produces (except the CodeQL results check-run)."""
    declared = _declared_required_checks(poll, weekly_path, errors)
    produced = _produced_check_run_names(workflows_dir)
    missing = produced - declared
    if missing:
        errors.append(f"{weekly_path}: required gate misses produced checks: {sorted(missing)}")
    stray = declared - produced - RESULTS_CHECK_RUNS
    if stray:
        errors.append(f"{weekly_path}: required gate names checks no workflow produces: {sorted(stray)}")


def _check_gh_repo_context(doc: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """A job with no checkout has no repo context: every logical gh call there
    must carry --repo (gh api names the repo in its endpoint path)."""
    for name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        steps = _steps(job)
        if any("actions/checkout" in str(step.get("uses", "")) for step in steps):
            continue
        for step in steps:
            errors.extend(
                f"{path}: job {name!r} calls gh without --repo and has no checkout"
                for command in _logical_lines(str(step.get("run", "")))
                if GH_CALL_RE.search(command) and "--repo" not in command and "GH_REPO" not in command
            )


def _check_gh_pr_queries(job: dict[Any, Any], path: Path, errors: list[str], label: str) -> None:
    """Scheduled jobs run without a checkout, so a bare gh pr call has no
    remote to resolve: the job must query the PR and name the repository.
    Logical lines, not raw ones: a wrapped gh call carries --repo on its
    continuation, and only the joined line proves it."""
    scripts = [script for script in _step_scripts(job) if "gh pr " in script]
    if not scripts:
        errors.append(f"{path}: {label} must query the pull request (gh pr)")
    for script in scripts:
        errors.extend(
            f"{path}: {label} calls gh pr without repository context: {line.strip()}"
            for line in _logical_lines(script)
            if "gh pr " in line and "--repo" not in line and "GH_REPO" not in line
        )


# --- weekly-maintenance.yml --------------------------------------------------


def _dependency_audit_reference(workflows_dir: Path) -> str:
    """The joined run scripts of dependency-audit.yml's pip-audit job."""
    doc = _load_workflow(workflows_dir / "dependency-audit.yml")
    job = (doc.get("jobs") or {}).get("pip-audit")
    if not isinstance(job, dict):
        return ""
    return "\n".join(_step_scripts(job))


def _check_weekly_prepare(job: dict[Any, Any], path: Path, errors: list[str], reference: str) -> None:
    """The prepare gate audits the upgraded lock with dependency-audit's own
    pinned scanner and export flags, so the two scans describe one graph."""
    scripts = _step_scripts(job)
    if not any("uv lock --upgrade" in script for script in scripts):
        errors.append(f"{path}: prepare must still upgrade dependencies (uv lock --upgrade)")
    audit_steps = [script for script in scripts if "pip-audit" in script]
    if not audit_steps:
        errors.append(f"{path}: prepare must run pip-audit against the upgraded lock")
        return
    script = "\n".join(audit_steps)
    if "uv export" not in script:
        errors.append(f"{path}: the prepare audit must read the locked graph (uv export)")
    pins = [token.strip("'\"") for token in reference.split() if "pip-audit==" in token]
    if not pins:
        errors.append(f"{path}: dependency-audit.yml no longer pins pip-audit; the prepare pin cannot be matched")
    elif pins[0] not in script:
        errors.append(f"{path}: the prepare scanner pin must match dependency-audit.yml")
    for flag in ("--frozen", "--all-extras", "--no-emit-project", "--no-hashes"):
        if flag not in reference:
            errors.append(f"dependency-audit.yml changed its export flags; update {flag}")
        if flag not in script:
            errors.append(f"{path}: the exported requirement set must match dependency-audit.yml on {flag}")


WAIT_POLL_REQUIRED = (
    'echo "head_sha=$HEAD_SHA"',
    "No check runs for $HEAD_SHA yet",
    "if CHECK_RUN_PAGES=$(gh api --paginate",
    'CHECKS_JSON="[]"',
    LIVE_REPLACEMENT_GUARD,
)
WAIT_POLL_FORBIDDEN = ("EMPTY_POLLS", '|| echo "[]"')


def _check_wait_checks(job: dict[Any, Any], path: Path, errors: list[str], poll: str) -> None:
    """The weekly gate names every check it waits on, exports the verified
    head, and keeps its jq programs on the declared-names argument shape.
    Every fragment is judged against the unique poll step's own script, so a
    second step cannot smuggle in (or mask) the gate's evidence."""
    outputs = job.get("outputs") or {}
    if outputs.get("head_sha") != "${{ steps.poll.outputs.head_sha }}":
        errors.append(f"{path}: wait-checks must export the verified head as outputs.head_sha")
    errors.extend(
        f"{path}: the {name} jq program is missing from the poll"
        for name in ("MISSING", "NON_SUCCESS")
        if JQ_MARKER.format(name=name) not in poll
    )
    errors.extend(
        f"{path}: wait-checks poll is missing {fragment!r}" for fragment in WAIT_POLL_REQUIRED if fragment not in poll
    )
    errors.extend(
        f"{path}: wait-checks poll must not contain {fragment!r}"
        for fragment in WAIT_POLL_FORBIDDEN
        if fragment in poll
    )


def _check_wait_check_deadlines(poll: str, path: Path, errors: list[str]) -> None:
    """Every non-pass outcome must red the job: a timed-out or failed check
    set cannot end the poll quietly.

    A missing timeout report fails closed, and each branch is judged only
    between its marker and the next control-flow close, so an ``exit 1``
    belonging to some other branch never stands in for this one's.
    """
    if "Timed out after" not in poll:
        errors.append(f"{path}: the poll must report its timeout, so a quiet poll end cannot pass the gate")
    else:
        timeout_branch = TIMEOUT_BRANCH_END_RE.split(poll.split("Timed out after", 1)[1], 1)[0]
        if "exit 1" not in timeout_branch:
            errors.append(f"{path}: a timed-out required-check gate must fail the job, not exit 0")
    if "check(s) failed:" in poll:
        failed_branch = poll.split("check(s) failed:", 1)[1].split("fi", 1)[0]
        if "exit 1" not in failed_branch:
            errors.append(f"{path}: a failed check set must red the job like the other non-pass paths")


def _creates_release(line: str) -> bool:
    """Whether one logical shell line creates a release through gh: a direct
    ``gh release create``, a POST to the releases API, or a createRelease call."""
    return any(marker in line for marker in RELEASE_CREATE_MARKERS) or (
        "gh api" in line and "releases" in line and "POST" in line
    )


def _check_weekly_release_free(jobs: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """Auto Release owns release creation: weekly maintenance must not bypass
    it through ``gh release create``, a releases-API POST, or any
    ``actions/github-script`` step (its script could call createRelease)."""
    for name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        for step in _steps(job):
            if GITHUB_SCRIPT_RE.search(str(step.get("uses", ""))):
                errors.append(f"{path}: job {name!r} must not run actions/github-script; Auto Release owns releases")
            script = str((step.get("with") or {}).get("script", ""))
            if "createRelease" in script or any(
                _creates_release(line) for line in _logical_lines(str(step.get("run", "")))
            ):
                errors.append(f"{path}: job {name!r} must not create releases; Auto Release owns release creation")


def _check_merge(job: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """The merge binds to the verified head and dispatches both post-merge
    gates on the immutable merge ref, never on the moving main tip. It also
    waits on the review gate and merges only when that gate clears."""
    permissions = job.get("permissions") or {}
    if permissions.get("actions") != "write":
        errors.append(f"{path}: merge must hold actions: write to dispatch the post-merge gates")
    needs_values = _needs_values(job.get("needs"))
    if not set(MERGE_JOB_NEEDS) <= needs_values:
        errors.append(f"{path}: merge must wait on wait-checks and review (needs {sorted(needs_values)!r})")
    merge_if = job.get("if")
    normalized = _normalize_condition(str(merge_if)) if merge_if is not None else ""
    if normalized != MERGE_JOB_CONDITION:
        errors.append(f"{path}: merge must run only when the review gate clears (got {normalized or 'missing if'!r})")
    steps = _steps(job)
    merge_index = next((i for i, step in enumerate(steps) if "gh pr merge" in str(step.get("run", ""))), None)
    if merge_index is None:
        errors.append(f"{path}: merge must merge the pull request (gh pr merge)")
        return
    merge_step = steps[merge_index]
    script = str(merge_step.get("run", ""))
    env = merge_step.get("env") or {}
    if env.get("HEAD_SHA") != "${{ needs.wait-checks.outputs.head_sha }}":
        errors.append(f"{path}: merge must bind HEAD_SHA to the verified head output")
    if env.get("REPO") != "${{ github.repository }}":
        errors.append(f"{path}: merge must set REPO from github.repository")
    errors.extend(f"{path}: merge must keep {fragment!r}" for fragment in MERGE_REQUIRED if fragment not in script)
    dispatch = "\n".join(str(step.get("run", "")) for step in steps[merge_index + 1 :])
    errors.extend(
        f"{path}: merge must dispatch the post-merge gates: {fragment!r}"
        for fragment in POST_MERGE_DISPATCH_REQUIRED
        if fragment not in dispatch
    )
    if POST_MERGE_DISPATCH_FORBIDDEN in dispatch:
        errors.append(f"{path}: post-merge dispatch must not target --ref main")


def _check_weekly_maintenance(path: Path, workflows_dir: Path, errors: list[str]) -> None:
    """The weekly gate's contracts: audit the upgrade, wait on named checks,
    bind the merge to the verified head, and dispatch the post-merge gates.
    Auto Release owns release creation; this workflow must not bypass it."""
    doc = _load_workflow(path)
    jobs = doc.get("jobs") or {}
    if "release" in jobs:
        errors.append(f"{path}: Auto Release owns release creation; weekly maintenance must not add a release job")
    _check_weekly_release_free(jobs, path, errors)
    prepare = _job(doc, "prepare", path, errors)
    _check_weekly_prepare(prepare, path, errors, _dependency_audit_reference(workflows_dir))
    wait = _job(doc, "wait-checks", path, errors)
    poll = _poll_script(wait, path, errors)
    _check_wait_checks(wait, path, errors, poll)
    _check_wait_check_deadlines(poll, path, errors)
    _check_gh_pr_queries(wait, path, errors, "wait-checks")
    merge = _job(doc, "merge", path, errors)
    _check_merge(merge, path, errors)
    _check_gh_pr_queries(merge, path, errors, "merge")
    _check_gate_coverage(path, poll, workflows_dir, errors)
    _check_gh_repo_context(doc, path, errors)


# --- version-bumper.yml ------------------------------------------------------


def _check_pr_code_leg(job: dict[Any, Any], name: str, path: Path, errors: list[str]) -> None:
    """The leg that resolves PR metadata holds no write permission and no
    persisted credential: a PR-supplied build backend must find nothing usable.
    The permission shape is exact, so an id-token or pull-requests write cannot
    ride along on the contents: read the rule once allowed."""
    permissions = job.get("permissions") or {}
    if permissions != {"contents": "read"}:
        errors.append(
            f"{path}: job {name!r} runs PR-controlled metadata resolution; "
            f"permissions must be exactly contents: read (got {permissions!r})"
        )
    if not job.get("timeout-minutes"):
        errors.append(f"{path}: job {name!r} must bound a hung dependency index or runner")
    checkouts = _checkout_steps(job)
    if not checkouts:
        errors.append(f"{path}: job {name!r} lost its checkout")
    errors.extend(
        f"{path}: job {name!r} must not leave a Git authorization where PR build backends run"
        for step in checkouts
        if (step.get("with") or {}).get("persist-credentials") is not False
    )


def _check_interpreter_isolation(runs: str, path: Path, errors: list[str]) -> None:
    """Every interpreter in the write leg runs isolated, on a trusted path.
    Lines are split into shell tokens, so any python/python3/python3.x
    invocation is judged on its own flags and script path — never on a
    substring. Comment lines run nothing and never reach the tokenizer:
    _logical_lines drops them before joining; an unparseable code line fails
    closed."""
    for line in _logical_lines(runs):
        try:
            tokens = shlex.split(line)
        except ValueError:
            errors.append(f"{path}: the write leg must run parsable shell commands ({line.strip()!r})")
            continue
        for index, token in enumerate(tokens):
            if not INTERPRETER_CALL_RE.fullmatch(token):
                continue
            flags = set(tokens[index + 1 : index + 3])
            if flags != {"-I", "-S"}:
                errors.append(f"{path}: the write leg must run every interpreter in isolated mode ({line.strip()!r})")
                break
            script = tokens[index + 3] if len(tokens) > index + 3 else ""
            if script not in TRUSTED_SCRIPTS:
                errors.append(f"{path}: the write leg may only run trusted scripts ({line.strip()!r})")
                break


# The write token's spellings, matched case-insensitively as env keys or as
# values: none may appear in any env mapping outside the single push step.
WRITE_TOKEN_ENV_TOKENS = ("gh_token", "github_token", "secrets.github_token", "github.token")


def _env_exposes_token(env: Any) -> bool:
    """Whether an env mapping spells the write token in any of its known
    forms — as a key (GH_TOKEN, GITHUB_TOKEN) or as a value
    (secrets.GITHUB_TOKEN, github.token). A mapping that is not a mapping
    fails closed: its meaning is unknowable, so it is treated as exposed."""
    if not isinstance(env, dict):
        return True
    for key, value in env.items():
        if str(key).casefold() in WRITE_TOKEN_ENV_TOKENS:
            return True
        if isinstance(value, str) and any(token in str(value).casefold() for token in WRITE_TOKEN_ENV_TOKENS):
            return True
    return False


def _check_push_isolation(job: dict[Any, Any], path: Path, errors: list[str], workflow_env: Any) -> None:
    """The write token lives in exactly one step: the push. No other step, the
    job's env, or the workflow's env may spell the write token in any of its
    known forms (GH_TOKEN, GITHUB_TOKEN, secrets.GITHUB_TOKEN, github.token)."""
    push_steps = [step for step in _steps(job) if "git push" in str(step.get("run", ""))]
    if len(push_steps) != 1:
        errors.append(f"{path}: the write leg must isolate the push in its own step")
        return
    push_step = push_steps[0]
    if "GH_TOKEN" not in (push_step.get("env") or {}):
        errors.append(f"{path}: the push step must hold the token")
    errors.extend(
        f"{path}: no step besides the push may expose the write token"
        for step in _steps(job)
        if step is not push_step and _env_exposes_token(step.get("env") or {})
    )
    if _env_exposes_token(job.get("env") or {}):
        errors.append(f"{path}: the job's env must not expose the write token outside the push step")
    if _env_exposes_token(workflow_env):
        errors.append(f"{path}: the workflow's env must not expose the write token")


def _check_write_leg(
    job: dict[Any, Any], name: str, path: Path, errors: list[str], workflow_env: dict[Any, Any]
) -> None:
    """The pushing leg is separate, trusted, and applies only the bumper's own
    files: it runs no PR code and regenerates from the trusted baseline."""
    if not job.get("timeout-minutes"):
        errors.append(f"{path}: job {name!r} must bound credential exposure on a hung runner")
    errors.extend(
        f"{path}: job {name!r} must not persist the write token into .git/config"
        for step in _checkout_steps(job)
        if (step.get("with") or {}).get("persist-credentials") is not False
    )
    runs = "\n".join(_step_scripts(job))
    errors.extend(f"{path}: the write leg must {fragment!r}" for fragment in WRITE_LEG_REQUIRED if fragment not in runs)
    errors.extend(
        f"{path}: the write leg must not run {fragment!r}" for fragment in WRITE_LEG_FORBIDDEN if fragment in runs
    )
    _check_interpreter_isolation(runs, path, errors)
    if runs.count(BAD_TYPES_PREFIX) != 2:
        errors.append(f"{path}: the write leg must require regular staged bump files before and after staging")
    _check_push_isolation(job, path, errors, workflow_env)


def _check_bump_inputs(doc: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """VERSION_BUMP_FILES is the single source for staging and validation, and
    stays in sync with version_sync's own file list."""
    declared = str((doc.get("env") or {}).get("VERSION_BUMP_FILES", "")).split()
    expected = [version_file.path for version_file in version_sync.VERSION_FILES] + ["uv.lock"]
    if declared != expected:
        errors.append(f"{path}: VERSION_BUMP_FILES must equal version_sync.VERSION_FILES plus uv.lock (got {declared})")
    compute = _job(doc, "compute-bump", path, errors)
    if not any('git add -- "${BUMP_FILES[@]}"' in script for script in _step_scripts(compute)):
        errors.append(f"{path}: compute-bump must stage from VERSION_BUMP_FILES")


def _check_bump_concurrency(doc: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """Bump runs serialise per PR and are never cancelled mid-push."""
    concurrency = doc.get("concurrency") or {}
    if concurrency.get("group") != "version-bumper-${{ github.event.pull_request.number }}":
        errors.append(f"{path}: bump runs must serialise per pull request")
    if concurrency.get("cancel-in-progress") is not False:
        errors.append(f"{path}: do not cancel a run in the middle of its push")


def _check_version_bumper(path: Path, errors: list[str]) -> None:
    """PR-controlled lock resolution stays read-only; exactly one trusted leg
    holds the write token, applies only the bumper's own patch, and runs no
    PR code (#964). The workflow-level permissions are exact, so an id-token
    or pull-requests write cannot leak in beside contents: read."""
    doc = _load_workflow(path)
    workflow_permissions = doc.get("permissions") or {}
    if workflow_permissions != {"contents": "read"}:
        errors.append(
            f"{path}: workflow-level permissions must be exactly contents: read (got {workflow_permissions!r})"
        )
    jobs = doc.get("jobs") or {}
    pr_code_legs = [
        name
        for name, job in jobs.items()
        if isinstance(job, dict) and any("uv lock" in str(step.get("run", "")) for step in _steps(job))
    ]
    if not pr_code_legs:
        errors.append(f"{path}: the version bumper lost the leg that re-locks after a version bump")
    for name in pr_code_legs:
        _check_pr_code_leg(jobs[name], name, path, errors)
    write_legs = [
        name
        for name, job in jobs.items()
        if isinstance(job, dict) and (job.get("permissions") or {}).get("contents") == "write"
    ]
    if len(write_legs) != 1:
        errors.append(f"{path}: exactly one leg may hold contents: write (found {len(write_legs)})")
    else:
        _check_write_leg(jobs[write_legs[0]], write_legs[0], path, errors, doc.get("env") or {})
    _check_bump_inputs(doc, path, errors)
    _check_bump_concurrency(doc, path, errors)


# --- auto-release.yml --------------------------------------------------------


def _check_auto_release_triggers(doc: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """Main releases stay gated on push runs; validation refs release through
    the post-merge gate, so both branch shapes must be watched."""
    workflow_run = _triggers(doc).get("workflow_run")
    if not isinstance(workflow_run, dict):
        errors.append(f"{path}: auto-release must trigger on workflow_run")
        return
    branches = workflow_run.get("branches") or []
    if "main" not in branches or "post-merge-validate/*" not in branches:
        errors.append(f"{path}: auto-release must watch main and post-merge-validate/* branches")


# The release job's whole condition, pinned: the main clause stays push-only
# on the main branch, and workflow_dispatch is only for post-merge validation
# refs. Comparing the normalized whole — not clause fragments — means no
# reordering, extra clause, or weakened comparison can smuggle a third path in.
EXPECTED_RELEASE_CONDITION = (
    "(github.event.workflow_run.conclusion == 'success' && "
    "github.event.workflow_run.head_branch == 'main' && "
    "github.event.workflow_run.event == 'push') || "
    "(github.event.workflow_run.event == 'workflow_dispatch' && "
    "startsWith(github.event.workflow_run.head_branch, 'post-merge-validate/'))"
)


def _check_release_condition(job: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """The main clause stays push-only; workflow_dispatch is only for
    post-merge validation refs. The normalized whole condition is compared
    against the pinned shape, so any edit fails closed."""
    normalized = _normalize_condition(str(job.get("if", "")))
    if normalized != EXPECTED_RELEASE_CONDITION:
        errors.append(
            f"{path}: the release condition must stay the pinned push/main and "
            f"post-merge-validate dispatch shape (got {normalized or 'missing if'!r})"
        )


def _check_ref_cleanup(steps: list[dict[Any, Any]], path: Path, errors: list[str]) -> None:
    """Cleanup runs even when the job failed and tolerates only the
    not-found case; a genuine delete failure must be logged."""
    cleanup = next((step for step in steps if step.get("name") == "Delete post-merge validation ref"), None)
    if cleanup is None:
        errors.append(f"{path}: auto-release must clean up the post-merge validation ref")
        return
    if "always()" not in str(cleanup.get("if", "")):
        errors.append(f"{path}: ref cleanup must run even when the job failed")
    cleanup_run = str(cleanup.get("run", ""))
    if "Reference does not exist" not in cleanup_run or "Not Found" not in cleanup_run:
        errors.append(f"{path}: ref cleanup must tolerate only the not-found case")
    if "|| true" in cleanup_run:
        errors.append(f"{path}: ref cleanup must log a genuine delete failure, not swallow it")


def _check_release_creation(steps: list[dict[Any, Any]], path: Path, errors: list[str]) -> None:
    """Release creation lives in exactly this workflow, stays idempotent, and
    targets the tested head SHA, never floating main. The createRelease call's
    own target_commitish argument is what is judged: a target_commitish
    spelling elsewhere in the script does not stand in for it, and any value
    that is not the tested-head variable fails closed."""
    create = next((step for step in steps if step.get("name") == CREATE_RELEASE_STEP), None)
    if create is None:
        errors.append(f"{path}: auto-release must create the release")
        return
    script = str((create.get("with") or {}).get("script", ""))
    if "getReleaseByTag" not in script:
        errors.append(f"{path}: release creation must stay idempotent (getReleaseByTag)")
    call = CREATE_RELEASE_CALL_RE.search(script)
    target = CREATE_RELEASE_TARGET_RE.search(call.group(1)) if call is not None else None
    if target is None or target.group(1) != "headSha":
        got = target.group(1) if target is not None else "no target_commitish"
        errors.append(f"{path}: the release must target the tested head, never floating main (got {got!r})")


# #1059: the release job's own contracts. Every checkout owns a distinct
# subdirectory — actions/checkout deletes the contents of its target when that
# target is not a git repository, so a checkout into the workspace root (or
# two checkouts sharing a directory) would delete the helper checkouts a later
# step still needs; targets are compared as normalized POSIX paths, so ``./``
# cannot hide the root target and ``../`` cannot leave the workspace. The
# label step consults the one shared policy CLI, with the fork/deleted-head
# short-circuit ahead of it (the fork flag reads back as "null" on a deleted
# head repository, so the full-name comparison is the eligible test), and it
# validates the decision's shape before deriving proceed; the version step
# extracts the tag through the workflow revision's helper against the release
# tree; and every downstream step gates on the label step's published proceed.
LABEL_POLICY_STEP = "Find merged PR and validate release labels"
VERSION_STEP = "Extract Project Version"
WORKFLOW_REF_HELPER = "workflow-ref/scripts/release_policy.py"
POLICY_EVALUATION = "release_policy.py evaluate"
HEAD_REPO_GUARD = 'if [ "$head_repo" != "$REPO" ]'
FORK_FLAG_PROBE = ".head.repo.fork"
FULL_NAME_PROBE = '.head.repo.full_name // ""'
INLINE_BUMP_EVALUATION = 'map(select(. == "bump-patch"'
DECISION_SHAPE_CHECK = (
    'jq -e \'type == "object" and (.valid | type == "boolean")'
    ' and (.errors | type == "array")'
    ' and ((.bump | type) == "string" or .bump == null)\''
)
PROCEED_DERIVATION = "proceed=$(printf"
VERSION_EXTRACTION = "workflow-ref/scripts/version_sync.py get"
RELEASE_TREE_ROOT = "--root release-tree"

# The label step's identity and termination contracts: ``id: pr`` keeps the
# proceed output reachable by the downstream gates; the fork short-circuit ends
# with exit 0 so an ineligible head never falls through to the policy helper;
# the unreadable-decision branch ends with exit 1 so a malformed policy never
# proceeds; the proceed derivation keeps the pinned predicate verbatim and
# publishes its result to $GITHUB_OUTPUT after deriving it.
LABEL_STEP_ID = "pr"
GUARD_TERMINATIONS = (
    (
        HEAD_REPO_GUARD,
        "exit 0",
        "the fork short-circuit must terminate with exit 0 inside its guard block",
    ),
    (
        DECISION_SHAPE_CHECK,
        "exit 1",
        "the unreadable-decision branch must terminate with exit 1 inside its guard block",
    ),
)
PROCEED_JQ_DERIVATION = (
    """proceed=$(printf '%s' "$policy" | jq -r 'if .valid and .bump != null then "true" else "false" end')"""
)
PROCEED_OUTPUT = 'echo "proceed=$proceed" >> "$GITHUB_OUTPUT"'

# Every downstream step gates on the label step's published proceed output: a
# step that runs without it could act on a malformed or no-bump decision.
PROCEED_GATE = "steps.pr.outputs.proceed == 'true'"
CREATE_RELEASE_STEP = "Generate Release Notes and Create Release"

# The helpers land before the steps that consume them; a missing step fails
# closed because the order cannot then be proven.
WORKFLOW_REF_CHECKOUT_STEP = "Checkout workflow revision (release helpers)"
RELEASE_TREE_CHECKOUT_STEP = "Checkout release tree"
STEP_ORDER_REQUIRED = (
    (WORKFLOW_REF_CHECKOUT_STEP, LABEL_POLICY_STEP),
    (WORKFLOW_REF_CHECKOUT_STEP, VERSION_STEP),
    (RELEASE_TREE_CHECKOUT_STEP, VERSION_STEP),
    (VERSION_STEP, CREATE_RELEASE_STEP),
)
DOWNSTREAM_GATE_STEPS = (RELEASE_TREE_CHECKOUT_STEP, VERSION_STEP, CREATE_RELEASE_STEP)

# The version step's verbatim tag extraction and its tag= output publication:
# a hardcoded tag or a dropped output write cannot ride along.
VERSION_ASSIGNMENT = 'TAG="v$(python3 workflow-ref/scripts/version_sync.py get --root release-tree)"'
VERSION_TAG_OUTPUT = 'echo "tag=$TAG" >> "$GITHUB_OUTPUT"'


def _appears_before(body: str, first: str, second: str) -> bool:
    """Whether ``first`` appears before ``second`` in ``body``; a missing
    fragment fails closed because the order cannot then be proven."""
    first_index = body.find(first)
    second_index = body.find(second)
    return first_index >= 0 and second_index >= 0 and first_index < second_index


def _guard_terminator(body: str, header: str) -> str | None:
    """The last statement line of the ``if``-style block whose opening line
    contains ``header`` — the first ``fi`` line after the header closes the
    block. The header is located in the script's code text, where comment lines
    are blanked: a commented-out header cannot anchor the search, so an
    unrelated ``exit`` elsewhere in the script cannot stand in for this guard's
    termination. Comments are not statements either: a commented-out ``exit``
    or ``fi`` cannot stand in for the block's real terminator, and a comment
    trailing a real one cannot mask it. The header's own line always
    contributes one statement, so the list is never empty. None when the
    header or its ``fi`` is missing, so the termination contract fails
    closed."""
    code = _code_text(body)
    index = code.find(header)
    if index < 0:
        return None
    rest = code[index:]
    close = re.search(r"^[ \t]*fi[ \t]*$", rest, re.MULTILINE)
    if close is None:
        return None
    statements = [line.strip() for line in rest[: close.start()].splitlines() if line.strip()]
    return statements[-1]


def _checkout_targets(job: dict[Any, Any]) -> list[str]:
    """Each checkout step's target the way actions/checkout resolves it: the
    ``with.path`` normalized as a POSIX path relative to the workspace root,
    defaulting to the root itself when the step declares no path."""
    return [posixpath.normpath(str((step.get("with") or {}).get("path") or ".")) for step in _checkout_steps(job)]


def _escapes_workspace(target: str) -> bool:
    """Whether a normalized checkout target leaves the workspace root: an
    absolute path or a ``..`` segment climbs out of it."""
    return target.startswith(("/", "../")) or target == ".."


def _check_auto_release_checkouts(job: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """Every checkout in the release job owns a distinct subdirectory and none
    targets or escapes the workspace root: a root checkout deletes the other
    checkouts' contents, since the root is not a git repository before the
    first checkout runs. Targets are compared as normalized POSIX paths, so
    ``./`` and ``.`` cannot hide the root target, ``./x`` cannot dodge a
    duplicate, and ``../`` cannot leave the workspace."""
    targets = _checkout_targets(job)
    if not targets:
        errors.append(f"{path}: the release job lost its checkouts")
        return
    if "." in targets:
        errors.append(f"{path}: a checkout targets the workspace root and would delete the other checkouts: {targets}")
    escapes = sorted(target for target in targets if _escapes_workspace(target))
    if escapes:
        errors.append(f"{path}: a checkout target escapes the workspace root: {escapes}")
    shared = sorted(target for target in targets if targets.count(target) > 1)
    if shared:
        errors.append(f"{path}: checkouts share a directory: {shared}")


def _check_auto_release_label_policy(job: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """The label step consults the one shared policy CLI — never restating the
    bump table inline — compares the head repository's full name (the fork
    flag reads back as "null" on a deleted head repository), short-circuits
    ineligible heads before the helper runs, and validates the decision's
    shape before deriving proceed: an unreadable decision must fail the job,
    not read as "no release"."""
    step = next((candidate for candidate in _steps(job) if candidate.get("name") == LABEL_POLICY_STEP), None)
    if step is None:
        errors.append(f"{path}: the release job lost its label-policy step")
        return
    body = str(step.get("run", ""))
    if WORKFLOW_REF_HELPER not in body:
        errors.append(f"{path}: the label step must evaluate labels through the shared policy CLI")
    if INLINE_BUMP_EVALUATION in "\n".join(_step_scripts(job)):
        errors.append(f"{path}: inline bump evaluation is banned; the shared policy CLI owns the decision")
    if FULL_NAME_PROBE not in body:
        errors.append(f"{path}: the label step must compare the head repository's full name")
    if FORK_FLAG_PROBE in body:
        errors.append(f'{path}: the fork flag reads back as "null" on a deleted head repository; compare the full name')
    if not _appears_before(body, HEAD_REPO_GUARD, POLICY_EVALUATION):
        errors.append(
            f"{path}: the label step must short-circuit ineligible head repositories before the policy helper"
        )
    if not _appears_before(body, DECISION_SHAPE_CHECK, PROCEED_DERIVATION):
        errors.append(f"{path}: the label step must validate the decision's shape before deriving proceed")
    _check_label_step_contract(step, body, path, errors)


def _check_label_step_contract(step: dict[Any, Any], body: str, path: Path, errors: list[str]) -> None:
    """The label step's identity and termination contracts: ``id: pr`` keeps
    the proceed output reachable by the downstream gates, the fork
    short-circuit ends with exit 0 so an ineligible head never falls through
    to the policy helper, the unreadable-decision branch ends with exit 1 so
    a malformed policy never proceeds, the proceed derivation keeps the
    pinned predicate verbatim, and the derived value is published to
    $GITHUB_OUTPUT after it is derived."""
    if step.get("id") != LABEL_STEP_ID:
        errors.append(f"{path}: the label step must keep id: pr so its proceed output is addressable")
    errors.extend(
        f"{path}: {message}"
        for header, terminator, message in GUARD_TERMINATIONS
        if _guard_terminator(body, header) != terminator
    )
    if PROCEED_JQ_DERIVATION not in body:
        errors.append(f"{path}: the proceed derivation must use the pinned .valid-and-.bump-null jq predicate")
    if not _appears_before(body, PROCEED_JQ_DERIVATION, PROCEED_OUTPUT):
        errors.append(f"{path}: the label step must publish the derived proceed to $GITHUB_OUTPUT")


def _check_auto_release_version_step(job: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """The version step extracts the tag through the workflow revision's
    helper against the release tree — verbatim, so a hardcoded tag cannot
    ride along — and publishes it as the tag= output the release creation
    consumes."""
    step = next((candidate for candidate in _steps(job) if candidate.get("name") == VERSION_STEP), None)
    if step is None:
        errors.append(f"{path}: the release job lost its version-extraction step")
        return
    body = str(step.get("run", ""))
    if VERSION_EXTRACTION not in body:
        errors.append(f"{path}: the version step must extract the tag through the workflow revision's helper")
    if RELEASE_TREE_ROOT not in body:
        errors.append(f"{path}: the version step must read the release tree's version")
    if VERSION_ASSIGNMENT not in body:
        errors.append(
            f"{path}: the version step must assign the tag verbatim from the helper's output, never hardcode it"
        )
    if VERSION_TAG_OUTPUT not in body:
        errors.append(f"{path}: the version step must publish its tag as the tag= output")


def _step_position(steps: list[dict[Any, Any]], name: str) -> int | None:
    """The index of the step named ``name``; None when the job does not define
    it, so an ordering contract cannot be proven and fails closed."""
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return index
    return None


def _ordering_holds(steps: list[dict[Any, Any]], earlier: str, later: str) -> bool:
    """Whether the step named ``earlier`` runs before the step named ``later``."""
    first = _step_position(steps, earlier)
    second = _step_position(steps, later)
    return first is not None and second is not None and first < second


def _check_auto_release_step_order(steps: list[dict[Any, Any]], path: Path, errors: list[str]) -> None:
    """The helpers land before the steps that consume them: the workflow-ref
    checkout precedes the label step and the version step, the release-tree
    checkout precedes the version step, and release creation follows version
    extraction. A missing step fails closed: the order cannot then be proven."""
    errors.extend(
        f"{path}: {earlier} must run before {later}"
        for earlier, later in STEP_ORDER_REQUIRED
        if not _ordering_holds(steps, earlier, later)
    )


def _check_downstream_proceed_gates(steps: list[dict[Any, Any]], path: Path, errors: list[str]) -> None:
    """Every downstream release step gates on the label step's published
    proceed output: a step that runs without it could act on a malformed or
    no-bump decision. A step the job lost is judged by the check that owns
    that step, so only present steps are gated here."""
    for name in DOWNSTREAM_GATE_STEPS:
        step = next((candidate for candidate in steps if candidate.get("name") == name), None)
        if step is None:
            continue
        if PROCEED_GATE not in str(step.get("if", "")):
            errors.append(f"{path}: {name} must gate on steps.pr.outputs.proceed == 'true'")


def _check_auto_release(path: Path, errors: list[str]) -> None:
    """Guards for single, post-merge-gated release ownership (#986) and the
    release job's checkout, label-policy, step-order, and proceed-gate
    contracts (#1059)."""
    doc = _load_workflow(path)
    _check_auto_release_triggers(doc, path, errors)
    job = _job(doc, "release", path, errors)
    _check_release_condition(job, path, errors)
    steps = _steps(job)
    if not steps:
        errors.append(f"{path}: the release job must gate before it releases")
        return
    gate_script = str(steps[0].get("run", ""))
    errors.extend(
        f"{path}: the release gate must {fragment!r}"
        for fragment in RELEASE_GATE_REQUIRED
        if fragment not in gate_script
    )
    _check_auto_release_checkouts(job, path, errors)
    _check_auto_release_label_policy(job, path, errors)
    _check_auto_release_version_step(job, path, errors)
    _check_auto_release_step_order(steps, path, errors)
    _check_downstream_proceed_gates(steps, path, errors)
    _check_ref_cleanup(steps, path, errors)
    _check_release_creation(steps, path, errors)


# --- version-guard.yml -------------------------------------------------------


def _check_baseline_checkout(
    baseline: dict[Any, Any], steps: list[dict[Any, Any]], path: Path, errors: list[str]
) -> None:
    """The baseline checkout pins main into main/, narrows to the scripts
    tree, never follows the event ref, and runs before Validate Labels."""
    if not str(baseline.get("uses", "")).startswith("actions/checkout@"):
        errors.append(f"{path}: the baseline checkout must use actions/checkout")
    checkout_with = baseline.get("with") or {}
    if checkout_with.get("ref") != "main" or checkout_with.get("path") != "main":
        errors.append(f"{path}: the baseline checkout must pin main into main/")
    if checkout_with.get("sparse-checkout") != "scripts":
        errors.append(f"{path}: the baseline checkout must narrow to the scripts tree")
    if "${{ github.ref" in yaml.safe_dump(baseline):
        errors.append(f"{path}: the baseline checkout must not follow the event ref")
    names = [str(step.get("name", "")) for step in steps]
    if names.index(BASELINE_CHECKOUT_STEP) >= names.index("Validate Labels"):
        errors.append(f"{path}: the baseline checkout must run before Validate Labels")


def _check_version_guard(path: Path, errors: list[str]) -> None:
    """The label policy is read from the baseline main checkout, never the PR
    tree, under strict shell options (#1059). Both the baseline checkout and
    Validate Labels carry a pinned step-level ``if``: setting either to
    ``false`` (or dropping it) would silently disable the guard, so the
    condition is compared, not merely present."""
    doc = _load_workflow(path)
    job = _job(doc, "check-labels", path, errors)
    if (job.get("permissions") or {}) != {"contents": "read", "pull-requests": "read"}:
        errors.append(f"{path}: check-labels must hold exactly contents: read and pull-requests: read")
    steps = _steps(job)
    baseline = next((step for step in steps if step.get("name") == BASELINE_CHECKOUT_STEP), None)
    validate = next((step for step in steps if step.get("name") == "Validate Labels"), None)
    if baseline is None or validate is None:
        errors.append(f"{path}: check-labels must check out the baseline before Validate Labels")
        return
    for label, step in (("the baseline checkout", baseline), ("Validate Labels", validate)):
        if _normalize_condition(str(step.get("if", ""))) != GUARD_STEP_CONDITION:
            errors.append(f"{path}: {label} must run for PR events (if: {GUARD_STEP_CONDITION!r})")
    _check_baseline_checkout(baseline, steps, path, errors)
    body = str(validate.get("run", ""))
    lines = body.splitlines()
    if not lines or lines[0].strip() != "set -euo pipefail":
        errors.append(f"{path}: Validate Labels must run under set -euo pipefail")
    errors.extend(
        f"{path}: Validate Labels must {fragment!r}" for fragment in LABEL_POLICY_REQUIRED if fragment not in body
    )


# --- e2e-container.yml concurrency ------------------------------------------


def _check_e2e_queue(doc: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """The live suite serializes repo-wide on one queue: queued, never
    cancelled, because cancellation can leak profiles and gate main's run."""
    concurrency = doc.get("concurrency") or {}
    if concurrency.get("group") != LIVE_API_GROUP:
        errors.append(f"{path}: the E2E workflow must hold the {LIVE_API_GROUP} concurrency group")
    if concurrency.get("queue") != "max":
        errors.append(f"{path}: the E2E queue must be max so pending runs queue instead of being superseded")
    if concurrency.get("cancel-in-progress") is not False:
        errors.append(f"{path}: the E2E workflow must never cancel a suite in progress")


def _check_e2e_job(job: dict[Any, Any], path: Path, errors: list[str], workflow_permissions: dict[Any, Any]) -> None:
    """The matrix job relies on the workflow queue: no lease, no environment
    reviewer, no step timeouts, no write permission, bounded at 120 minutes.
    A job without its own permissions mapping inherits the workflow-level
    mapping, so the resolved shape is what gets judged — and any write scope
    at all fails, not just contents: write."""
    if "concurrency" in job:
        errors.append(f"{path}: the E2E job must rely on the workflow-level queue")
    if (job.get("strategy") or {}).get("max-parallel") != 1:
        errors.append(f"{path}: the E2E matrix must serialize the image variants")
    if "environment" in job:
        errors.append(f"{path}: the E2E job must not gate on an environment reviewer")
    if job.get("timeout-minutes") != 120:
        errors.append(f"{path}: the E2E job must bound a hung suite at 120 minutes")
    for step in _steps(job):
        if "timeout-minutes" in step:
            errors.append(f"{path}: a step timeout would SIGTERM the suite past its profile teardown")
        if "live_api_lock" in str(step.get("run", "")):
            errors.append(f"{path}: the live suite runs under the queue without a lease")
    resolved = job.get("permissions") or workflow_permissions
    write_scopes = sorted(scope for scope, value in resolved.items() if value != "read")
    if write_scopes:
        errors.append(f"{path}: the E2E job must not hold any write permission (found {write_scopes})")


def _check_e2e_concurrency(workflows_dir: Path, errors: list[str]) -> None:
    """Only the E2E workflow holds the live-API concurrency group: a borrowed
    group would couple two suites' queues. The comparison is case-insensitive
    and spans both workflow-file extensions, so a restyled or renamed borrow
    cannot slip past."""
    path = workflows_dir / "e2e-container.yml"
    doc = _load_workflow(path)
    workflow_permissions = doc.get("permissions")
    if not isinstance(workflow_permissions, dict):
        workflow_permissions = {}
    _check_e2e_queue(doc, path, errors)
    _check_e2e_job(_job(doc, "e2e", path, errors), path, errors, workflow_permissions)
    wanted = LIVE_API_GROUP.casefold()
    for other in _workflow_files(workflows_dir):
        if other == path:
            continue
        other_doc = _load_workflow(other)
        if _concurrency_group(other_doc).casefold() == wanted:
            errors.append(f"{other}: must not share the E2E concurrency group")
        for name, job in (other_doc.get("jobs") or {}).items():
            if isinstance(job, dict) and _concurrency_group(job).casefold() == wanted:
                errors.append(f"{other}: job {name!r} must not share the E2E concurrency group")


# --- e2e-container.yml step contracts ---------------------------------------

# SEC-5/SEC-7: the live suite's credential reaches the runner only through the
# step environment — a command-line secret is readable by anything that can
# see /proc/<pid>/cmdline — while the /health probe's deliberately fake key
# stays on its command line and holds no secret, inheriting none through any
# env mapping. The live container runs the data-bearing plot profile on the
# write denylist, the way the actor harness protects it.
E2E_LIVE_RUN_STEP = "Run E2E validation"
E2E_HEALTH_RUN_STEP = "Validate /health"
E2E_LIVE_START_STEP = "Start MCP Server Container"
# The health probe's deliberately fake credential, verbatim: the probe must run
# with this literal as a real ``--api-key`` argument and nothing that references
# the real secret. It is judged as shell tokens, so an inline comment spelling
# the pairing out is documentation and never an argument.
HEALTH_FAKE_KEY = "e2e-invalid-key-not-a-real-credential"
PLOT_PROTECT_FRAGMENT = 'NEXTDNS_PROTECTED_PROFILES="${NEXTDNS_PLOT_PROFILE}"'
PLOT_GUARD_FRAGMENT = 'if [ -n "${NEXTDNS_PLOT_PROFILE}" ]'
# The protected-env array the live container's start helper must forward: the
# plot profile's write denylist only reaches the container through it.
PROTECTED_ENV_ARGS = '${PROTECTED_ENV[@]+"${PROTECTED_ENV[@]}"}'

# WORK-508: all three container starts delegate detach, port mapping, and the
# readiness wait to scripts/start_container.sh, so the three starts cannot
# drift between copies. Each contract pins the step's name prefix, its
# container name and port, and the env assignments the helper must receive.
E2E_START_HELPER = "bash scripts/start_container.sh"
E2E_MATRIX_IMAGE = '"nextdns-mcp:${{ matrix.variant }}"'
E2E_START_CONTRACTS = (
    (
        E2E_LIVE_START_STEP,
        "nextdns-container-e2e 8000",
        (
            "NEXTDNS_API_KEY=${NEXTDNS_API_KEY}",
            'NEXTDNS_READABLE_PROFILES="ALL"',
            'NEXTDNS_WRITABLE_PROFILES="ALL"',
            'NEXTDNS_TOOL_SEARCH="off"',
            'MCP_TRANSPORT="http"',
            'MCP_HOST="0.0.0.0"',
            'MCP_PORT="8000"',
        ),
    ),
    (
        "Start container with an invalid credential",
        "nextdns-container-e2e-health 8001",
        (
            "NEXTDNS_API_KEY=e2e-invalid-key-not-a-real-credential",
            'NEXTDNS_READABLE_PROFILES="ALL"',
            'MCP_TRANSPORT="http"',
            'MCP_HOST="0.0.0.0"',
            'MCP_PORT="8000"',
        ),
    ),
    (
        "Start container with generative UI enabled",
        "nextdns-container-e2e-prefab 8002",
        (
            "NEXTDNS_API_KEY=e2e-invalid-key-not-a-real-credential",
            'NEXTDNS_GENERATIVE_UI="on"',
            'NEXTDNS_TOOL_SEARCH="off"',
            'MCP_TRANSPORT="http"',
            'MCP_HOST="0.0.0.0"',
            'MCP_PORT="8000"',
        ),
    ),
)
E2E_START_FORBIDDEN = ("docker run", "wait_for_container_ready")


def _step_named_with_prefix(steps: list[dict[Any, Any]], prefix: str) -> dict[Any, Any] | None:
    """The first step whose name starts with ``prefix`` — step names carry the
    matrix variant suffix — or None when no step does."""
    return next((step for step in steps if str(step.get("name", "")).startswith(prefix)), None)


def _step_env(step: dict[Any, Any]) -> dict[Any, Any]:
    """The step's env mapping; anything that is not a mapping reads as empty,
    the same shape the workflow-level checks above use."""
    return _env_mapping(step.get("env"))


def _env_mapping(node: Any) -> dict[Any, Any]:
    """A node as an env mapping; anything that is not a mapping reads as empty."""
    return node if isinstance(node, dict) else {}


def _merged_step_env(job: dict[Any, Any], workflow_env: Any, step: dict[Any, Any]) -> dict[Any, Any]:
    """The env mappings the step actually runs under, merged in GitHub's
    resolution order — workflow-level, then job-level, then step-level — so a
    later level's key wins and an inherited alias cannot hide."""
    merged: dict[Any, Any] = {}
    for source in (workflow_env, job.get("env"), step.get("env")):
        merged.update(_env_mapping(source))
    return merged


def _code_lines(script: str) -> list[str]:
    """The script's lines with shell comments dropped: a comment naming the
    secret is documentation, not a reference, and must not trip the checks
    that judge real code."""
    return [line for line in script.splitlines() if not line.lstrip().startswith("#")]


def _secret_reference(line: str) -> bool:
    """Whether a line references the real credential: the NEXTDNS_API_KEY
    variable or a secrets context."""
    return "NEXTDNS_API_KEY" in line or "secrets." in line


def _passes_secret_on_cli(script: str) -> bool:
    """Whether the script passes the real credential on a command line: a
    --api-key flag line that references it. A secret in argv is readable by
    anything that can see /proc/<pid>/cmdline, in any quoting or = form. Bash
    removes ``\\<newline>`` with *no* whitespace at all — inside a word or a
    quote included — so ``--api-`` + newline + ``key`` and ``$NEXTDNS_`` +
    newline + ``API_KEY`` are one argument, and a space-joined reading of the
    same script misses both. Both readings are judged, the continuation-joined
    lines and the raw splice, so neither the wrap nor a comment can hide the
    pairing; splicing only ever adds a candidate line, never removes one."""
    views = (*_logical_lines(script), *_logical_lines(_splice_continuations(script)))
    return any("--api-key" in line and _secret_reference(line) for line in views)


def _references_secret(script: str) -> bool:
    """Whether the script references the real credential — the
    NEXTDNS_API_KEY variable or a secrets context — on any line that is not
    a comment."""
    return any(_secret_reference(line) for line in _code_lines(script))


def _health_env_leaks(merged: dict[Any, Any]) -> bool:
    """Whether the health probe's merged env hands it a real credential: a
    NEXTDNS_API_KEY variable of any value, or any variable whose value
    references a secrets context."""
    return any(key == "NEXTDNS_API_KEY" or "secrets." in str(value) for key, value in merged.items())


def _carries_health_fake_key(line: str) -> bool:
    """Whether one logical line really passes the probe's deliberately fake
    credential on its command line: shlex tokenizes the line with comments
    dropped, and only a real ``--api-key`` argument *immediately* followed by
    the fake literal counts. An inline ``# --api-key "..."`` note is
    documentation and never an argument, a flag with no value at all is not the
    probe's credential, and a line bash cannot parse fails closed."""
    try:
        tokens = shlex.split(line, comments=True)
    except ValueError:
        return False
    return any(
        token == "--api-key" and index + 1 < len(tokens) and tokens[index + 1] == HEALTH_FAKE_KEY
        for index, token in enumerate(tokens)
    )


def _check_health_probe(
    health: dict[Any, Any], job: dict[Any, Any], workflow_env: Any, path: Path, errors: list[str]
) -> None:
    """The /health probe stays credential-free: it runs with the fake literal
    key as a real command-line argument, references neither the secret's
    variable nor a secrets context in its script, and inherits no env mapping —
    workflow, job, or step level — that could hand it the real credential. The
    probe's command line is read as bash splices it, so the fake key is judged
    on real argument tokens rather than on a substring of a wrapped line."""
    body = str(health.get("run", ""))
    if not any(_carries_health_fake_key(line) for line in _logical_lines(_splice_continuations(body))):
        errors.append(f"{path}: the /health probe must run with its fake literal credential")
    if _references_secret(body):
        errors.append(f"{path}: the /health probe must not reference the real secret in its run body")
    if _health_env_leaks(_merged_step_env(job, workflow_env, health)):
        errors.append(f"{path}: the /health probe must not inherit the real secret through any env mapping")


def _check_live_start_protection(body: str, path: Path, errors: list[str]) -> None:
    """The plot profile's write denylist must actually reach the container:
    the denylist fragments are present, the NEXTDNS_PLOT_PROFILE guard
    precedes the shared start helper's invocation, and the invocation — joined
    across its backslash continuations — forwards ${PROTECTED_ENV[@]+...} in
    its arguments."""
    errors.extend(
        f"{path}: the live container must deny writes to the plot profile (missing {fragment!r})"
        for fragment in (PLOT_PROTECT_FRAGMENT, PLOT_GUARD_FRAGMENT)
        if fragment not in body
    )
    if not _appears_before(body, PLOT_GUARD_FRAGMENT, E2E_START_HELPER):
        errors.append(f"{path}: the plot-profile guard must precede the live container's start helper invocation")
    starts = [line for line in _logical_lines(body) if E2E_START_HELPER in line]
    if not starts or not all(PROTECTED_ENV_ARGS in line for line in starts):
        errors.append(f"{path}: the live container's start helper must forward the protected env array")


def _check_e2e_secrets(job: dict[Any, Any], workflow_env: Any, path: Path, errors: list[str]) -> None:
    """SEC-5/SEC-7: the live credential reaches the runner through the step
    environment only, the /health probe's fake literal credential stays off
    the secret and on its command line, and the live container runs the
    data-bearing plot profile on the write denylist."""
    steps = _steps(job)
    live = _step_named_with_prefix(steps, E2E_LIVE_RUN_STEP)
    health = _step_named_with_prefix(steps, E2E_HEALTH_RUN_STEP)
    live_start = _step_named_with_prefix(steps, E2E_LIVE_START_STEP)
    if live is None or health is None or live_start is None:
        errors.append(f"{path}: the E2E job lost its live-suite, /health-probe, or live-container step")
        return
    if _passes_secret_on_cli(str(live.get("run", ""))):
        errors.append(f"{path}: the live suite must not put the real credential on the command line")
    if "NEXTDNS_API_KEY" not in _step_env(live):
        errors.append(f"{path}: the live suite must receive NEXTDNS_API_KEY through its step env")
    _check_health_probe(health, job, workflow_env, path, errors)
    if "NEXTDNS_PLOT_PROFILE" not in _step_env(live_start):
        errors.append(f"{path}: the live container must receive NEXTDNS_PLOT_PROFILE through its step env")
    _check_live_start_protection(str(live_start.get("run", "")), path, errors)


def _check_e2e_start_step(
    step: dict[Any, Any], prefix: str, name_and_port: str, assignments: tuple[str, ...], path: Path, errors: list[str]
) -> None:
    """One container start delegates everything to the shared helper: the
    matrix image, its own name and port, and the helper's env assignments —
    never a private docker run block or readiness wait that could drift."""
    body = str(step.get("run", ""))
    if E2E_START_HELPER not in body:
        errors.append(f"{path}: {prefix} must use the shared start helper")
    if E2E_MATRIX_IMAGE not in body:
        errors.append(f"{path}: {prefix} lost the matrix image")
    if name_and_port not in body:
        errors.append(f"{path}: {prefix} lost its container name/port {name_and_port!r}")
    errors.extend(
        f"{path}: {prefix} lost env assignment {assignment!r}" for assignment in assignments if assignment not in body
    )
    errors.extend(
        f"{path}: {prefix} must delegate {banned} to the shared start helper"
        for banned in E2E_START_FORBIDDEN
        if banned in body
    )


def _check_e2e_start_helpers(job: dict[Any, Any], path: Path, errors: list[str]) -> None:
    """WORK-508: all three container starts delegate startup and readiness to
    one helper; a start that drifted back to its own docker run block or
    readiness wait fails here."""
    steps = _steps(job)
    for prefix, name_and_port, assignments in E2E_START_CONTRACTS:
        step = _step_named_with_prefix(steps, prefix)
        if step is None:
            errors.append(f"{path}: the E2E job lost its {prefix!r} start step")
            continue
        _check_e2e_start_step(step, prefix, name_and_port, assignments, path, errors)


def _check_e2e_container(workflows_dir: Path, errors: list[str]) -> None:
    """The E2E job's step contracts: SEC-5/SEC-7 credential handling and
    WORK-508's shared start delegation. Loaded independently of the queue scan
    so a workflow edit cannot hide behind the concurrency rules."""
    path = workflows_dir / "e2e-container.yml"
    doc = _load_workflow(path)
    job = _job(doc, "e2e", path, errors)
    _check_e2e_secrets(job, doc.get("env"), path, errors)
    _check_e2e_start_helpers(job, path, errors)


def _check_pr_concurrency_shape(concurrency: Any, path: Path, errors: list[str]) -> None:
    """One PR-check workflow's concurrency shape: no key at all is fine, the
    bare string shorthand carries no cancel policy and fails closed, a mapping
    must be ref-scoped and cancel only superseded PR runs, and any other shape
    is rejected."""
    if concurrency is None:
        return
    if isinstance(concurrency, str):
        errors.append(f"{path}: concurrency shorthand cannot cancel PR runs alone; use a mapping")
        if "github.ref" not in concurrency:
            errors.append(f"{path}: concurrency must be scoped to the branch or PR ref")
        return
    if isinstance(concurrency, dict):
        if "github.ref" not in str(concurrency.get("group", "")):
            errors.append(f"{path}: concurrency must be scoped to the branch or PR ref")
        cancel = concurrency.get("cancel-in-progress")
        if cancel is True:
            errors.append(f"{path}: bare cancel-in-progress: true would cancel non-PR evidence runs too")
        elif cancel != PULL_REQUEST_ONLY_CANCEL:
            errors.append(f"{path}: concurrency must cancel superseded PR runs without cancelling non-PR evidence")
        return
    errors.append(f"{path}: concurrency must be a group string or a mapping")


def _check_pr_check_concurrency(workflows_dir: Path, errors: list[str]) -> None:
    """PR-check workflows must never hold a repo-wide lock: any group is
    ref-scoped, only PR runs cancel superseded ones, and no job locks. The
    cancel policy is uniform across the whole list — version-guard included —
    and the bare string shorthand carries no cancel policy at all, so it is
    rejected outright instead of being skipped."""
    for name in PR_CHECK_WORKFLOWS:
        path = workflows_dir / name
        doc = _load_workflow(path)
        _check_pr_concurrency_shape(doc.get("concurrency"), path, errors)
        for job_name, job in (doc.get("jobs") or {}).items():
            if isinstance(job, dict) and "concurrency" in job:
                errors.append(f"{path}: job {job_name!r} should run concurrently")


# --- repo root ---------------------------------------------------------------


def _dockerfile_instructions(text: str) -> tuple[list[str], bool]:
    """The Dockerfile's logical instructions, read the way Docker's own parser
    reads them, and whether the file ends mid-instruction. Full-line comments
    and blank lines are dropped *before* backslash continuations are joined, so
    a ``#`` line inside a continued instruction is documentation and never an
    argument, and every instruction is one string, so a directive matches only
    at its own start: a continued ``RUN echo \\`` cannot smuggle in a ``COPY``,
    ``ENV``, or ``USER`` by spelling one out on its continuation. A trailing
    ``\\`` at end of file leaves an unterminated buffer that Docker itself
    refuses to build: the buffer is dropped here and the flag is reported by
    ``_check_dockerfile_terminator``, never read as a completed instruction
    that would fail open. The flag is an explicit boolean, not ``bool(buffer)``:
    a bare ``\\`` line collapses the buffer to empty, and that must still
    report mid-instruction instead of failing open."""
    instructions: list[str] = []
    buffer = ""
    dangling = False
    for line in text.splitlines():
        if COMMENT_LINE_RE.match(line) or not line.strip():
            continue
        buffer = f"{buffer} {line.strip()}" if buffer else line.strip()
        if buffer.endswith("\\"):
            dangling = True
            buffer = buffer[:-1].rstrip()
            continue
        instructions.append(buffer)
        buffer = ""
        dangling = False
    return instructions, dangling


def _check_dockerfile_terminator(repo_root: Path, errors: list[str]) -> None:
    """A shipped image definition must not end mid-instruction: a trailing
    ``\\`` at end of file is an unterminated continuation Docker itself refuses
    to build, and reading the truncated buffer as a completed instruction would
    fail open. The parser drops that buffer; this check reports it."""
    for name in ("Dockerfile", "Dockerfile.alpine"):
        path = repo_root / name
        if not path.is_file():
            continue
        _, dangling = _dockerfile_instructions(path.read_text(encoding="utf-8"))
        if dangling:
            errors.append(f"{path}: ends with an unterminated backslash continuation")


def _image_environment(dockerfile: Path) -> dict[str, str]:
    """Return the ``KEY=VALUE`` environment the *final* runtime stage inherits:
    every ``FROM`` resets the accumulated map, so a builder stage's ``ENV`` can
    never stand in for the runtime image's contract. The instructions are
    Docker's own logical ones — indentation, tabs, and lowercase spellings are
    the same instruction, a continuation joins into one, and a comment is
    neither a reset nor an assignment."""
    pairs: dict[str, str] = {}
    instructions, _ = _dockerfile_instructions(dockerfile.read_text(encoding="utf-8"))
    for instruction in instructions:
        if FROM_DIRECTIVE_RE.match(instruction):
            pairs.clear()
        match = ENV_DIRECTIVE_RE.match(instruction)
        if match is not None:
            for entry in instruction[match.end() :].split():
                key, _, value = entry.partition("=")
                pairs[key] = value
    return pairs


def _check_image_environment(repo_root: Path, errors: list[str]) -> None:
    """The shipped images' own environment must turn the origin guard on and
    bundle the renderer — image contract, not operator opt-in."""
    for name in ("Dockerfile", "Dockerfile.alpine"):
        path = repo_root / name
        if not path.is_file():
            errors.append(f"{path}:1: the shipped image definition is missing")
            continue
        environment = _image_environment(path)
        for key, expected in IMAGE_ENV_REQUIRED.items():
            if environment.get(key) != expected:
                errors.append(f"{path}: {key} must be {expected!r} in the image environment")


def _check_dockerfile_layer_order(repo_root: Path, errors: list[str]) -> None:
    """WORK-645: the runtime stage's own layer order — the Deno layer, then
    ``COPY src/``, then the unprivileged ``USER`` switch — keeps src edits from
    invalidating the Deno layer's cache and keeps the root build steps ahead of
    the unprivileged runtime. The scan reads only the final stage, the same
    boundary ``_check_runtime_user`` uses: a builder or pre-bake stage's
    ``COPY src/`` is a build step, so it can neither stand in for the runtime's
    nor mask its absence. The markers are matched against logical instructions
    at an instruction's own start, so a marker that exists only as a comment,
    or only inside a continued ``RUN``, fails closed; a missing file is already
    reported by the environment check above."""
    for name in ("Dockerfile", "Dockerfile.alpine"):
        path = repo_root / name
        if not path.is_file():
            continue
        instructions = _runtime_stage_instructions(path.read_text(encoding="utf-8"))
        deno = _marker_line(instructions, DENO_LAYER_MARKER[name])
        src = _marker_line(instructions, SRC_COPY_MARKER)
        user = _marker_line(instructions, USER_SWITCH_MARKER[name])
        if deno is None or src is None or user is None or not (deno < src < user):
            errors.append(f"{path}: the Deno layer must be installed before COPY src/ and both before the USER switch")


def _runtime_stage_instructions(text: str) -> list[str]:
    """The runtime stage's own instructions — everything after the final ``FROM``
    instruction — or [] when the definition has no ``FROM`` at all, so every
    contract below fails closed. The boundary is Docker's own logical boundary:
    indentation, tabs, and lowercase spellings are the same instruction, a
    continuation joins into one, and a commented-out ``FROM`` neither starts a
    stage nor ends one."""
    instructions, _ = _dockerfile_instructions(text)
    starts = [index for index, instruction in enumerate(instructions) if FROM_DIRECTIVE_RE.match(instruction)]
    if not starts:
        return []
    return instructions[starts[-1] + 1 :]


def _runtime_user_switch(instructions: list[str]) -> tuple[int, str] | None:
    """The runtime stage's effective ``USER`` switch — the position and principal
    of its last ``USER`` instruction — or None when the stage declares none, so
    the unprivileged-user contract fails closed. The instructions are already
    logical, so the principal is what counts and not the spelling: a numeric
    UID, a ``:group`` suffix, tabs, and lowercase are the same switch, and a
    ``USER`` spelled out inside a continued ``RUN`` is an argument, never a
    switch. An argument Docker cannot read — ``appuser#comment``, a second
    word, or no argument at all — is itself the principal, so a trailing
    malformed directive overrides an earlier valid one and fails closed instead
    of being skipped."""
    positions: list[tuple[int, str]] = []
    for index, instruction in enumerate(instructions):
        match = USER_INSTRUCTION_RE.match(instruction)
        if match is None:
            continue
        raw = (match.group(1) or "").strip()
        argument = USER_ARGUMENT_RE.match(raw)
        if argument is None:
            positions.append((index, raw))
        else:
            positions.append((index, argument.group(1).split(":", 1)[0]))
    return positions[-1] if positions else None


def _marker_line(instructions: list[str], marker: str) -> int | None:
    """The position of the first instruction that *starts with* ``marker``, or
    None when no instruction does. Anchoring at the instruction's own start is
    what makes the marker a layer rather than a word: a continued ``RUN echo``
    whose continuation spells out ``COPY src/ /app/src/`` is a ``RUN``, never a
    ``COPY``."""
    return next((index for index, instruction in enumerate(instructions) if instruction.startswith(marker)), None)


def _check_runtime_user(repo_root: Path, errors: list[str]) -> None:
    """The runtime image must not run as root: the runtime stage (after the
    final FROM) declares USER instructions, and its effective final one is the
    unprivileged appuser — a later USER root or a dropped instruction fails
    closed — and that switch comes after the Deno layer and the src copy, so
    the build's root layers precede the unprivileged runtime."""
    for name in ("Dockerfile", "Dockerfile.alpine"):
        path = repo_root / name
        if not path.is_file():
            continue
        instructions = _runtime_stage_instructions(path.read_text(encoding="utf-8"))
        switch = _runtime_user_switch(instructions)
        if switch is None or switch[1] != RUNTIME_USER:
            errors.append(f"{path}: the runtime stage must end as the unprivileged {RUNTIME_USER} user")
            continue
        deno = _marker_line(instructions, DENO_LAYER_MARKER[name])
        src = _marker_line(instructions, SRC_COPY_MARKER)
        if deno is None or src is None or not (deno < src < switch[0]):
            errors.append(f"{path}: the {RUNTIME_USER} switch must come after the Deno layer and COPY src/")


def _check_ignore_hygiene(repo_root: Path, errors: list[str]) -> None:
    """#416/.worktrees, #594/artifacts, and #1023/base-record stay out of git
    and the image build context; a ``!artifacts/`` negation below an excluded
    directory is inert config, so the rule declares none."""
    gitignore = _read_text(repo_root / ".gitignore").splitlines()
    errors.extend(
        f"{repo_root / '.gitignore'}: must ignore {entry}"
        for entry in (".worktrees/", "base-record/", "artifacts/")
        if entry not in gitignore
    )
    errors.extend(
        f"{repo_root / '.gitignore'}: must not re-include artifacts/ (a negation below an excluded directory is inert)"
        for line in gitignore
        if line.startswith("!artifacts/")
    )
    dockerignore = _read_text(repo_root / ".dockerignore").splitlines()
    errors.extend(
        f"{repo_root / '.dockerignore'}: must ignore {entry}"
        for entry in (".worktrees/", "base-record/")
        if entry not in dockerignore
    )


def _check_ruff_excludes(repo_root: Path, errors: list[str]) -> None:
    """Worktrees stay out of ruff's view so a stale tree cannot mask lint."""
    path = repo_root / "pyproject.toml"
    if not path.is_file():
        errors.append(f"{path}:1: pyproject.toml is missing")
        return
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    ruff = (data.get("tool") or {}).get("ruff") or {}
    if ".worktrees" not in (ruff.get("extend-exclude") or []):
        errors.append(f"{path}: tool.ruff.extend-exclude must contain .worktrees")


def _check_env_example(repo_root: Path, errors: list[str]) -> None:
    """The documented API base stays discoverable from the example env file."""
    if "# NEXTDNS_API_BASE=https://api.nextdns.io" not in _read_text(repo_root / ".env.example"):
        errors.append(f"{repo_root / '.env.example'}: must document # NEXTDNS_API_BASE=https://api.nextdns.io")


def check_repo(repo_root: Path) -> list[str]:
    """Return invariant violations in the repository root's shipped files."""
    errors: list[str] = []
    _check_dockerfile_terminator(repo_root, errors)
    _check_image_environment(repo_root, errors)
    _check_dockerfile_layer_order(repo_root, errors)
    _check_runtime_user(repo_root, errors)
    _check_ignore_hygiene(repo_root, errors)
    _check_ruff_excludes(repo_root, errors)
    _check_env_example(repo_root, errors)
    return errors


# --- entry points ------------------------------------------------------------


def check_workflows(root: Path) -> list[str]:
    """Return a list of security invariant violations under ``root`` (``.github``)."""
    errors: list[str] = []
    workflows_dir = root / "workflows"
    docker_publish_seen = False

    for path in sorted((*root.rglob("*.yml"), *root.rglob("*.yaml"))):
        node = yaml.compose(path.read_text(encoding="utf-8"))
        if node is None:
            continue
        _walk_yaml(node, path, errors)
        if path.parent != workflows_dir:
            continue
        top = _as_map(node)
        if "permissions" not in top:
            errors.append(f"{path}:1: missing top-level permissions block (got {sorted(top)!r})")
        if path.stem == "docker-publish":
            docker_publish_seen = True
            _check_docker_publish(path, top, errors)

    if not docker_publish_seen:
        errors.append(
            f"{workflows_dir / 'docker-publish.{yml,yaml}'}:1: "
            "docker-publish workflow is missing; fork-gate invariant cannot be verified"
        )

    _check_required_workflows(workflows_dir, errors)
    _check_checkout_credentials(workflows_dir, errors)
    _check_weekly_maintenance(workflows_dir / "weekly-maintenance.yml", workflows_dir, errors)
    _check_version_bumper(workflows_dir / "version-bumper.yml", errors)
    _check_auto_release(workflows_dir / "auto-release.yml", errors)
    _check_version_guard(workflows_dir / "version-guard.yml", errors)
    _check_e2e_concurrency(workflows_dir, errors)
    _check_e2e_container(workflows_dir, errors)
    _check_pr_check_concurrency(workflows_dir, errors)
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(".github"),
        help="Path to the .github directory (default: .github)",
    )
    args = parser.parse_args(argv)
    errors = check_workflows(args.root) + check_repo(args.root.parent)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Workflow security invariants passed.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    # Script entry point; main() is tested in-process.
    raise SystemExit(main())
