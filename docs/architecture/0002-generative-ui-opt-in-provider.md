# ADR 0002 — Opt-in generative UI: hermetic sandbox and wire contract

Status: accepted

## Context

Executing model-authored Python (`generate_prefab_ui(code, data)`) inside a server that holds `NEXTDNS_API_KEY` introduces two distinct threat boundaries: server-side code execution (environment secret exposure, cross-call interpreter poisoning, unbounded heap or disk growth, and orphaned subprocesses) and client-side rendering of untrusted wire trees (`PrefabApp.from_json` uses `model_construct`, bypassing Pydantic field validation, while Prefab's bundled renderer spreads unknown component props onto DOM nodes and mounts `{type: "<string>"}` component dicts inside `DataTable` cells and `ExpandableRow` `_detail`).

Default-on generative UI turns every DNS deployment into a code-execution host, while reusing a warm Pyodide interpreter across renders leaks shared class mutations (`Card.EVIL` monkeypatching) across prompt-injected DNS payloads because Pyodide `0.27.8` provides no hermetic JS+WASM snapshot rollback API. Host-side sandboxing obligations are specified in [docs/generative-ui.md](../generative-ui.md).

## Decision

**Ship generative UI strictly opt-in, execute every render in a disposable single-use Deno/Pyodide subprocess over a content-addressed persistent/pre-baked cache, and validate serialized wire trees against a closed component-property and local-state contract.**

1. **Opt-in mount, catalog parity, and read-only gating.**
   - Mount `PrefabGenerativeUI` only when `NEXTDNS_GENERATIVE_UI` parses as `true`/`1`/`on`/`yes`; reject unrecognized boolean tokens at startup with `ConfigurationError`.
   - Derive conditional catalog names from one source (`published_tool_names()`): publish both `generate_prefab_ui` (`read_only_hint=False, destructive_hint=False, open_world_hint=False`) and `search_prefab_components` (`read_only_hint=True`) normally, and withhold and refuse `generate_prefab_ui` whenever the server's `ServerConfig` is `read_only` ([ADR 0004](0004-lazy-singletons-and-server-lifespan.md)).
   - Point `generate_prefab_ui` at the single canonical bundled renderer URI and CSP defined in [ADR 0005](0005-curated-fastmcp-apps.md).

2. **Disposable single-use worker lifecycle, persistent cache, janitor, and `1 + 2` pool.**
   - Execute every `generate_prefab_ui` call in a fresh Deno+Pyodide subprocess terminated and reaped in `finally` across all transports (`stdio` and `http`). Never reuse an interpreter across renders and never add session-isolation configuration flags.
   - Store the Deno/Pyodide dependency cache at a deterministic path keyed by `sha256(deno.lock)[:16]`: `$XDG_CACHE_HOME/nextdns-mcp/sandbox-<sha16>` on hosts (populated atomically once and sealed owner-only `0o500` directories / `0o400` files) and a build-time pre-populated directory in `Dockerfile` and `Dockerfile.alpine` owned by `root` with read-only `0o555` / `0o444` modes so non-root `appuser` performs zero runtime `cdn.jsdelivr.net` fetches. Grant `--allow-net=cdn.jsdelivr.net:443` only during one-time cache bootstrap, never on render workers.
   - Use `lstat()` on all seal/unseal directory walks so symlinks are never traversed. Run an off-loop startup janitor (`asyncio.to_thread`) before pool warm-up that removes orphaned `nextdns-mcp-sandbox-scratch-*` and legacy temp directories owned by `os.geteuid()` after `lstat()` non-symlink verification.
   - Fix pool constants at `WORKER_POOL_SIZE = 1` and `MAX_CONCURRENT_SANDBOXES = 2` (peak live workers `<= 3`; each worker boots at ~436 MB RSS with a 1 GiB V8 heap limit via `DENO_V8_FLAGS` and up to 4 GiB theoretical `wasm32` linear memory). Count in-flight `_warm_tasks` toward pool capacity, await an already-spawning warm task on checkout instead of spawning uncounted duplicates, replenish the pool after releasing the active render slot, and reap all provider-owned children in `PrefabGenerativeUI.lifespan()` via one cancellation-shielded reap helper.
   - Launch workers through `_RLIMIT_LAUNCHER` (`setrlimit(RLIMIT_FSIZE, 64 MiB)` followed by in-place `os.execvp` into the pre-resolved absolute `deno` binary; fail closed on non-POSIX hosts lacking `RLIMIT_FSIZE`) with a secret-stripped env allowlist, `--no-config`, `--frozen`, `--cached-only` against vendored `runner.js` and `deno.lock` (`npm:pyodide@0.27.8`) resolved via public `importlib` paths ([ADR 0008](0008-upstream-integration-compatibility-surface.md)), `Deno.permissions.revoke` before user code runs, bounded stdout, 32 KiB code / 128 KiB UTF-8 JSON data / 256 KiB result budgets, and 10 s execution / 60 s startup timeouts (numeric latency gates in [ADR 0011](0011-deterministic-gates.md)).

3. **Single component registry, closed wire validation, AST pre-checks, and model guidance.**
   - Maintain one canonical component registry (`src/nextdns_mcp/apps/generative/components.py`) driving `SANDBOX_PRELUDE` imports, `ALLOWED_COMPONENT_TYPES`, per-component wire property allowlists (`model_fields` names/aliases plus `type`, `key`, `children`, `let`), and chart/tab sets. Never override `DataTable` with a positional subclass shim in `SANDBOX_PRELUDE`.
   - Validate the worker's serialized `wire` `dict` in one iterative pass (`validate_generated_tree`) and return `ToolResult(content=summary, structured_content=wire)` directly without `PrefabApp.from_json` re-parsing or `RenderedApp` subclassing:
     - Allow only top-level envelope keys `{"$prefab", "view", "state", "css", "mode"}` with `$prefab == {"version": "0.3"}` and `mode` in `{"light", "dark"}` (`tools` rejected).
     - Enforce per-component closed prop allowlists (rejecting `dangerouslySetInnerHTML`, `is`, `srcDoc`, `formAction`, and `style` dicts) and utility-token charsets on `css_class`, `cell_class`, and `header_class`.
     - Promote dicts in data positions (`DataTable` `rows`, `ExpandableRow` `_detail`, `state`, and `SetState` literals) to component validation whenever `node.get("type") in ALL_RENDERER_COMPONENT_TYPES` (`ALLOWED_COMPONENT_TYPES | DISALLOWED_RENDERER_COMPONENT_TYPES`), where `DISALLOWED_RENDERER_COMPONENT_TYPES` rejects `Embed`, `Slot`, `DropZone`, `Svg`, `Mermaid`, `Audio`, `Video`, and `Image`. Scope `$`-prefix state-key checks strictly to component props and top-level `wire["state"]` keys so DNS rows such as `{"type": "TXT", "name": "$ORIGIN"}` pass as data.
     - Allow local state actions (`setState`, `toggleState`, `appendState`, `popState`) with static non-`$` keys plus `openLink` (literal `https://` `url`, no `{{ }}`), `showToast`, and `closeOverlay`; ban `toolCall`, `fetch`, `sendMessage`, `updateContext`, `invokeAppTool`, `callHandler`, `setInterval`, `openFilePicker`, and `requestDisplayMode`.
     - Validate `wire["css"]` by O(1) membership in a precomputed `frozenset` of `PrefabApp(theme=Theme(accent=h)).to_json()["css"]` (`h` in `0..360`) plus `DASHBOARD_THEME`; require `#RRGGBB` or `var(--chart-1..5)` chart colors, delimiter-free `dataKey`/slice labels, literal `https://` `Link.href`, and literal `Markdown.content` without `{{ }}` (reactive text uses `Text`/`Metric` `.rx`).
   - Run a single-pass pre-sandbox AST check (`code_checks.py`) rejecting charts nested inside `Tab` across all four syntactic forms, checking component kwargs against `model_fields` names/aliases with `difflib.get_close_matches` suggestions (`searchable` -> `search`), and rejecting banned component/action imports with actionable alternatives.
   - Keep `GENERATE_DOC` to 200–250 words backed by sandbox-tested canonical recipes, and append a fixed compatibility footer to `search_prefab_components` noting the upstream `result_key` no-op and `toolCall` ban without mutating upstream guide text.

## Consequences

- Default deployments expose zero code-execution surface, while opt-in hosts gain local-state interactive Prefab composition with air-gapped CSP, cross-call process hermeticity, and zero runtime CDN dependencies.
- Closed `model_fields` property validation, `Theme` frozenset checks, and `ALL_RENDERER_COMPONENT_TYPES` table-cell promotion close DOM-prop, CSS, and cell-mounting injection paths without fragile regex sanitizers.
- Disallowing `toolCall` and external media inside generated views keeps generative UI strictly display-and-local-state; interactive server callbacks belong exclusively to curated `FastMCPApp` views ([ADR 0005](0005-curated-fastmcp-apps.md)).
