# ADR 0008 — Upstream integration hooks are an explicit compatibility surface

Status: accepted. Applies to the FastMCP and Prefab UI integration points listed
below, and to dependency changes that touch them. It supplements
[ADR 0002](0002-generative-ui-opt-in-provider.md),
[ADR 0003](0003-bm25-progressive-tool-disclosure.md), and
[ADR 0004](0004-lazy-singletons-and-server-lifespan.md).

Amended in part by [ADR 0012](0012-fastmcp-ui-tiers-and-generative-composition.md) and [ADR 0014](0014-deterministic-gates-over-prose.md) (exact FastMCP/`prefab-ui` pins, public `convert_result` and `app.add_tool` usage, and contract tests replacing manual private-hook checklists). The inventory below describes current `main` until those implementation PRs land.

## Context

The server deliberately composes upstream frameworks instead of reimplementing
MCP dispatch, search, OpenAPI parsing, UI rendering, and sandbox execution. Some
of the required hooks are private or dynamically dispatched. A rename can therefore
survive import and type checking, then fail only when a request reaches the hook.

`fastmcp` (`>=4.1.8`) and `prefab-ui` (`>=0.21.1,<0.22`) carry floors in
`pyproject.toml` and are deliberately unpinned above those bounds; weekly
Dependabot updates change the versions resolved in `uv.lock`. The integration
assumptions need one reviewable inventory rather than scattered comments that
can disagree after a dependency bump.

## Decision

**Treat every borrowed upstream hook as a compatibility contract. Keep the
complete inventory here, and re-check it for every relevant dependency bump.**

