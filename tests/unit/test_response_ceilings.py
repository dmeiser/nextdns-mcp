"""Response byte ceilings and bounded decompression across REST, DoH, and log downloads (issue #965).

Exercises the real ACL client and streaming transport against a local HTTP
server, plus streaming fakes for DoH and log downloads. A ``zlib.decompressobj``
spy records the largest single output buffer so the tests prove a gzip bomb is
refused *incrementally*, not merely refused after a multi-megabyte expansion.
"""

import gzip
import json
import random
import secrets
import struct
import threading
import zlib
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self, cast
from urllib.parse import urlsplit

import httpx
import pytest
import pytest_asyncio

from nextdns_mcp import clients as client_module
from nextdns_mcp import config as config_module
from nextdns_mcp import transport
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.spec import tools as spec_tools
from nextdns_mcp.tools import doh as doh_module
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import redirects
from tests.unit._serving import serving

_ROUTES: dict[str, tuple[int, dict[str, str], bytes]] = {}


class _StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _serve(self) -> None:
        status, headers, body = _ROUTES[urlsplit(self.path).path]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _serve

    def log_message(self, *args: object) -> None:
        pass


@pytest_asyncio.fixture
async def stub_api(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Serve scripted raw responses over real HTTP through a real ACL client."""
    _ROUTES.clear()
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    client = client_module.AccessControlledClient(base_url=base_url, timeout=5.0)
    monkeypatch.setattr(client_module, "create_nextdns_client", lambda: client)
    # Bind only the owner channel: the ceiling tests drive their cap from the
    # process environment after this fixture runs, so the serving server's
    # config snapshot must stay unbound for those reads - the same split the
    # DoH ceiling fixture uses.
    resources = ServerResources(api_client=client_module.ApiClientOwner())
    monkeypatch.setattr(client_module, "request_resources", lambda: resources)
    try:
        yield base_url
    finally:
        if not client.is_closed:
            await client.aclose()
        httpd.shutdown()
        httpd.server_close()
        _ROUTES.clear()


class _DecompressorSpy:
    """Wraps ``zlib.decompressobj`` to record the largest single inflated buffer."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.max_output = 0
        spy = self
        real = zlib.decompressobj

        def factory(*args: Any, **kwargs: Any) -> Any:
            inner = real(*args, **kwargs)

            class _Wrapped:
                @property
                def unconsumed_tail(self) -> bytes:
                    return inner.unconsumed_tail

                @property
                def unused_data(self) -> bytes:
                    return inner.unused_data

                @property
                def eof(self) -> bool:
                    return inner.eof

                def decompress(self, data: bytes, max_length: int = 0) -> bytes:
                    out = inner.decompress(data, max_length)
                    spy.max_output = max(spy.max_output, len(out))
                    return out

            return _Wrapped()

        monkeypatch.setattr(zlib, "decompressobj", factory)


class _ChunkedStream(httpx.AsyncByteStream):
    """An async byte stream over fixed chunks that records how many chunks were read."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.read_count = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk


def _streaming_response(
    body: bytes | list[bytes],
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    url: str = "https://api.nextdns.io/profiles/abc123/denylist",
) -> tuple[httpx.Response, _ChunkedStream]:
    stream = _ChunkedStream([body] if isinstance(body, bytes) else body)
    response = httpx.Response(status_code, headers=headers or {}, stream=stream, request=httpx.Request("GET", url))
    return response, stream


def _route_for(operation_id: str) -> Any:
    return next(r for r in spec_tools.spec_routes() if r.operation_id == operation_id)


# --- Oracle 1: non-series REST ceiling -------------------------------------


@pytest.mark.asyncio
async def test_non_series_rest_call_over_rest_cap_fails_closed(stub_api: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXTDNS_REST_MAX_RESPONSE_BYTES", "65536")
    oversized = json.dumps({"data": ["x" * 100 for _ in range(1000)]}).encode()
    assert len(oversized) > 65536
    _ROUTES["/profiles/abc123/denylist"] = (200, {"Content-Type": "application/json"}, oversized)

    result = await spec_tools.SpecApiTool(_route_for("getDenylist")).run({"profile_id": "abc123"})

    payload = cast(dict[str, Any], result.structured_content)
    assert payload["code"] == "response_too_large"
    assert payload["max_response_bytes"] == 65536
    assert result.is_error


@pytest.mark.asyncio
async def test_non_series_rest_call_under_rest_cap_succeeds(stub_api: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXTDNS_REST_MAX_RESPONSE_BYTES", "65536")
    _ROUTES["/profiles/abc123/denylist"] = (
        200,
        {"Content-Type": "application/json"},
        json.dumps({"data": [{"id": "example.com"}]}).encode(),
    )

    result = await spec_tools.SpecApiTool(_route_for("getDenylist")).run({"profile_id": "abc123"})

    assert result.structured_content == {"data": [{"id": "example.com"}]}
    assert not result.is_error


@pytest.mark.asyncio
async def test_non_series_rest_call_can_exceed_series_cap(stub_api: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A legitimate 600 KiB collection is not subject to the 512 KB ``;series`` ceiling."""
    monkeypatch.setenv("NEXTDNS_REST_MAX_RESPONSE_BYTES", str(2 * 1024 * 1024))
    entries = [{"id": f"host{i}.example.com"} for i in range(30_000)]
    body = json.dumps({"data": entries}).encode()
    assert len(body) > transport.MAX_SERIES_RESPONSE_BYTES
    _ROUTES["/profiles/abc123/denylist"] = (200, {"Content-Type": "application/json"}, body)

    result = await spec_tools.SpecApiTool(_route_for("getDenylist")).run({"profile_id": "abc123"})

    assert result.structured_content == {"data": entries}


@pytest.mark.asyncio
async def test_direct_rest_call_without_explicit_cap_uses_server_snapshot(
    stub_api: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXTDNS_REST_MAX_RESPONSE_BYTES", "4096")
    snapshot = config_module.ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_REST_MAX_RESPONSE_BYTES", "99999999")
    _ROUTES["/profiles"] = (200, {"Content-Type": "application/json"}, json.dumps({"data": ["y" * 100] * 100}).encode())

    monkeypatch.setattr(config_module, "request_resources", lambda: ServerResources(config=snapshot))
    payload = await transport.api_request_payload("GET", "/profiles")

    assert payload["code"] == "response_too_large"
    assert payload["max_response_bytes"] == 4096


# --- Oracle 2: DoH ceiling --------------------------------------------------


@pytest.fixture
def doh_stream_client(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    owner = doh_module.DohClientOwner()
    holder: dict[str, Any] = {}

    @asynccontextmanager
    async def _stream(*args: Any, **kwargs: Any) -> AsyncGenerator[httpx.Response, None]:
        yield holder["response"]

    class _Client:
        stream = staticmethod(_stream)

    owner._client = cast(Any, _Client())
    # Bind only the owner channel: these tests drive the ceiling from the
    # process environment (or their own snapshot patch), so the serving
    # server's config snapshot must stay unbound for the ceiling read.
    resources = ServerResources(doh_client_owner=owner)
    monkeypatch.setattr(doh_module, "request_resources", lambda: resources)
    yield holder


@pytest.mark.asyncio
async def test_doh_response_over_ceiling_fails_closed_without_buffering_whole_body(
    doh_stream_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXTDNS_DOH_MAX_RESPONSE_BYTES", "1024")
    chunks = [json.dumps({"Status": 0, "Answer": ["z" * 512]}).encode() for _ in range(8)]
    response, stream = _streaming_response(chunks, headers={"Content-Type": "application/dns-json"})
    doh_stream_client["response"] = response

    access = config_module.load_profile_access_control()
    result = await doh_module.doh_lookup(
        "https://dns.nextdns.io/abc123/dns-query", "example.com", "A", "abc123", access
    )

    assert result["code"] == "response_too_large"
    assert result["max_response_bytes"] == 1024
    assert result["profile_id"] == "abc123"
    assert result["domain"] == "example.com"
    assert result["type"] == "A"
    assert stream.read_count < len(chunks), "the oversized DoH stream must be abandoned before its final chunk"


@pytest.mark.asyncio
async def test_doh_default_one_mib_ceiling_allows_normal_answer(doh_stream_client: Any) -> None:
    assert config_module.get_doh_max_response_bytes() == 1024 * 1024
    response, _ = _streaming_response(json.dumps({"Status": 0, "Answer": []}).encode())
    doh_stream_client["response"] = response

    result = await doh_module.doh_lookup(
        "https://dns.nextdns.io/abc123/dns-query",
        "example.com",
        "A",
        "abc123",
        config_module.load_profile_access_control(),
    )

    assert result["data"] == {"Status": 0, "Answer": []}


@pytest.mark.asyncio
async def test_doh_uses_server_snapshot_ceiling(doh_stream_client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXTDNS_DOH_MAX_RESPONSE_BYTES", "512")
    snapshot = config_module.ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_DOH_MAX_RESPONSE_BYTES", "999999")
    response, _ = _streaming_response(json.dumps({"Status": 0, "Answer": ["a" * 2000]}).encode())
    doh_stream_client["response"] = response

    monkeypatch.setattr(config_module, "request_resources", lambda: ServerResources(config=snapshot))
    result = await doh_module.doh_lookup(
        "https://dns.nextdns.io/abc123/dns-query",
        "example.com",
        "A",
        "abc123",
        config_module.load_profile_access_control(),
    )

    assert result["code"] == "response_too_large"
    assert result["max_response_bytes"] == 512


# --- Oracles 3 & 4: bounded gzip decompression and chunk slicing -------------


@pytest.mark.asyncio
async def test_request_capped_aborts_gzip_amplification_incrementally(
    stub_api: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = _DecompressorSpy(monkeypatch)
    bomb = gzip.compress(b"x" * 5_000_000)
    assert len(bomb) < 10_000
    _ROUTES["/profiles/abc123/denylist"] = (
        200,
        {"Content-Type": "application/json", "Content-Encoding": "gzip"},
        bomb,
    )

    payload = await transport.api_request_payload("GET", "/profiles/abc123/denylist", max_response_bytes=8192)

    assert payload["code"] == "response_too_large"
    assert payload["max_response_bytes"] == 8192
    assert spy.max_output <= 8193, f"inflated a {spy.max_output}-byte buffer against an 8192-byte cap"


@pytest.mark.asyncio
async def test_read_body_capped_slices_gzip_amplification_to_cap_plus_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = _DecompressorSpy(monkeypatch)
    bomb = gzip.compress(b"x" * 5_000_000)
    response, _ = _streaming_response(bomb, headers={"Content-Encoding": "gzip"})

    body = await transport.read_body_capped(response, 8192)

    assert len(body) == 8193
    assert body == b"x" * 8193
    assert spy.max_output <= 8193


@pytest.mark.asyncio
async def test_read_body_capped_handles_deflate_and_empty_chunks() -> None:
    compressed = zlib.compress(b"hello world")
    response, _ = _streaming_response(
        [b"", compressed[:3], b"", compressed[3:]], headers={"Content-Encoding": "deflate"}
    )
    assert await transport.read_body_capped(response, 100) == b"hello world"


@pytest.mark.asyncio
async def test_raw_headerless_deflate_body_decodes_via_first_chunk_fallback() -> None:
    # Raw deflate has no zlib header; like httpx's DeflateDecoder, the first
    # chunk retries with wbits=-MAX_WBITS when the wrapped attempt fails.
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw = compressor.compress(b"hello world") + compressor.flush()
    response, _ = _streaming_response([raw[:2], raw[2:]], headers={"Content-Encoding": "deflate"})
    assert await transport.read_body_capped(response, 100) == b"hello world"


@pytest.mark.asyncio
async def test_raw_headerless_deflate_body_with_leading_empty_and_tiny_chunks_decodes() -> None:
    # An empty or 1-byte first wire chunk is buffered by the zlib-wrapped
    # decoder without erroring; the raw fallback window must stay open until
    # output is produced, and must re-feed every accumulated byte.
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw = compressor.compress(b"hello world") + compressor.flush()
    response, _ = _streaming_response([b"", raw[:1], raw[1:]], headers={"Content-Encoding": "deflate"})
    assert await transport.read_body_capped(response, 100) == b"hello world"


@pytest.mark.asyncio
async def test_consumed_gzip_response_is_refused_when_identity_required() -> None:
    streamed, _ = _streaming_response(
        gzip.compress(b"x"),
        headers={"Content-Encoding": "gzip"},
        url="https://storage.example/file.csv",
    )
    await streamed.aread()
    assert streamed.is_stream_consumed
    with pytest.raises(httpx.DecodingError, match="Unexpected response Content-Encoding: gzip"):
        async for _ in transport.iter_decoded_body_capped(streamed, 100, require_identity=True):
            pass


def _feed_deflate(decoder: Any, chunks: list[bytes]) -> tuple[bytes, int, int]:
    """Drive ``decoder`` as ``_inflate_chunks`` plus ``_decompress_into_state`` do.

    Returns the decoded bytes, the peak retained probe window, and the total
    bytes handed to ``decompress``, so a retention or re-copy regression
    shows up as a number instead of a hung read.
    """
    out = b""
    peak_probe = 0
    handed = 0
    pending = b""
    for raw in chunks:
        pending += raw
        while pending:
            handed += len(pending)
            out += decoder.decompress(pending, 1 << 20)
            peak_probe = max(peak_probe, len(decoder._probe))
            pending = decoder.unconsumed_tail
    return out, peak_probe, handed


@pytest.mark.asyncio
async def test_deflate_framing_probe_buffer_stays_bounded_when_output_is_delayed() -> None:
    # A valid zlib-wrapped stream of empty stored blocks consumes wire while
    # emitting nothing, so the framing-decision buffer must stay bounded
    # independently of the (40 MiB) response ceiling, not track the stream.
    empty_blocks = b"\x00\x00\x00\xff\xff" * 40_000  # ~200 KiB in, 0 bytes out
    final_block = b"\x01\x05\x00\xfa\xffhello"
    wire = b"\x78\x9c" + empty_blocks + final_block + zlib.adler32(b"hello").to_bytes(4, "big")
    assert len(wire) > 4 * transport._FRAMING_PROBE_BYTES

    chunks = [wire[start : start + 4096] for start in range(0, len(wire), 4096)]
    out, peak_retained, handed = _feed_deflate(transport._DeflateDecoder(), chunks)

    assert out == b"hello"
    assert peak_retained <= transport._FRAMING_PROBE_BYTES, (
        f"framing probe retained {peak_retained} bytes against a {transport._FRAMING_PROBE_BYTES}-byte window"
    )
    assert handed < 2 * len(wire), "wire bytes are replayed at most once, never re-copied quadratically"


@pytest.mark.asyncio
async def test_a_single_raw_deflate_chunk_beyond_the_probe_window_still_decodes() -> None:
    # Framing cannot depend on how the wire was chunked: a headerless raw
    # deflate body arriving in one chunk larger than the probe window must
    # still fall back to raw and decode in full, stash and all.
    payload = secrets.token_bytes(transport._FRAMING_PROBE_BYTES + 8192)
    compressor = zlib.compressobj(0, zlib.DEFLATED, -zlib.MAX_WBITS)
    wire = compressor.compress(payload) + compressor.flush()
    assert len(wire) > transport._FRAMING_PROBE_BYTES

    response, _ = _streaming_response(wire, headers={"Content-Encoding": "deflate"})
    body = await transport.read_body_capped(response, len(payload) + 4096)
    assert body == payload


@pytest.mark.asyncio
async def test_deflate_corruption_after_framing_is_settled_is_not_retried_as_raw() -> None:
    # The probe window filled with no error, so framing settled as wrapped;
    # the invalid block type after it is a corrupt body, never a raw retry.
    empty_blocks = b"\x00\x00\x00\xff\xff" * (transport._FRAMING_PROBE_BYTES // 5 + 8)
    wire = b"\x78\x9c" + empty_blocks + b"\x07\x00\x00\x00\x00"  # BFINAL=1, BTYPE=11: invalid block type
    assert len(wire) > transport._FRAMING_PROBE_BYTES

    decoder = transport._DeflateDecoder()
    with pytest.raises(zlib.error):
        _feed_deflate(decoder, [wire[start : start + 4096] for start in range(0, len(wire), 4096)])


@pytest.mark.asyncio
async def test_corrupt_first_deflate_chunk_fails_with_original_error() -> None:
    # Neither wrapped nor raw deflate decodes this garbage: the surfaced
    # error is the original (wrapped) decoder's, not the fallback's.
    response, _ = _streaming_response(b"not-a-deflate-stream-at-all", headers={"Content-Encoding": "deflate"})
    with pytest.raises(httpx.DecodingError, match="Failed to decompress response body"):
        await transport.read_body_capped(response, 100)

    # Once the first-chunk fallback window has passed, an error is not retried.
    decoder = transport._DeflateDecoder()
    assert decoder.decompress(b"", 10) == b""
    with pytest.raises(zlib.error):
        decoder.decompress(b"not-a-deflate-stream-at-all", 10)


@pytest.mark.asyncio
async def test_consumed_response_with_encoding_header_is_already_decoded() -> None:
    # httpx decodes `.content` when a stream is consumed; the buffered
    # response still carries `Content-Encoding: gzip`, so the capped reader
    # must not inflate the decoded bytes a second time.
    streamed, _ = _streaming_response(
        gzip.compress(b'{"data": [1, 2, 3]}'),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        url="https://api.nextdns.io/profiles",
    )
    await streamed.aread()  # consume like a real call did: httpx decodes `.content`
    assert streamed.is_stream_consumed
    assert streamed.content == b'{"data": [1, 2, 3]}'
    assert "gzip" in streamed.headers["content-encoding"]
    response = streamed
    assert await transport.read_body_capped(response, 100) == b'{"data": [1, 2, 3]}'
    assert len(await transport.read_body_capped(response, 4)) == 5


@pytest.mark.asyncio
async def test_capped_requests_pin_accept_encoding() -> None:
    # Without pinning, httpx's default Accept-Encoding negotiates br/zstd,
    # which the bounded decoder refuses.
    captured: list[dict[str, str]] = []

    class _Client:
        def stream(self, *args: Any, **kwargs: Any) -> Any:
            captured.append(kwargs["headers"])
            response, _ = _streaming_response(b'{"data": []}', headers={"Content-Type": "application/json"})
            return _ResponseCM(response)

    await transport.stream_response_capped(
        _Client(), "GET", "https://example.test/data", headers={"accept": "application/json"}, max_response_bytes=100
    )
    assert captured == [{"Accept-Encoding": "gzip, deflate", "accept": "application/json"}]


@pytest.mark.asyncio
async def test_deflate_body_with_trailing_data_fails_closed() -> None:
    # Deflate has no follow-on-member concept: bytes parked after its end
    # are unexpected trailing data, not a second stream to decode.
    raw = zlib.compress(b"hello world") + b"trailing-garbage"
    response, _ = _streaming_response(raw, headers={"Content-Encoding": "deflate"})
    with pytest.raises(httpx.DecodingError, match="unexpected trailing data"):
        await transport.read_body_capped(response, 100)


@pytest.mark.asyncio
async def test_read_body_capped_bounds_an_already_buffered_response() -> None:
    response = httpx.Response(200, content=b"0123456789", request=httpx.Request("GET", "https://example.test/x"))
    assert await transport.read_body_capped(response, 4) == b"01234"


@pytest.mark.asyncio
async def test_read_body_capped_refuses_unsupported_content_encoding() -> None:
    response, _ = _streaming_response(b"plain", headers={"Content-Encoding": "br"})
    with pytest.raises(httpx.DecodingError, match="Unsupported response Content-Encoding: br"):
        await transport.read_body_capped(response, 100)


@pytest.mark.asyncio
async def test_corrupt_gzip_body_maps_to_typed_http_error(stub_api: str) -> None:
    _ROUTES["/profiles"] = (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, b"not-a-gzip-stream")

    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=4096)

    assert payload["code"] == "http_error"
    assert "decompress" in payload["error"].lower()


@pytest.mark.asyncio
async def test_raw_reader_stops_before_consuming_trailing_chunks() -> None:
    response, stream = _streaming_response([b"", b"abcd", b"efgh", b"ijkl"])
    body = await transport.read_body_capped(response, 4)
    assert body == b"abcde"
    assert stream.read_count < len(stream.chunks)


@pytest.mark.asyncio
async def test_valid_gzip_body_with_wire_over_decoded_cap_passes_completely() -> None:
    raw = random.Random(42).randbytes(4080)
    compressed = gzip.compress(raw)
    assert len(compressed) > 4096, "wire bytes must exceed the 4096-byte decoded cap"
    assert len(compressed) <= transport._wire_ceiling(4096)

    response, _ = _streaming_response([compressed[:20], compressed[20:]], headers={"Content-Encoding": "gzip"})
    chunks = [chunk async for chunk in transport.iter_decoded_body_capped(response, 4096)]
    assert b"".join(chunks) == raw

    class _Client:
        def stream(self, *args: Any, **kwargs: Any) -> Any:
            body_response, _ = _streaming_response(compressed, headers={"Content-Encoding": "gzip"})
            return _ResponseCM(body_response)

    buffered = await transport.stream_response_capped(
        _Client(), "GET", "https://example.test/data", max_response_bytes=4096
    )
    assert buffered.content == raw
    assert "content-encoding" not in buffered.headers


@pytest.mark.asyncio
async def test_truncated_gzip_full_read_fails_closed_and_rest_maps_typed_error(stub_api: str) -> None:
    truncated = gzip.compress(b"a complete answer")[:18]
    response, _ = _streaming_response(truncated, headers={"Content-Encoding": "gzip"})
    with pytest.raises(httpx.DecodingError, match="before the compressed stream was complete"):
        await transport.read_body_capped(response, 4096)

    _ROUTES["/profiles"] = (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, truncated)
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=4096)
    assert payload["code"] == "http_error"


@pytest.mark.asyncio
async def test_multi_member_gzip_is_fully_decoded_across_member_boundaries(stub_api: str) -> None:
    # RFC 1952 §2.2: a gzip body may concatenate members. zlib parks the
    # bytes after the first member in ``unused_data``; silently stopping
    # there returned only the first member (50k of 100k) as the whole body.
    multi = gzip.compress(b"a" * 50_000) + gzip.compress(b"b" * 50_000)
    response, _ = _streaming_response(multi, headers={"Content-Encoding": "gzip"})
    body = await transport.read_body_capped(response, 200_000)
    assert body == b"a" * 50_000 + b"b" * 50_000

    # Chunk boundaries landing mid-member still decode whole.
    two = gzip.compress(b"hello ") + gzip.compress(b"world")
    chunked, _ = _streaming_response([two[:5], two[5:12], two[12:]], headers={"Content-Encoding": "gzip"})
    assert await transport.read_body_capped(chunked, 100) == b"hello world"

    # The cumulative cap still binds across the boundary: crossing in the
    # second member yields exactly cap+1 bytes for the REST path.
    crossing = gzip.compress(b"a" * 50) + gzip.compress(b"b" * 50_000)
    capped, _ = _streaming_response(crossing, headers={"Content-Encoding": "gzip"})
    assert len(await transport.read_body_capped(capped, 100)) == 101

    json_two = gzip.compress(b'{"data": ') + gzip.compress(b"[1, 2, 3]}")
    _ROUTES["/profiles"] = (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, json_two)
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=100)
    assert payload == {"data": [1, 2, 3]}


@pytest.mark.asyncio
async def test_incomplete_or_garbage_follow_on_gzip_member_fails_closed(stub_api: str) -> None:
    # A truncated second member must not read as a successful first-member
    # body, and garbage after the final member is not silently ignored.
    truncated_second = gzip.compress(b"complete") + gzip.compress(b"x" * 100)[:8]
    response, _ = _streaming_response(truncated_second, headers={"Content-Encoding": "gzip"})
    with pytest.raises(httpx.DecodingError, match="before the compressed stream was complete"):
        await transport.read_body_capped(response, 4096)

    garbage = gzip.compress(b"complete") + b"garbage-trailing"
    response, _ = _streaming_response(garbage, headers={"Content-Encoding": "gzip"})
    with pytest.raises(httpx.DecodingError):
        await transport.read_body_capped(response, 4096)

    _ROUTES["/profiles"] = (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, truncated_second)
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=4096)
    assert payload["code"] == "http_error"


@pytest.mark.asyncio
async def test_compressed_wire_over_allowance_raises_typed_error(stub_api: str) -> None:
    # Stored deflate blocks of one byte inflate wire size ~6x while decoded
    # output stays under the 1024-byte cap; the wire allowance is 1024 + 4096.
    raw = bytes(range(256)) * 4
    raw = raw[:900]
    blocks = b"".join(b"\x00\x01\x00\xfe\xff" + bytes([b]) for b in raw[:-1])
    blocks += b"\x01\x01\x00\xfe\xff" + raw[-1:]
    wire = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03" + blocks + struct.pack("<II", zlib.crc32(raw), len(raw))
    wire_limit = transport._wire_ceiling(1024)
    assert len(raw) < 1024 < wire_limit < len(wire)

    response, _ = _streaming_response(wire, headers={"Content-Encoding": "gzip"})
    from nextdns_mcp.errors import NextDNSResponseTooLargeError

    with pytest.raises(NextDNSResponseTooLargeError) as exc:
        await transport.read_body_capped(response, 1024)
    assert exc.value.max_response_bytes == wire_limit

    _ROUTES["/profiles"] = (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, wire)
    payload = await transport.api_request_payload("GET", "/profiles", max_response_bytes=1024)
    assert payload["code"] == "response_too_large"
    assert payload["max_response_bytes"] == wire_limit


# --- Oracle 5: log download encoding / amplification guard ------------------


class _LogRedirectClient:
    """Scripted unauthenticated redirect client returning canned streaming responses."""

    def __init__(self, responses: list[httpx.Response]) -> None:
        self._responses = responses
        self.cookies = httpx.Cookies()

    def stream(self, method: str, url: str, **kwargs: Any) -> Any:
        return _ResponseCM(self._responses.pop(0))


class _ResponseCM:
    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    async def __aenter__(self) -> httpx.Response:
        return self._response

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def log_download_clients(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    holder: dict[str, Any] = {}
    api_client = _ApiStreamClient(holder)
    monkeypatch.setattr(client_module, "create_nextdns_client", lambda: api_client)
    monkeypatch.setattr("nextdns_mcp.tools.logs.guard.check_download_redirect_target", _public_target)

    @asynccontextmanager
    async def _unauth_stream(*args: Any, **kwargs: Any) -> AsyncGenerator[httpx.Response, None]:
        yield holder["redirect_response"]

    class _Unauth:
        cookies = httpx.Cookies()
        stream = staticmethod(_unauth_stream)

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: cast(Any, _Unauth()))
    with serving(
        ServerResources(
            api_client=client_module.ApiClientOwner(),
            redirect_client_owner=redirects.RedirectClientOwner(),
            downloads=logs_module.DownloadRegistry(),
        )
    ):
        holder["tmp_path"] = tmp_path
        yield holder


def _public_target(url: httpx.URL) -> list[Any]:
    return [(2, 1, 6, "", ("93.184.216.34", 443))]


class _ApiStreamClient:
    def __init__(self, holder: dict[str, Any]) -> None:
        self._holder = holder

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncGenerator[httpx.Response, None]:
        yield self._holder["initial_response"]


@pytest.mark.asyncio
@pytest.mark.parametrize("redirected", [False, True], ids=["direct", "redirected"])
async def test_log_download_bounds_unexpected_gzip_amplification(
    log_download_clients: dict[str, Any], monkeypatch: pytest.MonkeyPatch, redirected: bool
) -> None:
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "65536")
    spy = _DecompressorSpy(monkeypatch)
    bomb = gzip.compress(b"domain,action\n" + b"example.com,blocked\n" * 100_000)
    assert len(bomb) < 65536
    response, _ = _streaming_response(bomb, headers={"Content-Type": "text/csv", "Content-Encoding": "gzip"})
    if redirected:
        log_download_clients["initial_response"], _ = _streaming_response(
            b"", status_code=302, headers={"Location": "https://storage.example/file.csv"}
        )
        log_download_clients["redirect_response"] = response
    else:
        log_download_clients["initial_response"] = response

    payload = await logs_module.download_logs_to_tempfile("abc123")

    assert payload["code"] == "http_error"
    assert spy.max_output == 0
    assert not list(log_download_clients["tmp_path"].iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("redirected", [False, True], ids=["direct", "redirected"])
async def test_log_download_rejects_gzip_at_default_download_cap(
    log_download_clients: dict[str, Any], monkeypatch: pytest.MonkeyPatch, redirected: bool
) -> None:
    monkeypatch.delenv("NEXTDNS_DOWNLOAD_MAX_BYTES", raising=False)
    assert config_module.get_download_max_bytes() == 1024 * 1024 * 1024
    spy = _DecompressorSpy(monkeypatch)
    bomb = gzip.compress(b"domain,action\n" + b"example.com,blocked\n" * 100_000)
    response, _ = _streaming_response(bomb, headers={"Content-Type": "text/csv", "Content-Encoding": "gzip"})
    if redirected:
        log_download_clients["initial_response"], _ = _streaming_response(
            b"", status_code=302, headers={"Location": "https://storage.example/file.csv"}
        )
        log_download_clients["redirect_response"] = response
    else:
        log_download_clients["initial_response"] = response

    payload = await logs_module.download_logs_to_tempfile("abc123")

    assert payload["code"] == "http_error"
    assert spy.max_output == 0
    assert not list(log_download_clients["tmp_path"].iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("redirected", [False, True], ids=["direct", "redirected"])
async def test_log_download_rejects_unsupported_content_encoding(
    log_download_clients: dict[str, Any], redirected: bool
) -> None:
    response, _ = _streaming_response(b"payload", headers={"Content-Encoding": "zstd"})
    if redirected:
        log_download_clients["initial_response"], _ = _streaming_response(
            b"", status_code=302, headers={"Location": "https://storage.example/file.csv"}
        )
        log_download_clients["redirect_response"] = response
    else:
        log_download_clients["initial_response"] = response

    payload = await logs_module.download_logs_to_tempfile("abc123")

    assert payload["code"] == "http_error"
    assert not list(log_download_clients["tmp_path"].iterdir())


@pytest.mark.asyncio
async def test_gzip_encoded_error_status_reads_bounded_body(log_download_clients: dict[str, Any]) -> None:
    error_gzip = gzip.compress(b"<html>" + b"x" * 1_000_000 + b"</html>")
    response, _ = _streaming_response(error_gzip, status_code=503, headers={"Content-Encoding": "gzip"})
    log_download_clients["initial_response"] = response

    payload = await logs_module.download_logs_to_tempfile("abc123")

    assert payload["code"] == "http_error"
    assert payload["status_code"] == 503
    assert payload["response_body_truncated"] is True


# --- Config validation ------------------------------------------------------


@pytest.mark.parametrize(
    ("env_name", "getter", "default"),
    [
        ("NEXTDNS_REST_MAX_RESPONSE_BYTES", config_module.get_rest_max_response_bytes, 32 * 1024 * 1024),
        ("NEXTDNS_DOH_MAX_RESPONSE_BYTES", config_module.get_doh_max_response_bytes, 1024 * 1024),
    ],
)
def test_new_byte_cap_settings_validate_positive_integers(
    monkeypatch: pytest.MonkeyPatch, env_name: str, getter: Any, default: int
) -> None:
    assert getter() == default
    monkeypatch.setenv(env_name, " 8192 ")
    assert getter() == 8192
    monkeypatch.setenv(env_name, "0")
    with pytest.raises(config_module.ConfigurationError, match=env_name):
        getter()
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
    with pytest.raises(config_module.ConfigurationError, match=env_name):
        config_module.validate_configuration()
