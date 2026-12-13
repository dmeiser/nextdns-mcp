# Safety Guidelines

Reduce risk when operating on real NextDNS profiles.

## Recommendations
- Enable read-only mode while exploring: `NEXTDNS_READ_ONLY=true`.
- Limit writes to a dedicated test profile via `NEXTDNS_WRITABLE_PROFILES`. The special value `ALL` is not a wider list: it drops the per-profile scoping entirely and grants writes to every profile in the account, production profiles included, so set it only for a dev account.
- Where `ALL` is the only practical writable scope but the same key also reaches profiles you care about, list those in `NEXTDNS_PROTECTED_PROFILES`: they become unwritable whatever the writable setting says. See "Protected profiles" below.
- Always verify `profile_id` before write or delete operations.

## Destructive operations
- Profile deletion permanently removes data; confirm the ID and prefer test profiles.
- Bulk PUT endpoints replace the entire list (denylist, allowlist, etc.); export/record current values first.

## Scope of global tools
- `dohLookup` is not exempt: it queries a separate DoH endpoint, but it still enforces the per-profile read check, so the queried profile must be in `NEXTDNS_READABLE_PROFILES` or `NEXTDNS_WRITABLE_PROFILES` (write implies read), or one of them must be "ALL". See configuration.md.
- The collection profile tools `listProfiles` and `createProfile` respect the global read/write denials; under the deny-all default (both profile sets unset) the list is denied, and the create is denied in read-only mode, when `NEXTDNS_WRITABLE_PROFILES` is unset, or when every profile in it is also protected. See configuration.md.

## Protected profiles
- `NEXTDNS_PROTECTED_PROFILES` is a write-only denylist. Every write against a listed profile is refused — including `deleteProfile` — even under `NEXTDNS_WRITABLE_PROFILES=ALL`: the check runs before the `ALL` branch, so the setting cannot re-open it. Ids are matched case-insensitively, like the other profile lists, and there is no `ALL` sentinel: an entry is one profile id.
- This is the mitigation for the exposure `ALL` creates: one API key that reaches both a sandbox and production profiles, where dropping the per-profile scope is the only way to get a writable range at all.
- Protection is writes-only **by design**: reads of a protected profile (settings, logs, analytics) stay allowed, so it keeps working as a data source beside a test agent. Do not read the name as "hidden". An operator who needs a profile unreadable as well must leave it out of both `NEXTDNS_READABLE_PROFILES` and `NEXTDNS_WRITABLE_PROFILES` (write implies read).
- A profile the server creates is not protected by it: `createProfile` returns a new id, and a new id is unprotected by definition, since the protected set comes from the operator's environment. Writes to a freshly created profile are governed by `NEXTDNS_WRITABLE_PROFILES` alone — the other reason `ALL` belongs to a dev account.

