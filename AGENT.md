# AGENT.md — Rules and behaviors for AI agents

This is the canonical contributor and agent guide. Coding conventions and development rules live here; architectural rationale lives in the ADRs indexed below; operator behavior lives in `docs/`.

## Git and development workflow

- Never push directly to `main`. Work on a feature branch and open a pull request.
- Every pull request to `main` must carry exactly one release label: `bump-patch`, `bump-minor`, `bump-major`, or `no-release`. `Verify Release Labels` fails when none is present or when more than one is applied. Open a pull request that is not intended to ship a release — including a package-visible fix — with `no-release`; never open a pull request unlabelled. The repository owner alone applies `bump-patch`, `bump-minor`, or `bump-major` at review: a contributor or agent never adds a `bump-*` label, and never changes or removes a label that is already present.
- Never approve or merge PRs; humans review, approve, and merge after GitHub Actions validates the change.
- Keep changes minimal and self-contained. Ask the repository owner before making a large design change.
- Preserve existing README and CI content. When adding a top-level file, update the README's run, test, or build instructions as applicable.
- Never commit API keys or other secrets.

## Coding conventions

### Server and tools

- Build the MCP server in Python with `fastmcp`; maintain both `Dockerfile` and `Dockerfile.alpine`.
- Generate tools from `src/nextdns_mcp/nextdns-openapi.yaml` with FastMCP's parser and this server's transport. Do not use `FastMCP.from_openapi()` or add a parallel hand-written endpoint surface. `plotAnalytics`, `dohLookup`, and `overviewDashboard` are the declared composite exceptions. Keep catalog/document drift checks in the container E2E. See ADR 0001.
- Use environment-variable-first configuration, such as `NEXTDNS_API_KEY`.
- Keep imports free of environment mutation, `.env` loading, and server construction. Use `configure()` for the shared server and defaults; never mutate FastMCP's live settings. See ADR 0004.
- Register every long-lived client with its server's `ServerResources`. `server_lifespan` must attempt every close, including the redirect pool once its in-flight chains drain. See ADR 0004.
- Keep `/health` a real NextDNS readiness probe with a binary response body and no credential-validity details. See ADR 0009 before changing it.
- Hand-written tool wrappers must re-declare their private `_impl` parameters and forward every argument by keyword. Cover these invariants in `tests/unit/test_plotting.py` and `tests/unit/test_doh_lookup.py`.
- Preserve the dashboard package and neutral chart-module boundaries. Cross package boundaries through public names, keep metadata imports free of Prefab UI, and keep `charts.py` pure. See ADR 0005.
- A resolved profile id that is absent without an error must produce `internal_error`; never narrow it with `assert`. Register each call site in `tests/unit/test_profile_resolver.py` and cover its failure path. See ADR 0010.
- Tools call `api_request_payload()`; never await `_api_request()` directly or add a private exception wrapper around it. Raw analytics callers use `fetch_analytics_payload()` and the shared `is_error_payload()`. Keep cross-module error helpers public. See ADR 0010.
- Put silent upstream input-trap rewrites in `spec_tools`' normalizers and path guards, not tool prose. Argument relaxation must report ignored arguments and a hint. See ADRs 0001 and 0010.
- Preserve middleware add order: `CallToolShapeMiddleware`, `StripExtraFieldsMiddleware`, then `CallLogMiddleware`. Each executed call produces exactly one call-log row under the real tool name. See ADR 0003.
- For FastMCP or Prefab UI upgrades, review ADR 0008's compatibility inventory, including private hooks, and run the unit suite and container E2E.

### Safety and logging

- Verify the target profile ID before every write. Preserve `NEXTDNS_WRITABLE_PROFILES` and `NEXTDNS_READ_ONLY` enforcement as documented in `docs/safety.md`.
- No log record at INFO or above may contain a query string or httpx's merged-URL exception text. Use `redacted()` or `log_safe_error()` from `src/nextdns_mcp/client.py`, and keep `httpx`/`httpcore` loggers at WARNING.

## Container channels and base-image pins

- `:latest`, `:alpine`, `:nightly`, `:nightly-alpine`, and short-sha tags are the unstable channel. The scheduled float updates their base; `FLOATING_CHANNEL=true` also upgrades OS packages and installs the newest Deno.
- Version tags must be reproducible: digest-pin every `FROM`, run no package upgrades, and use the Deno pins. Change a base tag only in the Dockerfile's `ARG` default.
- A base-image pin move is one change: the same pull request must move any dependency pin the new base invalidates (a package version the new distribution release no longer serves, such as the Alpine `deno` revision behind `Dockerfile.alpine`) and prove the combined pin set in CI.
- Do not remove the scheduled float, re-pin `:latest`, build the nightly from the release pin, re-add the `docker` ecosystem to Dependabot, run `apt-get upgrade`/`apk upgrade` or float Deno outside the floating gate, or pin rolling Deno back to `.dvmrc`.
- Different channel semantics require superseding ADRs 0006 and 0007, which own the incident rationale and channel design. See `docs/architecture/0006-base-image-channels.md` and `docs/architecture/0007-rolling-channel-non-reproducible.md`.

## Development and quality rules

