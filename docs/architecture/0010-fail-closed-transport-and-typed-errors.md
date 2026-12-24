# ADR 0010 — Fail-closed transport boundaries and typed tool errors

Status: accepted (issue #181 and subsequent access-control hardening). Applies to
`src/nextdns_mcp/transport.py`, `src/nextdns_mcp/errors/`,
`src/nextdns_mcp/relaxation.py`, profile-id resolution in composite tools, and
the request guards in the generated-tool path.

Amended in part by [ADR 0011](0011-unified-input-validation-and-server-config.md) (reportable relaxation as pure in-tool normalization and one compiled validator per route). The fail-closed profile and ACL invariants here are unchanged.

## Context

MCP tools need structured failures they can return to callers, while internal
transport and authorization failures must remain exceptions until that boundary.
Calling the raw request helper directly leaks an exception; catching it separately
in each tool creates divergent payloads and loses contract details such as the
404 profile/entry hint.

Fail-open behavior is especially dangerous around profile identifiers. An
`assert` used to narrow a missing identifier disappears under `python -O`, which
can turn it into a request for a literal `/profiles/None/...` URL. A URL whose
profile cannot be classified must not be fetched, and an unsafe generated-tool
identifier must become a typed error rather than a request.

Upstream failures also do not map cleanly onto HTTP status alone. NextDNS reports
a plural `{"errors": [{"code": ...}]}` document behind most 4xx responses, but
some endpoints return the same document behind 2xx (observed on `POST /allowlist`
for an existing entry). Treating status alone as success can publish an upstream
failure as data.

## Decision

**Use one exception-to-payload boundary, deny requests whose target cannot be
validated, normalize upstream error documents regardless of status, and make
input relaxation visible to the caller.**

1. **One tool-facing transport boundary.** Tools call `api_request_payload()` in
   `src/nextdns_mcp/transport.py`. It awaits `_api_request()` and converts the
   ACL's `AccessDeniedError` (typed denial code and profile id) and typed
   `NextDNSError` hierarchy (auth 401/403, rate limit 429, and server 5xx, each
   carrying `status_code`/`response_body`) into the standard payloads from
   `src/nextdns_mcp/errors/`. `_api_request()` raises for every failure,
   including access denial; only the payload boundary returns an error value.
   New tool code must not add a private try/except around `_api_request()`.
2. **One raw-result path and one predicate.** Analytics callers that need the raw
   `(payload, error)` split use `fetch_analytics_payload()` and classify it with
   `is_error_payload()`. A typed failure carries `code` and `error` and never a
   `data` key. Tools must not reproduce that predicate or bypass the wrapper and
   lose `_note_404_on_a_profile_path`'s hint.
3. **Public error-package seams.** `errors/codes.py` owns typed codes and
   `error_payload`; `body.py` owns the bounded response-body read; `upstream.py`
   owns the upstream `errors` document; `rate_limit.py` owns 429 header metadata;
   `exceptions.py` owns the typed hierarchy; and `http.py` composes them through
   `http_error_payload()`. Names beginning with `_` are module-internal, so a
   helper crossing a module boundary uses a public name, enforced by
   `tests/unit/test_error_boundaries.py`.
4. **Status-independent upstream errors.** `_api_request()` normalizes error
   documents returned with either 2xx or 4xx into the same typed failure.
   `http_error_payload()` copies upstream codes into
   `upstream_code`/`upstream_codes`, so callers branch on structured values
   instead of parsing an inlined response body.
5. **Closed profile routing.** A composite that resolves a profile id before
   constructing a URL returns `internal_error` when resolution produces neither
   an id nor an error; it never narrows with `assert`. The access-controlled
   client denies a URL whose profile cannot be classified, and generated tools
   return a typed payload for a missing or unsafe id without issuing a request.
6. **Silent input traps are normalized centrally.** The concrete analytics-window and
   blank-path behavior is declared in
   [ADR 0001](0001-openapi-spec-generated-tools.md). New rewrites for silent upstream
   traps belong in `spec_tools`' `_QUERY_NORMALIZERS` and path guards, not tool prose.
7. **Relaxation must be reportable.** `StripExtraFieldsMiddleware` may drop
   unknown top-level tool arguments and coerce string-typed values, but its result
   carries `ignored_arguments` and a `hint` naming what was not applied. Silent
   dropping would let a model believe arguments such as `privacy={...}` changed
   settings when they were ignored. Every new relaxation must preserve that
   visibility.

## Consequences

- Expected tool failures have one typed shape, while internal callers retain
  exceptions until the explicit payload boundary.
- Missing, malformed, or unclassifiable profile targets fail before a request can
  reach an unintended URL.
- Upstream 2xx error documents cannot masquerade as successful data, and callers
  can act on structured upstream codes.
- Input compatibility behavior remains visible and testable instead of becoming
  silent mutation or silent omission.
