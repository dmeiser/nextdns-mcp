# AGENT.md — Rules and behaviors for AI agents

This file contains repository-specific agent rules. Agents should follow these when making changes.

## CRITICAL GIT RULES

- **NEVER push directly to main branch** - All changes MUST go through pull requests
- **NEVER use `git push origin main`** - This bypasses branch protection and CI/CD
- **NEVER approve PRs** - PR approval requires human judgment and review
- **NEVER merge PRs** - PR merging is a human decision with accountability
- Always work on feature branches and create PRs for review
- Let humans review, approve, and merge PRs
- Let GitHub Actions workflows validate changes before merging

## Project Guidelines

- Purpose: implement an MCP server for NextDNS API in Python using the `fastmcp` library, containerized with Docker.
- Keep changes minimal and self-contained. Prefer adding new files rather than editing many unrelated files.
- Generate tools from the bundled OpenAPI document with FastMCP's parser and this server's transport. Do NOT use `FastMCP.from_openapi()` or add a parallel hand-written endpoint surface. Read `docs/architecture/0001-openapi-spec-generated-tools.md` before adding a tool by hand, withholding an operation, changing list-replacement arguments, or normalizing a generator argument.
- Configuration should be environment-variable first. Example: `NEXTDNS_API_KEY` for API access.
- Keep `/health` a real NextDNS readiness probe. Return `200 OK` with `{ "status": "ok" }` only on success; otherwise return `503` with exactly `{ "status": "error" }`. Never expose the `auth`/`unreachable` class or reason in the body: log both at WARNING once per real probe. Keep the 5-second timeout, ACL-free raw probe transport, and 30-second result cache. The disclosure decision and per-server ownership are recorded in `docs/architecture/0009-readiness-probe-disclosure.md` and ADR 0004.
- Tests: add pytest-based unit tests for new functionality and run them with `uv run pytest`.
  - See "Code Quality Standards" section below for coverage requirements and quality metrics
- Docker: provide a `Dockerfile` (primary, `python:3.15-slim`) and `Dockerfile.alpine` (Alpine variant) that produce small, runnable images.
- **Write Operation Safety Rules:**
  - Write scoping is enforced by the environment: `NEXTDNS_WRITABLE_PROFILES` limits writes to the listed profile ids (unset means writes are denied), the special value `ALL` removes per-profile scoping and grants writes to every profile in the account, production ones included, so it belongs only to a dev account, and `NEXTDNS_READ_ONLY=true` denies every write. See `docs/safety.md`.
  - Always verify the target profile ID before any write operation
- **Development Workflow:**
  - Build the server through `build_mcp_server()` and register every long-lived client with that instance's `ServerResources`. `server_lifespan` must close it through `ServerResources.aclose()`, which attempts every close even after a failure. Keep the log-download redirect client's close under the pinned-resolver fetch lock so shutdown cannot close it mid-chain. See `docs/architecture/0004-lazy-singletons-and-server-lifespan.md`.
  - Importing `src/nextdns_mcp/server.py` must stay side-effect free: no `load_dotenv()`, environment mutation, or module-level server instance. Call `configure()` to build the shared server and default `FASTMCP_CHECK_FOR_UPDATES`. Keep the module-entrypoint re-execution through `src/nextdns_mcp/__main__.py` when that variable was not shell-exported, and never mutate FastMCP's live settings in `configure()`. `tests/unit/test_server_dotenv.py` enforces the boundary; ADR 0004 records the import-order constraint.
  - `src/nextdns_mcp/nextdns-openapi.yaml` is the tool contract for `spec_tools`, `scripts/validate_schema.py`, and `scripts/run_container_e2e.py`. Keep `assert_operation_coverage()` checking catalog/document drift in both directions at container E2E startup. `streamLogs` is the one documented operation deliberately not published; its SSE constraint and the composite-tool exceptions are in ADR 0001. See `scripts/README.md`.
  - Each hand-written `plotAnalytics` and `dohLookup` tool keeps a thin MCP-facing wrapper over a private `_impl`. Re-declare the exact `_impl` parameter list and forward every argument **by keyword**; positional forwarding can bind silently to the wrong parameter. Exercise these invariants in `tests/unit/test_plotting.py` and `tests/unit/test_doh_lookup.py`, and register any new hand-written tool there. Generated tools take their signature from the document.
  - Preserve the `overviewDashboard` package and neutral chart-module boundaries in `docs/architecture/0005-dashboard-package-split.md`. Names beginning with `_` are package-internal; import the published tool from its package and cross into `charts.py`/`chart_ui.py` only by public names. Keep metadata imports free of Prefab UI and `charts.py` pure. `tests/unit/test_dashboard_boundaries.py` enforces these rules.
  - A tool that resolves a profile id with `resolve_profile_id()` and then builds a request URL must fail closed: when resolution returns no id and no error, return `internal_error` rather than narrowing with `assert`, which `python -O` strips. Register every such site in `tests/unit/test_profile_resolver.py` (`TestProfileIdCallSites`) and cover its `internal_error` path in the tool's suite. Keep the transport and generator guards covered by `tests/unit/test_access_controlled_client.py`, `tests/unit/test_access_control.py`, `tests/unit/test_spec_tools.py`, and `tests/unit/test_error_contract.py`. ADR 0010 records the fail-closed contract.