- Add pytest-based unit tests for new functionality. Unit tests live in `tests/unit/`; `tests/integration/` holds no tests. The container E2E (`scripts/run_container_e2e.py`) exercises the real MCP endpoint and `/health`.
- Do not add pytest tests for GitHub Actions workflows, Dockerfiles, or other repository infrastructure. Put new infrastructure assertions in a validator instead: actionlint at a pinned version, the planned `unit-tests` guard step (WORK-465), container builds, or the container E2E (`scripts/run_container_e2e.py`). The retained exceptions are the closed set below, kept because no current validator covers them:
  - `tests/unit/test_container_checkout_credentials.py` and `TestE2EWorkflowSecretHandling` in `tests/unit/test_run_container_e2e.py` — secret exposure (checkout credentials in PR container builds; live E2E API key handling and profile write protection).
  - `tests/unit/test_http_origin_protection.py` and `test_both_images_default_to_the_bundled_renderer` in `tests/unit/test_renderer_delivery.py` — image `ENV` defaults (`FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto` and `PREFAB_BUNDLED_RENDERER=1`); the origin-protection test runs the Dockerfile environment through the real application to observe the HTTP 421 rebinding rejection, and no Docker build or container E2E asserts either default.
  - `tests/unit/test_repo_hygiene.py` — `.gitignore`, ruff `extend-exclude`, and `.env.example` rules that no validator checks.
  - `TestE2EWorkflowReadinessWait` and `TestE2EWorkflowLiveSerialization` in `tests/unit/test_run_container_e2e.py` — project-specific workflow invariants (the shared readiness script and `WORK-381` per-ref concurrency) that actionlint cannot express.
- Workflow security invariants are now enforced in CI by the `unit-tests` job steps `Lint GitHub Actions workflows` (pinned, checksum-verified actionlint with `.github/actionlint.yaml`) and `Check workflow security invariants` (40-hex `uses:` pinning, top-level `permissions:` without `write-all`, and the `docker-publish.yml` fork gate); do not duplicate them in pytest.
- All tests must pass with 100% statement and branch coverage, project-wide and per file, across `src/nextdns_mcp/` and `scripts/`. Check that `Miss` and `BrPart` are both zero.
- Coverage exclusions require `# pragma: no cover` plus a why-comment, or `# pragma: no branch` for an impossible branch.
- Every Python block, module, and the project average in `src/` and `scripts/` must have xenon grade A (cyclomatic complexity at most 5). Refactor violations and never narrow the gate's paths.
- Add type hints to function signatures. Ruff, mypy, coverage, and complexity configuration belongs in `pyproject.toml` and CI, not duplicated here.
- Run formatting and type checking before validation. If checks fail, fix the cause and rerun the full sequence. Never ignore, skip, or comment out failing tests. The last commits before successful validation must contain only formatting/type-checking changes.

```bash
uv run ruff check --fix src/ tests/ scripts/
uv run ruff format src/ tests/ scripts/
uv run mypy src scripts tests
uv run pytest tests/unit --cov=src/nextdns_mcp --cov=scripts --cov-report=term-missing --cov-report=html
uv run xenon --max-absolute A --max-modules A --max-average A src/ scripts/
```

## Comments

Apply the deletion test: if deleting a comment would not cause the next reader to do something wrong, delete it.

- Delete code restatements, general platform documentation, current-state narration, change history, unowned TODOs, and commented-out code.
- Keep only a non-obvious implementation constraint, an incident or upstream workaround with its reference, or an invisible failure mode that deletion would lose.
- Do not repeat this file, ADRs, user documentation, or docstrings. Prefer renaming or restructuring when that removes the need for a comment.
- Preserve shebangs, encoding cookies, coverage pragmas, type/lint/formatter directives, and other functional comments.

## Architecture decision records

Read the relevant ADR before changing its area:

- [ADR 0001](docs/architecture/0001-openapi-spec-generated-tools.md): OpenAPI-generated tools, catalog exceptions, and generator guardrails.
- [ADR 0002](docs/architecture/0002-generative-ui-opt-in-provider.md): Opt-in generative UI, sandboxing, and provider ownership.
- [ADR 0003](docs/architecture/0003-bm25-progressive-tool-disclosure.md): BM25 disclosure, middleware ordering, and call logging.
- [ADR 0004](docs/architecture/0004-lazy-singletons-and-server-lifespan.md): Lazy construction, per-server resources, and shutdown ownership.
- [ADR 0005](docs/architecture/0005-dashboard-package-split.md): Dashboard package and neutral chart-module boundaries.
- [ADR 0006](docs/architecture/0006-base-image-channels.md): Floating nightly and reproducible release channels.
- [ADR 0007](docs/architecture/0007-rolling-channel-non-reproducible.md): Rolling-channel package and Deno upgrades.
- [ADR 0008](docs/architecture/0008-upstream-integration-compatibility-surface.md): FastMCP and Prefab UI compatibility hooks and upgrade checks.
- [ADR 0009](docs/architecture/0009-readiness-probe-disclosure.md): Readiness probing without credential-validity disclosure.
- [ADR 0010](docs/architecture/0010-fail-closed-transport-and-typed-errors.md): Typed errors, fail-closed routing, and reportable argument relaxation.
