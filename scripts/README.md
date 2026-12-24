# Scripts and Testing Prompts

This directory contains helper scripts and validation prompts for the NextDNS MCP server.

## Overview

- **`run_container_e2e.py`** - Orchestrates the container E2E run modes against a running MCP server container over MCP (HTTP streamable transport), backed by focused sibling modules: `container_e2e_config.py` (grouped config, `RunMode`, pacing), `container_e2e_validation.py` (`/health`, catalog/spec, response, Prefab, and schema checks), `container_e2e_transport.py` (MCP sessions, retries/pacing, call reporting), and `container_e2e_phases.py` (preflight, profile lifecycle, and suite/generative-UI sweeps).
- **`validate_schema.py`** - Validates tool responses against OpenAPI response schemas (see [Schema Validation](#schema-validation) below) and fails the E2E run when the served catalog drifts from the spec. The schema check is advisory: it reports drift, it does not enforce a strict response contract.
- **`docker_base.py`** - Standard-library-only CLI backing `.github/workflows/docker-publish.yml`: `matrix` prints the build variant matrix, `resolve` records a nightly build leg's floating base and multi-arch index digest, `drift` compares floating digests against `main`'s Dockerfile pins for the pin-notifier PR, and `record` verifies BuildKit provenance across platforms.
- **`version_sync.py`** - Shared version CLI for the release workflows: `get` prints the project version, `bump` rewrites the version-carrying files for a `bump-*` label, `check` verifies they agree with each other and exceed a baseline (including a `CHANGELOG.md` heading for the current version), and standalone `--check` verifies that heading alone.

## Usage

### Container E2E Validation

```bash
uv run python scripts/run_container_e2e.py --endpoint http://127.0.0.1:8000/mcp --variant slim
```

Options:
- `--endpoint`: MCP server HTTP endpoint (default: `http://127.0.0.1:8000/mcp`)
- `--variant`: Docker image variant being tested: `slim` or `alpine` (default: `slim`)
- `--allow-live-writes`: Enable profile creation and write operations (default: `false`)
- `--plot-profile`: Profile ID with analytics history for plotting tests
- `--artifacts-dir`: Directory for report output (default: `artifacts/`)
- `--health-url`: `/health` URL to validate (default: derived from `--endpoint`)
- `--api-key`: Credential the server was configured with; only used to assert it never appears in a `/health` response
- `--expect-health`: Assert `/health` returns `200` (`ok`) or `503` with exactly `{"status": "error"}` (`not-ok`) (default: `ok`)
- `--health-only`: Validate only the `/health` endpoint and skip the MCP tool suite (default: `false`, env `HEALTH_ONLY`)
- `--generative-ui-only`: Run only the enabled-container generative-UI check (`tools/list` plus a real call to each generative-UI tool) (default: `false`, env `GENERATIVE_UI_ONLY`)

`--health-only` and `--generative-ui-only` are mutually exclusive: passing both flags, or setting both `HEALTH_ONLY=true` and `GENERATIVE_UI_ONLY=true`, exits with an error.
#### Live-run rate limits

NextDNS enforces quotas per account. The `E2E Container` workflow serializes live runs across refs
with the repo-wide `nextdns-live-api` concurrency group (`queue: max`, `cancel-in-progress: false`:
up to 100 pending runs queue FIFO, so no ref's pending required check is superseded by another ref)
and serializes the slim and Alpine variants with `max-parallel: 1`.

The runner paces reads and writes (`READ_PACE_SECONDS`, `WRITE_PACE_SECONDS`), pauses before the write
phase (`PHASE_COOLDOWN_SECONDS`), and increases pacing after a `429` up to `ADAPTIVE_PACE_CAP_SECONDS`.
It retries a `429` up to `DEFAULT_MAX_RETRIES`, using the bounded `RATE_LIMIT_BACKOFF` table or the
upstream `Retry-After` value capped by `MAX_ADVERTISED_RETRY_AFTER_SECONDS`, and every 429 wait in
the suite draws on one shared `RATE_LIMIT_WAIT_BUDGET_SECONDS` ceiling. Teardown is the exception:
`cleanup_profile` refills that ceiling and deletes with one attempt more than a suite call, so
suite throttling cannot leave the delete with no wait at all. The allowance is still finite: a
throttle that outlasts it lets the delete be logged and the profile left behind for manual
recovery.

These are client-side safeguards only; the server never retries (see
[docs/safety.md](../docs/safety.md), "Rate limiting").

#### Validating the `/health` readiness probe

Run the failure-path check against a container started with a deliberately invalid key; no valid
NextDNS credential or live write is required:

```bash
uv run python scripts/run_container_e2e.py --health-only --expect-health not-ok \
  --health-url http://127.0.0.1:8001/health --api-key "<the invalid key>"
```

The failure-path check requires a `503` whose body is exactly `{"status": "error"}` and contains no
key material. The credentialed container run requires `200 {"status": "ok"}`. The `E2E Container`
CI job wires both cases up; [docs/safety.md](../docs/safety.md) owns the response security contract.

### Schema Validation

```bash
uv run python scripts/validate_schema.py <tool_name> <json_response>
```

Example:
```bash
uv run python scripts/validate_schema.py listProfiles '{"data":[{"id":"abc123","name":"My Profile"}]}'
```

**What it checks.** `get_operation_response_schema()` uses the tool name as the OpenAPI `operationId`
and resolves its `application/json` or `text/csv` response schema. A response is `VALID` when it
matches, `INVALID` when it does not, and `SKIPPED` when there is no response body to check (synthetic
`{"success": true}` payloads). Local tools use pinned schemas in `TOOL_RESPONSE_SCHEMAS` or structured
UI content in `CONTENT_TOOLS`. [ADR 0001](../docs/architecture/0001-openapi-spec-generated-tools.md)
owns the catalog-generation design and its exceptions.

Because the strategy is a union and most vendored schemas declare no `required` fields, this is a
drift smoke signal, not a strict conformance check; the E2E job summary labels it
"Schema Validation (advisory)" for that reason. The report records per-call `schema_validation`
values (`VALID` / `INVALID` / `SKIPPED`) and `INVALID` results fail the E2E job.

**When adding or renaming an operation.** `run_container_e2e.py` calls `assert_operation_coverage()` at
startup. It fails on catalog/spec drift, a local tool without a pinned schema or content classification,
or a published read without a response schema. The catalog policy and its exceptions are recorded in
[ADR 0001](../docs/architecture/0001-openapi-spec-generated-tools.md).

### Release Version CLI

```bash
uv run python scripts/version_sync.py get                                # print the project version
uv run python scripts/version_sync.py bump --label bump-minor            # rewrite the version-carrying files
uv run python scripts/version_sync.py check --root pr --baseline main    # full release guard
uv run python scripts/version_sync.py --check                            # CHANGELOG.md heading only
```

`check` verifies the four version-carrying files (`pyproject.toml`, `src/nextdns_mcp/__init__.py`,
`Dockerfile`, `Dockerfile.alpine`) agree with each other, that the version exceeds the baseline, and
that `CHANGELOG.md` carries a `## [<version>]` heading for the current version. Standalone `--check`
runs only that CHANGELOG heading guard against the current directory.

### MCP-Native, API-Verified E2E Harness

- **`ai_e2e_harness.py`** - Python. An MCP-native LLM harness is the actor; the script measures.
- **`ai_e2e_common.py`** - Python. Shared, pure (network-free) helpers (result model, constant tables, REST read-back).

The harness provisions its own isolated test profile, drives the live MCP server
through an MCP-native actor (default `opencode`, configurable), then independently
verifies the resulting state against the NextDNS REST API and owns cleanup.

Usage:

```bash
NEXTDNS_API_KEY=... uv run python scripts/ai_e2e_harness.py
NEXTDNS_API_KEY=... uv run python scripts/ai_e2e_harness.py --config my_run.json
NEXTDNS_API_KEY=... uv run python scripts/ai_e2e_harness.py --model ollama-cloud/kimi-k2.7-code
NEXTDNS_API_KEY=... NEXTDNS_E2E_MODEL=llama3 uv run python scripts/ai_e2e_harness.py
NEXTDNS_API_KEY=... uv run python scripts/ai_e2e_harness.py --profile-name "TEST_PROFILE_{date}"
uv run python scripts/ai_e2e_harness.py            # -> SKIP (no key)
```

The test profile is named `TEST_PROFILE_YYYYMMDD` by default (overridable via
`NEXTDNS_E2E_PROFILE_NAME` / `--profile-name`, with `{date}` / `{timestamp}`
placeholders). The model can be chosen with `--model`, `NEXTDNS_E2E_MODEL`, or
left to opencode's own configured default.

Progressive disclosure defaults to `bm25`. `--tool-search off` (or `NEXTDNS_TOOL_SEARCH=off` in the
env file) exposes the full listing, which the container E2E job uses so its steps can name tools
directly; `--tool-search bm25` sets the default explicitly. See
[ADR 0003](../docs/architecture/0003-bm25-progressive-tool-disclosure.md) for the disclosure design.

```bash
NEXTDNS_API_KEY=... uv run python scripts/ai_e2e_harness.py --tool-search bm25
NEXTDNS_API_KEY=... uv run python scripts/ai_e2e_harness.py --tool-search off
```

To run only part of the ~89-step checklist, print the step catalog and pass a
`--steps` selection: a comma-separated list of step ids, catalog positions, or
inclusive `A-B` ranges. `--start-step` / `--end-step` are the single-range
shorthand for the same thing.

```bash
uv run python scripts/ai_e2e_harness.py --print-steps
NEXTDNS_API_KEY=... uv run python scripts/ai_e2e_harness.py --steps 20-21,lists.privacy_natives.replace-36,profiles.delete
NEXTDNS_API_KEY=... uv run python scripts/ai_e2e_harness.py --start-step lists.allowlist.add --end-step rewrites.add.cname
```

Progress keeps the full-run numbering (`[31/89]`), so a targeted report can be
compared with a full run step by step. A selection that leaves out `profiles.create`
or `profiles.delete` makes the harness do that part of the profile lifecycle
itself, by calling the MCP `createProfile`/`deleteProfile` tools (so the server's
ACLs and error contract apply to it too); every other precondition is the caller's
job — if the selection tests "remove X", include the step that adds X.

### Reading a run: failure modes

A verdict per step is not a plan. `--summarize` groups a report's failures by
what actually went wrong, counts **steps** per mode (not calls), and names the
steps so they can be re-run after one fix:

```bash
uv run python scripts/ai_e2e_harness.py --summarize artifacts/ai_e2e_report.jsonl
uv run python scripts/ai_e2e_harness.py --summarize run1.jsonl run2.jsonl   # pooled
```

It needs no API key and runs no model, and it reads the server's own call log
records inside the report, so the modes it reports are what the server said
(`schema rejected argument 'profile_id'`, `upstream returned 400`, `no call
reached the server`) rather than a guess from the step name. The intended loop
is: pick the largest mode, change the server, re-run exactly the steps listed
beside it, then re-summarize.

### How a step is judged

A step passes when three things hold:

1. **The server recorded a call to the endpoint this step verifies.** Every
   published tool is bound to one endpoint, so naming it —
   `POST /profiles/{profile_id}/denylist` — names the API call the step is
   about no matter which tool the actor found to make it. The MCP server writes
   every tool call it executes to a JSONL call log (`NEXTDNS_CALL_LOG`, see
   `nextdns_mcp.call_log`): tool, endpoint, whether it mutates state (from the
   HTTP method), the arguments, whether it succeeded, and the payload it
   answered with. The step must match that record, and the call must have
   answered with a payload. `--print-steps` shows each step's resolved endpoint.
   `plotAnalytics` and `dohLookup` have no endpoint; their rule is their own
   record plus the payload (structured chart output, the DNS answer). The log is created
   mode 0600 and holds real account data — queried domains, device names,
   query-log rows — so a report written from it inherits that sensitivity; see
   "Call log" in `docs/safety.md`.
2. **No state-changing call came after it.** Confirming reads afterwards are
   normal and allowed; a later write is not, because it can undo the step's own
   work (observed live: a rewrite added and then deleted in one attempt).
3. **The REST end state is right.** The harness reads the account back over the
   raw REST API, the same transport the actor never touches.

Condition 3 alone is not enough, and that was a real bug: a REST assertion
proves the state, not who produced it. `profiles.get` passed a run whose
transcript was nothing but errors, because the profile had been created two
steps earlier. Reads are the sharper case — after `getDenylist()` the API looks
identical whether or not the call ever happened — so for a read the server's own
record, including the payload it answered with, is the only evidence there is.

See the module docstrings and `--help` for the full configuration reference.
