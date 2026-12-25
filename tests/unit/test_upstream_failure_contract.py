"""Upstream-failure contract at the product surface (issue #181).

These tests drive a real local HTTP server that plays the NextDNS API, a real
``AccessControlledClient`` pointed at it, and the real tool call path. Nothing
in ``nextdns_mcp`` is mocked, so what is asserted is what an MCP caller
observes: upstream ``429``/``5xx``/``401`` become typed ``NextDNSError``
subclasses carrying the status and body (so a caller can retry on 429 and
circuit-break on 5xx), and every registered tool still reports a standardized
error payload rather than success.
"""

import gzip
import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from fastmcp import Client

from nextdns_mcp import clients as client_module
from nextdns_mcp import transport
from nextdns_mcp.apps import plots as plots_module
from nextdns_mcp.apps.dashboard import data as dashboard_module
from nextdns_mcp.constants import CONTROL_CHARS_PATTERN
from nextdns_mcp.errors import (
    ErrorCode,
    NextDNSAuthError,
    NextDNSError,
    NextDNSRateLimitError,
    NextDNSServerError,
)
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.server import build_mcp_server
from nextdns_mcp.spec import series as spec_series
from nextdns_mcp.spec import tools as spec_tools
from tests.unit._serving import serving

_UPSTREAM: dict[str, tuple[int, str | bytes]] = {}


class _StubUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _serve(self) -> None:
        path = urlsplit(self.path).path
        # Drain the request body before answering. The stub speaks HTTP/1.1 with
        # keep-alive, so an unread body stays in the socket buffer and is parsed as
        # the next request line: a POST's JSON would come back as the following
        # call's method name and the stub would answer 501 instead of the status
        # under test.
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        status, body = _UPSTREAM[path]
        raw = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if isinstance(body, bytes):
            # Bytes fixtures are gzip-encoded; the capped stream must decode
            # them exactly once.
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

    def log_message(self, *args: object) -> None:
        pass


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """A stub-upstream server that stays quiet about expected disconnects (WORK-509).

    The capped-response tests close a connection mid-body while this
    server is still writing its oversized reply; the resulting
    ``ConnectionResetError`` / ``BrokenPipeError`` raised in the request
    thread is expected and should not print as a passing test's traceback.
    Any other exception delegates to ``BaseServer.handle_error`` and still
    reports loudly, so a genuinely broken stub handler is never swallowed.
    """

    def handle_error(self, request: Any, client_address: Any) -> None:
        _exc_type, exc, _tb = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


@pytest.fixture
async def stub_nextdns_api(monkeypatch, request):
    """Serve canned upstream statuses over real HTTP through the real ACL client."""
    _UPSTREAM.update(
        {
            "/profiles": (200, json.dumps({"data": [{"id": "abc123", "name": "Home Network"}]})),
            "/profiles/abc123/settings": (200, json.dumps({"data": {"name": "Home"}})),
            "/profiles/abc123/denylist": (200, json.dumps({"data": []})),
            "/profiles/abc123/privacy": (200, json.dumps({"data": []})),
            "/profiles/abc123/rewrites": (200, json.dumps({"data": []})),
            "/profiles/abc123/logs": (200, json.dumps({"data": []})),
            "/profiles/abc123/analytics/status;series": (200, json.dumps({"data": []})),
            "/profiles/abc123/upstream/rate-limited": (429, '{"error":"rate limit exceeded","retryAfter":30}'),
            "/profiles/abc123/upstream/unavailable": (503, '{"error":"upstream unavailable"}'),
            "/profiles/abc123/upstream/unauthorized": (401, '{"error":"invalid api key"}'),
        }
    )
    httpd = _QuietThreadingHTTPServer(("127.0.0.1", 0), _StubUpstream)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    client = client_module.AccessControlledClient(
        base_url=base_url,
        headers={"X-Api-Key": "test-key", "Accept": "application/json", "Content-Type": "application/json"},
        timeout=5.0,
        follow_redirects=False,
    )
    # The server's own owner builds from its config snapshot (one positional
    # arg); standalone callers build with none. Accept both.
    monkeypatch.setattr(client_module, "create_nextdns_client", lambda config=None: client)
    try:
        with serving(ServerResources(api_client=client_module.ApiClientOwner())):
            yield base_url
    finally:
        try:
            if not client.is_closed:
                await client.aclose()
        finally:
            httpd.shutdown()
            httpd.server_close()
            _UPSTREAM.clear()


