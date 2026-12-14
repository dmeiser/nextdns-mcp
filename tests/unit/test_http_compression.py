"""HTTP transport compression for the bundled renderer (WORK-492, Oracle B).

FastMCP 4.x ships no compression middleware, so a streamable-HTTP read of the
bundled renderer transferred its ~7 MB document uncompressed. The server's
HTTP app now negotiates gzip when the client advertises ``Accept-Encoding:
gzip``; SSE streams and small responses are left uncompressed by Starlette's
default content-type and size rules.
"""

import pytest
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.testclient import TestClient

from nextdns_mcp.server import build_mcp_server

_RENDERER_URI = "ui://nextdns/renderer.html"
_RENDERER_BYTES = 6_989_123


@pytest.mark.asyncio
async def test_http_app_compresses_renderer_read():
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
            assert len(raw) < _RENDERER_BYTES // 2, "the read is materially smaller than the bundle"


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
