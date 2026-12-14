"""Accept-Encoding negotiation for the HTTP gzip responder (WORK-492).

Starlette's ``GZipMiddleware`` picks its responder with a substring test
(``"gzip" in accept_encoding``), so a client that lists ``gzip`` with ``q=0`` —
an explicit refusal under RFC 9110 §12.5.3 — still receives a gzip body it
declared it cannot decode. This middleware rewrites the request's
``accept-encoding`` header before that responder sees it: refused codings are
removed, so Starlette's own identity path answers and its ``Vary:
Accept-Encoding`` bookkeeping stays intact.

SPDX-License-Identifier: MIT
"""

from starlette.types import ASGIApp, Receive, Scope, Send

__all__ = ["GzipNegotiationMiddleware", "scrubbed_accept_encoding"]

_REFUSABLE = frozenset({"gzip", "*"})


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

    RFC 9110 §12.5.3 gives ``q=0`` the meaning "not acceptable", so ``gzip;q=0``
    and a declined ``*`` are dropped while every other entry is forwarded
    verbatim. An unweighted or positively weighted ``gzip`` is kept, which is
    what lets Starlette's substring test see a client that really did accept it.
    """
    kept = [entry.strip() for entry in accept_encoding.split(",") if entry.strip() and not _entry_refused(entry)]
    return ", ".join(kept) if kept else None


def _entry_refused(entry: str) -> bool:
    """Tell whether one Accept-Encoding entry is ``gzip`` or ``*`` at ``q=0``."""
    token, _, parameters = entry.partition(";")
    return token.strip().lower() in _REFUSABLE and _quality(parameters) <= 0.0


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
