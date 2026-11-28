"""The API transport: execute a request through the access-controlled client and return a typed payload.

SPDX-License-Identifier: MIT

Every generated tool and every hand-written one that talks to the NextDNS API
reaches it through this module. It owns exactly one thing: sending a request
through ``client.get_api_client()`` - the current owner's access-controlled
client, which enforces the
profile read/write allowlists, read-only mode and the protected-profile
denylist - and turning every way a request can fail into the standardized
payload shape the server documents (the ``errors`` package):

- an ``AccessDeniedError`` from the ACL layer (no network request was made at
  that point) is logged with redaction and raised like every other failure;
- an upstream HTTP failure becomes the typed exception matching its status
  (auth / rate-limit / server);
- a 2xx that carries an error document instead of a payload is normalized into
  the same typed failure, because returning it as data would make an error
  look like a success;
- ``api_request_payload`` is the one place that turns those raised failures -
  including the ACL denial - into the standardized payloads;
- a 404 under ``/profiles/<id>`` gets the hint naming both ids it could be
  blaming, because upstream does not say which one is wrong.

``utils`` deliberately does not live here: it validates and normalizes values
and imports no network layer at all. The dependency runs one way - transport
imports client - and the call log, the client and the transport share their
few names in common through ``constants``.

There is deliberately no rate limiter in this module: upstream 429 handling is
never retried and the request/download bounds above cover the expensive axes;
the reasoning (and where a per-client limiter belongs instead) is in
``docs/safety.md`` under "Rate limiting" (issue #266 review, SEC-5).

Tests replace these functions by attribute on this module (or on the calling
module that imports them), which is why call sites resolve them as module
globals rather than capturing them at construction time.
"""

import logging
import re
from typing import Any

import httpx

from . import client
from .client import AccessDeniedError, log_safe_error, redacted
from .errors import (
    ErrorCode,
    NextDNSAuthError,
    NextDNSError,
    NextDNSRateLimitError,
    NextDNSResponseTooLargeError,
    NextDNSServerError,
    error_payload,
    http_error_payload,
    response_body_text,
    upstream_error_codes,
)

logger = logging.getLogger(__name__)

# Response ceiling for `;series` time-series endpoints, enforced while
# streaming by `_request_capped`. Lives here - the module that enforces it -
# rather than in `spec_tools`, because `tools.plots` needs it too and
# importing it from `spec_tools` kept a plots<->spec_tools import cycle alive
# (issue review, cycle finding).
MAX_SERIES_RESPONSE_BYTES = 512_000

# The attribute a transport sets to declare that it enforces a response byte
# ceiling itself. ``_request_capped`` streams the body and refuses the
# overshoot, so a payload from this module's request function is a body the
# wire already held under the ceiling, and the caller does not have to measure
# it again. The declaration is the transport's claim, not the caller's guess:
# a callable that merely names ``max_response_bytes`` in its signature says
# nothing about what it does with it, and gets no credit for a measurement it
# never made.
RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE = "enforces_response_cap"


def access_denied_payload(code: str, message: str, profile_id: str) -> dict[str, Any]:
    """Build the standardized error payload for an access denial (issue #178).

    The one builder for every denial the server reports, from either door: the
    transport's (``access_denied_payload_for`` wraps the raised
    ``AccessDeniedError``) and the DoH tool's gate, which enforces the same
    read rule without an exception in hand. Carries the typed denial ``code``
    (``read_access_denied`` / ``write_access_denied`` / ``access_denied``), the
    full denial reason in ``error``, the denied ``profile_id``, and a nominal
    ``status_code`` of 403 for caller compatibility.
    """
    payload = error_payload(code, message, status_code=403)
    payload["profile_id"] = profile_id
    return payload


def access_denied_payload_for(exc: AccessDeniedError) -> dict[str, Any]:
    """The standardized denial payload for a raised :class:`AccessDeniedError`.

    A refusal that carries its own payload (the collection-create refusal,
    whose contract predates the typed 403 denial) is passed through instead of
    being restyled as a profile denial.
    """
    if exc.payload is not None:
        return dict(exc.payload)
    return access_denied_payload(exc.code, exc.message, exc.profile_id)


