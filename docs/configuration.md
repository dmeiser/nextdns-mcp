# Configuration Reference

All configuration is done via environment variables.

## Argument Normalization

Each tool normalizes arguments with the pure `normalize_arguments` function in `src/nextdns_mcp/spec/normalize.py` before running its compiled `pydantic_core` validator (see [troubleshooting](troubleshooting.md#extraunknown-fields-in-tool-input)).

The normalizer drops unknown top-level keys, coerces top-level stringified scalars (such as `"true"` to `true` and `"86400"` to `86400`), and returns `ignored_arguments` naming every field that was not applied alongside a `hint`, so a caller never assumes an ignored argument took effect. Validation errors return typed `invalid_argument` payloads. See [ADR 0001](architecture/0001-openapi-spec-generated-tools.md) and [ADR 0010](architecture/0010-fail-closed-transport-and-typed-errors.md).

## Environment variables

| Variable | Type | Default | Required | Description |
|----------|------|---------|----------|-------------|
| NEXTDNS_API_BASE | string (URL) | https://api.nextdns.io | No | Sets the REST base URL and the DoH allowlist host; must use `https://` (a non-https value fails startup with `ConfigurationError`, and every runtime read re-checks it). Read at use time — a long-lived process picks up a changed value on the next client creation (recreate the shared client with `close_api_client()`), no process restart or reimport needed. A client that is still open keeps the base it was created with, and its destination allow-list moves with that base, until it is recreated |
| NEXTDNS_API_KEY | string | - | Yes | API key used for authenticated NextDNS API calls |
| NEXTDNS_API_KEY_FILE | string (path) | - | No | Path to a file containing only the API key (e.g., Docker secret) |
| NEXTDNS_DEFAULT_PROFILE | string | - | No | Default profile ID applied uniformly to every tool whose schema includes `profile_id` when it is omitted or blank; an explicit `profile_id` always takes precedence |
| NEXTDNS_HTTP_TIMEOUT | number (seconds) | 30 | No | HTTP timeout for API and DoH requests. Captured at client construction; changing this setting requires a process restart |
| NEXTDNS_DOWNLOAD_MAX_BYTES | number (bytes) | 1073741824 (1 GiB) | No | Hard cap on the total bytes a single `downloadLogs` may stream to disk; the download is aborted mid-stream when it would be exceeded. Concurrent in-flight downloads on one server share one aggregate byte budget of `max(2 GiB, NEXTDNS_DOWNLOAD_MAX_BYTES)`, raised to the largest per-download cap that server has admitted, and return `download_budget_exceeded` if a chunk would exceed it. Both download paths request `identity` encoding and refuse an unexpected `Content-Encoding` |
| NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS | bool (true/false/1/0/on/off/yes/no) | false | No | Opt-in spreadsheet-safe `downloadLogs` export (CWE-1236). Streams CSV records in one pass to a `0600` temporary file under `NEXTDNS_DOWNLOAD_MAX_BYTES` and prefixes cells starting with `=`, `+`, `-`, `@`, TAB, or CR with `'` (text kept, never dropped). Unset or false writes the CSV unchanged under the same streaming download guard. Oversized records or fields beyond bounded record buffers fail with `download_too_large` rather than buffering unboundedly or emitting an unescaped file. Unrecognized values fail startup with `ConfigurationError`. See "Spreadsheet formula escaping" in safety.md |
| NEXTDNS_REQUEST_MAX_BYTES | number (bytes) | 33554432 (32 MiB) | No | Hard cap on the encoded JSON size of a tool request body; a body over the cap is refused with an `invalid_argument` error naming `request_bytes` and `max_request_bytes` on the exact encoded byte length before schema validation or any upstream request |
| NEXTDNS_REST_MAX_RESPONSE_BYTES | number (bytes) | 33554432 (32 MiB) | No | Hard ceiling on decoded response bytes for non-`;series` REST calls (including unpaginated collections such as `getDenylist`); larger responses fail closed with `response_too_large` while streaming, and incomplete compressed bodies fail closed. `;series` endpoints keep their 512 KB ceiling |
| NEXTDNS_DOH_MAX_RESPONSE_BYTES | number (bytes) | 1048576 (1 MiB) | No | Hard ceiling on decoded response bytes for a `dohLookup` answer; larger responses fail closed with `response_too_large` while streaming |
| NEXTDNS_READ_ONLY | bool (true/false/1/0/yes/no/on/off) | false | No | Disables all write operations when true. Surrounding whitespace is ignored. Unrecognized values fail startup with ConfigurationError |
| NEXTDNS_READABLE_PROFILES | string | (unset) | No | Comma-separated profile IDs allowed for reads; special value "ALL" allows reads of all profiles; empty/unset denies all reads |
| NEXTDNS_WRITABLE_PROFILES | string | (unset) | No | Comma-separated profile IDs allowed for writes; special value "ALL" allows writes to all profiles; empty/unset denies all writes; ignored if NEXTDNS_READ_ONLY=true |
| NEXTDNS_PROTECTED_PROFILES | string | (unset) | No | Comma-separated profile IDs that are NEVER writable, overriding even `NEXTDNS_WRITABLE_PROFILES=ALL`; reads are unaffected — the denylist is writes-only by design, and a profile created by `createProfile` is not covered by it. Intended for data-bearing/production profiles a test agent must not modify or delete. See "Protected profiles" in safety.md |
| NEXTDNS_TOOL_SEARCH | string (off/bm25) | bm25 | No | Progressive tool disclosure via stock FastMCP `BM25SearchTransform`. `bm25` (the default) makes `tools/list` show `overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool`; `search_tools` finds the remaining tools in bounded answers and every real tool stays callable by exact name. `off` advertises every published tool in the listing. An invalid value fails startup with `ConfigurationError` |
| NEXTDNS_GENERATIVE_UI | bool (true/false/1/0/on/off/yes/no) | off | No | Opt-in beta feature: mounts the Prefab Generative UI provider for dynamic Prefab UI authoring in Pyodide (`search_prefab_components` always; `generate_prefab_ui` only when `NEXTDNS_READ_ONLY` is false). Disabled by default. Unrecognized values fail startup with ConfigurationError |
| NEXTDNS_CALL_LOG | string (path) | (unset) | No | Appends one JSON line per executed tool call to the named file: the tool name, the endpoint it executed, the `profile_id`, the arguments (bounded to ~600 characters) and up to ~2000 characters of what the call answered. The file is created mode `0600`. A harness/debug facility scoped to one run — nothing rotates or truncates it, so the operator bounds it. See "Call log" in safety.md |
| MCP_TRANSPORT | string | stdio | No | `stdio` (default) or `http` (streamable-HTTP). Case-insensitive and trimmed. Any other value fails startup with `ConfigurationError`. See "HTTP Transport" in the README |
| MCP_HOST | string | 127.0.0.1 | No | Bind interface for HTTP transport. Loopback-only by default; a non-loopback value is an explicit opt-in that requires reverse-proxy/auth protection |
| MCP_PORT | number | 8000 | No | Port for HTTP transport. Must be an integer in 1-65535; an invalid value fails fast at startup with `ConfigurationError`, like `NEXTDNS_HTTP_TIMEOUT` |
| FASTMCP_CHECK_FOR_UPDATES | string | off | No | FastMCP's automatic update check, disabled by default because it slows startup and can hang offline/CI. Set an explicit FastMCP value (e.g. `stable`) to opt back in |
| FASTMCP_HTTP_HOST_ORIGIN_PROTECTION | string (true/false/auto) | false (FastMCP's own default; `auto` in the container images) | No | FastMCP's HTTP host/origin header validation, which mitigates DNS-rebinding attacks against the unauthenticated HTTP transport. `auto` enforces the check when the bind address is loopback, and additionally Origin-checks any request presenting a loopback `Host` (see the note below). Set it to `false` behind a reverse proxy that already enforces origin checks |

Notes
- `FASTMCP_CHECK_FOR_UPDATES` defaults to `off`, and an explicit value you set is preserved. The `python -m nextdns_mcp.server` entrypoint loads `.env` and applies the default before FastMCP reads its settings, re-executing through `python -m nextdns_mcp` when needed; a shell-exported value takes effect without re-exec. Direct callers receive the same default from `configure()`. See [ADR 0004](architecture/0004-lazy-singletons-and-server-lifespan.md) for the import and lifecycle rationale.
- `FASTMCP_HTTP_HOST_ORIGIN_PROTECTION` is read directly by FastMCP, whose own default is `false`, so an application run has no protection unless you set it. Both container images set it to `auto`. It is deliberately **not** defaulted by the server's `configure()` step: on a loopback bind, turning it on also makes Host allowlisting unconditional, so an implicit default would answer `421 Misdirected Request` to every request that arrives under any name other than `127.0.0.1`, `localhost`, `::1` or the bind address — including the reverse proxy in front of a loopback bind that the README recommends. Enabling it requires configuring the names alongside it:
  - **Behind a TLS-terminating reverse proxy** (e.g. serving `https://mcp.example.com` and forwarding to `127.0.0.1:8000`) needs all three of the following, in order:
    1. **Make the server trust the proxy's forwarded headers.** The server takes the request scheme and client address from `X-Forwarded-Proto` / `X-Forwarded-For` only for proxies it trusts, so trust the proxy's address with the `FORWARDED_ALLOW_IPS` environment variable (it defaults to `127.0.0.1`, which already covers a same-host TLS-terminating proxy; set it explicitly when the proxy runs elsewhere). Without it the server sees a cleartext `http` socket while the browser sends `Origin: https://mcp.example.com`, treats the request as cross-origin and answers `403` to the proxy's own traffic. Never trust every source: a client could then forge `X-Forwarded-Proto` and talk its way past the guard.
    2. **List the public host**: `FASTMCP_HTTP_ALLOWED_HOSTS='["mcp.example.com"]'`. Its value is a JSON array of hostnames (`["a.example", "b.example"]`), not a comma-separated list: FastMCP parses it as JSON, and a bare value such as `mcp.example.com` fails validation at startup. Hostnames are matched without the port, so `mcp.example.com` also allows `Host: mcp.example.com:8000`.
    3. **Then enable the protection**: `FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto`. Enabling it before step 2 answers `421 Misdirected Request` to the proxy's forwarded `Host` and `/mcp` stops serving.

    With that in place this is a working combination — no server flag or code change is needed — so the alternative is simply to leave the protection off and knowingly accept the DNS-rebinding exposure described below.
  - **Plain local use, no proxy** (clients connecting to `http://127.0.0.1:8000/mcp`): `FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto` alone is enough; the loopback names are already allowed.
  - **Leaving it off** keeps FastMCP's `false` default: the loopback endpoint then serves any `Host` and `Origin` a browser can be tricked into sending, which is the DNS-rebinding exposure. The remaining mitigation is the network or reverse-proxy layer (an authenticating proxy, an allowlist, or not exposing the port at all).
- `auto` on a non-loopback bind (e.g. the `MCP_HOST=0.0.0.0` the container images are usually published on) leaves FastMCP's guard largely inert: no `Host` checking happens on that bind, and `Origin` checking happens only for a request that itself presents a loopback `Host`. So the shipped `auto` in those images does not protect the published port; protect it at the network or reverse-proxy layer.
- `NEXTDNS_API_KEY` (or `NEXTDNS_API_KEY_FILE`) is required. An absent or empty key fails fast instead of creating an unauthenticated client: at startup as `MissingApiKeyError`, and again on first client construction as `ConfigurationError`. `MissingApiKeyError` is a subclass of `ConfigurationError`, so a single `except ConfigurationError` covers both.
- `NEXTDNS_HTTP_TIMEOUT` must be a positive number of seconds. Invalid values (e.g. `abc`, `0`, empty) fail fast at startup with a clear `ConfigurationError` instead of a confusing crash deep in client construction. The timeout is captured once when the HTTP clients are constructed; changing this variable requires a full process restart.
- `MCP_TRANSPORT` must be `stdio` or `http` (case-insensitive, trimmed). An unrecognized value (e.g. `https`, `sse`, a typo, or a stray trailing space) fails fast at startup with a clear `ConfigurationError` instead of silently downgrading to a stdio server that speaks no HTTP.
- `MCP_PORT` must be an integer in 1-65535. A non-numeric or out-of-range value (e.g. `abc`, an empty value, `0`, `65536`) fails fast at startup with a clear `ConfigurationError` naming `MCP_PORT`, like the timeout above.
- `NEXTDNS_DOWNLOAD_MAX_BYTES` must be a positive integer of bytes. Invalid values (e.g. `abc`, `0`, `-5`) raise `ConfigurationError`, like the timeout above. See "Local log downloads" in safety.md.
- `NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS` takes the same boolean tokens as `NEXTDNS_READ_ONLY` (`true/false/1/0/yes/no/on/off`, whitespace trimmed); an unrecognized value fails startup with `ConfigurationError`, like the read-only flag. Off is the default: the export stays the raw upstream bytes. See "Spreadsheet formula escaping" in safety.md.
- `NEXTDNS_REQUEST_MAX_BYTES` must be a positive integer of bytes. Invalid values (e.g. `abc`, `0`, `-5`) raise `ConfigurationError` at startup, like the download cap above. When unset it defaults to 33,554,432 bytes (32 MiB), which bounds collection-replacement bodies without guessing an upstream item count.
- `NEXTDNS_REST_MAX_RESPONSE_BYTES` and `NEXTDNS_DOH_MAX_RESPONSE_BYTES` must be positive integers of bytes; invalid values fail startup with `ConfigurationError`.
- `NEXTDNS_CALL_LOG` writes what the calls did, not just that they happened: each row carries the arguments and the start of the answer, so enabling it persists whatever the run touched — queried domains, device names, query-log rows, contact details, settings payloads. The file is created mode `0600`, and it is a harness/debug facility scoped to a run: there is no rotation and no size cap, so an operator who sets it on a long-running server must bound and truncate the file themselves — retention is operator-managed. See "Call log" in safety.md.
- Profile IDs are lowercase alphanumeric, 6 to 10 characters (the shape `listProfiles` returns). Tool arguments must use that lowercase form. Entries in `NEXTDNS_READABLE_PROFILES`/`NEXTDNS_WRITABLE_PROFILES`/`NEXTDNS_PROTECTED_PROFILES` are normalized to lowercase before comparison, so `2F4A9B` in one of those environment lists matches a tool call for `2f4a9b`.
- `NEXTDNS_PROTECTED_PROFILES` is a **write-only denylist, by design**: reads of a protected profile (settings, logs, analytics) stay allowed so it remains usable as a data source beside a test agent, while every write to it — including `deleteProfile` — is refused even under `NEXTDNS_WRITABLE_PROFILES=ALL`. It is the mitigation for running with `ALL` on a key that also reaches production profiles; see safety.md. It has no `ALL` sentinel (an entry is one profile id), and a profile the server creates with `createProfile` is not protected by it: a new id is unprotected by definition, so writes to it are governed only by `NEXTDNS_WRITABLE_PROFILES`.
- Per-profile checks match the `profile_id` in the URL. Collection profile endpoints (`GET /profiles` for `listProfiles`, `POST /profiles` for `createProfile`) carry no `profile_id` but still respect the global denials above: collection reads are denied when both profile sets are unset, and collection writes are denied in read-only mode, when `NEXTDNS_WRITABLE_PROFILES` is unset, or when every profile in it is also protected.
- `dohLookup` uses a separate DoH endpoint, but it still enforces the per-profile read check: the queried profile must be in the effective readable set, i.e. `NEXTDNS_READABLE_PROFILES` or `NEXTDNS_WRITABLE_PROFILES` ("write implies read", below), or either set must be "ALL".
- "Write implies read": profiles allowed for writes are automatically considered readable.
- Profile access control follows an explicit per-server policy ([ADR 0004](architecture/0004-lazy-singletons-and-server-lifespan.md)). The CLI server (`ServerConfig.from_env()`) resolves ACL **dynamically**: every request re-reads the four profile-access variables, unchanged values reuse a cached parse, and an edit applies from the next request — no restart and no cache invalidation. An embedded server built with an explicit `ServerConfig(mapping)` freezes its ACL **once at construction** and never reads the process environment for ACL decisions, so sibling servers in one process never share or cross profile policy.

## Tool catalog

The server publishes one tool per operation of the bundled OpenAPI document (`src/nextdns_mcp/nextdns-openapi.yaml`): 78 of the document's 79 operations, each named for its own `operationId` (`getAllowlist`, `addToDenylist`, `updateBlockPageSettings`) and taking that endpoint's own arguments — `profile_id` plus the path, query and body fields the endpoint documents, with an endpoint whose body is a JSON array taking the array as one `body` argument the document describes. There is no `operation` argument: the name says what the call does. `streamLogs` — the live query-log Server-Sent Events stream — is the one spec operation that is not published.

Three tools do something no endpoint describes and are registered beside the generated ones: `overviewDashboard` renders interactive Prefab UI dashboards and specialized widgets, `dohLookup` resolves a name over DNS-over-HTTPS, and `plotAnalytics` renders an interactive area chart from analytics data. See [ADR 0001](architecture/0001-openapi-spec-generated-tools.md) for the generation decision, transport ownership, and exceptions.

`NEXTDNS_TOOL_SEARCH` controls listing, not permission: with `bm25` (the default), `tools/list` shows `overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool`, and `search_tools` searches the full catalog with an 8 KiB ranked answer budget (zero-hit queries get a small guidance answer, never a full-catalog dump). `NEXTDNS_TOOL_SEARCH=off` lists every real tool and omits the disclosure block from `initialize`. With `bm25` enabled, `initialize` instructions describe the listed discovery tools and state that exact known tool names can be called directly without listing all tool names. See [ADR 0003](architecture/0003-bm25-progressive-tool-disclosure.md).

## Generative UI sandbox resources

When `NEXTDNS_GENERATIVE_UI` is enabled, every render runs in a disposable Deno/Pyodide worker ([ADR 0002](architecture/0002-generative-ui-opt-in-provider.md), [generative-ui.md](generative-ui.md)). Size containers for the peak, not for idle:

- The worker pool is fixed at `WORKER_POOL_SIZE=1` idle worker plus `MAX_CONCURRENT_SANDBOXES=2` render slots, so at most 3 workers are live at once (peak `<= 3`).
- Measured cost: each worker boots at ~436 MB RSS, so the 3-worker peak is about 1.3 GB before the server process itself. The 1 GiB V8 heap limit and the 4 GiB theoretical `wasm32` linear-memory ceiling bound each worker — they are ceilings, not expected usage, but they are why the pool stays small and memory limits are set against worker ceilings rather than idle RSS.
- The Deno/Pyodide dependency cache is content-addressed and persistent: `$XDG_CACHE_HOME/nextdns-mcp/sandbox-<sha16>` (`sha16` is the first 16 hex characters of `sha256(deno.lock)`; `$XDG_CACHE_HOME` defaults to `~/.cache`). Hosts seal it owner-only after one bootstrap; the container images pre-bake it read-only, so render workers never fetch from a CDN.

## Examples

Bash/Zsh
```bash
export NEXTDNS_API_KEY=sk_live_...
export NEXTDNS_DEFAULT_PROFILE=abc123
export NEXTDNS_HTTP_TIMEOUT=45
export NEXTDNS_READABLE_PROFILES=ALL
export NEXTDNS_WRITABLE_PROFILES=test789
# Never writable, even with NEXTDNS_WRITABLE_PROFILES=ALL (reads still allowed):
# export NEXTDNS_PROTECTED_PROFILES=prod1aa1
# Record every executed tool call for one run (created 0600; no rotation):
# export NEXTDNS_CALL_LOG=./call-log.jsonl
# Read-only mode (overrides writes)
export NEXTDNS_READ_ONLY=true
```

PowerShell
```powershell
$env:NEXTDNS_API_KEY = "sk_live_..."
$env:NEXTDNS_DEFAULT_PROFILE = "abc123"
$env:NEXTDNS_HTTP_TIMEOUT = "45"
$env:NEXTDNS_READABLE_PROFILES = "ALL"
$env:NEXTDNS_WRITABLE_PROFILES = "test789"
# Never writable, even with NEXTDNS_WRITABLE_PROFILES=ALL (reads still allowed):
# $env:NEXTDNS_PROTECTED_PROFILES = "prod1aa1"
# Record every executed tool call for one run (created 0600; no rotation):
# $env:NEXTDNS_CALL_LOG = "./call-log.jsonl"
# Read-only mode (overrides writes)
$env:NEXTDNS_READ_ONLY = "true"
```

