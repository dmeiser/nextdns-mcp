# ADR 0011 — Unified input validation, typed errors, and server configuration

Status: accepted (target architecture; implementation phased). Amends [ADR 0001](0001-openapi-spec-generated-tools.md) (validation implementation), [ADR 0003](0003-bm25-progressive-tool-disclosure.md) (relaxation middleware and disclosure prose), [ADR 0004](0004-lazy-singletons-and-server-lifespan.md) (scope of live ACL reload), and [ADR 0010](0010-fail-closed-transport-and-typed-errors.md) (where relaxation runs). Extends [ADR 0014](0014-deterministic-gates-over-prose.md) for dependency and private-hook rules.

## Context

The server currently runs three parallel input-validation layers:

- FastMCP `FunctionTool` signature models validate composite arguments, with `TypedArgumentTool` and `CompositeTool` catching `ValidationError` and converting it to a typed payload.
- `SpecApiTool` subclasses `Tool` and overrides `run()`, bypassing FastMCP's `FunctionTool` validation and running pure-Python `jsonschema.Draft202012Validator` in `src/nextdns_mcp/spec_validation.py`.
- `StripExtraFieldsMiddleware` (`src/nextdns_mcp/relaxation.py`, ~730 lines) strips unknown keys and string-coerces values in a separate middleware pass.

That stack has measurable correctness and performance costs:

- A body for `replaceDenylist` is serialized for a byte-cap check, walked by pure-Python `jsonschema`, and serialized again by `httpx` (`json=`). On 50,000 valid entries this blocks the asyncio event loop for ~225 ms (~906 ms at 200,000 entries); 32 MB default body budgets permit larger stalls. With FastMCP `4.2.9`, `Tool.run` performs no central input validation for custom `Tool` subclasses, while upstream `OpenAPITool` uses `httpx2`, calls `_raise_for_status`, and discards NextDNS error bodies — so keeping a custom transport-owning tool class (`SpecApiTool`) remains right, but its validator and serialization do not.
- Argument refusals from `CallToolShapeMiddleware` and `StripExtraFieldsMiddleware` raise bare `ToolError` with `structured_content=None`, contradicting the server's typed-error contract in `initialize` instructions.
- Relaxation mutates `result.structured_content` in place, and `sync_result_content()` rebuilds `result.content` from `structured_content`, overwriting an existing human summary. Schema lookup keys on `fastmcp_server.get_tool(name)`, which returns `None` for FastMCP app-only hashed addresses (`__<12hex>_<name>`) and silently skips stripping/coercion on them.
- Delegated `downloadLogs` skips schema validation and coerces `profile_id` via `str(...)` while other generated tools reject non-strings. Composites apply `NEXTDNS_DEFAULT_PROFILE` while generated tools reject missing `profile_id`. Composites use `from_time`/`to_time` while generated analytics tools use `from`/`to`, causing avoidable `ignored_arguments` notes. Composite numeric bounds live in prose instead of `inputSchema` (`Annotated[int, Field(ge=..., le=...)]`).
- `ServerConfig` claims a frozen per-server snapshot, yet `AccessControlledClient._authorize()` calls `load_profile_access_control()` from process `os.environ` on every request, `_request_body_refusal()` reads live `get_request_max_bytes()`, and `generate_prefab_ui` checks live `is_read_only()`. Meanwhile [ADR 0004](0004-lazy-singletons-and-server-lifespan.md) intentionally keeps live environment ACL updates for CLI servers, and embedded servers given explicit mappings should not share process env ACLs.

## Decision

### 1. One pure normalizer, one compiled `pydantic_core` validator per tool

1. **`spec/normalize.py` (pure functions, no FastMCP context):** a small `normalize_arguments(schema, arguments, *, config)` function (~100 lines) replaces the middleware relaxation state machine:
   - Drops unknown top-level keys and records them for `ignored_arguments` reporting with a deterministic hint naming the owning parameter(s). Silent drops remain forbidden (ADR 0010 item 7).
   - Coerces stringified scalars for declared scalar types only when the input value is a `str` (`"3600"` to `3600`, `"true"` to `True`); never coerces `True` to `1`. Coerces `int` `profile_id` to `str` uniformly across generated, delegated, and composite paths (validated against the profile-id pattern afterwards).
   - Applies the ADR 0001 query normalizers (`from`, `to`, `partials`) once.
   - Applies `NEXTDNS_DEFAULT_PROFILE` uniformly whenever a tool's published schema requires `profile_id` and the argument is omitted or blank per the existing resolver rule; this replaces the composite-only default and the dedicated FAQ workaround.