def _serve(status: int, body: str | bytes) -> None:
    """Point every stubbed upstream path at the same canned failure."""
    for path in list(_UPSTREAM):
        _UPSTREAM[path] = (status, body)


@pytest.mark.parametrize(
    ("path", "expected_type", "expected_status"),
    [
        ("/profiles/abc123/upstream/rate-limited", NextDNSRateLimitError, 429),
        ("/profiles/abc123/upstream/unavailable", NextDNSServerError, 503),
        ("/profiles/abc123/upstream/unauthorized", NextDNSAuthError, 401),
    ],
)
@pytest.mark.asyncio
async def test_upstream_status_raises_typed_exception_with_status_and_body(
    stub_nextdns_api, path, expected_type, expected_status
):
    """The caller-facing surface a retry/circuit-breaker needs: type, status, body."""
    with pytest.raises(expected_type) as excinfo:
        await transport._api_request("GET", path)

    assert isinstance(excinfo.value, NextDNSError)
    assert excinfo.value.status_code == expected_status
    assert excinfo.value.response_body == _UPSTREAM[path][1]
    # The original transport error stays reachable for logging/retries.
    assert excinfo.value.__cause__ is not None


@pytest.mark.asyncio
async def test_successful_upstream_response_is_unchanged(stub_nextdns_api):
    payload = await transport.api_request_payload("GET", "/profiles")
    assert payload == {"data": [{"id": "abc123", "name": "Home Network"}]}


@pytest.mark.asyncio
async def test_a_2xx_error_document_over_real_http_becomes_a_typed_error(stub_nextdns_api):
    _serve(200, '{"errors":[{"code":"duplicate","detail":"Entry already exists."}]}')
    payload = await transport.api_request_payload("GET", "/profiles")
    assert payload["code"] == "http_error"
    assert payload["status_code"] == 200
    assert payload["upstream_code"] == "duplicate"
    assert "Entry already exists." in payload["error"]


@pytest.mark.asyncio
async def test_a_multi_megabyte_html_error_over_real_http_is_bounded(stub_nextdns_api):
    from nextdns_mcp.errors import MAX_RESPONSE_BODY_CHARS, TRUNCATION_MARKER

    _serve(502, "<html>" + ("x" * (2 * 1024 * 1024)) + "</html>")
    payload = await transport.api_request_payload("GET", "/profiles")
    assert payload["code"] == "http_error"
    assert payload["status_code"] == 502
    assert payload["response_body_truncated"] is True
    assert len(payload["response_body"]) <= MAX_RESPONSE_BODY_CHARS + len(TRUNCATION_MARKER)


