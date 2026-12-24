# ADR 0011 — Deterministic quality and performance gates

Status: accepted

## Context

Encoding formatting, import boundaries, private-attribute restrictions, complexity caps, and line-number inventories in contributor prose produces drift and perverse incentives: per-block complexity ceilings (`CC <= 5`) force artificial micro-helpers and tuple tricks that defeat short-circuiting, bespoke source-grepping AST boundary test suites ossify around grandfather allowlists, and unbenchmarked performance claims risk trading security or cache coherence for synthetic wins.

## Decision

**Enforce all mechanically decidable code, architecture, infrastructure, prose, and performance invariants through deterministic linters, standalone CI validator scripts, behavioral contract tests, and an offline benchmark harness.**

1. **Ruff, Mypy, and `import-linter` configuration (`pyproject.toml`).**
   - Configure `[tool.ruff.lint]` with `line-length = 120`, `preview = true`, `[tool.ruff.lint.mccabe] max-complexity = 10`, and `select = ["E", "W", "F", "I", "UP", "B", "SIM", "ASYNC", "C4", "PIE", "PERF", "RET", "RSE", "RUF", "LOG", "G", "C901", "SLF001", "PLC2701"]`. Enforce zero `SLF001` and `PLC2701` violations in `src/` with no source grandfather list, use lazy `%s` logging (`G004`), pass concrete `CSafeLoader` directly in YAML loads, and keep `per-file-ignores` narrow (`ASYNC109` on sandbox timeout wrappers; `SLF001`/`PLC2701` only in `tests/**` where needed). Omit `TID252`, `PT`, `TC`, and broad `S`; never add external complexity linters beyond Ruff `C901`.
   - Configure `[tool.mypy]` (`mypy>=2.4,<3`, `python_version = "3.12"`, `files = ["src", "scripts", "tests"]`, `mypy_path = "src"`) with `[[tool.mypy.overrides]] module = ["nextdns_mcp.*", "scripts.*"] strict = true`, and annotate every new or modified test function.
   - Configure `[tool.importlinter]` (`root_package = "nextdns_mcp"`, `include_external_packages = true`, `exclude_type_checking_imports = true`) with `layers`, `independence`, and `forbidden` contracts: `server`/`__main__` -> `spec`/`apps`/`tools`/`resources` -> `transport`/`clients` -> `config`/`profile_access`/`errors`; `apps` and `spec` independent; `nextdns_mcp.charts` and `nextdns_mcp.spec` forbidden from `prefab_ui`; `nextdns_mcp.errors` importing no sibling modules; `nextdns_mcp.call_log` forbidden from generative validator modules. Run `uv run lint-imports` in CI instead of source-parsing boundary pytest suites, paired with one fresh-interpreter subprocess test verifying default server startup imports neither `prefab_ui` nor generative sandbox modules.

2. **Standalone CI validator scripts and consolidated workflow jobs.**
   - Validate repository invariants and infrastructure through standalone CLI scripts invoked directly in CI steps — never pytest tests over workflow YAML, Dockerfiles, or source text:
     - `scripts/check_invariants.py`: single AST/text pass enforcing no `assert` in `src/`, no `_api_request` outside `transport.py`, no `os.environ`/`os.getenv` outside `config.py`, `__main__.py`, and the default ACL resolver, no runtime `jsonschema` imports in `src/nextdns_mcp/`, no banned private upstream hooks ([ADR 0008](0008-upstream-integration-compatibility-surface.md)), no coverage-exclusion comments in `src/`, no unredacted URL log arguments, `<= 10` reviewed security/upstream ticket references in `src/` comments, `AGENT.md` `<= 40` lines and `<= 5,000` bytes, and ADRs containing only `Status: accepted` + `## Context` / `## Decision` / `## Consequences` with zero history/status headings, amendment banners, or `file.py:NN` references outside inline code.
     - `scripts/check_coverage.py`: reads `coverage.json`, verifies `meta.branch_coverage` is true, and requires 100% statement and branch coverage (`num_statements == covered_lines`, `num_branches == covered_branches`) across `src/nextdns_mcp/` through behavioral tests — refactor unreachable branches instead of suppressing coverage.
     - `scripts/check_workflows.py` + pinned `actionlint`: enforces 40-hex `uses:` SHA pins, least-privilege `permissions:`, and fork/release gates. Run `ruff`, `mypy`, and `lint-imports` in one shared-env `quality` job while preserving workflow `name: Unit Tests` for `auto-merge-cleanup-evidence.yml`.

