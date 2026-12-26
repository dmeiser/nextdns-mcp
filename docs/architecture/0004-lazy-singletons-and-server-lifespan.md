# ADR 0004 — Per-server resources, configuration, and client lifecycle

Status: accepted

## Context

Two servers built in one process must never share HTTP connection pools, credentials, ACL policy, or shutdown lifecycle. Lazy construction avoids import side effects and cold-start connections, but warm lookups, concurrent first builds, cancellation, and shutdown races must have one deterministic owner.

## Decision

**Own all mutable runtime state in one per-server `ServerResources` instance, resolve it through FastMCP's lifespan context, and make warm client lookup allocation-free.**

1. Keep module imports side-effect-free. Importing `nextdns_mcp` or `nextdns_mcp.server` must not load `.env`, mutate `os.environ`, construct a server or HTTP client, or import `prefab_ui`, `generative_sandbox`, or generative wire validation into `sys.modules`. Apply `FASTMCP_CHECK_FOR_UPDATES="off"` via `os.environ.setdefault` only in `configure()` and the `__main__` entrypoint before `fastmcp` is first imported; re-exec once through `python -m nextdns_mcp` only when needed to apply that default before FastMCP settings load. Never mutate FastMCP's live settings object.
2. Hold every per-server mutable dependency in `ServerResources` (`src/nextdns_mcp/resources.py`, absorbing `lifespan.py` and `state.py` ownership helpers): API client owner, readiness probe client owner, DoH client owner, download byte-budget registry, redirect client owner, and immutable `ServerConfig`. Publish it in `server_lifespan` under one key in `Context.lifespan_context`. Resolve it with one function `request_resources()` checking active FastMCP `Context.lifespan_context` first, then transport `fastmcp_request_ctx.get().lifespan_context` for non-tool HTTP routes.
3. Never use module-level `__getattr__` singleton shims (`mcp`, `mcp_server`, `api_client`), `ambient_resources` context variables, process-global client dictionaries, or `*_owned` context-var registries. Standalone scripts and tests pass `ServerResources` or a `transport` callable directly into constructors. Build embedded servers with `build_mcp_server(config)` so two servers in one process own disjoint `ServerResources`.
4. Make `ServerConfig` an immutable snapshot with defensive `MappingProxyType(dict(_environ))` copying in `__post_init__` on every construction path. Include `dynamic_acl: bool`:
   - `ServerConfig.from_env()` sets `dynamic_acl=True` for the CLI process server: `_authorize` resolves ACL per request by calling `parse_profile_access_control(read_only, readable, writable, protected)` decorated with `@lru_cache(maxsize=16)` on the four raw `os.environ` strings. Unchanged strings reuse the cached `ProfileAccessControl`; changed strings apply on the next request.
   - Explicit `ServerConfig(mapping)` sets `dynamic_acl=False`: compute `ProfileAccessControl` once from the mapping at construction and return that frozen value on every request. Embedded servers never read process `os.environ` for ACL decisions.
   - Validate all boolean, mode, and byte-cap env values strictly at snapshot creation (`ConfigurationError` on unknown tokens); validate `NEXTDNS_HTTP_TIMEOUT` and `NEXTDNS_API_BASE` on client construction so `/health` still serves `503` per [ADR 0009](0009-readiness-probe-disclosure.md). Pass `ServerConfig` into `AccessControlledClient`, DoH client, and request byte-cap checks; never call `os.environ` inside `_authorize`, tool bodies, or middleware.
5. Implement `LazyAsyncClientOwner` (`src/nextdns_mcp/clients.py`) with a synchronous warm fast path:
   - `get_async()` starts with `client = self._client; if client is not None: return client` — zero `asyncio.create_task` calls and no lock acquisition when warm.
   - On an empty slot, build the client factory (which may read key files) in `asyncio.to_thread` inside one locked build task tracked in `_pending_builds` and awaited through `asyncio.shield` so caller cancellation never abandons an unowned client.
   - Track an integer `_generation` incremented at the start of `aclose()`. `aclose()` marks the generation retiring, awaits pending build tasks from that generation uninterruptibly with `asyncio.shield` (suppressing build exceptions), detaches `_client` before awaiting `client.aclose()`, and closes any client built for the retiring generation. Callers arriving after `aclose()` begins build on the new generation and never receive a client being closed. `aclose()` is idempotent and concurrent with `get()`/`get_async()`.
6. Close resources deterministically in `server_lifespan` using `contextlib.AsyncExitStack` so every registered client closes even when an earlier close raises. Drain in-flight redirect chains before closing the redirect client, and stop only subprocesses owned by the closing server instance. Never use a process-global sandbox or client registry to clean up one server's resources.
7. Build non-UI modules (`spec/`, `charts.py`, `transport.py`, `clients.py`, `call_log/`) without importing `prefab_ui` or generative validator modules; verify via a fresh-subprocess `sys.modules` test and `import-linter` contracts in [ADR 0011](0011-deterministic-gates.md). Enforce the warm `get_async` latency and race budgets in [ADR 0011](0011-deterministic-gates.md).

## Consequences

- Warm API lookups cost one attribute read, and cold builds cannot leak unclosed clients across cancellation or shutdown races.
- CLI operators keep next-request ACL env updates; embedded multi-server hosts get strict per-server ACL and client isolation.
- Import-time side effects and lazy module shims are impossible without failing contract tests or `import-linter`.