- **Tool API error handling (issue #181):**
  - Tools must call `api_request_payload()` (`src/nextdns_mcp/transport.py`), never await `_api_request()` directly or add a private try/except around it. A caller needing the raw `(payload, error)` split must use `fetch_analytics_payload()` and the shared `is_error_payload()` predicate. Keep cross-module helpers in `src/nextdns_mcp/errors/` public; `tests/unit/test_error_boundaries.py` enforces that boundary. See `docs/architecture/0010-fail-closed-transport-and-typed-errors.md` for the exception, upstream-error, and payload contracts.
  - Add rewrites for silent upstream traps to `spec_tools`' `_QUERY_NORMALIZERS` and path guards, not tool prose. Preserve the existing time-window rewrites and blank-path placeholder behavior described in ADRs 0001 and 0010.
  - `StripExtraFieldsMiddleware` may drop unknown *top-level* arguments and coerce string-typed values only when the result reports `ignored_arguments` and a `hint` naming what was not applied. Keep every new relaxation reportable.
- When in doubt, ask the repo owner for permission before making large design changes.
- API Key: Ensure that a valid API key is not in any files that will be committed to git.
- Logging: no log record at INFO or above may contain a query string or httpx's merged-URL exception text; use `_redacted()` / `_log_safe_error()` from `src/nextdns_mcp/client.py` at any new log site, and keep the `httpx`/`httpcore` loggers at WARNING. See `docs/safety.md`.

## Container channels and base-image pins

Follow `docs/architecture/0006-base-image-channels.md` and
`docs/architecture/0007-rolling-channel-non-reproducible.md` for every container-channel
change. The contributor-facing invariants are:

- `:latest`, `:alpine`, `:nightly`, `:nightly-alpine`, and short-sha tags are the
  unstable channel, non-reproducible by design. The scheduled float at 03:00 UTC floats
  the base and, behind `FLOATING_CHANNEL=true`, upgrades OS packages and installs the
  newest Deno.
- Version tags (`X.Y.Z`, `X.Y`, `X`) MUST be reproducible: digest-pin every `FROM`, run
  no package upgrades, and use the `.dvmrc`/`.deno-release.json` Deno pins.
- When the floating base moves, the nightly opens a `no-release` pin PR. Reviewed pin
  changes reach version tags through the next release merge.
- Change a base tag line (`python:3.15` → `python:3.16`) only in the Dockerfile's `ARG`
  default; the scheduled build and drift notifier both read that single source.

A security, dependency, or Dependabot change may tighten the stable channel, but may
**not**:

- remove the scheduled float or stop floating `:latest`;
- re-pin `:latest` or make the nightly build from the digest pin;
- re-add the `docker` ecosystem to `.github/dependabot.yml`;
- run `apt-get upgrade` / `apk upgrade` or float the Deno install outside the
  `FLOATING_CHANNEL` gate;
- pin the rolling channel's Deno back to `.dvmrc`.

A change seeking different channel semantics must supersede ADRs 0006 and 0007 in writing.
Those ADRs carry the WORK-248, WORK-251, and SEC-10 precedent and incident rationale.

## Middleware order invariants

`create_mcp_server()` (`src/nextdns_mcp/openapi.py`) must preserve this add order, which
is also the outside-in execution order because FastMCP runs the first-added middleware
outermost:

1. `CallToolShapeMiddleware`, only under disclosure;
2. `StripExtraFieldsMiddleware`;
3. `CallLogMiddleware`, only when `NEXTDNS_CALL_LOG` is set.

The synthetic `call_tool` re-enters the whole chain. Keep
`constants.SYNTHETIC_TOOL_NAMES` excluded from call logging and key the outer relaxation
pass on the resolved target rather than the wrapper. Every executed call must produce
**exactly one call-log row**, under the real tool name and with the arguments the tool
actually received; `tests/unit/test_call_log.py` pins that invariant. The repair/filter
ordering constraint and dispatch rationale are in
`docs/architecture/0003-bm25-progressive-tool-disclosure.md`.

## FastMCP integration surface

For every FastMCP or Prefab UI dependency bump, review the complete compatibility inventory
in `docs/architecture/0008-upstream-integration-compatibility-surface.md`. The `fastmcp`
floor is `>=4.1.8`, deliberately unpinned above it so weekly Dependabot runs can advance
`uv.lock`. Private or dynamically dispatched hooks can fail at request time without an
import or mypy failure. Re-read the `_search`, `_make_search_tool`, and `_make_call_tool`
overrides in `src/nextdns_mcp/tool_search.py`, then run the unit suite and container E2E.

## Testing Strategy

1. **Unit Tests** (`tests/unit/`)
   - Fast, isolated tests with mocked dependencies
   - Test individual functions and modules
   - Run frequently during development
   - See "Code Quality Standards" section for coverage requirements
   - Must achieve 100% code coverage

2. **Container E2E** (`scripts/run_container_e2e.py`, run in CI by `.github/workflows/e2e-container.yml`)
   - Builds and runs the container and exercises the real MCP endpoint
   - Verifies tool registration over the wire and the `/health` readiness endpoint
   - `tests/integration/` holds no tests; server creation and tool registration are covered by `tests/unit/test_mcp_server.py`. Keep the container catalog checks aligned with the OpenAPI contract and declared exceptions in `docs/architecture/0001-openapi-spec-generated-tools.md`.

Merging policy: small, incremental PRs. Preserve existing README/CI content; when adding new top-level files, update README to reflect run/test/build instructions.

## Code Quality Standards

All code changes must meet the following quality metrics before work is considered complete. These standards ensure maintainability, reliability, and consistency across the codebase.

### 1. Code Formatting and Type Checking

**CRITICAL**: Code formatting and type checking must be the **final step** before validation:

1. Run `ruff` to check and fix lint issues:
   ```bash
   uv run ruff check --fix src/ tests/ scripts/
   ```

2. Run `ruff format` to format code:
   ```bash
   uv run ruff format src/ tests/ scripts/
   ```

3. Run `mypy` for type checking:
   ```bash
   uv run mypy src/
   ```

**Workflow Order**:
- Make code changes
- Write/update tests
- Run formatters: `ruff check --fix` → `ruff format`
- Run type checker: `mypy` (fix any errors)
- Run tests and validation
- **If any code changes are needed after validation, repeat the formatting steps**

The last commits before a successful validation run MUST be formatting/type-checking changes only.

### 2. Unit Test Coverage Requirements

**CRITICAL**: All unit tests must pass with 100% success rate. Failing tests are NEVER acceptable.

**Minimum Coverage Standards**:
- **Project-wide**: 100% code coverage
- **Per-file**: No single file may have <100% coverage
- **Branch**: The 100% target covers statements *and* branches (`[tool.coverage.run] branch = true` in `pyproject.toml`). A statement-only report cannot see an untested branch, and the `Cover` column is rounded to whole percent, so it can read `100%` while a branch is untaken: check that the `Miss` and `BrPart` columns are `0`, as the CI gate does.
- **Exceptions**: Only for truly untestable code (e.g., `if __name__ == "__main__"`, module-level `sys.exit()`). Every exception must be covered by an explicit `# pragma: no cover` plus the why-comment the **Comments** section below requires (the marker says *what* is excluded; only the comment can carry the *why*), or `# pragma: no branch` for a branch that cannot be taken.

**Running Coverage**:
```bash
# Generate coverage report
uv run pytest tests/unit --cov=src/nextdns_mcp --cov-report=term-missing --cov-report=html

# View HTML report
open htmlcov/index.html
```

**Coverage Validation**:
- Check the `Miss` and `BrPart` columns in the terminal output, not just the rounded `Cover` percentage (see the Branch standard above)
- Review HTML report for per-file coverage
- Ensure no file falls below 100% statements and branches
- Document any intentional gap with the why-comment the **Comments** section below requires — a gap note that only says the gap exists is not that comment
- **All tests must pass** - zero failures, zero errors

### 3. Cyclomatic Complexity Standards

**The gate is `xenon`, and it requires grade A everywhere** — every block, every module, and the project average:

```bash
uv run xenon --max-absolute A --max-modules A --max-average A src/ scripts/
```

- Grade A means cyclomatic complexity ≤5, so no block may sit at grade B or worse. The `complexity` job in `.github/workflows/unit-tests.yml` runs exactly that command, and `tests/unit/test_complexity_gate.py` executes the workflow's own step against throwaway trees so the documented contract and CI cannot drift.
- **What the contract covers:** every Python file under `src/` and under `scripts/`, gated by directory rather than by name — a new file in either root is inside the gate the moment it lands, and a file cannot leave the gate by being dropped from a list. The E2E harness files (`ai_e2e_*.py`) and `validate_schema.py` were folded in after their blocks were split to grade A; narrowing the path list again is a decision to argue, not a convenience to take when one file gets busy.
- `radon` stays the local diagnostic — it names and ranks the blocks the way the gate summarizes them:
  ```bash
  uv run radon cc src/ scripts/ -a    # average
  uv run radon cc src/ scripts/ -nb   # every block ranked B or worse
  ```
- If a block exceeds grade A:
  - Refactor into smaller functions
  - Table-drive repeated branches instead of adding another conditional
  - Use early returns to reduce nesting

**Complexity Grading Scale** (the radon grades the gate's `--max-absolute A` is stated in):
- A: 1-5 (simple, low risk) ✅ The only allowed grade
- B: 6-10 (more complex, moderate risk) ❌ Not allowed
- C: 11-20 (complex, high risk) ❌ Not allowed
- D: 21-30 (very complex, very high risk) ❌ Not allowed
- E: 31-40 (extremely complex, extreme risk) ❌ Not allowed
- F: 41+ (unmaintainable, extreme risk) ❌ Not allowed

### 4. Pre-Commit Quality Checklist

Before claiming work is complete:

- [ ] Run `uv run ruff check --fix src/ tests/ scripts/`
- [ ] Run `uv run ruff format src/ tests/ scripts/`
- [ ] Run `uv run mypy src/` (0 errors)
- [ ] Run `uv run pytest tests/unit --cov=src/nextdns_mcp --cov-report=term` (100% statements and branches, **ALL tests pass**)
- [ ] Apply the deletion test in the **Comments** section below to every comment this change adds or edits
- [ ] Verify per-file coverage: all files 100% in `htmlcov/index.html` (statements and branches; see section 2)
- [ ] Run the complexity gate locally: `uv run xenon --max-absolute A --max-modules A --max-average A src/ scripts/` (every block in both roots grade A; see section 3)
- [ ] Optionally confirm the report with `uv run radon cc src/ scripts/ -nb` (it names the blocks the gate fails on)
- [ ] Commit formatting changes as final commit before validation

**CRITICAL**: If ANY check fails, fix the issues and restart from step 1. Continue iterating through all quality checks until every standard is met with zero failures.

### 5. Quality Tools Configuration

**ruff** (code formatting and linting):
- Line length: 120 characters
- Target version: Python 3.12
- Configuration in `pyproject.toml`:
  ```toml
  [tool.ruff]
  line-length = 120
  target-version = "py312"
  ```

**mypy** (type checking):
- Strict mode recommended
- Add type hints to all function signatures
- Use `typing` module for complex types

**xenon** (complexity gate) - the machine contract for complexity:
- Installed as a dev dependency
- CI runs `uv run xenon --max-absolute A --max-modules A --max-average A src/ scripts/` in the `complexity` job of `.github/workflows/unit-tests.yml`: every block in those paths, every module, and the average must be grade A
- The gate's path list is part of the contract: it covers `src/` and all of `scripts/` by directory, so new files in either root are gated without editing the command (see section 3)

**radon** (complexity analysis) - the same measurement, for reading locally:
- Installed as a dev dependency
- Use `cc` (cyclomatic complexity) command
- Use `-a` flag for average complexity
- Use `-nb` flag to list every block ranked B or worse (i.e. anything the gate would reject)
- Diagnostic only: CI fails on xenon's verdict, not on a radon report

### 6. Handling Quality Failures

**CRITICAL**: Code quality is non-negotiable. If any check fails, the quality pipeline must be rerun until ALL standards are met.

**Failure Response Process**:

1. **ruff failures**: Should auto-fix, re-run all subsequent checks
2. **mypy failures**: Add type hints, fix type errors, document `# type: ignore` if absolutely necessary, then restart quality checks
3. **Test failures (unit or integration)**: 
   - Debug and fix the failing test or code
   - **NEVER ignore, skip, or comment out failing tests**
   - Restart quality checks from step 1 after fixes
4. **Coverage <100%**: Add missing test cases, remove dead code, or document why code is untestable with the exclusion markers listed in section 2, then restart quality checks
5. **Complexity above grade A**: Refactor the block into smaller units, table-drive its branches, simplify the logic, then restart quality checks. Everything under `src/` and `scripts/` is gated, so a violation in a harness or validator script is yours to refactor — never narrow the gate's path list to get past it

**Iteration Loop**:
- Fix the issue identified
- Run `ruff` → `mypy`
- Run all unit tests with coverage
- Run all integration tests
- If any check fails, repeat the loop
- Continue until 100% of quality standards are met

**Never skip quality checks** — they catch bugs before production and ensure code maintainability. Failing tests indicate broken code that must be fixed, not ignored.

## Comments

A comment is code that is not executed, so no test can say whether it earns its place. The reviewer is the gate; this section is the contract that the reviewer applies.

> A comment may exist only to answer: **why does this particular confusing piece of code exist, and what problem was it meant to solve?**

The test to apply: Delete the comment. Does the next reader now do something wrong? No → delete it. Yes → keep it, and make it say what goes wrong.

### Delete

| Kind | Example |
|---|---|
| restates what the code says | `# increment the counter` above `count += 1` |
| narrates general platform or vendor documentation | "FastMCP handles MCP routing" |
| narrates current repo or package state | "not yet verified"; "for now"; "until the next release" |
| change history | `# added in #181`; `# since 4.1.0` |
| factory vocabulary | card keys, lane names, agent names, status names |
| TODO/FIXME/XXX with no owner and no trigger | `# TODO: fix this` |
| commented-out code | — |

### Keep

| Kind | Example |
|---|---|
| the constraint that forced an odd shape | FastMCP applies middleware outside-in, so add order is load order |
| the incident, with its handle | issue number, upstream error string, the run that failed |
| a guard whose absence is invisible | "a positional forward can bind to the wrong parameter silently" |

Before writing the why-comment, check whether renaming or restructuring removes the need for it. A comment is the last resort for confusing code, not the first.

Architectural decisions and integration rationale belong in the relevant ADR; actionable
coding and workflow conventions belong here; user behavior belongs in the user docs. A
code comment must not repeat any of them. For a genuinely confusing local implementation,
keep only the specific constraint, incident, workaround, or invisible failure mode that
deletion would lose, with an ADR reference when the longer context is useful.

Whether a surviving comment answers why instead of what cannot be checked by any tool in this repository — no lint rule and no script reads prose to guess at intent. That judgement belongs to review, and the deletion test above is how it is made.
