# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [5.0.0]

### Breaking Changes

- Replaced the custom `NEXTDNS_SANDBOX_CACHE_DIR` override with the standard
  `XDG_CACHE_HOME` cache path. The sandbox cache now lives at
  `$XDG_CACHE_HOME/nextdns-mcp/sandbox-<hash>`, pre-baked in the container
  images.
- Retired `ErrorCode.MISSING_PROFILE_ID`: every tool now reports the uniform
  `missing_required_argument` code for a missing required argument.
- `NEXTDNS_DEFAULT_PROFILE` now applies uniformly to every tool whose schema
  accepts `profile_id`, and profile-ID and path safety is re-validated after
  the substitution.
- Pinned `fastmcp==4.2.9` and `prefab-ui==0.21.1` explicitly, and moved
  `jsonschema` to dev-only dependencies.
- Migrated static type checking from `mypy` to Astral's `ty` (`ty>=1.5,<2`),
  paired with Ruff `ANN`/`PYI` rules on `src/`, `scripts/`, and `benchmarks/`.

### Security

- Rewrote the opt-in `downloadLogs` CSV escaping as a single-pass streaming
  processor (`_CsvStreamProcessor`) that writes one `0600` file with no
  `.escaped` staging copy. It neutralizes formula triggers even after leading
  empty quotes (for example `""=cmd`) and reports the exact RFC-4180 logical
  `row_count`.
