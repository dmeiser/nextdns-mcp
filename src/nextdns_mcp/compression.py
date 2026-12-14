"""Accept-Encoding negotiation for the HTTP gzip responder (WORK-492).

Starlette's ``GZipMiddleware`` picks its responder with a case-sensitive
substring test (``"gzip" in accept_encoding``), which reads the header neither
as RFC 9110 §12.5.3 weights nor as case-insensitive tokens: a client that lists
``gzip`` with ``q=0`` — an explicit refusal — still receives a gzip body it
declared it cannot decode, while ``GZIP`` or the refused ``x-gzip`` alias is
misread the other way. This middleware rewrites the request's ``accept-encoding``
header before that responder sees it: declined entries are dropped, kept coding
tokens are lower-cased, and a coding whose name merely contains ``gzip`` is
dropped too, so the header the responder reads contains that substring exactly
when the client named gzip with a positive weight. Starlette's own identity path
then answers a refusal and its gzip path answers an acceptance, with its
``Vary: Accept-Encoding`` bookkeeping left to Starlette.

SPDX-License-Identifier: MIT
"""

from starlette.types import ASGIApp, Receive, Scope, Send

__all__ = ["GzipNegotiationMiddleware", "scrubbed_accept_encoding"]

_GZIP_TOKENS = frozenset({"gzip", "x-gzip"})
_REFUSABLE = _GZIP_TOKENS | {"*"}


def _quality(parameters: str) -> float:
    """Return the ``q`` weight of one Accept-Encoding entry (absent or invalid is 1)."""
    for parameter in parameters.split(";"):
        name, separator, value = parameter.partition("=")
        if separator and name.strip().lower() == "q":
            try:
                return float(value.strip())
            except ValueError:
                return 1.0
    return 1.0


def scrubbed_accept_encoding(accept_encoding: str) -> str | None:
    """Return ``accept_encoding`` with declined entries dropped, or ``None`` if none remain.

    RFC 9110 §12.5.3 gives ``q=0`` the meaning "not acceptable", so ``gzip;q=0``,
    the ``x-gzip`` alias at ``q=0``, and a declined ``*`` are dropped. A kept
    entry's coding token is lower-cased and trimmed, because Starlette matches
    ``"gzip"`` case-sensitively and would otherwise miss a client that wrote
    ``GZIP``; parameters are forwarded as written. A coding whose name merely
    contains ``gzip`` is dropped as well, so the result holds that substring
    exactly when the client named gzip or its alias with a positive weight — the
    only thing Starlette's responder choice looks at.
    """
    kept = [
        _normalized_entry(entry) for entry in accept_encoding.split(",") if entry.strip() and not _entry_dropped(entry)
    ]
    return ", ".join(kept) if kept else None


def _normalized_entry(entry: str) -> str:
    """Lower-case one entry's coding token, leaving its parameters as they were."""
    token, separator, parameters = entry.partition(";")
    return f"{token.strip().lower()}{separator}{parameters.strip()}"


def _entry_dropped(entry: str) -> bool:
    """Tell whether one Accept-Encoding entry must be kept away from the gzip responder.

    Two reasons: the client declined it (``gzip``, its ``x-gzip`` alias, or the
    ``*`` wildcard at ``q=0``), or its name merely *contains* ``gzip`` — an
    extension coding such as ``x-gzip-frame`` names a different coding, yet
    Starlette's substring test would read it as an offer of gzip.
    """
    token, _, parameters = entry.partition(";")
    token = token.strip().lower()
    if token in _REFUSABLE:
        return _quality(parameters) <= 0.0
    return "gzip" in token


class GzipNegotiationMiddleware:
    """Apply the client's gzip refusal before ``GZipMiddleware`` sees the request.

    Install it ahead of ``GZipMiddleware`` in the middleware list, so the scope
    reaching the gzip responder carries only the codings the client accepted.
    A client that declines gzip with ``q=0`` then gets the document
    uncompressed, and a client that asks for gzip still gets it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Rewrite ``accept-encoding`` on HTTP requests, then hand the scope inward."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers: list[tuple[bytes, bytes]] = []
        for name, value in scope.get("headers", []):
            if name != b"accept-encoding":
                headers.append((name, value))
                continue
            advertised = scrubbed_accept_encoding(value.decode("latin-1"))
            if advertised is not None:
                headers.append((b"accept-encoding", advertised.encode("latin-1")))
        await self.app({**scope, "headers": headers}, receive, send)
