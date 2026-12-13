# ADR 0008 — Upstream integration hooks are an explicit compatibility surface

Status: accepted. Applies to the FastMCP and Prefab UI integration points listed
below, and to dependency changes that touch them. It supplements
[ADR 0002](0002-generative-ui-opt-in-provider.md),
[ADR 0003](0003-bm25-progressive-tool-disclosure.md), and
[ADR 0004](0004-lazy-singletons-and-server-lifespan.md).

## Context

The server deliberately composes upstream frameworks instead of reimplementing
MCP dispatch, search, OpenAPI parsing, UI rendering, and sandbox execution. Some
of the required hooks are private or dynamically dispatched. A rename can therefore
survive import and type checking, then fail only when a request reaches the hook.

`fastmcp` carries a `>=4.1.8` floor in `pyproject.toml` and is deliberately
unpinned above that floor; weekly Dependabot updates change the version resolved
in `uv.lock`. The integration assumptions need one reviewable inventory rather
than scattered comments that can disagree after a dependency bump.

## Decision

**Treat every borrowed upstream hook as a compatibility contract. Keep the
complete inventory here, and re-check it for every relevant dependency bump.**

| Borrowed from | What we do with it | Invariant it carries |
|---|---|---|
| `BM25SearchTransform._search` | Overridden to score the catalog our way (`src/nextdns_mcp/tool_search.py`) | The hook's signature, and that results arrive in the order it returns |
| `BM25SearchTransform._make_search_tool` / `_make_call_tool` | Overridden to re-describe the synthetic pair | The synthetic `search_tools` + `call_tool` pair is still built through these hooks |
| `BaseSearchTransform._max_results` | Read by our `_search` (declared on the subclass, set by the base `__init__`) | The attribute still exists when a search runs |
| `BaseSearchTransform.get_tool_catalog` | The shape middleware's view of the callable catalog, through `MiddlewareContext.fastmcp_context` | The catalog the proxy dispatches against is the one this returns |
| `search_result_serializer` | Passed through to the base constructor; search answers are rendered by our `_render_results` → `_serialize_results`, using cached compaction and the mode's byte budget | The base still accepts the argument, and every answer this transform renders goes through our serialize path |
| Middleware list | First-added runs outermost; order is fixed in `create_mcp_server` | Preserve the execution and call-logging order in ADR 0003 |
| `ctx.fastmcp.call_tool` | The synthetic proxy's dispatch, which re-enters the whole chain | One dispatch per executed call, so one call-log row and no double relaxation |
| `Tool.run` | `SpecApiTool` subclasses `Tool` and overrides `run` entirely (`src/nextdns_mcp/spec_tools.py`) | `run(arguments)` returns a `ToolResult` and never raises for an expected failure |
| `parse_openapi_to_http_routes`, `route.flat_param_schema`, `route.parameter_map` | The generator's whole view of the document | A flat one-level parameter schema, and a parameter map that reports an unknown argument as absent rather than guessed |
| `FastMCP(transforms=...)`, `add_middleware` | Wiring disclosure, relaxation, and the call log | Transforms still apply to `tools/list`, and middleware still wraps every tool call |
| `Provider._list_tools`, `_list_resources`, `lifespan` (`fastmcp.server.providers.base`) | `PrefabGenerativeUI` publishes its tools and renderer resource through these documented hooks, and reaps its own sandbox worker in `lifespan()` | They remain the provider override points, and each server enters exactly one lifespan per provider instance, so shutdown reclaims only that server's subprocess (issues #408, #542) |
| `prefab_ui.generative.execute(code, data=, sandbox=)`, `search_components`, `RESOURCE_URI` | `generate_prefab_ui` hands the wire round trip and `PrefabApp` validation to `execute`, passing our own sandbox; `search_prefab_components` is `search_components` | `execute` accepts any object exposing `run(code, data=...) -> wire dict`, reports worker failures as `RuntimeError` (rewritten into the tool's `ValueError`), and `PrefabApp.from_json` consumes the returned wire dict |
| `prefab_ui.sandbox._pyodide` (`RUNNER_JS`, `PREFAB_SRC`, `DENO_LOCK`) | `DenoPyodideSandbox` builds the worker command from these paths and speaks the runner protocol itself rather than inheriting `PyodideSandbox` | They stay module-level paths, and the wire protocol stays one JSON request line `{id, code, data}` on stdin, one JSON answer line `{id, result}` or `{id, error}` on stdout, and a `pyodide:ready` stderr line before the first answer |
| `prefab_ui.renderer.get_generative_renderer_html`, `get_renderer_html` | Both renderer resources load Prefab's bundled HTML; the CSP is declared locally because Python executes in the server sandbox | `mode="bundled"` stays explicit and the HTML stays a single self-contained document |

For a bump touching any row, run the unit suite and container E2E. Re-read the
private FastMCP hook overrides in `src/nextdns_mcp/tool_search.py` (`_search`,
`_make_search_tool`, `_make_call_tool`) even when imports and mypy pass.

## Consequences

- Dependency review has one complete checklist, including assumptions static
  analysis cannot validate.
- Private upstream names remain localized implementation details; their contract
  and failure mode are architectural knowledge recorded here.
- A changed hook requires an explicit compatibility decision and wire-level
  verification, not merely a lockfile update.