| Borrowed from | What we do with it | Invariant it carries |
|---|---|---|
| `BM25SearchTransform._search` | Overridden to score the catalog our way (`src/nextdns_mcp/tool_search.py`) | The hook's signature, and that results arrive in the order it returns |
| `BM25SearchTransform._make_search_tool` / `_make_call_tool` | Overridden to re-describe the synthetic pair | The synthetic `search_tools` + `call_tool` pair is still built through these hooks |
| `BaseSearchTransform._max_results` | Read by our `_search` (declared on the subclass, set by the base `__init__`) | The attribute still exists when a search runs |
| `BaseSearchTransform.get_tool_catalog` | The shape middleware's view of the callable catalog, through `MiddlewareContext.fastmcp_context` | The catalog the proxy dispatches against is the one this returns |
| `search_result_serializer` / `BaseSearchTransform._search_result_serializer` | The constructor argument is forwarded as given, then the effective serializer is registered on the instance because FastMCP 4.2.7 registers with `or` and drops a supplied callable that evaluates false; rendering goes through the base's `_render_results`, which invokes the registered serializer | The base still accepts the argument, `_render_results` invokes `self._search_result_serializer`, and the fallback byte-budget flag is published only inside `fallback_answer_scope` (the synthetic search call), never by a standalone `_search` and never reset by the serializer path |
| `FunctionTool.fn` (the synthetic `search_tools` body) | `_build_search_tool` replaces it with a `functools.wraps` wrapper so `fallback_answer_scope` covers the whole search-and-render call (`src/nextdns_mcp/tool_search.py`) | `fn` is the callable `Tool.run` invokes and stays writable after construction; a bump that returns another subtype or freezes `fn` raises `ConfigurationError` at the first listing instead of leaking `fallback_answer`. The scope also restores `exact_named_answer` on exit, since a caller-supplied serializer never clears it (it bypasses `_serialize_results`); both answer states publish only inside the scope, so a standalone `_search()` sets neither, and there is no token to reset - a `contextvars.Token` cannot be reset in a child Context, which is how a server runs the tool body |
| Middleware list | First-added runs outermost; order is fixed in `create_mcp_server` | Preserve the execution and call-logging order in ADR 0003 |
| `ctx.fastmcp.call_tool` | The synthetic proxy's dispatch, which re-enters the whole chain | One dispatch per executed call, so one call-log row and no double relaxation |
| `Tool.run` | `SpecApiTool` subclasses `Tool` and overrides `run` entirely (`src/nextdns_mcp/spec_tools.py`) | `run(arguments)` returns a `ToolResult` and never raises for an expected failure |
| `parse_openapi_to_http_routes`, `route.flat_param_schema`, `route.parameter_map` | The generator's whole view of the document | A flat one-level parameter schema, and a parameter map that reports an unknown argument as absent rather than guessed |
| `FastMCP(transforms=...)`, `add_middleware` | Wiring disclosure, relaxation, and the call log | Transforms still apply to `tools/list`, and middleware still wraps every tool call |
| `Provider._list_tools`, `_list_resources`, `lifespan` (`fastmcp.server.providers.base`) | `PrefabGenerativeUI` publishes its tools and renderer resource through these documented hooks, and reaps its own sandbox worker in `lifespan()` | They remain the provider override points, and each server enters exactly one lifespan per provider instance, so shutdown reclaims only that server's subprocess (issues #408, #542) |
| `FastMCP.http_app` (ASGI app + middleware) | `NextDNSMCP` (`src/nextdns_mcp/server_factory.py`) overrides it to append Starlette's `GZipMiddleware` plus `GzipNegotiationMiddleware` (`src/nextdns_mcp/compression.py`), so a streamable-HTTP renderer read goes out gzip-encoded when the client accepts gzip and uncompressed when it declines gzip | The override forwards every argument and binds the caller's values through ``inspect.signature(FastMCP.http_app)`` so positional slots, duplicate-argument `TypeError`s and parameter order follow FastMCP's own signature rather than a hand-copied name list; it appends rather than replaces caller middleware and defaults ``json_response`` to `True` unless a caller opts out — the FastMCP default (`False`, an SSE reply whose content type the gzip responder excludes) would leave the renderer uncompressed on the default app; Starlette's excluded content types keep SSE streams uncompressed regardless |
| `prefab_ui.generative.execute(code, data=, sandbox=)`, `search_components` | `generate_prefab_ui` hands the wire round trip and `PrefabApp` validation to `execute`, passing our own sandbox; `search_prefab_components` is `search_components`; the renderer is published at our own URI rather than `RESOURCE_URI` because both loader functions return the same document, and a second URI over it is a duplicate transfer a host cache cannot deduplicate | `execute` accepts any object exposing `run(code, data=...) -> wire dict`, reports worker failures as `RuntimeError` (rewritten into the tool's `ValueError`), and `PrefabApp.from_json` consumes the returned wire dict |
| `fastmcp.server.dependencies.fastmcp_request_ctx`, `get_context` (`Context.lifespan_context`) | `request_resources()` reads the active tool `Context.lifespan_context` first and falls back to `fastmcp_request_ctx.get().lifespan_context` (`src/nextdns_mcp/state.py`) | `get_context()` raises `RuntimeError` outside an active context; both contexts expose a `lifespan_context` dict carrying the owning server's `ServerResources` under `RESOURCES_LIFESPAN_KEY`, with the active `Context` winning so a mounted server resolves its own resources rather than the parent's |
| `FunctionTool.run`, `fastmcp.exceptions.ValidationError` (vs body-raised `_ToolBodyError`) | `TypedArgumentTool.run` catches argument-validation `ValidationError` and answers with the typed `invalid_argument` `ToolResult` (`src/nextdns_mcp/typed_error_tool.py`, used by `CompositeTool` in `server.py` and `generate_prefab_ui` in `generative.py`) | `super().run(arguments)` validates through the signature's cached pydantic model (preserving coercions and JSON schema) and raises bare `ValidationError` only for argument refusals; pydantic errors raised inside the tool body are re-tagged as `_ToolBodyError` and pass through untouched |
| `prefab_ui.app.PrefabApp` (`from_json`, `to_json(*, tool_resolver=...)`) | `src/nextdns_mcp/chart_ui.py` wraps plain `PrefabApp` instances in `RenderedApp.from_app` (`model_construct` over `model_fields_set`, `PrivateAttr` `_wire_payload` caching `to_json()` output with fresh shallow top-level dict copies); `generative.py` uses `rendered_app()` from `chart_ui.py` | `PrefabApp.from_json` builds via `model_construct`, bypassing pydantic validation, so `validate_generated_tree` must check the tree; `_wire_payload` is private state (not in `model_dump`), and apps built from wire frames carry no callable tool references for `tool_resolver` to rewrite (ADR 0012 removes `RenderedApp` in favor of plain serialized wire dicts and `Tool.convert_result`) |
| `fastmcp.apps.config.app_config_to_meta_dict` | Builds the `meta["ui"]` dict for bundled-renderer composite tools and generative UI tools/resources (`src/nextdns_mcp/server.py`, `src/nextdns_mcp/generative.py`) | Converts `AppConfig` with `by_alias=True, exclude_none=True` (passing a dict through unchanged) so the wire keys (`resourceUri`, `csp`, ...) stay the MCP Apps keys the client reads |
| `Tool.model_copy` (per-read app-tool catalog copies) | `_cached_compaction` fingerprints tools across catalog reads (`src/nextdns_mcp/tool_search.py`) | Catalog reads return shallow copies that rebuild `meta` per read while sharing `parameters`, `output_schema`, `annotations`, `icons`, `execution`, and `task_config` by identity; `_tool_fingerprint` compares heavy fields by `id()` (pinned against id reuse) and `meta` by JSON content |
| `prefab_ui.sandbox._pyodide` (`RUNNER_JS`, `PREFAB_SRC`, `DENO_LOCK`) | `DenoPyodideSandbox` builds the worker command from these paths and speaks the runner protocol itself rather than inheriting `PyodideSandbox` | They stay module-level paths, and the wire protocol stays one JSON request line `{id, code, data}` on stdin, one JSON answer line `{id, result}` or `{id, error}` on stdout, and a `pyodide:ready` stderr line before the first answer |
| `starlette.middleware.gzip.GZipMiddleware` (`__call__` responder choice) | `GzipNegotiationMiddleware` (`src/nextdns_mcp/compression.py`) sits ahead of it and rewrites `accept-encoding` so a declined coding never reaches the responder | Starlette 1.10.0 chooses its responder with `"gzip" in accept_encoding`, a case-sensitive substring test that ignores RFC 9110 §12.5.3 weights and coding-token case: `Accept-Encoding: gzip;q=0` ("not acceptable") selects the gzip responder and a client that cannot decode gzip receives it anyway, while `GZIP` selects the identity responder and the `x-gzip` alias refuses without being honored. The rewrite therefore drops declined `gzip`/`x-gzip`/`*` entries, lower-cases kept coding tokens, and drops any coding whose name merely *contains* `gzip` (`x-gzip-frame`, `br-gzip`) — a substring test is not a coding-token match — leaving the forwarded header with that substring only when the client named gzip with a positive weight; it only works while the middleware is the **outermost** entry — Starlette treats the first middleware in the list as outermost, so `NextDNSMCP` moves it there even when the caller supplied it further in. Starlette's `Vary: Accept-Encoding` and excluded-content-type rules are left to Starlette |
| `prefab_ui.renderer.get_generative_renderer_html`, `get_renderer_html` | Both loaders return Prefab's bundled HTML; the composite resource and the generative renderer load it under the one `RENDERER_RESOURCE_URI`; the CSP is declared locally because Python executes in the server sandbox | `mode="bundled"` stays explicit and the HTML stays a single self-contained document |

For a bump touching any row, run the unit suite and container E2E. Re-read the
private FastMCP hook overrides in `src/nextdns_mcp/tool_search.py` (`_search`,
`_make_search_tool`, `_make_call_tool`) even when imports and mypy pass. Re-check
the runtime hooks above as well: active-vs-transport lifespan resolution in
`state.py`, argument `ValidationError` vs body `_ToolBodyError` separation in
`typed_error_tool.py`, `PrefabApp.from_json` validation bypass and the in-place
`RenderedApp` payload cache in `chart_ui.py`, and `app_config_to_meta_dict`
wire keys plus shallow `Tool.model_copy` identity/content assumptions in
`server.py`, `generative.py`, and `tool_search.py`.

## Consequences

- Dependency review has one complete checklist, including assumptions static
  analysis cannot validate.
- Private upstream names remain localized implementation details; their contract
  and failure mode are architectural knowledge recorded here.
- A changed hook requires an explicit compatibility decision and wire-level
  verification, not merely a lockfile update.