@pytest.mark.asyncio
async def test_non_http_failure_raises_base_exception_without_status(stub_nextdns_api, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("kaboom")

    api_client = await client_module.get_api_client_async()
    monkeypatch.setattr(api_client, "stream", boom)

    with pytest.raises(NextDNSError) as excinfo:
        await transport._api_request("GET", "/profiles")
    assert type(excinfo.value) is NextDNSError
    assert excinfo.value.status_code is None
    assert excinfo.value.response_body is None


class TestToolsReportUpstreamFailuresAsPayloads:
    """No tool may report success, or an untyped crash, when upstream fails.

    The set below is representative rather than exhaustive: one call per HTTP
    method the surface uses (GET, POST, PUT, PATCH, DELETE), a collection
    endpoint beside the profile-scoped ones, and the hand-written plot tool,
    which reaches the API through its own fetch helper instead of a generated
    body. Those are the paths where a failure can be swallowed differently.
    """

    _CALLS: ClassVar[tuple[tuple[str, dict[str, Any]], ...]] = (
        ("listProfiles", {}),
        ("getSettings", {"profile_id": "abc123"}),
        ("getDenylist", {"profile_id": "abc123"}),
        ("addToDenylist", {"profile_id": "abc123", "id": "example.com"}),
        ("replaceDenylist", {"profile_id": "abc123", "body": [{"id": "example.com"}]}),
        ("updatePrivacySettings", {"profile_id": "abc123", "disguisedTrackers": True}),
        ("listRewrites", {"profile_id": "abc123"}),
        ("getLogs", {"profile_id": "abc123"}),
        ("clearLogs", {"profile_id": "abc123"}),
        ("getAnalyticsStatusSeries", {"profile_id": "abc123", "from": "-1d"}),
        ("plotAnalytics", {"metric": "status", "profile_id": "abc123"}),
    )

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [401, 429, 500, 503])
    async def test_every_tool_returns_typed_error_payload(self, stub_nextdns_api, status):
        _serve(status, '{"error":"upstream failure"}')

        async with Client(build_mcp_server()) as client:
            for tool, args in self._CALLS:
                result = await client.call_tool(tool, args, raise_on_error=False)
                payload = result.structured_content
                assert payload.get("code") == "http_error", f"{tool} did not report http_error: {payload}"
                assert payload.get("status_code") == status, f"{tool} lost the upstream status: {payload}"
                assert "success" not in payload

    @pytest.mark.asyncio
    async def test_tools_still_succeed_when_upstream_is_healthy(self, stub_nextdns_api):
        """The failure handling above must not swallow a good response."""
        async with Client(build_mcp_server()) as client:
            profiles = await client.call_tool("listProfiles", {}, raise_on_error=False)
            denylist = await client.call_tool("getDenylist", {"profile_id": "abc123"}, raise_on_error=False)
        assert profiles.structured_content == {"data": [{"id": "abc123", "name": "Home Network"}]}
        assert denylist.structured_content == {"data": []}


# Issue #266: the cap must fire while streaming; a post-parse check would not
# bound transport memory.


@pytest.mark.asyncio
async def test_an_oversized_response_is_refused_before_it_is_parsed(stub_nextdns_api):
    """An undecodable giant body still refuses as the typed ceiling error.

    "[" * 200_000 is not valid JSON anywhere; if the cap did not fire during
    streaming, the failure would be a JSON decode error, not this one.
    """
    _serve(200, "[" * 200_000)
    with pytest.raises(transport.NextDNSResponseTooLargeError) as excinfo:
        await transport._api_request("GET", "/profiles", max_response_bytes=10_000)
    assert excinfo.value.max_response_bytes == 10_000


@pytest.mark.asyncio
async def test_the_payload_surface_types_the_ceiling_refusal(stub_nextdns_api):
    _serve(200, "[" * 200_000)
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=10_000)
    assert payload["code"] == "response_too_large"
    assert payload["max_response_bytes"] == 10_000


@pytest.mark.asyncio
async def test_response_cap_refusal_logs_a_redacted_warning(stub_nextdns_api, caplog):
    """The streaming cap refusal logs a WARNING with the query string stripped."""
    _serve(200, "[" * 200_000)
    url = "/profiles/abc123/settings?token=supersecret&cursor=abc"

    with caplog.at_level(logging.WARNING, logger="nextdns_mcp.transport"):
        payload = await transport.api_request_payload("GET", url, max_response_bytes=10_000)

    assert payload["code"] == "response_too_large"
    warnings = [
        r.getMessage() for r in caplog.records if r.name == "nextdns_mcp.transport" and r.levelno == logging.WARNING
    ]
    assert any("response ceiling" in msg and "GET" in msg for msg in warnings)
    for msg in warnings:
        assert "supersecret" not in msg
        assert "token=" not in msg
        assert not CONTROL_CHARS_PATTERN.search(msg)