def _handle_api_error(e: NextDNSError) -> dict[str, Any]:
    """The standardized error payload for a raised :class:`NextDNSError`."""
    cause = getattr(e, "__cause__", None)
    if cause is not None and isinstance(cause, httpx.HTTPError):
        return http_error_payload(str(e), cause)
    if getattr(e, "response", None) is not None:
        # Typed error built directly around a response (e.g. an upstream 2xx
        # that carried an error document); keep its structured body instead of
        # flattening to an internal error.
        return http_error_payload(str(e), e)
    return error_payload(ErrorCode.INTERNAL_ERROR, str(e))


async def _api_request(
    method: str,
    url: str,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    max_response_bytes: int | None = None,
) -> dict[str, Any]:
    """Make an HTTP request through the access-controlled client and return JSON.

    Every failure is raised as a typed exception: an ACL denial raises the
    original ``AccessDeniedError`` (with its denial code and profile id), and
    all other failures raise a ``NextDNSError`` subclass with status_code and
    response_body attributes, so callers can implement retry-with-backoff for
    429 or circuit-breaking for 5xx. Callers that want payloads await
    ``api_request_payload``, where the denial becomes
    ``{"error": ..., "code": "read_access_denied" | "write_access_denied" | "access_denied", "status_code": 403, ...}``.
    ``NextDNSError`` is the base exception, with subclasses ``NextDNSAuthError`` (401/403), ``NextDNSRateLimitError`` (429), and ``NextDNSServerError`` (5xx).
    For non-HTTP failures, a ``NextDNSError`` is raised with status_code=None.
    Tools that report failures as payloads should await ``api_request_payload``,
    which applies this conversion.

    ``max_response_bytes`` caps the response body at the caller's ceiling: the
    body is streamed and read no further than the cap, so an oversized answer
    never fills transport memory and is never JSON-decoded - the refusal comes
    from the wire, not from the finished document.
    """
    try:
        return await _api_request_json(
            method, url, params=params, json_body=json_body, max_response_bytes=max_response_bytes
        )
    except AccessDeniedError as e:
        # Raised by the ACL layer before any network request. Logged redacted
        # here and re-raised like every other failure; a real upstream 403
        # (raise_for_status) still takes the httpx.HTTPError branch, and the
        # payload translation lives in api_request_payload.
        logger.warning(f"Access denied in {method} {redacted(url)}: {log_safe_error(e)}")
        raise
    except NextDNSError:
        # Already typed (including the 2xx-with-error-document case in
        # _api_request_json); re-raised so the generic branch cannot strip its
        # status/response.
        raise
    except httpx.HTTPError as e:
        logger.error(f"HTTP error in {method} {redacted(url)}: {log_safe_error(e)}")
        raise _typed_http_error(f"HTTP error in {method} {url}: {e}", *_http_error_parts(e)) from e
    except Exception as e:
        logger.error(f"Unexpected error in {method} {redacted(url)}: {log_safe_error(e)}")
        raise NextDNSError(f"Unexpected error in {method} {url}: {e}", status_code=None) from e


async def _api_request_json(
    method: str,
    url: str,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    max_response_bytes: int | None = None,
) -> dict[str, Any]:
    """Send the request and return its JSON document, raising typed errors on failure.

    With ``max_response_bytes`` the response arrives through the client's
    streaming path and the body is read only up to the cap; crossing it raises
    :class:`NextDNSResponseTooLargeError` with nothing oversized ever buffered
    or parsed. The capped body is then re-exposed as an ordinary buffered
    :class:`httpx.Response` so the status, empty-body and error-document
    handling below is the same on both paths.
    """
    response = (
        await client.get_api_client().request(method, url, params=params, json=json_body)
        if max_response_bytes is None
        else await _request_capped(method, url, params, json_body, max_response_bytes)
    )
    response.raise_for_status()
    if _is_empty_success(response):
        return {"success": True}
    data = response.json()
    _reject_error_document(method, url, response, data)
    return data


async def read_body_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """Read a (possibly streaming) response's decoded body until ``max_bytes`` is reached.

    ``aiter_bytes`` yields decoded bytes, so the result is what would be
    parsed. The read stops after the whole chunk that reaches ``max_bytes``,
    so the result exceeds ``max_bytes`` by up to one chunk, and is shorter
    only at end-of-stream. The caller is the download guard's bounded
    error-body read; its ``response_body_truncated`` flag is set either when
    the returned body runs past the guard's byte slice or when the decoded
    prefix exceeds ``MAX_RESPONSE_BODY_CHARS``.
    """
    parts: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        parts.append(chunk)
        total += len(chunk)
        if total >= max_bytes:
            break
    return b"".join(parts)