2. **`spec/schema.py` (startup compiler):** compiles each route's published `flat_param_schema` into `pydantic_core.core_schema` once at tool construction and builds one `pydantic_core.SchemaValidator` per tool. Only the keywords present in the shipped `flat_param_schema` are supported: `type` (`string`, `integer`, `number`, `boolean`, `array`, `object`), `properties`, `required`, `pattern`, `anyOf`, `enum`, `minimum`, `maximum`, and `items` (nine keywords; no `format` or `additionalProperties` appears today). Integer, number, and boolean core schemas use `strict=True` so a `bool` never passes as an integer. Unsupported keywords or unsupported `type` values raise `ConfigurationError` at startup — never a runtime fallback to `Draft202012Validator`.
   - `jsonschema` moves from runtime `dependencies` to the dev group for differential parity tests only.
   - Contract tests verify verdict parity against `Draft202012Validator` across all 78 schemas with seeded valid and mutated inputs (100,000 cases minimum plus explicit boundary cases), and pin `strict=True` edge cases (`True` vs `1`).

### 2. `SpecApiTool` execution pipeline and body encoding

`SpecApiTool.run()` executes in one order: unsafe-path and malformed-profile guards (also applied to delegated `downloadLogs`, which never stringifies missing IDs) -> `normalize_arguments` -> `SchemaValidator` validation with bounded error rendering (keep at most 5 described violations, cap message length so large inputs are not echoed, never hold every error subtree) -> series point-budget and empty-write refusals -> serialize the validated body once into compact UTF-8 bytes and check `len(body_bytes) <= max_request_bytes` in O(1) against the server's configured `request_max_bytes`.

- Pass pre-encoded bytes as `content=body_bytes` through the transport so `httpx` never re-serializes `json_body`. Keep `api_request_payload()`'s public keyword signature compatible for callers passing `json_body`, with pre-encoded `content` used by the generated path.
- For serialized bodies above 64 KiB, run validation plus body encoding via `asyncio.to_thread` so large-body validation does not block the event loop (benchmark gates in [ADR 0013](0013-generative-sandbox-cache-pool-and-performance-budgets.md)).

### 3. Unified typed error and immutable `ToolResult` handling

- `TypedArgumentTool` remains the `FunctionTool` subclass for hand-written functions and app callbacks, mapping argument `ValidationError` to the same `invalid_argument` typed `ToolResult` and applying shared scalar/`profile_id` coercion semantics. Numeric bounds move into signatures via `Annotated[int, Field(ge=..., le=...)]` (`overviewDashboard` `limit`, `plotAnalytics` `interval`, `search_prefab_components` `limit`) so `inputSchema` carries them and prose stops restating ranges.
- Window arguments on composite tools keep one canonical published schema name (`from_time` / `to_time`) and accept `from` / `to` aliases via `Field(validation_alias=AliasChoices("from_time", "from"))` (and likewise for `to_time`), tested against published `tools/list` schema and live calls.
- Every expected refusal — schema, budget, shape repair, or callback validation — returns `ToolResult(structured_content=error_payload(...), is_error=True)`. `CallToolShapeMiddleware` stops raising bare `ToolError` for expected refusals.
- Middleware or helpers never mutate `result.structured_content` or overwrite `result.content`; annotations build a fresh shallow-copied `dict` and return a new `ToolResult` preserving `content`, `meta`, and `is_error`.
- Once normalization runs inside tools, delete `StripExtraFieldsMiddleware` and `relaxation.py`'s middleware state machine. Middleware chain under disclosure becomes `CallToolShapeMiddleware` (outer safety net only, acting solely on `message.name == "call_tool"`) then `CallLogMiddleware`, preserving ADR 0003's exactly-one call-log row under the real tool name when synthetic `call_tool` re-enters `ctx.fastmcp.call_tool`.

### 4. `ServerConfig` and ACL policy resolution

- `ServerConfig` gets an explicit `dynamic_acl` distinction:
  - Explicit mapping construction (`ServerConfig(mapping)`, `dynamic_acl=False`): freezes `ProfileAccessControl` (read-only flag, readable, writable, and protected sets) once from that mapping at construction. Clients built for that server never read process `os.environ` for ACL decisions.
  - `ServerConfig.from_env()` (CLI process server, `dynamic_acl=True`): each request resolves ACL from current `os.environ` through an `@lru_cache(maxsize=16)` pure parser keyed on the four raw strings `(NEXTDNS_READ_ONLY, NEXTDNS_READABLE_PROFILES, NEXTDNS_WRITABLE_PROFILES, NEXTDNS_PROTECTED_PROFILES)`. Unchanged env strings hit the cache; env edits still take effect on the next request per ADR 0004.
