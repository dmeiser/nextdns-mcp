# ADR 0009 — Readiness probes upstream without disclosing credential validity

Status: accepted

## Context

`/health` must verify that the configured API key can reach NextDNS rather than report a constant liveness response. Because the HTTP endpoint is unauthenticated, distinguishing `auth` failures from network failures in the response body would expose a credential-validity oracle. Unbounded polling must not become an upstream request amplifier.

## Decision

**Probe NextDNS over a dedicated raw probe transport, return only a binary HTTP result, and put diagnostics only in the operator log.**

- Return HTTP `200` with exact JSON body `{"status": "ok"}` only when the upstream probe succeeds. Return HTTP `503` with exact JSON body `{"status": "error"}` on every failure. Never include failure `class` (`auth` vs `unreachable`), `reason`, status codes, URLs, or upstream bodies in the HTTP response body.
- Log one operator `WARNING` record per uncached probe on failure containing `class` (`auth` or `unreachable`) and a short `reason` built only from configuration state (key present/absent), HTTP status code, and exception type name. Never log API keys, URLs, upstream response bodies, or merged `httpx` exception strings, and keep `httpx`/`httpcore` loggers at `WARNING`.
- Set a 5-second timeout and cache the probe result for 30 seconds per server. Coalesce concurrent cache misses into one shared in-flight probe task so parallel polls issue one upstream request.
- Send probes through the server's `RawProbeTransport`, which skips profile access control so a local `NEXTDNS_READABLE_PROFILES` denial is never reported as an upstream authentication failure, while enforcing the configured API host destination allowlist and `https` scheme.
- Own the probe transport, 30-second cache, and in-flight task on that server's `ServerResources` and close the transport in `server_lifespan` per [ADR 0004](0004-lazy-singletons-and-server-lifespan.md). Never share a probe cache across two embedded servers.

## Consequences

- Unauthenticated HTTP callers learn readiness without gaining a credential-validity oracle.
- Operators get actionable failure class and reason in server logs while upstream probe load stays bounded to at most one request per 30 seconds per server under polling.
