"""HTTP transport compression for the bundled renderer (WORK-492, Oracle B).

FastMCP 4.x ships no compression middleware, so a streamable-HTTP read of the
bundled renderer transferred its ~7 MB document uncompressed. The server's
HTTP app now negotiates gzip when the client advertises ``Accept-Encoding:
gzip``; SSE streams and small responses are left uncompressed by Starlette's
default content-type and size rules.
"""

import pytest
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
    app = server.http_app(json_response=True)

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