def buffered_response(status_code: int, headers: httpx.Headers, body: bytes, request: httpx.Request) -> httpx.Response:
    """Rebuild a buffered response around decoded body bytes, stripping stale headers.

    The body bytes are already decoded, so the copied headers must not keep
    ``content-encoding`` (or the now-wrong ``content-length``): an
    :class:`httpx.Response` built with ``content=`` runs its decoder at
    construction, and leaving the header would decompress the plain body a
    second time and die with a zlib "incorrect header check" (real-world:
    the NextDNS edge gzips larger ``;series`` answers).
    """
    stripped = httpx.Headers(headers)
    stripped.pop("content-encoding", None)
    stripped.pop("content-length", None)
    return httpx.Response(status_code, headers=stripped, content=body, request=request)


async def _request_capped(
    method: str, url: str, params: dict[str, Any] | None, json_body: Any, max_response_bytes: int
) -> httpx.Response:
    """Stream the response, buffering it only while it stays under the cap.

    The cap counts *decoded* body bytes - the bytes that would be parsed and
    returned - which ``aiter_bytes`` yields after undoing any content
    encoding, and the boundary is exact: a body of exactly
    ``max_response_bytes`` passes, and a longer one is refused before the
    chunk that crosses the cap is ever appended.
    """
    async with client.get_api_client().stream(method, url, params=params, json=json_body) as streamed:
        body = bytearray()
        async for chunk in streamed.aiter_bytes():
            if len(body) + len(chunk) > max_response_bytes:
                # Checked *before* the append: a body that would cross the
                # cap is refused with the overshoot never buffered, so the
                # buffered amount never exceeds the cap by even one byte.
                raise NextDNSResponseTooLargeError(
                    f"HTTP response to {method} {url} exceeded the {max_response_bytes}-byte response ceiling",
                    max_response_bytes=max_response_bytes,
                )
            body += chunk
        return buffered_response(streamed.status_code, streamed.headers, bytes(body), streamed.request)


def _http_error_parts(error: Exception) -> tuple[int | None, Any]:
    """The ``(status_code, response_body)`` carried by an httpx error, if any."""
    return _response_error_parts(getattr(error, "response", None))


def _is_empty_success(response: httpx.Response) -> bool:
    """A 204, or a 2xx with no body, is a successful write with nothing to return."""
    return response.status_code == 204 or not response.content


def _reject_error_document(method: str, url: str, response: httpx.Response, data: Any) -> None:
    """Raise when a 2xx answer is actually an error document; return when it is data.

    Observed: POST /allowlist on an existing entry returns 200
    ``{"errors":[{"code":"duplicate"}]}``, while the same condition on
    /privacy/blocklists returns 400. Returning that body as if it were data
    makes an error look like a success; it is normalized into the same typed
    failure every other upstream error produces. The code is named by
    ``http_error_payload`` from the body, so this message only has to say that
    the status lied.
    """
    if not (upstream_error_codes(data) and "data" not in data):
        return
    raise NextDNSError(
        f"HTTP error in {method} {url}: upstream answered {response.status_code} "
        "with an error document instead of a payload",
        status_code=response.status_code,
        response_body=response.text,
        response=response,
    )


def _response_error_parts(response: Any) -> tuple[Any, Any]:
    """The (status code, body text) an httpx exception carried, or (None, None).

    A transport failure (connection refused, timeout) has no response at all;
    the typed exception still wants the two attributes, as None. The body read
    is the safe one: a failure caught on a *streaming* response has no
    buffered body, and reading ``.text`` there raises - the error path must
    not raise while describing a failure.
    """
    if response is None:
        return None, None
    return getattr(response, "status_code", None), response_body_text(response)


def _typed_http_error(message: str, status_code: int | None, response_body: str | None) -> NextDNSError:
    """Build the NextDNSError subclass matching an upstream HTTP status."""
    if status_code in (401, 403):
        return NextDNSAuthError(message, status_code=status_code, response_body=response_body)
    if status_code == 429:
        return NextDNSRateLimitError(message, status_code=status_code, response_body=response_body)
    if status_code is not None and 500 <= status_code < 600:
        return NextDNSServerError(message, status_code=status_code, response_body=response_body)
    return NextDNSError(message, status_code=status_code, response_body=response_body)


