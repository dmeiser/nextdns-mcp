"""HTTP transport compression for the bundled renderer (WORK-492, Oracle B).

FastMCP 4.x ships no compression middleware, so a streamable-HTTP read of the
bundled renderer transferred its ~2.5 MB packed document uncompressed. The server's
HTTP app now negotiates gzip when the client advertises ``Accept-Encoding:
gzip``; SSE streams and small responses are left uncompressed by Starlette's
default content-type and size rules.
"""

import pytest
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.testclient import TestClient

from nextdns_mcp.apps.renderer import bundled_renderer_html, canonical_renderer_uri
from nextdns_mcp.server import build_mcp_server

_RENDERER_URI = canonical_renderer_uri()
_RENDERER_BYTES = len(bundled_renderer_html().encode("utf-8"))


@pytest.mark.asyncio
async def test_http_app_compresses_renderer_read() -> None:
    """A ``resources/read`` with ``Accept-Encoding: gzip`` returns gzip and a small body.

    Against ``build_mcp_server().http_app()`` the renderer read is gzip-encoded
    and its wire size is materially below the uncompressed document.
    """
    server = build_mcp_server()
    app = server.http_app()  # the bare call the card's oracle names; no arguments

    with TestClient(app, base_url="http://test") as client:
        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
            headers={"Content-Type": "application/json"},
        )
        assert init.status_code == 200
        session_id = init.headers.get("mcp-session-id")
        headers = {"Content-Type": "application/json"}
        if session_id:
            headers["mcp-session-id"] = session_id
        client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)

        with client.stream(
            "POST",
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/read",
                "params": {"uri": _RENDERER_URI},
            },
            headers={**headers, "Accept-Encoding": "gzip"},
        ) as response:
            raw = b"".join(response.iter_raw())
            assert response.status_code == 200
            assert response.headers.get("content-encoding") == "gzip"
            # Base64-over-gzip: HTTP gzip pulls the packed document's 6-bit
            # alphabet back down to ~75% of identity (~1.86 MiB).
            assert len(raw) < int(_RENDERER_BYTES * 0.85), "the read is materially smaller than the bundle"


def test_http_app_includes_gzip_middleware_by_default():
    """The compression middleware is part of the app, not only the run entrypoint."""
    from starlette.middleware.gzip import GZipMiddleware

    app = build_mcp_server().http_app()
    middleware_classes = [getattr(m, "cls", None) for m in app.user_middleware]
    assert GZipMiddleware in middleware_classes


def test_http_app_does_not_duplicate_gzip_middleware():
    """A caller that already supplies gzip is not given a second instance."""
    from starlette.middleware import Middleware
    from starlette.middleware.gzip import GZipMiddleware

    server = build_mcp_server()
    supplied = [Middleware(GZipMiddleware, minimum_size=512)]
    app = server.http_app(middleware=supplied)
    gzip_instances = [m for m in app.user_middleware if getattr(m, "cls", None) is GZipMiddleware]
    assert len(gzip_instances) == 1


def test_http_app_does_not_duplicate_gzip_negotiation():
    """A caller that already negotiates Accept-Encoding is not given a second pass."""
    from starlette.middleware import Middleware

    from nextdns_mcp.compression import GzipNegotiationMiddleware

    server = build_mcp_server()
    supplied = [Middleware(GzipNegotiationMiddleware), Middleware(GZipMiddleware, minimum_size=512)]
    app = server.http_app(middleware=supplied)
    negotiation = [m for m in app.user_middleware if getattr(m, "cls", None) is GzipNegotiationMiddleware]
    gzip_instances = [m for m in app.user_middleware if getattr(m, "cls", None) is GZipMiddleware]
    assert len(negotiation) == 1
    assert len(gzip_instances) == 1
    assert app.user_middleware.index(negotiation[0]) < app.user_middleware.index(gzip_instances[0])


def test_gzip_negotiation_stays_outside_a_caller_supplied_gzip():
    """A caller who puts their negotiation inside gzip still gets the refusal honored.

    Starlette treats the first middleware in the list as the outermost, so
    negotiation that arrives after a caller's ``GZipMiddleware`` would read
    ``accept-encoding`` too late and a ``gzip;q=0`` client would be served a
    gzip body again. The merge moves it ahead of the responder.
    """
    from starlette.middleware import Middleware

    from nextdns_mcp.compression import GzipNegotiationMiddleware

    server = build_mcp_server()
    supplied = [Middleware(GZipMiddleware, minimum_size=512), Middleware(GzipNegotiationMiddleware)]
    app = server.http_app(middleware=supplied)
    classes = [getattr(m, "cls", None) for m in app.user_middleware]
    negotiation = [m for m in app.user_middleware if getattr(m, "cls", None) is GzipNegotiationMiddleware]
    gzip_instances = [m for m in app.user_middleware if getattr(m, "cls", None) is GZipMiddleware]
    assert len(negotiation) == 1, classes
    assert app.user_middleware.index(negotiation[0]) < app.user_middleware.index(gzip_instances[0]), classes