@pytest.mark.asyncio
async def test_response_cap_refusal_on_the_exception_surface_also_logs(stub_nextdns_api, caplog):
    """Direct ``_api_request`` callers get the same sanitized warning before the raise."""
    _serve(200, "[" * 200_000)
    url = "/profiles/abc123/settings?token=supersecret"

    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.transport"),
        pytest.raises(transport.NextDNSResponseTooLargeError),
    ):
        await transport._api_request("GET", url, max_response_bytes=10_000)

    warnings = [
        r.getMessage() for r in caplog.records if r.name == "nextdns_mcp.transport" and r.levelno == logging.WARNING
    ]
    assert any("response ceiling" in msg for msg in warnings)
    for msg in warnings:
        assert "supersecret" not in msg
        assert "token=" not in msg


@pytest.mark.asyncio
async def test_a_response_under_the_cap_parses_unchanged(stub_nextdns_api):
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=10_000)
    assert payload == {"data": [{"id": "abc123", "name": "Home Network"}]}


@pytest.mark.asyncio
async def test_an_error_status_under_the_cap_keeps_its_typed_error(stub_nextdns_api):
    """The capped (streamed) path re-exposes the body as a normal response:
    status handling and the error payload are unchanged below the cap."""
    _serve(503, '{"error":"upstream unavailable"}')
    payload = await transport.api_request_payload(
        "GET", "/profiles/abc123/upstream/unavailable", max_response_bytes=10_000
    )
    assert payload["code"] == "http_error"
    assert payload["status_code"] == 503


@pytest.mark.asyncio
async def test_a_gzipped_response_under_the_cap_is_decoded_exactly_once(stub_nextdns_api):
    """Regression (CI E2E, round 4): the real NextDNS edge gzips larger answers.

    ``aiter_bytes`` already decompresses, so the re-exposed response must not
    keep ``content-encoding``: re-decoding plain JSON dies with a zlib
    "incorrect header check", turning every capped ``;series`` call into a
    transport failure.
    """
    _serve(200, gzip.compress(json.dumps({"data": [{"x": i} for i in range(2000)]}).encode()))
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=5_000_000)
    assert len(payload["data"]) == 2000


@pytest.mark.asyncio
async def test_the_cap_counts_decoded_bytes_of_a_gzipped_body(stub_nextdns_api):
    """The ceiling bounds what would be parsed, not what the wire compressed."""
    big = json.dumps({"data": [{"x": i} for i in range(50_000)]}).encode()
    _serve(200, gzip.compress(big))
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=10_000)
    assert payload["code"] == "response_too_large"


@pytest.mark.asyncio
async def test_the_cap_boundary_is_exact_a_single_chunk_exactly_at_the_cap_parses(stub_nextdns_api):
    """Exactly the cap is not "exceeded": a one-chunk body of cap bytes parses."""
    body = json.dumps({"data": [f"row-{i}" for i in range(300)]})
    _serve(200, body)
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=len(body))
    assert payload.get("code") != "response_too_large"
    assert len(payload["data"]) == 300


@pytest.mark.asyncio
async def test_a_single_chunk_one_byte_over_the_cap_refuses_without_the_overshoot(stub_nextdns_api):
    """The projected length is checked before the append: the refusal needs no
    buffer beyond the cap, and the boundary is one byte, not one chunk."""
    body = json.dumps({"data": [f"row-{i}" for i in range(300)]})
    _serve(200, body)
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=len(body) - 1)
    assert payload["code"] == "response_too_large"
    assert payload["max_response_bytes"] == len(body) - 1


