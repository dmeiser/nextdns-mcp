# ADR 0010 — Fail-closed transport and typed tool errors

Status: accepted

## Context

MCP callers need structured failures they can branch on, while ACL denials and transport failures must never leak credentials, reach unintended endpoints, or produce divergent ad hoc payload shapes. Concurrent identical reads should coalesce in flight without introducing stale-read caches.

## Decision

**Use one transport error boundary, fail-closed per-request authorization, in-flight-only read coalescing, and immutable typed `ToolResult` refusals.**

1. Route every tool REST request through `api_request_payload()` in `src/nextdns_mcp/transport.py`. Only `transport.py` calls the raising `_api_request()` helper: never call `_api_request()` from tools or wrap it in private try/except blocks.
2. Keep one raw analytics pair `fetch_analytics_payload()` and `is_error_payload()` for callers that need the raw result before building views. Treat a payload as an error iff it is a dict carrying `code` and `error` and no `data` key; use `is_error_payload()` everywhere rather than duplicating predicates. Keep error helpers public across module boundaries.
3. Convert expected failures into the single error payload builder `error_payload(code, message, **extra)` in `src/nextdns_mcp/errors/`, returning `ToolResult(structured_content=payload, is_error=True)` with `structured_content` always populated and never bare `ToolError` exceptions for expected refusals:
   - `missing_required_argument`: a required argument (including `profile_id` after `NEXTDNS_DEFAULT_PROFILE` fallback) is absent or blank. Use this code uniformly on generated, composite, and delegated tools.
   - `invalid_profile_id`: a `profile_id` is malformed or contains path/query/fragment separators (`/`, `\`, `?`, `#`, `..`, `%`, whitespace, braces).
   - `invalid_entry_id`: an `entry_id`/`id` path parameter is unsafe for URL substitution.
   - `access_denied`, `read_access_denied`, `write_access_denied`: destination or profile ACL refusal.
   - `internal_error`: an internal resolver returns neither value nor error, or an invariant fails. Never narrow a nullable resolver result with `assert`.
   - `response_too_large`: response or render body exceeds its configured byte ceiling.
4. Fail closed on every request in `AccessControlledClient`:
   - Authorize destination host (`https` and configured NextDNS host allowlist) and profile ACL (`NEXTDNS_READ_ONLY`, `NEXTDNS_READABLE_PROFILES`, `NEXTDNS_WRITABLE_PROFILES`, `NEXTDNS_PROTECTED_PROFILES`) from one `ProfileAccessControl` snapshot per request obtained through the server's ACL resolver in [ADR 0004](0004-lazy-singletons-and-server-lifespan.md).
   - Refuse `/profiles/...` URLs whose profile segment cannot be classified with `access_denied`; never issue an unclassifiable `/profiles/` request.
   - Enforce ACL identically for UI callbacks (`visibility=["app"]`), direct `call_tool` calls, and `SpecApiTool` calls. Tool `visibility` metadata never grants authorization.
5. Stream and bound response bodies under their configured byte ceilings (`rest_max_response_bytes` for REST, 512 KiB for `;series` endpoints, DoH cap for DoH, `request_max_bytes` for request bodies) using bounded decoded-byte accounting. Reject incomplete compressed streams and unexpected `Content-Encoding` values as typed transport failures; never buffer an unbounded body before checking size. Log URLs only via `redacted(url)` and exceptions only via `log_safe_error(error)`; never log query strings or `HTTPStatusError` merged-URL text at `INFO` or above.
6. Normalize upstream `{"errors": [...]}` documents on both 2xx and 4xx responses into the same typed failure, copying upstream codes to `upstream_code` and `upstream_codes` so callers branch on fields rather than parsing response text. Preserve actionable hints for profile 404s without echoing large upstream bodies.
7. Coalesce concurrent identical reads in flight inside `transport.py` with a small singleflight helper:
   - Key the map on the resolved `AccessControlledClient` identity plus canonical `(method, url, sorted query parameter items)` and only for `GET` requests.
   - Store one shared `asyncio.Task` and `await asyncio.shield(task)` so one caller's cancellation never cancels the shared fetch for other callers.
   - Remove the map entry in `finally` when the task finishes. Cache nothing after completion. Never add TTL read caches or per-profile write-invalidation caches.
8. Never mutate an incoming `ToolResult` or its `structured_content` to attach `ignored_arguments` or hints. Construct a shallow-copied payload dict and return a fresh `ToolResult(content=result.content, structured_content=copied, meta=result.meta, is_error=result.is_error)`. Apply `ignored_arguments` annotation from the in-tool normalizer or tool wrapper before returning, preserving existing summary text in `content` per [ADR 0001](0001-openapi-spec-generated-tools.md).

## Consequences

- Callers can rely on one typed JSON error shape and exact codes on every surface — generated tools, composites, disclosure proxies, and UI callbacks alike.
- Profile targeting cannot fail open through unclassified URLs, `assert` removal, or audience-metadata assumptions.
- Concurrent read bursts share upstream requests without stale-read risk; the transport remains stateless after each request completes.
- Verified by transport boundary contract tests, cancellation tests on singleflight, and redaction tests at `INFO` and above.
