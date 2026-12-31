# ADR 0008 — Exact upstream pins and public integration seams

Status: accepted

## Context

NextDNS MCP composes FastMCP, Prefab UI, Starlette, Pydantic, and HTTPX rather than reimplementing MCP protocol dispatch, UI rendering, or ASGI middleware. Reaching into undocumented private framework attributes (such as `BM25SearchTransform._make_search_tool`, `FunctionTool.fn` reassignment, `_local._add_component`, `prefab_ui.sandbox._pyodide`, or `httpx._pool._ssl_context`) while leaving `fastmcp` and `prefab-ui` unpinned above floor versions creates silent request-time breakages that static type checking cannot catch.

## Decision

**Pin `fastmcp` and `prefab-ui` in `pyproject.toml`, integrate exclusively through documented public APIs and an explicit closed set of contract-tested extension seams, never write unit tests pinning package versions, and ban private upstream attribute access via `scripts/check_invariants.py`.**

1. **Exact framework pins and explicit runtime dependencies.**
   - Pin `"fastmcp==4.2.10"` and `"prefab-ui==0.22.0"` (`$prefab` wire protocol `"0.3"`) in `project.dependencies`, declare `"pydantic>=2.12,<3"` and `"pydantic-core>=2.41,<3"` explicitly, and keep `"jsonschema"` in `dependency-groups.dev` solely for differential schema parity tests ([ADR 0001](0001-openapi-spec-generated-tools.md)).
   - Keep project `httpx` (`AccessControlledClient`, redirect pool, probe transport) strictly separate from FastMCP's internal `httpx2` dependency; never pass `httpx` clients into `FastMCP.from_openapi()` or `OpenAPITool`.

2. **Approved public seams (and zero private upstream hooks).**
   - **OpenAPI parsing & execution ([ADR 0001](0001-openapi-spec-generated-tools.md)):** Use `parse_openapi_to_http_routes` (`route.flat_param_schema`, `route.parameter_map`) for spec parsing and override `Tool.run` only on `SpecApiTool`.
   - **Typed functions & UI conversion ([ADR 0001](0001-openapi-spec-generated-tools.md), [ADR 0005](0005-curated-fastmcp-apps.md)):** Subclass `FunctionTool` in `TypedArgumentTool` to convert argument `ValidationError` into typed `invalid_argument` `ToolResult`s, and override public `Tool.convert_result` in `DigestTool` over `RenderedView` so FastMCP's `_meta.fastmcp.toolNames` identity rebinding runs natively.
   - **MCP Apps & Providers ([ADR 0002](0002-generative-ui-opt-in-provider.md), [ADR 0005](0005-curated-fastmcp-apps.md)):** Register curated app tools via public `FastMCPApp.add_tool(tool)` with explicit `AppConfig` metadata (`app_config_to_meta_dict`) and mount providers via `server.add_provider`. Implement `PrefabGenerativeUI` using documented `Provider` methods (`_list_tools`, `_list_resources`, `lifespan`), vendored `runner.js`/`deno.lock`, and public `importlib.util.find_spec("prefab_ui")` paths.
   - **Progressive disclosure & hashed app callbacks ([ADR 0003](0003-bm25-progressive-tool-disclosure.md)):** Configure stock `BM25SearchTransform(max_results=6, always_visible=..., search_result_serializer=...)` through constructor parameters, and resolve `__<12hex>_<name>` callback calls via `parse_hashed_backend_name` and `server.get_tool_by_hash`.
   - **Lifespan & ASGI HTTP ([ADR 0004](0004-lazy-singletons-and-server-lifespan.md), [ADR 0005](0005-curated-fastmcp-apps.md)):** Read `ServerResources` from `Context.lifespan_context` (with `fastmcp_request_ctx` fallback only for non-tool HTTP routes), wrap `FastMCP.http_app` via `inspect.signature` binding with `GzipNegotiationMiddleware` outermost ahead of Starlette `GZipMiddleware(compresslevel=5)`, and build custom TLS contexts in `tools/logs/guard.py` via stdlib `ssl.create_default_context`.
   - **Banned private hooks (enforced by `scripts/check_invariants.py`, [ADR 0011](0011-deterministic-gates.md)):** Never access or mutate `_local._add_component`, `_make_search_tool`, `_make_call_tool`, `_search_result_serializer`, `FunctionTool.fn`, `app.__class__`, `prefab_ui.sandbox._pyodide`, or `httpx` `_pool._ssl_context`.

3. **Upgrade gate for deliberate version bumps (no version-pin unit tests).**
   - Treat every `fastmcp` or `prefab-ui` bump PR as a wire-contract change requiring green unit, UI/schema contract (`$prefab` `"0.3"`, `model_fields` alias parity, closed renderer component registry parity, mounted namespace rebinding, renderer CSP), adversarial generative-UI, container E2E, and [ADR 0011](0011-deterministic-gates.md) benchmark gates before review.
   - **Never write unit tests pinning or asserting specific package versions** (such as `__version__` or distribution metadata equality checks); version pins belong solely in `pyproject.toml` and `uv.lock`, while tests validate behavioral and wire-contract invariants.

## Consequences

- Exact pins prevent unreviewed minor updates from altering `$prefab` wire schemas, `CallTool` fields, or middleware dispatch under a frozen lockfile check.
- Restricting integrations to public constructors, `Tool.convert_result`, `FastMCPApp.add_tool`, and `importlib` eliminates brittle monkeypatches while `scripts/check_invariants.py` blocks private-hook regressions automatically.