class TestSeriesCeilingIsMeasuredOnce:
    """The generated ``;series`` tool prices its answer once, on the wire.

    The transport already refused an over-wide body while it streamed, so a
    second full serialization of the decoded payload - the backstop written
    for transports that were never given the cap - measured a bound that had
    already been enforced, on every successful call. These drive the real
    transport against the stub upstream with ``spec_series.json`` replaced by a
    recorder, so the assertion is about the work the call does and not only
    about the answer it returns.
    """

    class _JsonRecorder:
        """The json module as ``spec_series`` sees it, recording every dumps call."""

        def __init__(self) -> None:
            self.dumped: list[Any] = []

        def dumps(self, obj: Any, *args: Any, **kwargs: Any) -> str:
            self.dumped.append(obj)
            return json.dumps(obj, *args, **kwargs)

    async def _call_series_tool(self, monkeypatch):
        """One real generated ``;series`` call, with the serializer watched."""
        recorder = self._JsonRecorder()
        monkeypatch.setattr(spec_series, "json", recorder)
        route = next(r for r in spec_tools.spec_routes() if r.operation_id == "getAnalyticsStatusSeries")
        return recorder, await spec_tools.SpecApiTool(route).run({"profile_id": "abc123", "from": "-1d"})

    @pytest.mark.asyncio
    async def test_an_answer_inside_the_ceiling_is_returned_without_being_re_measured(
        self, stub_nextdns_api, monkeypatch
    ):
        body = json.dumps({"data": [{"status": "no", "count": i} for i in range(2_000)]})
        _serve(200, body)
        recorder, result = await self._call_series_tool(monkeypatch)

        assert result.structured_content == json.loads(body)
        assert not result.is_error
        assert recorder.dumped == [], "the streamed cap is the measurement; nothing re-prices the payload"

    @pytest.mark.asyncio
    async def test_an_answer_over_the_ceiling_is_refused_before_it_is_decoded(self, stub_nextdns_api, monkeypatch):
        """The ceiling still holds without the backstop, because the wire enforces it."""
        _serve(200, json.dumps({"data": [{"status": "no", "count": i} for i in range(30_000)]}))
        recorder, result = await self._call_series_tool(monkeypatch)

        payload = result.structured_content
        assert payload["code"] == ErrorCode.RESPONSE_TOO_LARGE
        assert "series response ceiling" in payload["error"]
        assert payload["max_response_bytes"] == transport.MAX_SERIES_RESPONSE_BYTES
        assert "response_bytes" not in payload, "the refusal came from the wire, which names no size"
        assert recorder.dumped == [], "an oversized answer is never serialized, let alone re-serialized"


class TestSharedBufferedBodyHelpers:
    """``read_body_capped`` / ``buffered_response`` are the one copy of the
    decoded-body buffering the capped path and the download guard share."""

    @pytest.mark.asyncio
    async def test_read_body_capped_stops_at_the_cap(self):
        import httpx

        request = httpx.Request("GET", "https://example.test/f.csv")

        class _Chunks:
            def __init__(self):
                self._chunks = [b"a" * 100, b"b" * 100, b"c" * 100]

            def __aiter__(self):
                async def gen():
                    for chunk in self._chunks:
                        yield chunk

                return gen()

        response = httpx.Response(503, request=request)
        response.is_stream_consumed = False
        response.aiter_raw = lambda: _Chunks()  # type: ignore[method-assign]
        body = await transport.read_body_capped(response, 150)
        assert body == b"a" * 100 + b"b" * 51

    @pytest.mark.asyncio
    async def test_buffered_response_strips_stale_encoding_headers(self):
        import httpx

        request = httpx.Request("GET", "https://example.test/x")
        response = transport.buffered_response(
            503,
            httpx.Headers({"content-encoding": "gzip", "content-length": "999", "x-keep": "yes"}),
            b"plain",
            request,
        )
        assert response.status_code == 503
        assert response.content == b"plain"
        assert "content-encoding" not in response.headers
        assert int(response.headers["content-length"]) == len(b"plain")
        assert response.headers["x-keep"] == "yes"
        assert response.request is request


