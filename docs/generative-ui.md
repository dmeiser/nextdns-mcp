# Generative UI Trusted-Host Contract

NextDNS MCP exposes a Generative UI provider (`generate_prefab_ui`) that executes Prefab Python in a sandbox and renders the resulting tree in the host client. The generated tree crosses host-controlled boundaries the backend cannot verify, so the **host client** must provide the guarantees below. Where a guarantee is unavailable, the host (not this server) must restrict output to passive, allowlisted components and reject dangerous actions and raw HTML. The server also enforces a display-only allowlist on the trees it returns (see "Backend-side guards"), but that does not sandbox the host page.

## Trusted-host guarantees required

1. **Iframe sandboxing.** Render generated trees inside a sandboxed iframe with `sandbox="allow-scripts"` only; never `allow-same-origin`, `allow-top-navigation`, `allow-forms`, or `allow-popups` unless explicitly required and audited.
2. **Content Security Policy.** Apply a CSP that permits only the server-provided renderer origin and explicitly allowlisted asset domains (`resourceDomains`); block inline eval of untrusted code and `data:`/`javascript:` URIs.
3. **Network/navigation policy.** Block outbound navigation and arbitrary network requests from the rendered tree; only the host may initiate requests, and only to approved origins.
4. **UI-initiated tool calls.** Treat any tool call originating from rendered UI as untrusted input: validate arguments server-side, enforce the same read/write ACLs and profile scoping as direct calls, and require explicit user confirmation for destructive actions.
5. **Chart sizing.** Provide a measurable container width before charts render; charts placed in zero-width containers render blank (see sizing rules in tool docs).

## Fallback when guarantees are unavailable (host obligation)

If the host cannot provide the above (e.g. clients without iframe sandboxing or CSP support), output must be limited to passive, allowlisted Prefab components (text, tables, charts, static layout) and must reject:
- raw HTML or script injection,
- navigation/link actions,
- form submissions and tool calls initiated from UI,
- external resource loading beyond the allowlist.

## Backend-side guards

The server additionally enforces:
- Chart placement validation (charts may not be nested in `Tab` components).
- Read-only gating: when `NEXTDNS_READ_ONLY=true`, the catalog and provider withhold `generate_prefab_ui` — and the tool refuses direct calls — while `search_prefab_components` remains published (`src/nextdns_mcp/catalog.py`, `src/nextdns_mcp/generative.py`).
- Tool annotations on the UI tools: `generate_prefab_ui` is annotated `read_only_hint=False, destructive_hint=False, open_world_hint=False` — it executes generated code, so it is not published as read-only — while `search_prefab_components` is `read_only_hint=True` (`src/nextdns_mcp/generative.py`).
- The composite UI tools `overviewDashboard` and `plotAnalytics`, registered as interactive apps in `src/nextdns_mcp/server.py`, publish Prefab UI views without going through `generate_prefab_ui`, and carry `read_only_hint=True, destructive_hint=False, open_world_hint=True`.
- Renderer resources serve Prefab's self-contained bundled build, with no CDN script or stylesheet tags, and advertise an empty `ResourceCSP` (`resourceDomains`, `connectDomains`, `frameDomains` and `baseUriDomains` are all empty). Generated Python executes only in the guarded server-side Deno/Pyodide sandbox; the browser renderer displays completed results and cannot load its latent Pyodide bridge from an external origin.
- Sandbox memory sizing: each Deno/Pyodide worker is started with `DENO_V8_FLAGS=--max-old-space-size=1024` (`SANDBOX_V8_HEAP_MB = 1024` in `src/nextdns_mcp/generative_sandbox.py`), which bounds the V8 JavaScript old-space heap to 1 GiB per worker. That cap does not bound Pyodide's Python allocations: Pyodide allocates Python objects inside `wasm32` WebAssembly linear memory (`WebAssembly.Memory`), which sits outside V8 old-space and can grow up to the 4 GiB `wasm32` linear-memory ceiling per live worker. With the current `WORKER_POOL_SIZE + MAX_CONCURRENT_SANDBOXES` peak live-process count (2 + 2 = 4 per provider, `src/nextdns_mcp/generative.py`), operators sizing container memory limits must not assume 1 GiB per worker is the total: the theoretical per-worker ceiling above the V8 heap is a further up-to-4 GiB of WebAssembly linear memory, plus Deno/process overhead outside both numbers.
- Generated trees are checked server-side before they leave the server (`validate_generated_tree()` in `src/nextdns_mcp/generative_validation.py`): only allowlisted passive component types (no `Embed`, `Slot` or `DropZone`), only the display-only actions `openLink`, `showToast` and `closeOverlay` (no state mutations, MCP bridge calls, file pickers, app-tool or handler invocations), no `{{ ... }}` interpolation in an action, state key, component type, URL or `let` binding, HTTPS-only links and media sources, and no per-node `style`, inline or external CSS, or app-level `tools`. Component coverage is shape-based and expression-independent: any object whose `type` names a wire component gets the component checks wherever it sits — including table cells, `ExpandableRow` details (`_detail`), and state lists — so reactive row sources such as `rows="{{ items }}"` or a `let` alias stay supported without parsing binding expressions, while plain data records such as `{"type": "MX"}` are not wire types and stay data.
- The wire envelope carries the Prefab protocol version (`{"$prefab": {"version": "0.3"}}` for the pinned `prefab-ui` 0.21.1). Hosts should render with the bundled renderer shipped in the same resource and must not assume compatibility with another `$prefab` version.

Hosts remain responsible for the guarantees above; backend guards are defense in depth, not a substitute.

Why the provider is opt-in, how the sandbox is hardened, and what those guards are in service of is recorded in [ADR 0002](architecture/0002-generative-ui-opt-in-provider.md).