async def api_request_payload(
    method: str,
    url: str,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    max_response_bytes: int | None = None,
) -> dict[str, Any]:
    """Perform an API request, reporting every raised failure as an error payload.

    Awaits ``_api_request`` and translates both of its failure surfaces: an
    ``AccessDeniedError`` through ``access_denied_payload_for``, and the typed
    ``NextDNSError`` hierarchy through ``_handle_api_error``. Every tool
    therefore reports the same standardized failure shape. A response that
    crosses ``max_response_bytes`` - refused while streaming, before parsing -
    comes back as the typed ``response_too_large`` payload.
    """
    try:
        return await _api_request(
            method, url, params=params, json_body=json_body, max_response_bytes=max_response_bytes
        )
    except AccessDeniedError as e:
        return access_denied_payload_for(e)
    except NextDNSResponseTooLargeError as e:
        return error_payload(ErrorCode.RESPONSE_TOO_LARGE, str(e), max_response_bytes=e.max_response_bytes)
    except NextDNSError as e:
        return _note_404_on_a_profile_path(_handle_api_error(e), url)


# This transport streams under ``max_response_bytes``, so it makes the claim its
# name declares. Callers read it instead of comparing function objects, which
# would tie every consumer of the ceiling to this exact callable.
setattr(api_request_payload, RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE, True)


def has_error_field(payload: Any) -> bool:
    """True when ``payload`` is a dict carrying an ``error`` key.

    The one ``error``-field inspection behind the error-payload predicates
    (issue #804): the call log's row builder, the E2E harness and the
    container runner each used to test the key themselves. A caller that must
    tell a missing key from an empty value uses this; ``error_field_text``
    reports only a payload that actually carries error text.
    """
    return isinstance(payload, dict) and "error" in payload


def error_field_text(payload: Any) -> str | None:
    """The text of a dict payload's non-empty ``error`` field, else None."""
    if has_error_field(payload) and payload["error"]:
        return str(payload["error"])
    return None


def is_error_payload(payload: Any) -> bool:
    """Say whether a payload from ``api_request_payload`` is a typed failure.

    The whole classification behind the ``(payload, error)`` convention the
    analytics tools use (AGENT.md, issue #181): a typed failure carries a
    ``code`` and an ``error`` and never a ``data`` key; a 2xx body that merely
    happens to carry an ``error`` key is data. It lives here, next to the
    wrapper that produces those payloads, so the analytics fetchers cannot each
    keep their own copy of the contract and drift apart on it.
    """
    return has_error_field(payload) and "code" in payload and "data" not in payload


async def fetch_analytics_payload(
    url: str,
    params: dict[str, Any] | None = None,
    *,
    max_response_bytes: int | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch an analytics payload and split success from typed failure.

    Awaits ``api_request_payload`` and classifies the result with
    ``is_error_payload``, returning ``(payload, None)`` on success and
    ``(None, error_payload)`` on a typed failure - the one place that shape is
    built. ``max_response_bytes`` is passed through unchanged, because the cap
    is the caller's decision: ``;series`` endpoints run under
    ``MAX_SERIES_RESPONSE_BYTES`` at every door, and the dashboard's bounded
    analytics endpoints under its own ``MAX_DASHBOARD_RESPONSE_BYTES``
    (``tools/dashboard/data.py``, issue #550). A caller that names no cap
    gets no cap.
    """
    payload = await api_request_payload("GET", url, params=params, max_response_bytes=max_response_bytes)
    if is_error_payload(payload):
        return None, payload
    return payload, None


# The first path segment every profile-scoped endpoint shares.
_PROFILE_PATH_RE = re.compile(r"^/profiles/([^/?#]+)")


def _note_404_on_a_profile_path(payload: dict[str, Any], url: str) -> dict[str, Any]:
    """Say which id a 404 under ``/profiles/<id>`` could be blaming.

    A 404 on that path has two possible causes and the upstream answer does not
    say which: the profile id is wrong, or the entry within the profile is.
    Live runs show the first happening because the tool description shows a
    ``profile_id="abc123"`` example and the caller sends exactly that - a
    six-character hex string, which is the shape of a real NextDNS profile id,
    so nothing about it reads as a placeholder.

    The hint names both possibilities rather than guessing one, and where to get a
    real profile id: ``listProfiles()``, the tool that lists them.
    """
    if not isinstance(payload, dict) or payload.get("upstream_code") != "notFound":
        return payload
    if not _PROFILE_PATH_RE.match(url):
        return payload
    return {
        **payload,
        "hint": (
            "a 404 here means the profile id or the entry id in this request does not exist. "
            "listProfiles() returns the profile ids this API key can access"
        ),
    }