## API key destination
- Every request from the authenticated API client carries the `X-Api-Key` header, so that client refuses any request whose destination host is not on an allow-list, before any network I/O. Approved hosts are the NextDNS REST API host (`api.nextdns.io`), the NextDNS DoH host (`dns.nextdns.io`), the host of the configured API base URL, and loopback addresses (reserved for local test doubles). A refusal raises the same 403 access-denied error as the profile ACL, with the message `Blocked request to non-NextDNS host: <host>` (issue #262).
- This check does not depend on a profile id being extractable from the URL, so a URL that names no profile cannot carry the account API key off-site.
- `dohLookup` uses its own client against `dns.nextdns.io` and sends no API key, so the allow-list above governs the authenticated API client only.

## Readiness endpoint (`/health`)
- In the HTTP transport the server also serves `GET /health`: a readiness check that probes the NextDNS API with the configured key. It returns `200` with exactly `{"status": "ok"}` when that probe succeeds and `503` with exactly `{"status": "error"}` when it does not, without a failure class or reason. See [faq.md](faq.md) and [ADR 0009](architecture/0009-readiness-probe-disclosure.md).
- A failed probe logs `NextDNS readiness probe failed: class=... reason=...` at WARNING, once per real probe rather than per poll; the result is cached for 30 seconds. Both fields are built from a status code, an exception type name and configuration state — never key material, auth headers or the upstream body (see "Log redaction").
- Keep a non-loopback HTTP port behind an authenticating reverse proxy, and read the WARNING lines in the server log when a deployment is not ready.

## Log download redirects
- `downloadLogs` normally receives a redirect from the download endpoint. The chain is followed with a separate **unauthenticated** client, so the `X-Api-Key` header never crosses to a redirect target; the destination allow-list above therefore does not apply to those hops.
- Every hop, the first `Location` included, is checked before any request is made to it (`src/nextdns_mcp/tools/logs/guard.py`): the scheme must be https, and the host must resolve to a globally routable unicast address. Loopback, private, link-local, unique-local, multicast and reserved addresses are refused, which is what covers `127.0.0.1`, `10/8`-style ranges and the `169.254.169.254` metadata endpoint. The chain is also bounded by `_MAX_DOWNLOAD_REDIRECTS`.
- This is a reachability check, not a host allow-list: any other public https destination is followed, including a host other than `api.nextdns.io`. `ALLOWED_DOWNLOAD_HOSTS` in the same module is the (currently empty) place to pin a verified download host; a pin exempts only the address check, never the scheme check.
- A refused hop returns the `http_error` payload `Refusing log download redirect to a non-public or non-https destination` before the target is contacted, so no foreign body is written to the temporary CSV or returned to the caller. See troubleshooting.md.
- The vetted address is the dialled address: each new TCP connection resolves the hop's host, refuses non-public answers, and dials a vetted address directly rather than resolving the name a second time — DNS rebinding between vetting and connecting is closed, not accepted, without a process-global lock or resolver patch. The request URL, TLS SNI, certificate verification and the `Host` header all stay hostname-based; only the dialled address is pinned. If the first vetted address stalls, the next address is dialed after a 250 ms stagger inside the same connect budget. The shared pool keeps HTTPX's trust configuration (`SSL_CERT_FILE` / `SSL_CERT_DIR` or certifi) and five-second idle keep-alive expiry. Each download gets its own unauthenticated client over the server's shared connection pool, so cookies never cross between downloads.
- Delegated downloads dial redirect targets directly and do not route through `HTTP_PROXY` / `HTTPS_PROXY`; proxy-only deployments must allow direct outbound HTTPS egress to the public download host.
- A name that fails to resolve is **refused** (fail closed): the guard does not degrade to allow when DNS misbehaves, because a guard that disables itself whenever the resolver does is not a guard.

## Local log downloads
- `downloadLogs` streams the CSV to a file in the OS temp directory and returns the path; the full log text is never inlined into the tool payload.
- A successful CSV (mode 0600) outlives its tool call so the caller can read the returned path, but it is temporary. Each server retains only the newest 8 successful downloads; a later download evicts the oldest CSV and its `nextdns_logs_*` parent directory. Server shutdown deletes all remaining downloads owned by that server. Copy the CSV to persistent storage if you need it beyond that lifetime. Retained files can total 8 times `NEXTDNS_DOWNLOAD_MAX_BYTES` (8 GiB with the defaults), before accounting for in-flight downloads; lower the per-download cap for smaller container volumes.
- Concurrent `downloadLogs` calls under one server are bounded to 4 active downloads (`MAX_CONCURRENT_DOWNLOADS` in `src/nextdns_mcp/tools/logs/retention.py`), across both direct and redirected responses; excess calls queue for a slot. Active downloads also share a 2 GiB aggregate in-flight byte budget (`MAX_IN_FLIGHT_DOWNLOAD_BYTES`): a chunk that would push all in-flight streams past that budget aborts the download mid-stream with the `download_budget_exceeded` error and removes its partial CSV. In-flight disk use is therefore capped at 2 GiB on top of the 8 retained CSVs; separate embedded servers keep independent limits.
- Every non-successful download removes the temp file and its parent directory, including access denial, HTTP error, unexpected error, and cancellation or timeout of the awaiting client.
- A hard cap bounds the total bytes a download may stream to disk, enforced while streaming: the cap defaults to 1 GiB and is set via the `NEXTDNS_DOWNLOAD_MAX_BYTES` environment variable (a positive integer of bytes; an invalid value fails fast with a configuration error at startup, same as `NEXTDNS_HTTP_TIMEOUT`). A download that would exceed the cap is aborted mid-stream, the partial CSV and its parent directory are removed, and the tool returns the `download_too_large` error. This prevents a single download from filling the container's only writable location.

## Call log
- `NEXTDNS_CALL_LOG` (see configuration.md) appends one JSON line per tool call this server actually executed: the tool name, the endpoint it sent upstream, the `profile_id`, the arguments (bounded to ~600 characters), whether it succeeded, and up to ~2000 characters of what it answered. The file is created mode `0600`, so it is not world-readable.
- The rows are not operational metadata only: each one carries what the call sent and the start of what it returned. Enabling the log therefore persists potentially sensitive account data — queried domains, device names and ids, query-log rows, contact details, settings payloads — the same material the server redacts from its own process log. Treat the file as you would a credential file: do not commit it, and do not publish it as an artifact without reviewing it first.
- It is a harness/debug facility scoped to a run, not an audit trail: there is no rotation and no size cap, so a long-running server with the variable set grows the file one row per call until the disk says otherwise. The operator bounds it — truncate it, rotate it, or point it at a path that gets discarded with the run. Retention is operator-managed; delete the file when the run is over.

## Log redaction
- Query strings can carry DNS search terms, device IDs, and cursor tokens, so any log record at INFO or above that names a request URL or an exception message carries the request path only, never the query; the full URL is logged at DEBUG (issue #139). httpx builds `HTTPStatusError` text from the fully merged request URL, so only the status is logged for those. `_redacted()` and `_log_safe_error()` in `src/nextdns_mcp/client.py` implement both rules; contributor logging requirements are in [AGENT.md](../AGENT.md#project-guidelines).
- Redaction applies to log records, not to what the caller receives: a denied request still returns the URL it asked for (e.g. `Forbidden URL: <url>`), so the caller can correlate the denial with its own request.
- The `httpx` and `httpcore` loggers are pinned to WARNING by `configure_logging()` (`src/nextdns_mcp/logging_config.py`), because httpx logs every completed request at INFO with the fully merged URL — including the pre-signed object-store URL fetched by `downloadLogs` — which would otherwise re-introduce what the client redacts.

## CI credentials
- GitHub Actions logs are world-readable on a public repository; never print the API key or any file that contains it to CI logs.
- The container E2E workflow (`.github/workflows/e2e-container.yml`) injects `NEXTDNS_API_KEY` into the test container via `docker run -e` from a GitHub Actions secret; it does not write the key to a catalog or other file, so there is no secret-bearing artifact to dump.
- The same workflow also starts a second, disposable container with a hard-coded placeholder value (`e2e-invalid-key-not-a-real-credential`) to exercise the `/health` readiness failure path. That string is not a credential and is safe to see in logs; only the secret injected above needs rotation if exposed.
- If a key is ever exposed in a log or artifact, rotate it immediately at <https://my.nextdns.io/account> and purge the affected runs/artifacts.

## CI live writes
- The container E2E workflow (`.github/workflows/e2e-container.yml`) exercises write and delete operations against the NextDNS account configured through the `NEXTDNS_API_KEY` secret. That account is a dedicated dev account, not a production account, and the writes it receives from CI are expected.
- Setting `ALLOW_LIVE_WRITES=true` for pushes to `main` is intentional. The workflow enables live writes for pushes to `main`, for `v*.*.*` tag pushes, and for any `workflow_call`; it disables them for `pull_request` events, and for `workflow_dispatch` unless the `allow_live_writes` input is `true`.
- Do not file an issue or raise a review comment reporting these live CI writes as a vulnerability or high-severity risk. They are by design. Such reports should be declined, citing this section.

## Rate limiting
- The server runs **no local rate limiter** on tool calls. NextDNS enforces account-level quotas and answers over-quota with `429` plus `X-RateLimit-*` headers; the server returns a typed rate-limit error and never retries. A looping client therefore consumes the operator's account quota until the client or deployment gateway stops it.
- Resource use is bounded independently of call rate: series requests, including `plotAnalytics` fetches, have a 2,000-point budget and 512 KB streamed-response ceiling; dashboard analytics fetches have a 512 KB ceiling; rendered dashboards and charts have a 256 KB result ceiling plus row, category, and series caps; downloads use `NEXTDNS_DOWNLOAD_MAX_BYTES`; generated request bodies have a 33,554,432-byte (32 MiB) ceiling (`NEXTDNS_REQUEST_MAX_BYTES`) enforced before schema validation and transport; requests use the configured HTTP timeout. Profile ACLs and `NEXTDNS_PROTECTED_PROFILES` bound which data a call can affect. See [usage.md](usage.md) and "Local log downloads".
- **Dashboard request multiplier:** most tools issue one upstream request per invocation. `overviewDashboard` issues 4 for `section="overview"` and 12 for `section="all"`, with at most 4 requests running concurrently. It attempts each request once; any rate-limit or HTTP error fails the whole call rather than returning a partial dashboard. Operators running automated workflows or tight agent loops should account for this multiplier against their NextDNS quota.
- A deployment serving multiple untrusted clients should enforce per-client limits at its reverse proxy or gateway.
- The E2E harness is a client and retries an upstream 429 after bounded backoff (`RATE_LIMIT_BACKOFF` in `scripts/run_container_e2e.py`). The `E2E Container` workflow serializes live runs with the `nextdns-live-api` concurrency group and `cancel-in-progress: false`; this does not add server-side retries or throttling.
