# ADR 0005 — Curated FastMCP Apps and dashboard boundaries

Status: accepted

## Context

NextDNS MCP serves both non-UI MCP clients (CLI agents, scripts, and models gathering raw JSON data) and MCP Apps hosts rendering interactive analytics views (`overviewDashboard` and `plotAnalytics`). Static server-rendered component trees force a full LLM turn and upstream API refetch for purely visual switches (table filtering or Table/Bar/Pie toggles), while sharing time-series primitives across UI modules risks pulling `prefab_ui` into non-UI OpenAPI request paths.

Adopting `FastMCPApp` in `fastmcp==4.2.9` and `prefab-ui==0.21.1` requires solving three framework behaviors: (1) `FastMCPApp.ui()` auto-provisions an upstream renderer whose bundled mode sets `meta.csp = None` with no `<meta>` CSP tag (and whose default mode serves a `cdn.jsdelivr.net` stub); (2) wrapping `PrefabApp` directly in `ToolResult(content=summary, structured_content=app)` bypasses `_meta.fastmcp.toolNames` annotation (`app_name=None`), breaking `CallTool` rebinding under `mount(..., namespace=...)`, whereas returning bare `PrefabApp` emits generic `"[Rendered Prefab UI]"` text; and (3) `@app.tool` registers hashed `__<12hex>_<name>` addresses via plain `Tool.from_function` (which lacks typed error payloads) while `CallTool` (`extra="ignore"`) silently drops the nonexistent `result_key` argument shown in upstream docs.

## Decision

**Preserve all plain JSON tools alongside one `FastMCPApp("analytics")` provider registered via public `app.add_tool`, unify UI rendering on a single content-hashed air-gapped resource, drive visual switches with client-side `Rx`, and isolate pure analytics primitives from `prefab_ui`.**

1. **Plain JSON preservation and `FastMCPApp("analytics")` registration.**
   - Keep all 78 OpenAPI-generated `SpecApiTool`s (including delegated `downloadLogs`) and `dohLookup` as plain JSON tools ([ADR 0001](0001-openapi-spec-generated-tools.md)).
   - Mount one `FastMCPApp("analytics")` provider via `server.add_provider`. Construct entry and callback tools as `TypedArgumentTool` / `DigestTool` instances carrying explicit `meta={"ui": app_config_to_meta_dict(AppConfig(resource_uri=CANONICAL_RENDERER_URI, visibility=...))}` and register them through public `analytics_app.add_tool(tool)` ([ADR 0008](0008-upstream-integration-compatibility-surface.md)), deriving `published_tool_names()` from the same registration declarations.
   - Entry tools (`overviewDashboard`, `plotAnalytics`, `visibility=["model"]`) return `RenderedView(summary_markdown, app)` on success, where `summary_markdown` (`<= 2 KiB`) reports key totals and top rows for models and non-App hosts. `DigestTool` overrides public `Tool.convert_result`: on `RenderedView`, call `base = super().convert_result(raw.app)` so FastMCP populates `_meta.fastmcp.toolNames` and rebinds `CallTool` targets across `mount` namespaces, then return `ToolResult(content=raw.summary_markdown, structured_content=base.structured_content, meta=base.meta)`. Never use `RenderedApp` subclasses.

2. **One canonical content-hashed renderer resource, CSP, and HTTP compression.**
   - Register exactly one bundled self-contained renderer resource at `ui://nextdns/renderer-<sha12>.html` (`PREFAB_BUNDLED_RENDERER=1` default) shared by curated and generative UI ([ADR 0002](0002-generative-ui-opt-in-provider.md)); never advertise upstream auto-renderer URIs or register duplicate `ui://nextdns/...` resources.
   - Declare explicit empty `ResourceCSP` lists (`resourceDomains`, `connectDomains`, `frameDomains`, `baseUriDomains` all `[]`) in resource `meta.ui.csp` and inject `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:;">` into the HTML.
   - Keep `GzipNegotiationMiddleware` outermost (preventing Starlette's case-sensitive `"gzip"` substring check from compressing `Accept-Encoding: gzip;q=0`) ahead of `GZipMiddleware(compresslevel=5)` (numeric delivery gates in [ADR 0011](0011-deterministic-gates.md)).

3. **Client-side `Rx` layouts, read-only `visibility=["app"]` callbacks, and visibility rules.**
   - Seed bounded analytics rows into `PrefabApp(state=...)` and switch views client-side with zero server calls via `Select(name="viewMode")` with `SelectOption` children (`Select` has no `options=` field), `If(Rx("viewMode") == ...)` / `Elif` / `Else` (`Condition`) outside `Tab` (never nest charts inside `Tab` panels due to 0 px Recharts width initialization), and `DataTable(columns=..., rows=..., search=True, paginated=True, page_size=25)` (never `searchable=`). Keep `Card` padding consistent (never mix `CardHeader` subcomponents with `Card(css_class="p-6")`), use `#RRGGBB` hex series colors, and strip `{ } ; : \ " '` delimiters from display labels.
   - Expose read-only callbacks `refreshDashboardSection` (returning `{"rows": [...], "summary": "..."}`) and `domainLookup` (returning `{"records": [...], "summary": "..."}`) with `AppConfig(visibility=["app"])` and `read_only_hint=True`. Wire `CallTool` actions via `on_success=[SetState("rows", RESULT.rows), SetState("summary", RESULT.summary)]` (and `SetState("records", RESULT.records)` for `domainLookup`), where `RESULT = Rx("$result")` receives `structuredContent`; never pass `result_key`.
   - Treat `visibility=["app"]` strictly as audience metadata, never authorization: raw wire `tools/list` still includes app-only tools with `_meta.ui.visibility` for MCP Apps host filtering while `search_tools` excludes them via `is_model_visible` ([ADR 0003](0003-bm25-progressive-tool-disclosure.md)). Enforce profile ACLs and `ServerConfig.read_only` on every callback ([ADR 0010](0010-fail-closed-transport-and-typed-errors.md)).

4. **Neutral chart-primitive and dashboard module boundaries.**
   - Keep `src/nextdns_mcp/charts.py` pure (range resolution, series point budgets, row math) with zero imports from `prefab_ui` so `SpecApiTool` prices series requests without loading UI modules ([ADR 0004](0004-lazy-singletons-and-server-lifespan.md)).
   - Separate dashboard responsibilities cleanly across `data` (transport fan-out, KPI math, pre-shaped rows), `components` (pure Prefab view builders taking explicit parent containers), `formatters` (`<= 2 KiB` Markdown digests), `constants` (UI-free section vocabulary), and `tool` (provider registration). Enforce module layering and `prefab_ui` isolation via `import-linter` and Ruff privacy rules ([ADR 0011](0011-deterministic-gates.md)).

## Consequences

- Non-App hosts retain the full JSON surface and receive concise Markdown digests on visual entry tools, while MCP Apps hosts get sub-millisecond zero-call `Rx` view toggles and namespace-safe read-only refresh callbacks.
- One content-hashed renderer resource eliminates duplicate registrations, ensures explicit dual-layer CSP enforcement, and allows MCP hosts to cache the ~7 MB bundle by URI.
- Pure `charts.py` and declarative `import-linter` contracts keep OpenAPI tool startup free of `prefab_ui` without brittle source-grepping boundary tests.
