"""Standardized structured error payloads for NextDNS MCP tools.

Every tool failure is reported as a plain dict with a stable, machine-readable
``code`` and a human-readable ``error`` message. Callers (including LLMs) can
therefore predict the failure shape regardless of which tool produced it, and can
branch on the typed ``code`` instead of parsing opaque exception text.

The package is split by responsibility, one concern per module:

- ``codes`` - the typed ``ErrorCode`` names and the ``error_payload`` builder.
- ``body`` - the response-body cap, the bounded read of a failed response, the
  walk that bounds every free-form key and string in an inlined document, and the
  shared cap-and-marker helper.
- ``upstream`` - the NextDNS plural ``errors`` document: its codes, its detail
  sentences, and the clause folded into a caller's message.
- ``rate_limit`` - the ``Retry-After`` and ``X-RateLimit-*`` metadata of a 429.
- ``http`` - ``http_error_payload``, the composer: the only module here that reads a
  response, and the only one that imports ``body``, ``upstream`` and ``rate_limit``.
- ``exceptions`` - ``NextDNSError`` and its four typed subclasses, plus the
  ``ConfigurationError``/``MissingApiKeyError`` pair the configuration layer
  raises (kept here so ``config`` and ``profile_access`` share one definition
  without an import cycle).

Import the surface from here (``from nextdns_mcp.errors import ErrorCode``); names
beginning with ``_`` inside the submodules are package-internal, and a helper that
crosses into another module - here or in another module of the package - does so
under a public name, which is what ``tests/unit/test_error_boundaries.py`` enforces.
The recursive JSON bounder these modules delegate to is not part of this contract:
it lives in ``nextdns_mcp.json_bounds``, shared with the call log.

``codes`` and ``exceptions`` are imported eagerly because they are the lightweight
surface every consumer needs; the body/http/upstream parser names resolve lazily
(PEP 562) so importing ``ErrorCode`` (or any other lightweight name) does not
execute the response-body slicing and header-parsing code, which is what keeps
the package's import graph isolated.

SPDX-License-Identifier: MIT
"""

import importlib
from typing import TYPE_CHECKING, Any

from .codes import ErrorCode, error_payload
from .exceptions import (
    ConfigurationError,
    MissingApiKeyError,
    NextDNSAuthError,
    NextDNSError,
    NextDNSRateLimitError,
    NextDNSResponseTooLargeError,
    NextDNSServerError,
    StateOwnershipAttributeError,
    StateOwnershipError,
)

if TYPE_CHECKING:
    from .body import (
        BODY_SLICE_BYTES,
        MAX_RESPONSE_BODY_CHARS,
        TRUNCATION_MARKER,
        cap_with_marker,
        response_body_text,
    )
    from .http import http_error_payload
    from .upstream import has_upstream_error, upstream_error_codes, upstream_error_details

__all__ = [
    "BODY_SLICE_BYTES",
    "MAX_RESPONSE_BODY_CHARS",
    "TRUNCATION_MARKER",
    "ConfigurationError",
    "ErrorCode",
    "MissingApiKeyError",
    "NextDNSAuthError",
    "NextDNSError",
    "NextDNSRateLimitError",
    "NextDNSResponseTooLargeError",
    "NextDNSServerError",
    "StateOwnershipAttributeError",
    "StateOwnershipError",
    "cap_with_marker",
    "error_payload",
    "has_upstream_error",
    "http_error_payload",
    "response_body_text",
    "upstream_error_codes",
    "upstream_error_details",
]


def __getattr__(name: str) -> Any:
    """Resolve the parser surface on first access (PEP 562).

    The body/upstream/http modules carry the response-body slicing and
    header-parsing code; importing them eagerly would put that stack into every
    process that only needs ``ErrorCode`` or an exception class. The package
    surface is unchanged - ``from nextdns_mcp.errors import http_error_payload``
    works exactly as before.
    """
    _LAZY_PARSERS = {
        "BODY_SLICE_BYTES": "body",
        "MAX_RESPONSE_BODY_CHARS": "body",
        "TRUNCATION_MARKER": "body",
        "cap_with_marker": "body",
        "response_body_text": "body",
        "http_error_payload": "http",
        "has_upstream_error": "upstream",
        "upstream_error_codes": "upstream",
        "upstream_error_details": "upstream",
    }
    module = _LAZY_PARSERS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f".{module}", __name__), name)