- Served the bundled HTML renderer as a content-hashed
  `ui://nextdns/renderer-<hash>.html` resource, with a dual-layer
  no-`'unsafe-eval'` Content Security Policy: a `<meta>` tag plus an empty
  `ResourceCSP`. The document is packed as a deterministic self-extracting
  gzip+base64 bundle (~2.46 MB, under Open WebUI's 5 MB MCP App limit)
  unpacked client-side via `DecompressionStream("gzip")` under the same
  dual-layer empty-origin CSP.
- Overhauled the opt-in generative UI wire validator with closed per-component
  property allowlists, fixed allowed theme stylesheets, strict literal
  slice-chart (`PieChart`/`RadialChart`) data and label checks that close the
  CSS injection bypass, HTTPS-only links and Markdown, and local-state-only
  actions. It sanitizes untrusted strings and errors, `Video.poster`, and
  dotted or padded `$` state keys. The single-use Deno/Pyodide render workers
  run `--cached-only` with no `--allow-net` access;
  `--allow-net=cdn.jsdelivr.net:443` is granted only during one-time
  host-cache bootstrap when no pre-populated cache exists. The sandbox cache
  publishes atomically under a file lock, and temp-directory cleanup is
  symlink-safe and PID-checked.
- Bounded the Prefab component search limit.
- Replaced the private `httpx` SSL pool access in the log download guard with
  `ssl.create_default_context()`.
- Hardened workflow and Dockerfile security verification in the standalone
  `scripts/check_workflows.py`, made `.dockerignore` match `.env*` files
  recursively, and required an exact Copilot bot filter in CI.

### Added

- Offline benchmark harness (`benchmarks/`) with 46 per-round extrema budget
  checks.
- Tier-2 integration suites: live Deno/Pyodide sandbox runs and headless
  Chrome browser tests.
- Consolidated CI `quality` job.
- Standalone `scripts/check_invariants.py`, `scripts/check_coverage.py`,
  `scripts/check_workflows.py`, and `scripts/dev_apps_server.py`.
- Curated `FastMCPApp("analytics")` dashboard with read-only app-only
  callbacks (`refreshDashboardSection`, `domainLookup`,
  `visibility=["app"]`), logged under canonical names.

### Changed

- Each server now owns its `ServerResources` explicitly through its lifespan,
  replacing the `ContextVar` global singletons. `ServerConfig` is validated
  eagerly, with dynamic-CLI and frozen-embedded ACL snapshots.
- Consolidated the `src/nextdns_mcp/spec/` package and unified the `from`/`to`
  time aliases.
- Replaced about 1,900 lines of custom search code with the stock FastMCP
  `BM25SearchTransform` (`max_results=6`; `overviewDashboard` and
  `plotAnalytics` always visible; 408-byte zero-hit guidance). Routing
  instructions are mode-agnostic, and `plotAnalytics` `no_data` answers name
  the exact `getAnalytics*`/`getAnalytics*Series` operations.
- Centralized the Prefab predicate and decoupled the generative UI from the
  transport layer.

### Performance

- Compiled the `pydantic_core` schema validator, replacing the runtime
  `jsonschema` import, and encode large bulk payloads with chunked single-pass
  JSON (`content=body_bytes`) off the event loop. A 50,000-item denylist now
  validates and encodes in under 25 ms with about 1 ms of event-loop lag.
- Added a warm HTTP client acquisition fast path with zero
  `asyncio.create_task` calls and a generation-safe `aclose()`, and coalesce
  in-flight `GET` requests (singleflight), with no post-completion TTL cache.
- Compressed bundled renderer delivery with HTTP gzip (`compresslevel=5`,
  with `gzip;q=0` identity support), kept `prefab_ui` unloaded during default
  server startup, and moved dashboard view toggles, table search and
  pagination, and `plotAnalytics` stacking to client-side `Rx` state with zero
  MCP/HTTP round-trips.
- `CallLogMiddleware` now appends through one persistent `0600` file handle.
- Skipped deep-equality checks and context copies on unchanged tool arguments,
  capped the table-only upstream dashboard limit, and reordered the Dockerfile
  layers so source edits keep the Deno cache.

### Fixed

- Fixed DoH blank-domain and encoding handling, the empty key-file fallback,
  nullable list coercion, tab-attached chart detection, boolean and malformed
  row rejection in the dashboard shapers, unintervalled `;series` offset
  validation, `now` offset case-sensitivity, log preview oversized-record
  handling, and cancelled download reclamation.
- Bounded the allowlist cache, classified a missing API key by its error type,
  and gave the composite tools proper titles.
- Tracked cold-starting and asynchronously reaped Deno subprocesses in
  `stop()`, converted parser overflow and non-serializable data to
  `ValueError`, and enforced a valid transport `status_code` and error code in
  structured error payloads.
- Fixed the `ai_e2e_run.py` strftime typo (`%Y%client%d` → `%Y%m%d`) and
  switched the live AI E2E security toggle from the upstream-noop
  `googleSafeBrowsing` to `cryptojacking`.

### Docs

- Rewrote `docs/architecture/0001`–`0011` as concise directive specifications
  and trimmed `AGENT.md` to at most 40 lines.
- Updated the user-facing guides (`README.md`, `docs/*.md`) to match the
  5.0.0 architecture.

## [4.4.1]

### Changed

- Weekly maintenance release: refreshed the pinned Python base images in
  `Dockerfile` and `Dockerfile.alpine` and re-locked dependencies with
  `uv lock --upgrade` (`fastmcp` 4.2.7 → 4.2.9, `cyclopts` 5.7.3 → 5.7.5,
  `idna` 3.21 → 3.22, `sse-starlette` 3.7.1 → 3.7.2, `ruff` 0.17.6 → 0.17.7),
  with no feature or behavioural changes.

## [4.4.0]

### Security

- Added the opt-in spreadsheet-safe `downloadLogs` CSV export
  (`NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS`): the download is streamed first, then a
  separate pass escapes formula-leading cells into the `0600` file.
- Required HTTPS for non-loopback client destinations, bounded REST/DoH response
  reads and gzip decompression, closed the profile ACL bypass through
  dot-segment paths, and failed closed on unrecognized runtime boolean tokens.
- Bounded the error-payload, sandbox-response, and generated-request-body
  surfaces (pre-parse fields, JSON nesting depth, request bytes) and the
  concurrent-download disk budget, enforced a passive allowlist on generated
  Prefab UI trees, sanitized security refusal warnings, and hardened the
  container runtime images.

### Fixed

- Classified a missing mandatory `profile_id` consistently, kept per-server
  state isolated under nested lifespans, snapshotted `NEXTDNS_READ_ONLY` and
  `NEXTDNS_CALL_LOG` into `ServerConfig`, and passed that snapshot to the
  readiness probe client.
- Preserved exact-named tools past the search result limits, honored the
  search result serializer, repaired the streaming CSV preview buffer at record
  boundaries, renamed the upstream data key in structured HTTP error payloads,
  and synced `ToolResult` wire content after annotations.
- Hardened the E2E harness and release automation: unique container E2E profile
  names, mid-suite profile cleanup, child-environment isolation, post-merge
  gated auto-release, and a version bumper that computes bumps without write
  credentials.

### Performance

- Pre-started a bounded pool of single-use generative sandbox workers, ran
  sandbox startup off the event loop, memoized the bundled renderer, and
  recalled in-flight dashboard fan-out waves at the first error.
- Parsed each request URL once, offloaded key-file reads, probed `/profiles`
  with `HEAD`, serialized protected profiles once per listing, and parsed the
  OpenAPI document with `CSafeLoader`.

### Changed

- Nightly images now float OS packages and Deno while releases stay
  reproducible (ADR 0007); manual Docker publication is restricted to `main`,
  and CI enforces workflow security invariants with `actionlint`.
- Split generative validation into a FastMCP-free module, renamed `openapi.py`
  to `server_factory.py`, and pruned the dead export surface left by the
  module splits.

### Docs

- Added the missing 4.3.0 and 4.3.1 changelog sections, corrected stale
  tool-count and log-download docstrings, and aligned `AGENT.md` with the
  infrastructure-test policy.

## [4.3.1]

### Changed

- Bumped Python dependencies (`exceptiongroup`, `sse-starlette`, `packaging`,
  `certifi`, `uncalled-for`), the pinned Python base images, and GitHub
  Actions (`github/codeql-action`, `actions/github-script`,
  `docker/login-action`, `docker/metadata-action`, `docker/build-push-action`).
- Weekly maintenance release bumping the version from 4.3.0 to 4.3.1, with no
  feature or behavioural changes.

## [4.3.0]

### Security

- Gated `generate_prefab_ui` on read-only mode and audited its execution,
  scoped Deno launch flags to bounded filesystem paths, replaced the sandbox
  environment blocklist with an explicit allowlist, and validated generated
  Prefab trees server-side with passive prelude components allowlisted.
- Bounded free-form dict keys and error-body structure/deduplication in linear
  time, bounded UI JSON depth and rejected NaN/Infinity, sized results as
  UTF-8 and rejected serializer failures, and sanitized chart failures, bar
  colors, and dashboard labels.
- Stopped a trailing newline in a profile ID from bypassing the
  protected-profile ACL, coerced only integer profile IDs (treating `0` as
  invalid rather than missing), raised ACL denials consistently in transport,
  and limited ACL refusal warning metadata to the profile ID or host.
- Escaped control characters in log records to stop log forging, opened
  call-log and harness artifact files with `O_NOFOLLOW` and regular-file
  checks, kept `/health` failure class and reason out of the unauthenticated
  response body, and kept middleware notes out of the `$prefab` wire document.
- Pinned Docker base images by digest and dropped build-time distro upgrades,
  validated the API base URL and bounded retained sandbox startup stderr,
  floored `opentelemetry-api>=1.45.2` to exclude CVE-2026-126360, and added
  a `pip-audit` dependency CVE scan against `uv.lock`.

### Fixed

- Fixed dashboard and chart edge cases: bound overview extra sections to their
  payloads by name rather than position, sorted share ratios numerically,
  clamped negative pie counts and security progress, honored the pie-only
  GAFAM view, narrowed series error catches, rejected charts attached to tabs
  via `parent=`, walrus scopes, and all chart types, and named both rejected
  tab forms in chart-placement errors.
- Isolated sandbox renders with a per-render worker, a locked shutdown, and a
  bounded worker semaphore, and failed sandbox startup when the worker closed
  stderr before readiness.
- Offloaded log-download disk writes and temp-file cleanup off the event loop,
  reused a bounded httpx client for redirects, failed fast when a download had
  no owning server lifespan, and reported log-download timeouts as
  `http_error`.
- Keyed the tool-search compaction cache on tool name rather than instance,
  reused the catalog's word structures across unknown `call_tool` names, kept
  English words in scope queries, fell back on a blank API key, and stopped
  denying `execute` in the E2E harness (which had hidden every MCP tool).
- Keyed `StripExtraFieldsMiddleware` caches on the server object rather than
  `id(server)`, stored the `spec_routes` cache as a tuple and handed out
  copies, snapshotted immutable server configuration at creation, resolved
  mounted server resources from the active context, and registered the
  composite Prefab renderer resource under `bm25` disclosure.
- Fixed whole-second negative offsets in `normalize_time_value`, typed
  `limit_range_error` payloads for non-numeric limits, and hardened the E2E
  harness to capture long JSONL events, paginate profile listings, skip
  ID-dependent steps, and validate responses with `jsonschema`.

### Changed

- `NEXTDNS_API_BASE` is now read at use time via `get_api_base()`, so a
  recreated client picks up a changed value without a process restart; the
  stale `NEXTDNS_BASE_URL` name was dropped from `config.__all__`.
- Accepted profile IDs from 6 to 10 characters, refused NaN and fractional
  floats in limit and interval validators, and used native Prefab tabs while
  keeping the typed JSON error contract and aligned UI interfaces across
  layers.
- Widened the `prefab-ui` pin to `>=0.21.1,<0.22`, bumped the locked
  `fastmcp` from 4.2.0 to 4.2.1 (keeping the `>=4.1.8` floor), and bumped
  `cyclopts`, `cachetools`, `python-multipart`, `httpx2`, `pyyaml`, and
  `librt`.
- Split the large server, config, errors, OpenAPI, spec-tools, logs, call-log,
  generative-UI, and AI E2E harness modules into focused modules, gave the
  five process-global singletons explicit owners, and centralized shared
  helpers.
- Pinned Docker, npm, and GitHub Actions dependencies, centralized Python and
  uv CI setup, and keyed E2E Container concurrency by ref.

### Performance

- Capped rendered dashboard rows, charts, and result size, read renderer HTML
  and shaped dashboard rows once, and removed the no-op `Column` shell.
- Stopped re-serializing series payloads and `generate_prefab_ui` payloads to
  measure size, rendered search answers without copying entries, reused
  catalog lookups on the disclosure hot path, and stopped failed fan-out
  waves.
- Memoized the transport capability probe per callable and the destination
  allow-list per base URL, and skipped idle catalog reads and CSV decode work.

### Docs

- Added the missing 4.2.0 and 4.2.1 changelog sections, ADRs for generative
  UI, progressive tool search, lazy singletons, and the dashboard split, and
  documented the sandbox stdout bound's single live enforcement point,
  `AreaChart` in `chart_series`, keyword `DataTable`, and dashboard view
  formats.
- Refreshed ADRs 0003/0004 and the FastMCP surface claim, repaired the ADR
  lifespan citation, corrected `read_body_capped`'s docstring, and fixed
  stale 3.x tool names in comments and docstrings.

## [4.2.1]

### Fixed

- Combined the nested conditionals in `scripts/validate_schema.py` into a single
  `elif` so newer Ruff versions (SIM102) pass, and widened the PR lint steps to
  cover `scripts/` in addition to `src` and `tests`.
- Added the missing `requires_deno` skip marker to the host-smoke state-leak
  test, and the weekly maintenance release gate now installs Deno so the
  sandbox smoke tests execute there instead of silently skipping.

## [4.2.0]

### Security

- Hardened the generative-UI sandbox end to end: the Deno release download is
  checksum-verified and `curl`/`unzip` are removed from the runtime image,
  sandbox stdout reads enforce `MAX_RESULT_BYTES`, code-size and data
  validation run before AST parsing and serialization, chart-placement
  validation is an iterative walk, the sandbox environment, V8 heap, and
  interpreter isolation are tightened, and sandbox teardown is scoped to the
  server lifespan.
- `generate_prefab_ui` is annotated as non-read-only and its sandbox gained
  timeout and size limits.
- `x-mcp-destructive` is honored for `destructive_hint`, `open_world_hint` is
  set explicitly on all tool annotations, and non-endpoint write tools refuse
  loose or ambiguous name matches.
- Upstream-controlled dashboard and chart fields, including DNS labels in
  summaries, are sanitized consistently.

### Fixed

- `overviewDashboard` correctness: `section`/`view_type`/`domain_view` and
  time ranges are validated up front; `view_type`/`domain_view` are honored
  across all cards, with `domain_view` scoped to domain cards so
  `view_type="auto"` survives; the countries card is included in
  `section="all"` with `limit` forwarded; `_item_queries` is guarded against
  malformed and infinite upstream counts; sub-request errors propagate instead
  of being swallowed; and production asserts on request paths are replaced.
- Empty-state cards render consistently when a section has no data.
- `_parse_ui_data` rejects malformed and non-dict payloads.
- The Deno/Pyodide sandbox subprocess stops on server shutdown.
- The Prefab component walk in the call log is bounded.
- `limit` is validated and forwarded in `overviewDashboard` and
  `plotAnalytics`.
- Boolean environment parsing is unified with recognized-token validation, and
  surrounding whitespace is stripped from `NEXTDNS_READ_ONLY`.
- The streaming-path payload cap applies only to series endpoints.
- Chart `Column` children are passed instead of mutating the child list.
- `is_float_shaped` rejects malformed numerics with an interior sign stripped.
- Queued dashboard fan-out waves short-circuit on an early typed error.
- Chart downsampling is shared between dashboard and plots, interval counts
  are reported truthfully, and dashboard payloads are bounded.

### Changed

- `dashboard.py` is split into a package over a neutral charts module, with
  dashboard sections single-sourced and a shared `build_timeseries_area_chart`
  factory and analytics-card builder.
- The triplicated domain-card analytics implementations are consolidated, and
  single-card handlers, dispatch wrappers, and summary formatters are
  deduplicated.
- `fastmcp` moved from a `==4.1.2` pin to a `>=4.1.8` floor.
- CI, packaging metadata, and docs are aligned on Python 3.15, and the runtime
  image is `python:3.15-slim`.
- CI and release hardening: Docker images are not published for `no-release`
  merges, the docker-publish gate fails closed, the revert watchdog validates
  `HEAD_SHA` and checks out the repo before opening auto-revert PRs, and Auto
  Release polls the unit-tests check-run instead of racing it.
- Live E2E suites are serialized repo-wide with backoff on upstream 429s,
  `Retry-After` headers are surfaced, and E2E write bursts are paced.

### Performance

- `overviewDashboard` upstream fan-out is bounded.
- `plotAnalytics` chart series are downsampled above 250 points.
- Destination domain labels accumulate only to the display budget.
- Each chart series' query list is read once per chart build.
- Call-log intermediates are serialized once, without `sort_keys`.

### Docs

- Documented the `NEXTDNS_API_BASE` environment override.
- Added the trusted-host contract for generative UI and documented the FastMCP
  private members borrowed by `NextDNSGenerativeUI`.
- Analytics tool docstrings state their differing default time windows.
- Corrected stale references to hand-written tools, image-only plotting,
  dashboard fail-closed behaviour, UI tool annotations, and the sandbox
  inventory.
- `AGENT.md` states the why-only comment rule.

## [4.1.0]

### Added

- Interactive Prefab UI charts and dashboards:
  - `overviewDashboard`: Consolidated analytics dashboard tool supporting `section` selection (`"overview"`, `"all"`, `"kpi"`, `"domains"`, `"blocked_domains"`, `"reasons"`, `"devices"`, `"ips"`, `"root_domains"`, `"countries"`, `"gafam"`, `"security"`), with flexible formatting (`view_type="auto" | "bar" | "table" | "pie"` and `domain_view="table" | "bar" | "pie"`).
  - Compact factual text summaries in `ToolResult` alongside `PrefabApp` structured content across all dashboard sections and plots, ensuring text-only clients and LLMs have actual data values without behavioral prompt steering.
  - FastMCP `GenerativeUI` provider available as an opt-in beta feature (`generate_prefab_ui`, `search_prefab_components`), disabled by default and enabled via `NEXTDNS_GENERATIVE_UI=on` (or `true`).
  - Added `/v1/models` route to satisfy OpenWebUI's periodic model discovery probes without 404s.

### Changed

- `plotAnalytics` now renders interactive Prefab UI `AreaChart` with smooth curves and soft gradient fills instead of static PNGs.
- Replaced `matplotlib` dependency with pinned `prefab-ui==0.21.1`, eliminating its ~35MB footprint and cold import overhead.

## [4.0.0]

### Breaking

- The eight grouped management tools are replaced by one tool per operation of
  the shipped OpenAPI document (78 generated tools), registered under the
  operationId names, plus the two hand-written composites (`plotAnalytics`,
  `dohLookup`). There is no `streamLogs` replacement: poll `getLogs` or call
  `downloadLogs`. See [docs/migration.md](docs/migration.md) for the
  old-tool-to-new-tool mapping.
- List and rewrite entries are addressed by their opaque entry `id` (the `id`
  field of the endpoint's list response); the old hostname/value addressing is
  gone and there is no hostname→id resolution.
- `tools/list` no longer enumerates the catalog when `NEXTDNS_TOOL_SEARCH` is
  enabled (the default): discovery runs through `search_tools`/`call_tool`
  (progressive disclosure), and a query that matches nothing falls back to the
  whole catalog, reads first.

### Security

- Per-profile access control: read/write allowlists, a protected-profile
  denylist, and read-only mode, decided from the rendered path of each request.
- The log-download redirect chain is vetted hop by hop (https only, globally
  routable hosts, pinned DNS for the dialled address) and fetched
  unauthenticated, so the API key never crosses to a redirect host and a
  hostile `Location` cannot probe internal services.
- Signed download URLs are never included in error payloads, logs, or tool
  answers.
- The test harness (`scripts/ai_e2e_harness.py`) protects every pre-existing
  profile before a key-bearing run starts and fails closed on any probe or
  pagination failure.

### Added

- `downloadLogs`: streams the full log CSV to a bounded temp file and returns
  only a bounded preview; total size capped by `NEXTDNS_DOWNLOAD_MAX_BYTES`.
- `plotAnalytics` renders a PNG chart from any analytics `;series` endpoint.
- Search answers and series responses carry byte/point budgets
  (`SEARCH_ANSWER_MAX_BYTES`, `MAX_SERIES_RESPONSE_BYTES`).
- Query length is capped at 512 characters so a huge query cannot stall the
  server.
- `docs/migration.md`: the 3.x → 4.0.0 tool mapping.

### Fixed

- Error payloads set the MCP `isError` flag consistently, including the two
  hand-written composite tools.
- Successful `downloadLogs` temp files are reclaimed per server lifespan (with
  bounded retention), so one embedded server can no longer delete another
  live server's CSVs.
- Tool annotations reflect side effects: `downloadLogs` is not marked
  read-only despite its GET method.
