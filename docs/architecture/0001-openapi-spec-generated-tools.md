# ADR 0001 — OpenAPI-generated tools and input validation

Status: accepted

## Context

Tool schemas, names, and descriptions must come from one contract so they cannot drift from the NextDNS API, while every HTTP request must traverse the server's ACL-enforcing transport and typed error boundary. Splitting argument checks across middleware, pure-Python JSON Schema validators, and function wrappers produces divergent error codes, repeated serialization, and event-loop stalls on large bodies.

## Decision

**Generate one tool per OpenAPI `operationId` through our own transport, and validate every call through one pure normalizer and one compiled `pydantic_core` validator per tool.**

1. Generate tools from `src/nextdns_mcp/nextdns-openapi.yaml` using FastMCP's `parse_openapi_to_http_routes` and register each as `SpecApiTool` in `src/nextdns_mcp/spec/tools.py` (consolidating route loading, descriptions, and series budgets under `spec/`). Never call `FastMCP.from_openapi()` or build a parallel hand-written endpoint surface.
2. Keep these explicit endpoint exceptions only: withhold `streamLogs` (SSE stream, not request/response) and delegate `downloadLogs` to the guarded streaming downloader in `tools/logs/`. Register `overviewDashboard`, `plotAnalytics`, and `dohLookup` as composites. Publish the exact same tool-name set from `catalog.py` to registration, instructions, and `scripts/validate_schema.py`.
3. Delegate `downloadLogs` to one streaming pass that reads the upstream body under byte caps, escapes formula-leading CSV cells inline when `NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS` is enabled, and writes a single `0600` temporary CSV file. Never write a second `.escaped` copy, pre-scan CSV record lengths in a separate pass, or count raw LF bytes as `row_count`; compute `row_count` with CSV-aware quote/CRLF state.
4. `SpecApiTool` overrides `Tool.run(arguments) -> ToolResult` and returns typed `ToolResult` payloads rather than raising for expected failures. Set `annotations` from the HTTP method (`read_only_hint=True` for `GET`/`HEAD` except `downloadLogs`, `destructive_hint=True` for `DELETE`/`PUT`/`PATCH` or `x-mcp-destructive`, `open_world_hint=True`). Derive human titles from `operationId` word boundaries while keeping acronyms whole.
5. Put argument normalization in one pure function `normalize_arguments(schema, arguments, *, config)` in `src/nextdns_mcp/spec/normalize.py`:
   - Drop unknown top-level keys and record them for `ignored_arguments` plus a hint naming the parameter that owns any dropped field. Never drop silently.
   - Coerce stringified scalars only when the input value is a `str` (`"true"` to bool, numeric strings to int/float for numeric schema fields). Never coerce `bool` to `int` or touch nested body fields.
   - Coerce integer `profile_id` values to `str` uniformly across generated, delegated, and composite tools, then validate the pattern `^[a-z0-9]{6,10}$`.
   - Apply the analytics query normalizers (`from` negative relative integer to `Ns`, `partials` boolean `false` to `"none"`) to what the server sends, and validate against the normalized shape.
   - Apply `NEXTDNS_DEFAULT_PROFILE` uniformly to every tool whose schema includes `profile_id` when `profile_id` is omitted or blank. Explicit `profile_id` always wins. Never apply the default only to a subset of tools.
6. Compile each route's `flat_param_schema` once at tool construction in `src/nextdns_mcp/spec/schema.py` into a `pydantic_core.core_schema` and one `SchemaValidator` per tool. Support only the keywords `type` (`string`, `integer`, `number`, `boolean`, `array`, `object`), `properties`, `required`, `pattern`, `anyOf`, `enum`, `minimum`, `maximum`, and `items`. Use `strict=True` on integer, number, and boolean schemas. Raise `ConfigurationError` at startup on any unsupported keyword or type; never fall back to a second runtime validator. Keep `jsonschema` in the dev dependency group solely for differential parity tests.
7. Execute `SpecApiTool.run` in this order: unsafe-path and malformed `profile_id` guards (also applied before any delegated handler) -> `normalize_arguments` -> for a non-`None` body run `encode_and_validate_body` once (encode compact UTF-8 `body_bytes`, check `len(body_bytes) <= config.request_max_bytes` returning typed `invalid_argument` on overflow, validate `SchemaValidator.validate_json(body_bytes)`) -> apply series point-budget and non-empty `PATCH`/`PUT` checks -> send via `api_request_payload` using pre-encoded `content=body_bytes` (never `json_body=` re-serialization) -> wrap with `ToolResult(structured_content=payload, is_error=is_error_payload(payload))`.
   - Render at most 5 schema violations with messages capped at 300 characters, reporting an aggregate count for the rest without retaining violation subtrees. Bodiless requests skip body encoding entirely.
   - Trigger `asyncio.to_thread` offload for the entire `encode_and_validate_body` function (both `body_bytes` encoding and validation together) from an O(1) container-size check (`isinstance(body, (list, dict)) and len(body) > 512`) so large `json.dumps` encoding never runs on the event loop, per the event-loop budgets in [ADR 0011](0011-deterministic-gates.md).
8. Validate arguments on hand-written functions and app callbacks with `TypedArgumentTool` (`src/nextdns_mcp/apps/tool_base.py`), mapping signature `ValidationError` to the typed `invalid_argument` payload defined in [ADR 0010](0010-fail-closed-transport-and-typed-errors.md) and sharing scalar and `profile_id` coercion rules. Declare numeric bounds in signatures with `Annotated[int, Field(ge=..., le=...)]` (`overviewDashboard` `limit` 1–500, `plotAnalytics` `interval` 60–86400, `search_prefab_components` `limit` 1–50). Declare composite window parameters with `Field(validation_alias=AliasChoices("from_time", "from"))` and `AliasChoices("to_time", "to")` so `inputSchema` shows one canonical name while both spellings are accepted.
9. Register `overviewDashboard`, `plotAnalytics`, and `dohLookup` directly from their public async functions. Never write `_impl` forwarding wrappers, duplicate parameter lists, or module `__getattr__` compatibility attributes. Enforce `dohLookup`'s profile read check against the server's ACL policy before resolving or sending on its pinned DoH transport.

## Consequences

- Every tool validates against the published `inputSchema` through one Rust-backed validator and reports argument refusals in one typed shape.
- Request bodies are serialized once, byte-capped on exact encoded length, and validated off the event loop when large; `jsonschema` is absent from runtime dependencies.
- Default profile and window aliases behave identically across tools, eliminating per-surface error-code and fallback tables.
- Enforced by differential parity tests against dev-only `jsonschema`, schema snapshot tests on `inputSchema` bounds and aliases, and the gates in [ADR 0011](0011-deterministic-gates.md).