class TestSharedAnalyticsPayloadContract:
    """The analytics ``(payload, error)`` split exists once, in the transport (issue #421).

    ``dashboard._fetch_analytics_payload`` and ``plots._fetch_series_payload`` each
    carried their own copy of the typed-error predicate around the same wrapper,
    so the contract AGENT.md states had two implementations that could drift -
    one learning the 404 hint and the other not, one keeping the response cap and
    the other dropping it. These pin the single implementation: where the
    predicate's boundary is, what the fetch helper returns, and that both call
    sites route through it.
    """

    @pytest.mark.parametrize(
        ("payload", "is_failure"),
        [
            pytest.param({"code": "http_error", "error": "upstream", "status_code": 503}, True, id="typed-failure"),
            pytest.param({"code": "response_too_large", "error": "series too large"}, True, id="cap-refusal"),
            pytest.param(
                {"code": "notFound", "error": "no such profile", "hint": "listProfiles() lists them"},
                True,
                id="four-oh-four-with-hint",
            ),
            pytest.param({"code": "partial", "error": "truncated", "data": []}, False, id="data-wins-over-a-code"),
            pytest.param({"error": "an answer about a domain named error"}, False, id="two-x-x-error-key-is-data"),
            pytest.param({"code": "a free-text status a 2xx body carried"}, False, id="two-x-x-code-key-is-data"),
            pytest.param({"data": [{"queries": 1}]}, False, id="plain-data"),
            pytest.param(None, False, id="not-a-dict"),
        ],
    )
    def test_only_a_typed_failure_reads_as_an_error(self, payload: Any, is_failure: bool) -> None:
        assert transport.is_error_payload(payload) is is_failure

    @pytest.mark.asyncio
    async def test_a_typed_upstream_failure_returns_as_the_error_half(self, stub_nextdns_api: str) -> None:
        """Through real HTTP, not a mock: what an analytics fetcher sees on 5xx."""
        _serve(503, '{"error":"upstream unavailable"}')
        payload, error = await transport.fetch_analytics_payload(
            "/profiles/abc123/analytics/status;series", max_response_bytes=transport.MAX_SERIES_RESPONSE_BYTES
        )
        assert payload is None
        assert error is not None
        assert error["code"] == "http_error"
        assert error["status_code"] == 503

    @pytest.mark.asyncio
    async def test_a_successful_answer_returns_as_the_data_half(self, stub_nextdns_api: str) -> None:
        payload, error = await transport.fetch_analytics_payload(
            "/profiles/abc123/analytics/status;series", max_response_bytes=transport.MAX_SERIES_RESPONSE_BYTES
        )
        assert error is None
        assert payload == {"data": []}

    @pytest.mark.asyncio
    async def test_both_analytics_fetchers_delegate_to_the_shared_helper(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The drift guard: neither tool module may hold its own fetch-and-classify.

        What each call site keeps is only its own cap decision - the dashboard
        caps a ``;series`` endpoint at the series ceiling and every other
        analytics endpoint at its own dashboard cap (issue #550, follow-up to
        the uncapped-fetch note in #478), the plot fetch caps every series.
        """
        dashboard_shared = AsyncMock(return_value=({"data": []}, None))
        monkeypatch.setattr(dashboard_module, "fetch_analytics_payload", dashboard_shared)
        plots_shared = AsyncMock(return_value=({"data": []}, None))
        monkeypatch.setattr(plots_module, "fetch_analytics_payload", plots_shared)

        assert await dashboard_module._fetch_analytics_payload("abc123", "status;series") == ({"data": []}, None)
        dashboard_shared.assert_awaited_once_with(
            "/profiles/abc123/analytics/status;series", None, max_response_bytes=transport.MAX_SERIES_RESPONSE_BYTES
        )

        await dashboard_module._fetch_analytics_payload("abc123", "destinations")
        assert dashboard_shared.await_args is not None
        assert dashboard_shared.await_args.kwargs["max_response_bytes"] == dashboard_module.MAX_DASHBOARD_RESPONSE_BYTES

        assert await plots_module._fetch_series_payload("/profiles/abc123/analytics/status;series", {}) == (
            {"data": []},
            None,
        )
        plots_shared.assert_awaited_once_with(
            "/profiles/abc123/analytics/status;series", {}, max_response_bytes=transport.MAX_SERIES_RESPONSE_BYTES
        )