3. **Three-tier testing discipline (`tests/unit/`, `tests/integration/`, `scripts/`).**
   - `tests/unit/`: fast, offline behavioral and contract tests (100k-case `pydantic_core` vs `Draft202012Validator` parity, OpenAPI `operationId` catalog parity, Prefab `model_fields` / `$prefab` `"0.3"` / renderer CSP / mounted namespace `CallTool` rebinding / `search_tools` `visibility=["app"]` exclusion, and mocked-seam sandbox/wire checks) with zero outbound network or Pyodide downloads.
   - `tests/integration/`: local subprocess and live Deno/Pyodide sandbox integration tests (executing all canonical generative recipes and adversarial rejections against pre-seeded local cache without live NextDNS account calls).
   - `scripts/run_container_e2e.py` & `scripts/ai_e2e_harness.py`: built-container MCP wire + `/health` E2E and live-model checklist sweeps against designated test profiles. Never write tests that grep, regex-match, or walk ASTs of implementation source code.

4. **Benchmark harness (`benchmarks/`) and performance budgets.**
   - Run scenarios `B1`–`B6` (`>= 30` warmup-excluded rounds against controlled mock/simulated-RTT transports) recording median/p95 wall time, RSS, structural counters, and max event-loop ticker delay:
     - `LazyAsyncClientOwner.get_async` warm lookup ([ADR 0004](0004-lazy-singletons-and-server-lifespan.md)): median `<= 0.05 µs` and `0` `asyncio.create_task` calls across 10,000 warm lookups, with `0` leaked clients under concurrent `get_async`/`aclose` races.
     - Curated `Rx` view toggles and table filtering ([ADR 0005](0005-curated-fastmcp-apps.md)): `< 1 ms` client update with `0` MCP `tools/call` or upstream HTTP requests.
     - `replaceDenylist` bulk validation + single encoding ([ADR 0001](0001-openapi-spec-generated-tools.md)): 50,000 items CPU median `<= 25 ms` and p95 event-loop ticker delay `<= 10 ms` (`1,000` items `<= 1.5 ms`), `1` JSON serialization pass, `0` runtime `jsonschema` calls.
     - In-flight singleflight `GET` coalescing ([ADR 0010](0010-fail-closed-transport-and-typed-errors.md)): `100` concurrent identical `GET`s issue `1` upstream request; `100` sequential `GET`s issue `100` requests (never use TTL read caches).
     - Hermetic sandbox ([ADR 0002](0002-generative-ui-opt-in-provider.md)): `1` fresh worker per render (`Card.EVIL` canary clean); pre-warmed pool-ready first render median `<= 100 ms` (target `~40–45 ms`); cold pre-baked-cache request before pool readiness `<= 2.5 s` with `0` outbound network sockets; peak Deno processes `<= 3`; `0` symlinks traversed by janitor.
     - Bundled renderer HTTP delivery ([ADR 0005](0005-curated-fastmcp-apps.md)): `Accept-Encoding: gzip` (`compresslevel=5`) median `<= 160 ms`, `Accept-Encoding: gzip;q=0` uncompressed identity, `1` canonical renderer URI in `resources/list` (never splice raw deflate/RFC 1952 gzip members around JSON-RPC envelopes). Streaming CSV escaping writes `1` `0600` output file with bounded RSS and exact embedded-CRLF `row_count`.

## Consequences

- Linters, `import-linter`, and `scripts/check_*.py` fail immediately on boundary, privacy, type, coverage, or prose-budget regressions without maintaining thousands of lines of brittle AST tests.
- Keeping `AGENT.md` `<= 40` lines / `<= 5,000` bytes reserves contributor prose strictly for architectural intent, human release governance, and engineering taste.
- Combining timing medians with exact structural counters and loop-stall probes prevents flaky benchmarks and forbids gaming latency metrics with stale TTL caches or unsafe sandbox reuse.