- `AccessControlledClient` receives its server's ACL resolver (or `ServerConfig`) from its owning `ServerResources` rather than calling global `load_profile_access_control()` against process env. DoH keeps its own ACL enforcement wired to the same server policy snapshot/resolver.
- `SpecApiTool` request byte ceilings come from `current_server_config()` (or constructor-passed config), and `generate_prefab_ui`'s read-only check uses the provider's configured `read_only` snapshot.
- `ServerConfig.__post_init__` defensively copies and wraps `_environ` in `MappingProxyType` on every construction path, not only `from_env()`.

### 5. Delete redundant wrappers, shims, and private state channels

- Register `overviewDashboard`, `plotAnalytics`, and `dohLookup` directly as functions (via `TypedArgumentTool` / app tool builders), deleting `_overview_dashboard_impl`, `_plot_analytics_series_impl`, and `_dohLookup_impl` parameter-forwarding copies, their AST forwarding tests, and the old `_impl` forwarding prose rule. Existing wrappers are removed in the same implementation PR that lands this item, never piecemeal leaving mixed conventions.
- Replace multi-channel `ContextVar` state resolution and module `__getattr__` singleton shims (`mcp`, `mcp_server`, `api_client`, `StateOwnershipAttributeError`) with `ServerResources` resolved from active FastMCP `Context.lifespan_context` (with a single helper for HTTP handler fallback if needed and explicit `ServerResources`/`transport` constructor injection for scripts and tests). Remove `LEGACY_CROSS_MODULE_PRIVATES` compatibility re-export blocks and migrate tests to patch/inject public constructor seams.
- Simplify progressive disclosure without turning it off: full `tools/list` measured 103,959 bytes across 81 tools versus 2,252 bytes for the two synthetic tools under `bm25`. Replace `FallbackBM25SearchTransform`'s private-hook overrides with stock FastMCP `BM25SearchTransform` and its public `search_result_serializer` hook, `always_visible=["overviewDashboard", "plotAnalytics"]` so the two visual entry points are directly callable, a compact pure serializer (8 KB ranked budget), and a zero-hit response capped under 2 KB of guidance or compact name-only suggestions — never a 128 KB all-schema dump on a typo query. Keep a small pure name-boost pre-filter only if an ablation run on the `scripts/ai_e2e_*` checklist shows a measured success-rate gain over stock BM25. `initialize` instructions under `bm25` state truthfully that `tools/list` exposes the pinned entry points plus `search_tools`/`call_tool`, that `search_tools` returns input schemas, and that exact known tool names can be passed to `call_tool` — removing the false claim that guessing names always fails.

## Consequences

**Gained**

- One validation mechanism per tool, one typed `invalid_argument` shape for argument failures, and reportable normalization with no middleware duplication.
- Large request bodies validate once and serialize once; event-loop blocking on bulk bodies drops from hundreds of milliseconds to milliseconds-scale scheduling work, and `jsonschema` leaves runtime dependencies.
- Embedded servers with explicit config mappings are isolated from process env ACL changes; CLI servers keep ADR 0004's next-request live ACL behavior with bounded parsing cost.
- Progressive disclosure keeps its ~46x smaller listing without 128 KB fallback dumps or contradictory initialize prompts.

**Accepted costs and guardrails**

- `SpecApiTool` continues to override `Tool.run` (parser, not transport); its contract stays pinned by catalog, parity, and transport tests rather than `Tool.from_openapi`.
- Explicit-mapping `ServerConfig` users who relied on process env changes after construction no longer get them — they must pass updated mappings when rebuilding embedded servers.
- Removing `StripExtraFieldsMiddleware` and module `__getattr__` shims is an internal breaking change for tests that patched private globals; tests migrate to constructor injection in the same PR.

## Implementation status

- **Live on `main` today:** `SpecApiTool` + `jsonschema`, `StripExtraFieldsMiddleware`, `TypedArgumentTool`, composite-only `NEXTDNS_DEFAULT_PROFILE`, live `os.environ` ACL parsing on every request, and the custom BM25 subclass.
- **Phased implementation PRs (gate order per [ADR 0014](0014-deterministic-gates-over-prose.md)):** pure normalizer and `pydantic_core` compiler land behind differential parity tests before `jsonschema` runtime removal and middleware deletion; `ServerConfig` ACL resolver and `ServerResources` consolidation land with the client-owner fast path; BM25 serializer simplification lands after the name-boost ablation is recorded in a short note under this ADR's decision (no `History` section).