@pytest.mark.parametrize(
    ("label", "make_app"),
    [
        ("bare", lambda srv: srv.http_app()),
        ("positional path", lambda srv: srv.http_app("/mcp")),
        ("positional middleware", lambda srv: srv.http_app("/mcp", [Middleware(GZipMiddleware, minimum_size=512)])),
        ("positional middleware and json_response", lambda srv: srv.http_app("/mcp", None, True)),
        ("keyword path", lambda srv: srv.http_app(path="/mcp")),
        ("keyword middleware", lambda srv: srv.http_app(middleware=[Middleware(GZipMiddleware, minimum_size=512)])),
        ("keyword json_response", lambda srv: srv.http_app(json_response=False)),
        ("sse", lambda srv: srv.http_app(transport="sse")),
    ],
)
def test_http_app_shapes_build_one_gzip(label, make_app):
    """Every FastMCP.http_app caller shape builds exactly one gzip responder.

    Regression: the override used to move ``middleware`` keyword-only, so the
    second positional argument (which FastMCP accepts) raised ``TypeError``.
    """
    server = build_mcp_server()
    try:
        app = make_app(server)
    except Exception as exc:
        raise AssertionError(f"{label}: http_app raised {type(exc).__name__}: {exc}") from exc
    gzip_instances = [m for m in app.user_middleware if getattr(m, "cls", None) is GZipMiddleware]
    assert len(gzip_instances) == 1, label


def test_http_app_rejects_misbound_arguments():
    """Misbound calls fail loudly, exactly as FastMCP's own signature would.

    The override binds the caller's arguments through
    ``inspect.signature(FastMCP.http_app)``, so an argument given both
    positionally and by keyword, or a positional past the last parameter,
    raises ``TypeError`` instead of being silently discarded.
    """
    server = build_mcp_server()
    with pytest.raises(TypeError) as excinfo:
        server.http_app("/mcp", [Middleware(GZipMiddleware)], middleware=[Middleware(GZipMiddleware)])
    assert "middleware" in str(excinfo.value)
    with pytest.raises(TypeError) as excinfo:
        server.http_app("/mcp", path="/other")
    assert "path" in str(excinfo.value)
    with pytest.raises(TypeError) as excinfo:
        server.http_app(*(["x"] * 15))
    assert "positional" in str(excinfo.value)


@pytest.mark.parametrize(
    ("accept_encoding", "expected_encoding"),
    [
        ("gzip", "gzip"),
        ("gzip, deflate", "gzip"),
        ("gzip;q=0.5, identity;q=0.5", "gzip"),
        ("gzip;q=0", None),
        ("gzip;q=0, identity;q=1", None),
        ("x-gzip;q=0", None),
        ("x-gzip;q=0, identity", None),
        ("x-gzip", "gzip"),
        ("gzip;q=0, identity;q=1, X-GZIP-FRAME", None),
        ("identity, X-GZIP-FRAME", None),
        ("deflate, br-gzip", None),
        ("gzip, X-GZIP-FRAME", "gzip"),
        ("GZIP", "gzip"),
        ("GZIP;q=0", None),
        ("identity", None),
        ("*", None),
    ],
)
def test_http_app_honors_gzip_quality_values(accept_encoding: str, expected_encoding: str | None) -> None:
    """A client that refuses gzip with ``q=0`` is served the document uncompressed.

    Starlette 1.10.0 selects its gzip responder with ``"gzip" in accept_encoding``,
    so ``gzip;q=0`` — an explicit refusal under RFC 9110 §12.5.3 — used to come
    back gzip-encoded anyway. The negotiation middleware strips declined codings
    before that test runs.
    """
    app = build_mcp_server().http_app()
    with TestClient(app, base_url="http://test") as client:
        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
            headers={"Content-Type": "application/json"},
        )
        session_headers = {"Content-Type": "application/json"}
        session_id = init.headers.get("mcp-session-id")
        if session_id:
            session_headers["mcp-session-id"] = session_id
        client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=session_headers)

        with client.stream(
            "POST",
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/read",
                "params": {"uri": _RENDERER_URI},
            },
            headers={**session_headers, "Accept-Encoding": accept_encoding},
        ) as response:
            raw = b"".join(response.iter_raw())
            assert response.status_code == 200
            assert response.headers.get("content-encoding") == expected_encoding, accept_encoding
            assert "accept-encoding" in (response.headers.get("vary") or "").lower(), (
                f"{accept_encoding}: the response is conditional on the header, so it must vary on it"
            )
            if expected_encoding is None:
                assert len(raw) > _RENDERER_BYTES, "a refused read keeps the full document"
            else:
                # The same ~75% gzip-of-base64 bound as the compresses-renderer test.
                assert len(raw) < int(_RENDERER_BYTES * 0.85), accept_encoding


@pytest.mark.parametrize(
    ("advertised", "scrubbed"),
    [
        ("gzip", "gzip"),
        ("GZIP", "gzip"),
        ("X-GZIP", "x-gzip"),
        ("X-GZIP-FRAME", None),
        ("gzip, X-GZIP-FRAME", "gzip"),
        ("br-gzip;q=1", None),
        ("x-gzip-frame", None),
        ("deflate, x-gzip", "deflate, x-gzip"),
        ("GZIP;q=0", None),
        ("x-gzip;q=0", None),
        ("x-gzip;q=0, identity", "identity"),
        ("  gzip  ;q=1  ", "gzip;q=1"),
        ("gzip;q=1", "gzip;q=1"),
        ("gzip;q=0.5", "gzip;q=0.5"),
        ("gzip;q=0", None),
        ("gzip;q=0, identity;q=1", "identity;q=1"),
        ("gzip;q=0, br", "br"),
        ("*;q=0", None),
        ("*;q=0, gzip", "gzip"),
        ("br;q=0", "br;q=0"),
        ("gzip;q=oops", "gzip;q=oops"),
        (", ,", None),
    ],
)
def test_scrubbed_accept_encoding_drops_declined_codings(advertised, scrubbed):
    """``q=0`` on gzip or the wildcard is removed; every other entry is forwarded."""
    from nextdns_mcp.compression import scrubbed_accept_encoding

    assert scrubbed_accept_encoding(advertised) == scrubbed
