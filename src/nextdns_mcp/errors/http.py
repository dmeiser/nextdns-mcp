"""The one composer: turning a failed HTTP request into a typed error payload.

``http_error_payload`` is where the package's three readers meet - the bounded
response body, the upstream error document, and the rate-limit headers - so it
is the only module here that imports them, and the only one that touches a
response. Each reader on its own answers a different question and none of them
needs another; keeping the composition in one place is what stops a body-bounding
helper from being called from a header parser.

SPDX-License-Identifier: MIT
"""

import re
from typing import Any

from ..payload import has_error_field_text
from .body import (
    BODY_SLICE_BYTES,
    MAX_RESPONSE_BODY_CHARS,
    TRUNCATION_MARKER,
    bound_error_payload,
    bound_structured_fields,
    read_response_body_prefix,
)
from .codes import ErrorCode, error_payload
from .rate_limit import attach_rate_limit_headers
from .upstream import add_upstream_diagnosis

# Strip httpx's MDN status-link boilerplate, which can consume the call log's
# 300-character error budget without describing the failed request.
_STATUS_DOC_LINK = re.compile(r"\s*For more information check: \S+")

# A structured error document is a small JSON object. Larger bodies (a
# multi-megabyte JSON error page) are never JSON-decoded here; the bounded
# prefix is the diagnosis for those.
MAX_ERROR_JSON_BYTES = 256 * 1024


def _is_error_object_bytes(raw: bytes) -> bool:
    """True when a response body is within the error budget and starts a JSON object."""
    return len(raw) <= MAX_ERROR_JSON_BYTES and raw[:BODY_SLICE_BYTES].lstrip().startswith(b"{")


def _parse_error_body(response: Any) -> Any:
    """Decode a small JSON object error body, or None without parsing anything larger.

    A failed request can answer with a multi-megabyte HTML or JSON error page;
    running ``response.json()`` on it spends the event loop decoding a document
    whose fields would only be cut to a 2 KiB prefix anyway. Only a leading
    slice is inspected: a body past ``MAX_ERROR_JSON_BYTES`` or whose first
    non-whitespace byte is not ``{`` is left unparsed. A test double exposing
    no byte ``content`` keeps the direct ``response.json()`` call.
    """
    try:
        raw = getattr(response, "content", None)
    except RuntimeError:
        return None
    if isinstance(raw, bytes) and not _is_error_object_bytes(raw):
        return None
    try:
        return response.json()
    except (ValueError, TypeError, RuntimeError):
        # An unread streaming response raises httpx.ResponseNotRead (a RuntimeError);
        # treat it as no parsed body so error reporting does not raise again.
        return None


def _parsed_error_body(exc: Exception, response: Any) -> Any:
    """Reuse a 2xx error document the transport already parsed, or parse ``response`` once."""
    if response is None:
        return None
    parsed = getattr(exc, "parsed_body", None)
    return _parse_error_body(response) if parsed is None else parsed


def http_error_payload(message: str, exc: Exception, fallback_code: str = ErrorCode.HTTP_ERROR) -> dict[str, Any]:
    """Build a typed error payload for a failed HTTP request.

    If the failed response body is a structured JSON error, its fields are
    surfaced so they are not lost, with every string (top level or nested in
    dicts and lists) bounded at ``MAX_RESPONSE_BODY_CHARS`` and the payload
    flagged with ``response_body_truncated`` when any value was cut (issue
    #297). Bodies past ``MAX_ERROR_JSON_BYTES`` or not shaped as a JSON object
    are never decoded; the bounded prefix stands in for them. Otherwise a
    generic payload built from ``fallback_code`` is returned, always carrying
    ``status_code`` when the response has one. The composed payload is finally
    capped at ``MAX_ERROR_PAYLOAD_CHARS`` so no error result can flood the
    caller's context. (ACL denials do not reach this helper: the
    access-control layer raises the typed ``AccessDeniedError`` instead of
    faking a response.)

    Args:
        message: The human-readable message used when no structured body exists.
        exc: The caught exception; a ``response`` attribute is read when present.
        fallback_code: Typed code used when the body is not a structured error.

    Returns:
        A standardized error payload dict.
    """
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None) if response is not None else None
    parsed = _parsed_error_body(exc, response)

    if response is not None:
        structured = _structured_error_payload(parsed, fallback_code, status_code)
        if structured is not None:
            attach_rate_limit_headers(structured, response)
            return bound_error_payload(structured)

    payload = error_payload(fallback_code, message, status_code=status_code)
    _attach_error_body(payload, response)
    add_upstream_diagnosis(payload, parsed)
    attach_rate_limit_headers(payload, response)
    payload["error"] = _STATUS_DOC_LINK.sub("", str(payload["error"]))
    return bound_error_payload(payload)


def _set_transport_status_code(payload: dict[str, Any], status_code: Any) -> None:
    """Keep the HTTP transport ``status_code`` authoritative, preserving collisions."""
    if status_code is None:
        payload.setdefault("status_code", None)
        return
    if "status_code" in payload and payload["status_code"] != status_code:
        payload["upstream_status_code"] = payload["status_code"]
    payload["status_code"] = status_code


def _normalize_structured_fields(payload: dict[str, Any], fallback_code: str, status_code: Any) -> None:
    """Normalize ``code`` and ``status_code`` in a structured upstream error payload."""
    code = payload.get("code")
    if not isinstance(code, str) or not code.strip():
        payload["code"] = fallback_code
    _set_transport_status_code(payload, status_code)


def _structured_error_payload(parsed: Any, fallback_code: str, status_code: Any) -> dict[str, Any] | None:
    """The payload when the failed body is already a structured error document.

    Its own fields are kept - they are the diagnosis - with every free-form
    string bounded, so nothing upstream said is lost. An upstream ``data``
    field is renamed to ``upstream_data`` so the payload still satisfies
    ``is_error_payload`` (a typed failure never carries ``data``). A missing,
    blank, or non-string ``code`` is replaced with ``fallback_code``, and the
    HTTP transport ``status_code`` (when not None) overrides any colliding
    upstream ``status_code``, which is preserved as ``upstream_status_code``.
    None means the body is not one, and the generic payload path applies
    instead.
    """
    if not has_error_field_text(parsed):
        return None
    payload = dict(parsed)
    if "data" in payload:
        payload["upstream_data"] = payload.pop("data")
    _normalize_structured_fields(payload, fallback_code, status_code)
    bounded, truncated = bound_structured_fields(payload)
    if truncated:
        bounded["response_body_truncated"] = True
    return bounded


def _attach_error_body(payload: dict[str, Any], response: Any) -> None:
    """Include the raw body as a bounded prefix, flagged when it had to be cut.

    An unparseable body is the only case where the text stands in for a
    diagnosis, so it is included - but bounded, because the payload goes into
    an LLM context and a 2 MB HTML error page does not (issue #297). The
    ``response_body_truncated`` flag covers both ways content was dropped: a
    character cut at the cap, and a byte slice that stopped short of the body.
    """
    text, more = read_response_body_prefix(response)
    if not text:
        return
    truncated = more or len(text) > MAX_RESPONSE_BODY_CHARS
    payload["response_body"] = text[:MAX_RESPONSE_BODY_CHARS] + (TRUNCATION_MARKER if truncated else "")
    payload["response_body_truncated"] = truncated
