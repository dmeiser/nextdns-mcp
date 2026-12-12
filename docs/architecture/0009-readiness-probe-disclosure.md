# ADR 0009 — Readiness probes upstream without disclosing credential validity

Status: accepted (issue #603). Applies to `src/nextdns_mcp/health.py`, the raw
probe transport owned by `src/nextdns_mcp/lifespan.py`, and the `/health` HTTP
route.

## Context

A constant successful response would make `/health` a liveness endpoint, not a
readiness check: callers need to know whether the configured credentials can
reach NextDNS. A real probe, however, can distinguish accepted credentials from
rejected ones. The HTTP transport is unauthenticated by design
([docs/safety.md](../safety.md)), so every host that can reach the port can read
the response. Returning an `auth` class and upstream reason would expose a
credential-validity oracle.

Polling creates a second constraint: each health request must not become a new
upstream request, and a local profile ACL denial must not be misreported as an
upstream authentication failure.

## Decision

**Probe NextDNS with the configured API key, expose only a binary readiness
result, and keep diagnostic detail on the operator side of the boundary.**

- Return `200 OK` with exactly `{ "status": "ok" }` only when the upstream probe
  succeeds. Every failure returns `503` with exactly `{ "status": "error" }`.
  Neither the failure class (`auth` or `unreachable`) nor its reason appears in
  the response body.
- Log the failure class and reason at WARNING once per real probe, not once per
  poll. Build those fields from configuration state, status codes, and exception
  type names rather than credentials, response bodies, URLs, or merged exception
  text.
- Use a 5-second probe timeout and cache the result for 30 seconds. Concurrent
  cache misses share one in-flight probe.
- Send through the server's raw probe transport, bypassing profile access
  control so a local ACL denial cannot mask upstream authentication state. The
  transport, cache, and single-flight state belong to the server that registered
  the route and follow the ownership rules in
  [ADR 0004](0004-lazy-singletons-and-server-lifespan.md).

## Consequences

- Readiness reflects actual upstream access without revealing credential
  validity to unauthenticated HTTP callers.
- Operators retain actionable failure detail in logs, bounded upstream traffic,
  and an authentication result independent of local profile policy.
- Cached readiness can be stale for up to 30 seconds; this is the accepted cost
  of bounding probe traffic.
