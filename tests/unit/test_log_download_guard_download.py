"""The log-download tool end to end: typed failures, byte accounting, and lifecycle.

This part pins the tool surface: typed failures, byte accounting and partial
codepoints, dialling the vetted address, preview record boundaries, pinned windows,
oversized records, and the successful-download lifecycle. The address vetting half
lives in ``test_log_download_guard.py`` and the streaming half in
``test_log_download_guard_streaming.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import ipaddress
import logging
import os
import socket
import tempfile
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Self, cast

import httpx
import pytest

from nextdns_mcp import client as client_module
from nextdns_mcp import config
from nextdns_mcp import state as state_module
from nextdns_mcp.client import AccessDeniedError
from nextdns_mcp.errors import ErrorCode
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import guard, preview, retention, stream, tool

# example.com: an address Python's ipaddress module reports as globally routable.
PUBLIC_IP = "93.184.216.34"
PRIVATE_IPS = ("127.0.0.1", "10.0.0.5", "169.254.169.254", "172.16.0.1", "fc00::1", "::1")


def _is_ip_literal(host: str) -> bool:
    """Whether a URL's host is an address rather than a name to resolve."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class _FakeResponse:
    """A streaming response shaped the way ``_write_stream_to_tempfile`` reads one."""

    def __init__(
        self,
        url: str,
        *,
        chunks: list[str] | None = None,
        location: str | None = None,
        status_code: int = 200,
        content_type: str = "text/csv",
        set_cookie: str | None = None,
    ) -> None:
        self.request = httpx.Request("GET", url)
        self.status_code = status_code
        headers = {"location": location} if location else {} | ({"content-type": content_type} if content_type else {})
        if set_cookie:
            # A target's ``Set-Cookie`` is what the shared cookie jar has to
            # survive: see the isolation test on the persistent redirect client.
            headers["set-cookie"] = set_cookie
        self.headers = httpx.Headers(headers)
        self._chunks = chunks or []
        # Tracks the fake's own consumption so is_stream_consumed matches a
        # real httpx stream: unconsumed until every chunk has been iterated.
        self._consumed = False

    @property
    def has_redirect_location(self) -> bool:
        return "location" in self.headers

    @property
    def is_error(self) -> bool:
        return self.status_code >= 400

    @property
    def is_stream_consumed(self) -> bool:
        return self._consumed

    def raise_for_status(self) -> None:
        if self.is_error:
            # Faithful to streaming httpx: the error carries the *streaming*
            # response (body still unread), which is the shape that used to
            # crash the payload builder with ResponseNotRead.
            raise httpx.HTTPStatusError(
                f"upstream said {self.status_code}", request=self.request, response=cast(httpx.Response, self)
            )

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk.encode("utf-8") if isinstance(chunk, str) else chunk
        self._consumed = True

    async def aiter_text(self) -> AsyncIterator[str]:
        for chunk in self._chunks:
            yield chunk
        self._consumed = True

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class _FakeClient:
    """Records the requests made through it, so the absence of a key is checkable."""

    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def stream(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": method, "url": str(url), "kwargs": kwargs})
        if not self.responses:
            raise AssertionError(f"no scripted response left for {method} {url}")
        return self.responses.pop(0)


class _FakeRedirectClients:
    """Shared record of the per-download clients built over one owner's pool."""

    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []
        self.jars: list[dict[str, str]] = []
        self.timeouts: list[Any] = []
        self.clients: list[_FakeUnauthenticatedClient] = []

    @property
    def constructions(self) -> int:
        return len(self.clients)

    @property
    def closed(self) -> bool:
        return bool(self.clients) and all(client.closed for client in self.clients)


class _FakeUnauthenticatedClient:
    """Stands in for one per-download unauthenticated client with its own cookie jar."""

    def __init__(self, shared: _FakeRedirectClients) -> None:
        self._shared = shared
        self.closed = False
        self.cookies: dict[str, str] = {}

    def stream(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self._shared.jars.append(dict(self.cookies))
        self._shared.timeouts.append(kwargs.get("timeout"))
        self._shared.calls.append((method, str(url)))
        if not self._shared.responses:
            raise AssertionError(f"no scripted redirect response left for {url}")
        response = self._shared.responses.pop(0)
        for item in response.headers.get_list("set-cookie"):
            name, _, value = item.partition("=")
            self.cookies[name.strip()] = value.strip()
        return response

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def unauthenticated(monkeypatch):
    """Route per-download redirect clients through fakes sharing one pool record."""

    def _install(responses: list[_FakeResponse]) -> _FakeRedirectClients:
        shared = _FakeRedirectClients(responses)

        def factory(*args: Any, **kwargs: Any) -> _FakeUnauthenticatedClient:
            assert kwargs.get("follow_redirects") is False
            assert not kwargs.get("headers")
            assert isinstance(kwargs.get("transport"), guard._BorrowedTransport)
            client = _FakeUnauthenticatedClient(shared)
            shared.clients.append(client)
            return client

        monkeypatch.setattr(httpx, "AsyncClient", factory)
        return shared

    return _install


@pytest.fixture
def owned_api_client(monkeypatch):
    """Build a context manager publishing an API-client owner around a fake.

    The download path resolves the client through the current owner (issue
    #642), so tests install the fake as the owner's lazy build instead of
    patching the old module-level ``api_client`` attribute. Enter the context
    around the download call: the owner is scoped to the calling context.
    """

    def _owner_publishing(fake):
        monkeypatch.setattr(client_module, "create_nextdns_client", lambda: fake)
        return client_module.api_client_owned(client_module.ApiClientOwner())

    return _owner_publishing


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    """Resolve every name to a public address unless a test says otherwise.

    A literal IP resolves to itself: the vetting has to see the address the URL
    actually names, or a test about a metadata address would pass by accident of
    the fake resolver rather than of the guard.
    """

    def fake_getaddrinfo(host: str, port: Any, **kwargs: Any) -> list[Any]:
        address = host if _is_ip_literal(host) else PUBLIC_IP
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture
def owned_registry():
    """Bind an owning download registry, as ``_server_lifespan`` would.

    A download with no owner is refused before any disk is touched, so a test
    that wants the download to actually run has to publish one.
    """
    with logs_module.downloads_owned() as registry:
        yield registry


class TestDownloadTool:
    """``downloadLogs`` answers with a payload and leaves nothing behind on failure."""

    @pytest.fixture(autouse=True)
    def _api_key(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

    async def test_a_redirect_is_followed_to_a_file(
        self, monkeypatch, unauthenticated, owned_api_client, owned_registry
    ):
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])

            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["row_count"] == 2
        assert os.path.exists(payload["file_path"])
        assert payload["preview"]["text"].startswith("host,reason")
        logs_module.cleanup_successful_downloads()
        assert not os.path.exists(payload["file_path"])

    async def test_the_initial_fetch_uses_the_owner_not_the_legacy_shim(
        self, monkeypatch, owned_api_client, owned_registry
    ):
        """The initial download fetch resolves the owner directly, without client.api_client."""

        def no_shim(name):
            raise AssertionError(f"the deprecated client.{name} shim was used")

        monkeypatch.setattr(client_module, "__getattr__", no_shim)
        with owned_api_client(
            _FakeClient(
                [
                    _FakeResponse(
                        "https://api.nextdns.io/profiles/abc123/logs/download",
                        chunks=["host,reason\na.com,blocked\n"],
                    )
                ]
            )
        ):
            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["row_count"] == 2
        logs_module.cleanup_successful_downloads()

    async def test_a_successful_download_is_reclaimed_at_shutdown(
        self, monkeypatch, unauthenticated, owned_api_client, owned_registry
    ):
        """The kept CSV is bounded: the owning registry's cleanup removes it and its dir.

        The file must outlive the call (the caller reads the returned path),
        so the reclaim point is the owning lifetime's end - without it, every
        successful download accumulated for the life of the container. The
        registry is explicit (issue #642): a standalone session owns one via
        ``downloads_owned``, a server lifespan owns one per server.
        """
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])

            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert os.path.exists(payload["file_path"])
        assert payload["file_path"] in owned_registry
        logs_module.cleanup_successful_downloads()
        assert not os.path.exists(payload["file_path"])
        assert not os.path.exists(os.path.dirname(payload["file_path"]))
        owned_registry.cleanup()

    async def test_a_download_without_a_lifespan_is_refused_before_touching_disk(
        self, monkeypatch, unauthenticated, owned_api_client
    ):
        """No owning lifespan means no reclaim point: the download is refused
        with an explicit missing-registry error rather than silently registered
        where nothing would ever reclaim it. The refusal comes before the slot,
        so an unowned call never streams: with no registry there is no semaphore
        and no byte ledger bounding it, and it would otherwise fill temp storage
        up to its own cap only to reject the result."""
        created: list[str] = []
        real_mkdtemp = __import__("tempfile").mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tempfile, "mkdtemp", watch_mkdtemp)

        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])

            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.INTERNAL_ERROR
        assert "could not be handed out" in payload["error"]
        assert "no server lifespan" in payload["error"].lower()
        assert not created, "a refused download must not allocate a temp directory at all"

    async def test_an_acl_denial_is_typed_and_leaves_no_temp_file(self, owned_registry, monkeypatch, owned_api_client):
        class Denied:
            def stream(self, method, url, **kwargs):
                raise AccessDeniedError(
                    "Read access denied for profile: abc123",
                    code=ErrorCode.READ_ACCESS_DENIED,
                    profile_id="abc123",
                )

        with owned_api_client(Denied()):
            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert "Read access denied for profile: abc123" in payload["error"]

    async def test_an_acl_denial_warns_server_side(self, owned_registry, monkeypatch, caplog, owned_api_client):
        """WORK-250: an ACL denial mid-download leaves a server-side WARNING, not just a payload."""
        caplog.set_level(logging.WARNING, logger="nextdns_mcp.tools.logs")

        class Denied:
            def stream(self, method, url, **kwargs):
                raise AccessDeniedError(
                    "Read access denied for profile: abc123",
                    code=ErrorCode.READ_ACCESS_DENIED,
                    profile_id="abc123",
                )

        with owned_api_client(Denied()):
            payload = await logs_module._download_logs_to_tempfile("abc123")

        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert any("Access denied downloading logs" in record.getMessage() for record in caplog.records)

    async def test_a_refused_redirect_warns_server_side(self, owned_registry, monkeypatch, caplog, owned_api_client):
        """WORK-250: a refused redirect leaves a server-side WARNING, not just a payload."""
        caplog.set_level(logging.WARNING, logger="nextdns_mcp.tools.logs")

        class Redirect:
            def stream(self, method, url, **kwargs):
                return _FakeResponse(
                    "https://api.nextdns.io/profiles/abc123/logs/download", location="https://169.254.169.254/x"
                )

        with owned_api_client(Redirect()):
            payload = await logs_module._download_logs_to_tempfile("abc123")

        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert any("Refusing log download redirect" in record.getMessage() for record in caplog.records)

    async def test_a_refused_redirect_leaves_no_temp_directory(self, owned_registry, monkeypatch, owned_api_client):
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

        class Redirect:
            def stream(self, method, url, **kwargs):
                return _FakeResponse(
                    "https://api.nextdns.io/profiles/abc123/logs/download", location="https://169.254.169.254/x"
                )

        with owned_api_client(Redirect()):
            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert "non-https" in payload["error"] or "non-public" in payload["error"]

    async def test_a_size_cap_abort_reports_download_too_large(self, owned_registry, monkeypatch, owned_api_client):
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "10")

        class Stream:
            def stream(self, method, url, **kwargs):
                return _FakeResponse(
                    "https://api.nextdns.io/profiles/abc123/logs/download", chunks=["x" * 20, "y" * 20]
                )

        with owned_api_client(Stream()):
            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.DOWNLOAD_TOO_LARGE
        assert "NEXTDNS_DOWNLOAD_MAX_BYTES" in payload["error"]

    async def test_a_network_failure_at_the_api_reports_http_error(self, owned_registry, monkeypatch, owned_api_client):
        """An httpx failure on the NextDNS request keeps the documented http_error shape."""

        class Down:
            def stream(self, method, url, **kwargs):
                raise httpx.ConnectError("connection refused")

        with owned_api_client(Down()):
            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] is None

    async def test_a_chain_deadline_expiry_reports_http_error_not_internal(
        self, owned_registry, monkeypatch, owned_api_client
    ):
        """The redirect-chain deadline surfaces as http_error, not internal_error (WORK-326).

        The chain deadline in ``redirects._follow_redirects_to_tempfile`` is an
        ``asyncio.timeout``, which raises the *builtin* ``TimeoutError`` - not
        an httpx error - so it used to fall through to the generic handler and
        a download timeout was reported as ``internal_error`` with an empty
        message (issue #760). A zero deadline expires the real ``asyncio.timeout``
        at the chain's first await, with no network at all.
        """
        created: list[str] = []
        real_mkdtemp = __import__("tempfile").mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tempfile, "mkdtemp", watch_mkdtemp)
        monkeypatch.setattr(state_module, "get_http_timeout", lambda: 0.0)

        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload == {"error": "Timed out while downloading logs", "code": ErrorCode.HTTP_ERROR}
        assert created and not os.path.exists(created[0]), "a timed-out download must leave no temp directory"

    async def test_the_temp_file_and_its_directory_are_removed_on_failure(
        self, owned_registry, monkeypatch, owned_api_client
    ):
        """A failed download leaves neither a partial CSV nor an empty directory."""
        created: list[str] = []
        real_mkdtemp = __import__("tempfile").mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tempfile, "mkdtemp", watch_mkdtemp)

        class Boom:
            def stream(self, method, url, **kwargs):
                raise RuntimeError("upstream is down")

        with owned_api_client(Boom()):
            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.INTERNAL_ERROR
        assert created and not os.path.exists(created[0])

    def test_the_default_size_cap_is_the_configured_one(self, monkeypatch):
        monkeypatch.delenv("NEXTDNS_DOWNLOAD_MAX_BYTES", raising=False)
        assert config.get_download_max_bytes() == config.DEFAULT_DOWNLOAD_MAX_BYTES


class TestStreamedFailureIsTyped:
    """A mid-download upstream failure answers as the typed payload, not a crash.

    A streaming response raises ``httpx.ResponseNotRead`` from ``.json()`` and
    ``.text`` until its body has been read, and ``http_error_payload`` reads
    both - so a streaming 503 used to escape as ``ResponseNotRead`` instead of
    describing the failure. The error document is now read bounded and
    re-raised around a buffered copy of the response, so the payload carries
    what upstream said without buffering an unbounded failure page.
    """

    async def test_a_streaming_503_reports_the_typed_error_with_its_body(
        self, monkeypatch, unauthenticated, owned_api_client, owned_registry
    ):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated(
                [
                    _FakeResponse(
                        signed,
                        status_code=503,
                        chunks=['{"errors":[{"code":"serverError","detail":"upstream down"}]}'],
                    )
                ]
            )

            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 503
        assert "upstream down" in payload.get("response_body", ""), "the error document must ride along"

    async def test_a_consumed_error_response_reraises_without_another_body_read(self, monkeypatch):
        """A failure whose body is already read goes straight back out.

        ``is_stream_consumed`` is False on a live stream - the shape that
        needs the bounded read - and True once the body has been read. Reading
        a consumed body again raises inside the error handler, so the consumed
        case must re-raise untouched, carrying the body it already holds.
        """
        reads: list = []

        async def watch_body(response, max_bytes):
            reads.append(response)
            return b""

        monkeypatch.setattr(stream, "read_body_capped", watch_body)
        response = _FakeResponse("https://x/f.csv", status_code=502, chunks=["bad gateway"])
        async for _ in response.aiter_bytes():
            pass

        with pytest.raises(httpx.HTTPStatusError):
            await logs_module._raise_for_streamed_status(response)
        assert reads == [], "a consumed body must not be re-read"

    async def test_the_error_body_read_is_bounded(self, owned_registry, monkeypatch, unauthenticated, owned_api_client):
        """A hostile multi-megabyte failure page is read only up to the cap."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            huge = ["<html>" + ("x" * 5000), "x" * 5000 + "</html>"]
            unauthenticated([_FakeResponse(signed, status_code=503, chunks=huge)])

            payload = await logs_module._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload.get("response_body_truncated") is True
        assert len(payload.get("response_body", "")) <= logs_module.BODY_SLICE_BYTES + len(" [truncated]")


class TestByteAccountingAndPartialCodepoints:
    """The file gets the raw bytes; text accounting never rewrites what is stored.

    The size cap and the disk write use the raw chunk (no re-encode round
    trip), and the text for row/preview tallying comes from an incremental
    decoder, so a codepoint split across chunk boundaries still decodes -
    as a whole codepoint when the stream supplies the rest, as the decoder's
    replacement when it does not. What is on disk is byte-identical either way.
    """

    async def test_a_split_codepoint_decodes_across_chunks(self, tmp_path):
        pieces = ["名前,値\n".encode(), b"ok", "é行".encode()]
        tail = "é行".encode()
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[pieces[0], pieces[1], tail[:1], tail[1:]]), str(tmp_path / "d.csv")
        )
        assert Path(payload["file_path"]).read_bytes() == pieces[0] + pieces[1] + tail
        assert "é行" in payload["preview"]["text"]

    async def test_a_truncated_codepoint_is_replaced_not_a_crash(self, tmp_path):
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[b"row\n", b"\xc3"]),
            str(tmp_path / "d.csv"),
        )
        assert Path(payload["file_path"]).read_bytes() == b"row\n\xc3"
        assert payload["preview"]["text"].startswith("row")

    async def test_the_cap_measures_raw_bytes_not_reencoded_text(self, tmp_path, monkeypatch):
        """The limit applies to the bytes read, so accounting cannot drift from the file."""
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "6")
        with pytest.raises(logs_module.DownloadTooLargeError):
            await logs_module._write_stream_to_tempfile(
                _FakeResponse("https://x/f.csv", chunks=["一二三".encode()]),
                str(tmp_path / "d.csv"),
            )


class TestDiallingTheVettedAddress:
    """The vetted IP is the dialled IP: the rebinding window is closed, not accepted.

    A ``Location`` that vets public on the first lookup must not be fetched
    after a second lookup flips the name to loopback (classic rebinding): the
    per-connection backend refuses the flipped answer before dialing. The URL,
    and therefore TLS SNI, certificate verification and the Host header, stay
    hostname-based.
    """

    async def test_a_name_that_flips_to_private_is_refused_before_dialing(self, monkeypatch):
        dialed: list[tuple[str, int]] = []

        class _RecordingBackend(guard._PinnedNetworkBackend):
            async def _dial_vetted(self, infos, port, timeout, local_address, socket_options):
                dialed.append((infos[0][4][0], port))
                return object()

        answers = iter([PUBLIC_IP, "127.0.0.1"])

        def flip(host: str, port: Any, **kwargs: Any) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers), port))]

        monkeypatch.setattr(socket, "getaddrinfo", flip)
        backend = _RecordingBackend()
        await backend.connect_tcp("storage.example", 443)
        with pytest.raises(logs_module.DownloadRedirectRefusedError):
            await backend.connect_tcp("storage.example", 443)
        assert dialed == [(PUBLIC_IP, 443)]

    async def test_a_real_httpx_connection_dials_the_vetted_address(self, monkeypatch):
        """The backend owns the dial: a real TCP connection through a real httpx client.

        A real TCP server stands in for the storage host: the URL names a
        public hostname, the resolver is stubbed to answer with the listener's
        loopback address for this test only, and the request must actually
        arrive at that address with the Host header still the hostname.
        """
        hits: list[tuple[bytes, bytes]] = []
        body = b"host,reason\na.example,blocked\n"

        async def _serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            request_line = await reader.readline()
            headers = b""
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b""):
                    break
                headers += line
            hits.append((request_line, headers))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/csv\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(_serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def fake_resolve(host: str, port_arg: int | None = None) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port_arg))]

        monkeypatch.setattr(guard, "_resolve_public_addresses", fake_resolve)
        transport = guard._PinnedTransport()
        try:
            async with httpx.AsyncClient(transport=transport, timeout=10.0) as client:
                response = await client.get(f"http://pin.example:{port}/file.csv")
            assert response.status_code == 200
            assert response.content == body
        finally:
            await transport.aclose()
            server.close()
            await server.wait_closed()
        assert len(hits) == 1, "exactly one real connection arrived"
        request_line, headers = hits[0]
        assert request_line.startswith(b"GET /file.csv ")
        assert f"host: pin.example:{port}".encode() in headers.lower(), (
            "the dialled IP is the vetted one; the Host stays the hostname"
        )

    async def test_a_download_never_patches_the_process_resolver(self, tmp_path, unauthenticated, monkeypatch):
        original = socket.getaddrinfo
        signed = "https://storage.example/f.csv"
        unauthenticated([_FakeResponse(signed, chunks=["a,ok\n"])])
        await logs_module._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "a.csv"))
        assert socket.getaddrinfo is original


class TestPreviewRespectsRecordBoundaries:
    """Chunk boundaries are not CSV record boundaries: a split line is previewed whole."""

    def test_append_preview_short_circuits_once_the_window_is_full(self, monkeypatch):
        """No later text is split or appended once either preview cap is reached."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_LINES", 1)
        lines = ["first\n"]
        assert preview._append_preview(lines, 6, "second\nthird\n") == 6
        assert lines == ["first\n"]

    async def test_a_record_split_across_chunks_is_previewed_whole(self, tmp_path, unauthenticated, monkeypatch):
        signed = "https://storage.example/file.csv"
        unauthenticated([_FakeResponse(signed, chunks=["host,rea", "son\na.co", "m,blocked\n"])])
        payload = await logs_module._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "d.csv"))
        assert payload["preview"]["text"] == "host,reason\na.com,blocked\n"
        assert payload["preview"]["line_count"] == 2

    async def test_the_final_unterminated_record_is_previewed(self, tmp_path, unauthenticated, monkeypatch):
        signed = "https://storage.example/file.csv"
        unauthenticated([_FakeResponse(signed, chunks=["a\nb,c"])])
        payload = await logs_module._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "d.csv"))
        assert payload["preview"]["text"] == "a\nb,c"

    async def test_a_record_larger_than_the_preview_does_not_grow_the_carry(
        self, tmp_path, unauthenticated, monkeypatch
    ):
        """One oversized record: the carry is dropped, not accumulated forever."""
        signed = "https://storage.example/file.csv"
        giant = "x" * (logs_module.DOWNLOAD_PREVIEW_MAX_BYTES * 2 + 1024)
        unauthenticated([_FakeResponse(signed, chunks=[giant[: len(giant) // 2], giant[len(giant) // 2 :] + "\n"])])
        payload = await logs_module._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "d.csv"))
        assert payload["row_count"] == 1
        assert payload["preview"]["line_count"] <= 1


class TestConcurrentDownloadsDoNotSerialize:
    """No process-global lock or resolver pin is held across a CSV body stream (issue #963)."""

    async def test_a_held_stream_does_not_block_another_download_or_a_sibling_close(self, tmp_path, unauthenticated):
        """While download A's body is held open, download B completes on the same
        owner and a sibling owner's close finishes immediately."""
        a_url = "https://a.example/f.csv"
        b_url = "https://b.example/f.csv"
        a_started = asyncio.Event()
        release_a = asyncio.Event()

        class _HeldResponse(_FakeResponse):
            async def aiter_bytes(self) -> AsyncIterator[bytes]:
                a_started.set()
                await release_a.wait()
                yield b"a,ok\n"
                self._consumed = True

        unauthenticated([_HeldResponse(a_url), _FakeResponse(b_url, chunks=["b,ok\n"])])
        sibling = logs_module.RedirectClientOwner()
        owner = logs_module.RedirectClientOwner()
        try:
            with logs_module.redirect_client_owned(owner):
                task_a = asyncio.create_task(
                    logs_module._follow_redirects_to_tempfile(httpx.URL(a_url), str(tmp_path / "a.csv"))
                )
                await asyncio.wait_for(a_started.wait(), timeout=5)
                async with asyncio.timeout(2):
                    result_b = await logs_module._follow_redirects_to_tempfile(
                        httpx.URL(b_url), str(tmp_path / "b.csv")
                    )
                    await sibling.aclose()
                assert owner._generation is not None and owner._generation.in_flight == 1, (
                    "A's stream is still open behind the held body"
                )
                release_a.set()
                result_a = await asyncio.wait_for(task_a, timeout=5)
        finally:
            release_a.set()
            await owner.aclose()
            await sibling.aclose()
        assert result_a["row_count"] == result_b["row_count"] == 1

    async def test_default_executor_saturation_does_not_deadlock_queued_downloads(self, tmp_path, unauthenticated):
        """More concurrent downloads than default-executor workers complete cleanly.

        Pre-fix, queued downloads each parked a default-executor thread inside
        ``_CrossLoopLock.__aenter__`` for the active download's entire body
        stream, starving that download's own offloaded DNS and file writes.
        """
        loop = asyncio.get_running_loop()
        executor = ThreadPoolExecutor(max_workers=2)
        loop.set_default_executor(executor)
        urls = [f"https://storage.example/{index}.csv" for index in range(6)]
        unauthenticated([_FakeResponse(url, chunks=[f"row{index},ok\n"]) for index, url in enumerate(urls)])
        try:
            async with asyncio.timeout(5):
                payloads = await asyncio.gather(
                    *(
                        logs_module._follow_redirects_to_tempfile(httpx.URL(url), str(tmp_path / f"{index}.csv"))
                        for index, url in enumerate(urls)
                    )
                )
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
        assert [payload["row_count"] for payload in payloads] == [1] * len(urls)


class TestOversizedRecordsDropWhole:
    """A record longer than the whole preview cap is dropped once, not reborn."""

    async def test_a_dropped_records_tail_does_not_resurface_as_a_new_record(self, tmp_path, monkeypatch):
        """The carry is dropped when one unterminated record crosses the byte
        cap; later chunks still belong to THAT record. Appending their leading
        text to the preview would show a fragment and imply a record that
        never existed."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["A" * 30, "AAAA\nreal,row\n"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == "real,row\n"
        assert payload["row_count"] == 2
        assert payload["size"] == 44

    async def test_an_oversized_record_spanning_several_chunks_stays_dropped(self, tmp_path, monkeypatch):
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["A" * 30, "more", "tail\nx,y\n"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == "x,y\n"
        assert payload["row_count"] == 2


class TestOversizedRecordAtEof:
    """The dropped record's final tail stays dropped when the stream just ends."""

    async def test_an_unterminated_oversized_record_stays_out_of_the_preview_at_eof(self, tmp_path, monkeypatch):
        """The carry survives into EOF mid-dropped-record; _flush_tail must not
        preview it (it is the same record already excluded), while the row
        itself still counts - it exists on disk."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        payload = await logs_module._write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["A" * 30, "xyz"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == ""
        assert payload["preview"]["line_count"] == 0
        assert payload["row_count"] == 1
        assert payload["size"] == 33


def test_download_error_details_url_raises():
    from types import SimpleNamespace

    from nextdns_mcp.tools.logs import _download_error_details

    class Req:
        @property
        def url(self):
            raise RuntimeError("boom")

    e = Exception()
    e.response = SimpleNamespace(status_code=500)
    e.request = Req()
    status, scheme, host = _download_error_details(e)
    assert status == 500
    assert scheme is None
    assert host is None


class TestSuccessfulDownloadLifecycle:
    """Registration bounds disk use and never forgets a failed deletion."""

    def _register(self, tmp_path: Path, tag: str) -> str:
        path = tmp_path / tag / "download.csv"
        path.parent.mkdir(parents=True)
        path.write_text("csv")
        logs_module._note_successful_download(str(path), True)
        return str(path)

    def test_retention_is_bounded_by_evicting_the_oldest_download(self, tmp_path):
        """A long-lived server must not keep every CSV it ever handed out."""
        with logs_module.downloads_owned() as registry:
            cap = logs_module.MAX_RETAINED_DOWNLOADS
            paths = [self._register(tmp_path, f"dl{i}") for i in range(cap + 2)]
            assert not (tmp_path / "dl0" / "download.csv").exists()
            assert not (tmp_path / "dl1" / "download.csv").exists()
            for tag in range(2, cap + 2):
                assert (tmp_path / f"dl{tag}" / "download.csv").exists()
            assert len(registry) == cap
            assert all(path in registry for path in paths[2:])
            logs_module.cleanup_successful_downloads()
            assert len(registry) == 0

    async def test_a_cancellation_while_the_commit_is_pending_reclaims_the_csv(
        self, monkeypatch, unauthenticated, owned_api_client
    ):
        """Cancelled while the commit is still running: the abort wins, no trace stays.

        Registration has settled (the CSV is in flight), then the download is
        cancelled while ``commit`` is queued behind its worker thread. Settling
        the commit must observe the abort, so the finally cleanup reclaims the
        CSV and the registry holds nothing at all - never a retained entry
        pointing at a file the reclaim is about to delete.
        """
        entered = threading.Event()
        release = threading.Event()

        real_commit = retention._commit_download

        def gated_commit(path: str, abort: Any = None) -> bool:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            # The real commit, so the registry's own state is what the asserts
            # read: it sees the abort the cancellation set and refuses the path.
            return real_commit(path, abort)

        monkeypatch.setattr(retention, "_commit_download", gated_commit)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned() as registry,
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
            assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS), "the commit never started"
            assert created, "the streamed download created no temp directory"
            assert os.path.exists(os.path.join(created[0], "download.csv")), "the finished CSV is missing"
            download.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(download, _WRITE_START_SECONDS)

            download_csv = os.path.join(created[0], "download.csv")
            assert download_csv not in registry._paths, "an aborted commit left a retained entry"
            assert not os.path.exists(created[0]), "the aborted commit must still reclaim CSV and directory"
            assert len(registry) == 0, "nothing may stay registered for shutdown reclaim"

    async def test_a_cancellation_after_the_commit_landed_keeps_the_csv_and_owner(
        self, monkeypatch, unauthenticated, owned_api_client
    ):
        """Cancelled while the commit is still running, but the worker already landed it.

        The commit settled before the abort was observed, so the path is a
        retained download the registry owns. The caller sees its cancellation;
        the CSV stays for the owner to reclaim at shutdown instead of being
        deleted out from under the registry that now owns it.
        """
        entered = threading.Event()
        release = threading.Event()

        real_commit = retention._commit_download

        def gated_commit(path: str, abort: Any = None) -> bool:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            # The worker reached the real commit before the cancellation could
            # abort it: the path moves into the retained set for real.
            return real_commit(path, None)

        monkeypatch.setattr(retention, "_commit_download", gated_commit)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned() as registry,
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
            assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS), "the commit never started"
            assert created, "the streamed download created no temp directory"
            download_csv = os.path.join(created[0], "download.csv")
            assert os.path.exists(download_csv), "the finished CSV is missing"
            download.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(download, _WRITE_START_SECONDS)

            assert os.path.exists(download_csv), "a landed commit's CSV was deleted by the cancelled caller"
            assert download_csv in registry._paths, "a landed commit was never retained by the registry"

    def test_a_failed_deletion_stays_registered_for_a_later_retry(self, tmp_path, caplog):
        """The old cleanup popped each path BEFORE unlinking: one OSError and the
        CSV leaked forever with no record it had ever existed. A failed removal
        must keep the path registered so a later cleanup can retry it."""
        with logs_module.downloads_owned() as registry:
            blocker = tmp_path / "blocker"
            blocker.mkdir()
            blocked = str(blocker)
            logs_module._note_successful_download(blocked, True)
            gone = self._register(tmp_path, "gone")

            with caplog.at_level("WARNING"):
                logs_module.cleanup_successful_downloads()

            assert "Failed to remove temp log file" in caplog.text
            assert blocked in registry
            assert gone not in registry

    def test_registration_without_a_lifespan_fails_fast_and_records_nothing(self, tmp_path):
        """Outside a lifespan there is no owner that could ever reclaim the
        CSV, so registration is refused with an explicit error before the path
        is recorded - not silently kept in a process-global registry."""
        path = tmp_path / "orphan" / "download.csv"
        path.parent.mkdir(parents=True)
        path.write_text("csv")
        with pytest.raises(logs_module.MissingDownloadRegistryError):
            logs_module._note_successful_download(str(path), True)
        assert logs_module._download_registry.get() is None

    def test_a_failed_download_is_never_registered(self, tmp_path):
        """``downloaded=False`` records nothing and needs no owning lifespan."""
        path = tmp_path / "nope" / "download.csv"
        logs_module._note_successful_download(str(path), False)
        assert logs_module._download_registry.get() is None

    def test_registration_goes_to_the_owning_registry(self, tmp_path):
        """The owning registry is explicit: a standalone session owns one via downloads_owned."""
        registry = logs_module.DownloadRegistry()
        with logs_module.downloads_owned(registry):
            path = self._register(tmp_path, "owned")
            assert path in registry
            assert logs_module.current_download_registry() is registry

    def test_a_never_written_path_is_removed_without_a_trace(self, tmp_path):
        """FileNotFoundError means there is nothing to remove and nothing to report."""
        missing = str(tmp_path / "nope" / "download.csv")
        assert logs_module._remove_temp_file(missing) is True

    def test_a_shared_parent_directory_survives_removal(self, tmp_path):
        """The mkdtemp parent is removed only when empty; a parent another file
        still lives in must not be rmdir'd (or its removal failure reported)."""
        parent = tmp_path / "shared"
        parent.mkdir()
        registered = parent / "download.csv"
        registered.write_text("csv")
        (parent / "other").write_text("still here")
        assert logs_module._remove_temp_file(str(registered)) is True
        assert not registered.exists()
        assert parent.exists(), "a parent another file lives in must survive"

    def test_an_unevictable_oldest_download_stops_the_eviction_sweep(self, tmp_path):
        """When the oldest registered path cannot be unlinked, the sweep stops
        instead of spinning; the overflow stays registered for shutdown reclaim."""
        with logs_module.downloads_owned() as registry:
            blocker = tmp_path / "blocker"
            blocker.mkdir()
            logs_module._note_successful_download(str(blocker), True)
            survivors = [self._register(tmp_path, f"dl{i}") for i in range(logs_module.MAX_RETAINED_DOWNLOADS + 1)]
            assert str(blocker) in registry, "the failed eviction must stay registered"
            assert all(survivor in registry for survivor in survivors), (
                "an unevictable oldest must stop the sweep, not drop the rest"
            )


_REAL_FDOPEN = os.fdopen
_WRITE_START_SECONDS = 5.0
_RELEASE_SECONDS = 10.0


class TestFilesystemCallsLeaveTheLoop:
    """Creating, opening and reclaiming a CSV must not hold the event loop (issue #791).

    The writes were already offloaded; the surrounding lifecycle calls were not.
    Each probe records the thread that made the call: on the base behaviour the
    recorded thread is the loop's own, and every other request waits behind it.
    """

    async def test_the_temp_directory_and_csv_are_created_off_the_loop(
        self, monkeypatch, unauthenticated, owned_api_client
    ):
        loop_thread = threading.get_ident()
        calls: list[tuple[str, bool]] = []
        real_mkdtemp = tempfile.mkdtemp
        real_open = os.open

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            if kwargs.get("prefix") == "nextdns_logs_":
                calls.append(("mkdtemp", threading.get_ident() == loop_thread))
            return real_mkdtemp(*args, **kwargs)

        def watch_open(path: Any, *args: Any, **kwargs: Any) -> int:
            if str(path).endswith("download.csv"):
                calls.append(("open", threading.get_ident() == loop_thread))
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        monkeypatch.setattr(retention.os, "open", watch_open)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned(),
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            payload = await logs_module._download_logs_to_tempfile("abc123")

        assert {name for name, _ in calls} == {"mkdtemp", "open"}
        assert not any(on_loop for _, on_loop in calls), calls
        assert payload["size"] == len("host,reason\na.com,blocked\n")

    async def test_a_failed_download_is_unlinked_off_the_loop(self, owned_registry, monkeypatch, owned_api_client):
        loop_thread = threading.get_ident()
        removed: list[bool] = []
        real_unlink = os.unlink
        real_rmdir = os.rmdir

        def watch_unlink(path: Any) -> None:
            if str(path).endswith("download.csv"):
                removed.append(threading.get_ident() == loop_thread)
            return real_unlink(path)

        def watch_rmdir(path: Any) -> None:
            if "nextdns_logs_" in str(path):
                removed.append(threading.get_ident() == loop_thread)
            return real_rmdir(path)

        monkeypatch.setattr(retention.os, "unlink", watch_unlink)
        monkeypatch.setattr(retention.os, "rmdir", watch_rmdir)

        class Denied:
            def stream(self, method, url, **kwargs):
                raise AccessDeniedError(
                    "Read access denied for profile: abc123",
                    code=ErrorCode.READ_ACCESS_DENIED,
                    profile_id="abc123",
                )

        with owned_api_client(Denied()):
            payload = await logs_module._download_logs_to_tempfile("abc123")

        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert len(removed) == 2, "both the CSV and its parent must be reclaimed"
        assert not any(removed), removed

    async def test_registration_including_eviction_runs_off_the_loop(
        self, monkeypatch, unauthenticated, owned_api_client
    ):
        loop_thread = threading.get_ident()
        notes: list[bool] = []

        class RecordingRegistry(logs_module.DownloadRegistry):
            def note(self, path: str, downloaded: bool, *, evict: bool = True) -> None:
                notes.append(threading.get_ident() == loop_thread)
                super().note(path, downloaded, evict=evict)

            def commit(self, path: str, abort: threading.Event | None = None) -> bool:
                notes.append(threading.get_ident() == loop_thread)
                return super().commit(path, abort)

        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned(RecordingRegistry()),
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            payload = await logs_module._download_logs_to_tempfile("abc123")

        assert notes == [False, False], "registration and its committed eviction must both run on a worker"
        assert payload["row_count"] == 2

    async def test_shutdown_reclaim_runs_off_the_loop(self, monkeypatch):
        from nextdns_mcp import lifespan as lifespan_module

        loop_thread = threading.get_ident()
        threads: list[bool] = []

        class RecordingRegistry(logs_module.DownloadRegistry):
            def cleanup(self) -> None:
                threads.append(threading.get_ident() == loop_thread)
                super().cleanup()

        class _Server:
            pass

        server = _Server()
        resources = lifespan_module.ServerResources()
        resources.downloads = RecordingRegistry()
        lifespan_module.register_server_resources(server, resources)
        async with lifespan_module.server_lifespan(server):
            pass
        assert threads == [False], "shutdown reclaim must run on a worker"
        await resources.aclose()
        assert threads == [False, False], "the resources-close path must offload too"

    async def test_the_reported_size_never_stats_the_file(self, tmp_path, monkeypatch):
        def refuse_stat(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("payload size must come from the bytes written, not a second fs call")

        monkeypatch.setattr(os.path, "getsize", refuse_stat)
        chunks = ["a.com,blocked\n", "bb.com,blocked\n"]
        path = str(tmp_path / "download.csv")
        payload = await logs_module._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
        assert payload["size"] == sum(len(chunk) for chunk in chunks)
        assert payload["size"] == os.stat(path).st_size


class TestOffloadedCallsSurviveCancellation:
    """An offloaded filesystem call whose await is cancelled must still be undone.

    A worker thread cannot be cancelled, so the syscall lands after the caller
    is already unwinding. Each probe parks the worker, cancels the awaiting
    task, and checks what the abandoned result became: a directory nobody
    reclaims, an open handle left to the collector, or a registry mutated from
    two threads at once.
    """

    async def test_a_cancelled_temp_directory_creation_is_reclaimed(self, owned_registry, monkeypatch):
        """The directory mkdtemp created after the cancel has no owner yet, so the creating call reclaims it."""
        created: list[str] = []
        entered = threading.Event()
        release = threading.Event()
        real_mkdtemp = tempfile.mkdtemp

        def slow_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            entered.set()
            release.wait(_RELEASE_SECONDS)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", slow_mkdtemp)
        download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS), (
            "the download never reached the temp-directory call"
        )
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download

        assert created, "no temp directory was created, so the reclaim claim is unproven"
        assert not os.path.exists(created[0]), f"the cancelled download left {created[0]} behind"

    async def test_an_abandoned_creation_that_never_landed_reclaims_nothing(self):
        """A creation cancelled before it ran made no directory: there is nothing to hand back."""
        never: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        never.cancel()
        await tool._reclaim_abandoned_temp_dir(never)

    async def test_an_abandoned_creation_that_landed_is_handed_back(self, tmp_path):
        """The creation task holds the only reference to the directory, so waiting for it makes the reclaim exact."""
        made = tmp_path / "nextdns_logs_abandoned"
        made.mkdir()
        done: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        done.set_result(str(made))
        await tool._reclaim_abandoned_temp_dir(done)
        assert not made.exists()

    async def test_a_cancelled_file_open_closes_the_handle(self, tmp_path, monkeypatch):
        """A handle the caller never bound is a handle no exit path can close; the opening call closes it."""
        path = str(tmp_path / "download.csv")
        entered = threading.Event()
        release = threading.Event()
        closed: list[bool] = []

        class _ParkingOpen:
            """Stands in for ``os.fdopen`` and parks inside the opening worker thread."""

            def __init__(self) -> None:
                self._file: Any = None

            def __call__(self, fd: int, *args: Any, **kwargs: Any) -> Self:
                self._file = _REAL_FDOPEN(fd, *args, **kwargs)
                entered.set()
                release.wait(_RELEASE_SECONDS)
                return self

            def write(self, raw: bytes) -> int:
                return self._file.write(raw)

            def close(self) -> None:
                closed.append(True)
                self._file.close()

        sink = _ParkingOpen()
        monkeypatch.setattr(retention.os, "fdopen", sink)
        download = asyncio.create_task(
            stream._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=["a.com,blocked\n"]), path)
        )
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS), "the download never reached the open"
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download

        assert closed, "the abandoned handle was left to the garbage collector instead of being closed"

    async def test_an_abandoned_open_that_never_landed_closes_nothing(self):
        never: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        never.cancel()
        await stream._close_abandoned_handle(never)

    def test_registration_and_eviction_hold_the_registry_lock(self, tmp_path, monkeypatch):
        """Every registry mutation, including the eviction unlink, happens inside one lock."""
        monkeypatch.setattr(retention, "MAX_RETAINED_DOWNLOADS", 1)
        with logs_module.downloads_owned() as registry:
            observed: list[bool] = []
            real_remove = retention._remove_temp_file

            def watch(path: str) -> bool:
                observed.append(registry._lock.locked())
                return real_remove(path)

            monkeypatch.setattr(retention, "_remove_temp_file", watch)
            for index in range(logs_module.MAX_RETAINED_DOWNLOADS + 1):
                csv = tmp_path / f"dl{index}.csv"
                csv.write_text("csv")
                logs_module._note_successful_download(str(csv), True)
            registry.cleanup()

        assert observed, "no eviction or reclaim ran, so the locking claim is unproven"
        assert all(observed), "a registry mutation happened outside the lock"

    def test_a_concurrent_registration_waits_for_the_eviction_sweep(self, tmp_path, monkeypatch):
        """The register-then-evict step is one step: a second note cannot mutate the dict mid-sweep.

        The probe calls ``note`` from another thread while the eviction unlink
        is running. Held under the lock, that call waits and lands; unlocked, it
        mutates ``_paths`` inside the sweep's own iteration, which is the
        ``RuntimeError: dictionary changed size during iteration`` that escapes
        a download which had already finished writing.
        """
        monkeypatch.setattr(retention, "MAX_RETAINED_DOWNLOADS", 1)
        second = tmp_path / "second.csv"
        probed: set[int] = set()
        waited: list[bool] = []
        finished: list[bool] = []
        others: list[threading.Thread] = []

        def _register_second() -> None:
            registry.note(str(second), True)
            finished.append(True)

        def probing_remove(path: str) -> bool:
            if probed:
                return True
            probed.add(1)
            other = threading.Thread(target=_register_second, name="second-note")
            other.start()
            other.join(0.3)
            waited.append(other.is_alive())
            others.append(other)
            return True

        monkeypatch.setattr(retention, "_remove_temp_file", probing_remove)
        with logs_module.downloads_owned() as registry:
            first = tmp_path / "first.csv"
            logs_module._note_successful_download(str(first), True)
            logs_module._note_successful_download(str(tmp_path / "evicted.csv"), True)

        for other in others:
            other.join(_RELEASE_SECONDS)
        assert waited == [True], "a second registration mutated the registry while the sweep was iterating it"
        assert finished == [True], "the waiting registration never landed"
        assert str(second) in registry

    async def test_a_registration_failure_reclaims_the_written_csv(
        self, monkeypatch, unauthenticated, owned_api_client
    ):
        """A registry that did not take the path must not leave the CSV unregistered and unreclaimable."""

        def refuse_note(path: str, downloaded: bool) -> None:
            raise RuntimeError("dictionary changed size during iteration")

        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(retention, "_note_successful_download", refuse_note)
        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned(),
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            payload = await logs_module._download_logs_to_tempfile("abc123")

        assert payload["code"] == ErrorCode.INTERNAL_ERROR
        assert "could not be handed out" in payload["error"]
        assert created and not os.path.exists(created[0]), (
            "a rejected download must not leave an unregistered CSV behind"
        )


class TestCancelledRegistrationKeepsOwnership:
    """The download owns a finished CSV until it is handed back, cancellation included."""

    async def test_a_cancellation_while_registration_is_pending_reclaims_everything(
        self, monkeypatch, unauthenticated, owned_api_client
    ):
        """A cancel before the registry call runs must leave no CSV, no directory and no registry entry.

        Registration is a separate task from the download. Cancelling the
        download while that task is still pending must not strand the file in
        the gap between ``downloaded = True`` and the caller receiving the
        payload: the cleanup settles the registration, undoes it, and then
        removes what the download made.
        """
        original = tool._register_successful_download
        started = asyncio.Event()
        gate: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()

        async def gated_register(path: str, downloaded: bool) -> dict[str, Any] | None:
            started.set()
            await gate
            return await original(path, downloaded)

        monkeypatch.setattr(tool, "_register_successful_download", gated_register)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned() as registry,
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
            await asyncio.wait_for(started.wait(), _WRITE_START_SECONDS)
            assert created and os.path.exists(os.path.join(created[0], "download.csv")), (
                "the download finished writing before registration was cancelled"
            )
            download.cancel()
            gate.set_result(None)
            with pytest.raises(asyncio.CancelledError):
                await download

            assert created and not os.path.exists(created[0]), "the cancelled download left its CSV behind"
            assert len(registry) == 0, "a deleted CSV stayed registered for shutdown reclaim"

    async def test_a_second_cancellation_during_reclaim_still_leaves_nothing(self, owned_registry, monkeypatch):
        """A second cancel during the directory reclaim cannot strand an abandoned temp directory."""
        created: list[str] = []
        entered_mkdtemp = threading.Event()
        release_mkdtemp = threading.Event()
        entered_removal = threading.Event()
        release_removal = threading.Event()
        real_mkdtemp = tempfile.mkdtemp
        real_removal = retention._remove_temp_file

        def slow_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            entered_mkdtemp.set()
            release_mkdtemp.wait(_RELEASE_SECONDS)
            return made

        def slow_removal(path: str) -> None:
            entered_removal.set()
            release_removal.wait(_RELEASE_SECONDS)
            real_removal(path)

        monkeypatch.setattr(tool.tempfile, "mkdtemp", slow_mkdtemp)
        monkeypatch.setattr(retention, "_remove_temp_file", slow_removal)
        download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
        assert await asyncio.to_thread(entered_mkdtemp.wait, _WRITE_START_SECONDS)
        download.cancel()
        release_mkdtemp.set()
        assert await asyncio.to_thread(entered_removal.wait, _WRITE_START_SECONDS)
        download.cancel()
        release_removal.set()
        with pytest.raises(asyncio.CancelledError):
            await download

        assert created and not os.path.exists(created[0]), "the second cancellation stranded the temp directory"


class TestSettlingThroughCancellation:
    """Review findings: cleanup finishes before a cancellation is propagated."""

    async def test_shutdown_reclaim_survives_a_cancellation(self, tmp_path, monkeypatch):
        from nextdns_mcp import lifespan as lifespan_module

        registry = logs_module.DownloadRegistry()
        csv = tmp_path / "download.csv"
        csv.write_text("a.com,blocked\n")
        registry.note(str(csv), True)
        entered = threading.Event()
        release = threading.Event()
        real_cleanup = registry.cleanup

        def slow_cleanup() -> None:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            real_cleanup()

        monkeypatch.setattr(registry, "cleanup", slow_cleanup)
        absorbed: list[bool] = []
        closing = asyncio.create_task(lifespan_module._cleanup_downloads(registry, absorbed))
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        await closing
        assert absorbed == [True], "the shutdown cancellation was not reported to the stack owner"
        assert not csv.exists(), "a cancelled shutdown abandoned the CSV reclaim worker"
        assert len(registry) == 0

    async def test_a_second_cancellation_still_closes_an_abandoned_handle(self, tmp_path, monkeypatch):
        path = str(tmp_path / "download.csv")
        entered = threading.Event()
        release = threading.Event()
        closed: list[bool] = []

        class _ParkingOpen:
            def __init__(self) -> None:
                self._file: Any = None

            def __call__(self, fd: int, *args: Any, **kwargs: Any) -> Self:
                self._file = _REAL_FDOPEN(fd, *args, **kwargs)
                entered.set()
                release.wait(_RELEASE_SECONDS)
                return self

            def write(self, raw: bytes) -> int:
                return self._file.write(raw)

            def close(self) -> None:
                closed.append(True)
                self._file.close()

        sink = _ParkingOpen()
        monkeypatch.setattr(retention.os, "fdopen", sink)
        download = asyncio.create_task(
            stream._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=["a.com,blocked\n"]), path)
        )
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        download.cancel()
        loop = asyncio.get_running_loop()
        for _ in range(3):  # level-based cancellation re-raises at every await
            loop.call_soon(download.cancel)
        loop.call_soon(release.set)
        with pytest.raises(asyncio.CancelledError):
            await download
        assert closed, "a second cancellation skipped the abandoned handle's close"

    async def test_close_offloaded_awaits_close_before_reraising_cancellation(self):
        from nextdns_mcp.tools.logs import stream

        release = threading.Event()
        closed: list[bool] = []

        def parked_close() -> None:
            release.wait(_RELEASE_SECONDS)
            closed.append(True)

        closing_task = asyncio.create_task(stream._close_offloaded(parked_close))
        await asyncio.sleep(0.01)
        closing_task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing_task
        assert closed, "a cancellation skipped the abandoned handle's close"

    async def test_close_offloaded_survives_a_level_triggered_cancellation(self):
        from nextdns_mcp.tools.logs import stream

        closing = threading.Event()
        release = threading.Event()
        closed: list[bool] = []

        def parked_close() -> None:
            closing.set()
            release.wait(_RELEASE_SECONDS)
            closed.append(True)

        closing_task = asyncio.create_task(stream._close_offloaded(parked_close))
        assert await asyncio.to_thread(closing.wait, _WRITE_START_SECONDS)
        closing_task.cancel()
        await asyncio.sleep(0.01)
        loop = asyncio.get_running_loop()
        for _ in range(3):  # a level-based source fires again at every await
            loop.call_soon(closing_task.cancel)
        await asyncio.sleep(0.05)
        assert not closing_task.done(), "the caller returned before the offloaded close finished"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing_task
        assert closed, "a repeated cancellation skipped the offloaded close"

    async def test_a_failing_offloaded_close_does_not_mask_the_cancellation(self):
        from nextdns_mcp.tools.logs import stream

        closing = threading.Event()
        release = threading.Event()

        def failing_close() -> None:
            closing.set()
            release.wait(_RELEASE_SECONDS)
            raise OSError("close failed")

        closing_task = asyncio.create_task(stream._close_offloaded(failing_close))
        assert await asyncio.to_thread(closing.wait, _WRITE_START_SECONDS)
        closing_task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing_task

    async def test_a_failing_offloaded_close_without_cancellation_raises(self):
        from nextdns_mcp.tools.logs import stream

        def failing_close() -> None:
            raise OSError("close failed")

        with pytest.raises(OSError, match="close failed"):
            await stream._close_offloaded(failing_close)

    async def test_a_failing_close_does_not_mask_the_cancellation(self, tmp_path, monkeypatch):
        path = str(tmp_path / "download.csv")
        entered = threading.Event()
        release = threading.Event()

        class _ParkingOpen:
            def __init__(self) -> None:
                self._file: Any = None

            def __call__(self, fd: int, *args: Any, **kwargs: Any) -> Self:
                self._file = _REAL_FDOPEN(fd, *args, **kwargs)
                entered.set()
                release.wait(_RELEASE_SECONDS)
                return self

            def write(self, raw: bytes) -> int:
                return self._file.write(raw)

            def close(self) -> None:
                raise OSError("close failed")

        monkeypatch.setattr(retention.os, "fdopen", _ParkingOpen())
        download = asyncio.create_task(
            stream._write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=["a.com,blocked\n"]), path)
        )
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download

    async def test_a_cancellation_inside_cleanup_is_re_raised(self, tmp_path, monkeypatch):
        csv = tmp_path / "download.csv"
        csv.write_text("partial")
        path = str(csv)
        entered = threading.Event()
        release = threading.Event()
        real_removal = retention._remove_temp_file

        def slow_removal(target: str) -> bool:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            return real_removal(target)

        monkeypatch.setattr(retention, "_remove_temp_file", slow_removal)
        cleaning = asyncio.create_task(tool._finish_abandoned_download(str(path), None))
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        cleaning.cancel()
        release.set()
        unlinked, cancelled_absorbed = await cleaning
        assert cancelled_absorbed, "the absorbed cancellation was not reported"
        assert unlinked, "the file was not removed"
        assert not csv.exists(), "the absorbed cancellation prevented the file removal"

    async def test_a_cancellation_during_release_releases_no_bytes_until_reclaim_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The slot's bytes free only once the cancelled reclaim actually left disk.

        ``_release_after_cleanup`` sits between the reclaim and the byte ledger:
        a cancellation absorbed mid-removal must not release the reservation
        while the partial CSV is still there, and must still surface as
        ``CancelledError`` so the awaiting task sees its own cancellation.
        """
        parent = tmp_path / "logs"
        parent.mkdir()
        csv = parent / "download.csv"
        csv.write_text("partial")
        path = str(csv)
        entered = threading.Event()
        release = threading.Event()
        real_removal = retention._remove_temp_file

        def slow_removal(target: str) -> bool:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            return real_removal(target)

        released: list[str] = []
        gone_at_release: list[bool] = []

        class _Ledger(retention.DownloadRegistry):
            """A real registry that records what the cleanup did to the ledger.

            ``_release_after_cleanup`` is typed against ``DownloadRegistry``, so
            the double is one: the recording overrides stand in for the two
            ledger methods the helper may call, and the inherited state lets the
            asserts read the reservation itself rather than a parallel list.
            """

            def release_bytes(self, target: str) -> None:
                released.append(target)
                gone_at_release.append(not os.path.exists(target))

            def note_failed_reclaim(self, target: str) -> None:
                raise AssertionError(f"a completed reclaim parked its bytes: {target}")

        monkeypatch.setattr(retention, "_remove_temp_file", slow_removal)
        settling = asyncio.create_task(tool._release_after_cleanup(path, [], [], _Ledger()))
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        settling.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await settling
        assert not csv.exists(), "the cancelled reclaim left the partial CSV behind"
        assert released == [path], "the reservation was never released after a successful reclaim"
        assert gone_at_release == [True], "bytes were released while the partial CSV was still on disk"

    async def test_a_failing_registry_undo_still_reclaims_the_csv(self, tmp_path, monkeypatch):
        csv = tmp_path / "download.csv"
        csv.write_text("partial")
        path = str(csv)

        def refuse_forget(target: str) -> None:
            raise RuntimeError("registry unavailable")

        monkeypatch.setattr(retention, "_forget_download", refuse_forget)
        registration: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()
        registration.set_result(None)
        with pytest.raises(RuntimeError, match="registry unavailable"):
            await tool._finish_abandoned_download(path, registration)
        assert not csv.exists(), "a failing unregister skipped the CSV reclaim"
        assert not tmp_path.exists(), "a failing unregister skipped the temp directory reclaim"


class TestCleanupNeverMasksCancellation:
    """Follow-up review: a failing worker or later close must not hide cancellation."""

    async def test_shutdown_cancellation_survives_a_later_close_failure(self, tmp_path, monkeypatch, caplog):
        from nextdns_mcp import lifespan as lifespan_module

        resources = lifespan_module.ServerResources()
        csv = tmp_path / "download.csv"
        csv.write_text("a.com,blocked\n")
        resources.downloads.note(str(csv), True)
        entered = threading.Event()
        release = threading.Event()
        real_cleanup = resources.downloads.cleanup
        closed: list[str] = []

        def slow_cleanup() -> None:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            real_cleanup()

        async def good_close() -> None:
            closed.append("ok")

        async def bad_close() -> None:
            closed.append("bad")
            raise RuntimeError("close failed")

        monkeypatch.setattr(resources.downloads, "cleanup", slow_cleanup)
        monkeypatch.setattr(resources.api_client, "aclose", good_close)
        monkeypatch.setattr(resources.probe_client, "aclose", good_close)
        monkeypatch.setattr(resources.doh_client, "aclose", good_close)
        monkeypatch.setattr(resources.redirect_client, "aclose", bad_close)
        closing = asyncio.create_task(resources.aclose())
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert not csv.exists(), "the cancelled shutdown left the CSV behind"
        assert len(closed) == 4, "a later close failure skipped the remaining closes"
        assert "Releasing server resources failed during shutdown" in caplog.text, (
            "the close failure masked by the cancellation was never logged"
        )

    async def test_a_failing_cleanup_worker_still_surfaces_the_cancellation(self, monkeypatch, caplog):
        from nextdns_mcp import lifespan as lifespan_module

        resources = lifespan_module.ServerResources()
        entered = threading.Event()
        release = threading.Event()

        def broken_cleanup() -> None:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            raise RuntimeError("cleanup failed")

        monkeypatch.setattr(resources.downloads, "cleanup", broken_cleanup)
        closing = asyncio.create_task(resources.aclose())
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert "Releasing server resources failed during shutdown" in caplog.text, (
            "the worker failure masked by the cancellation was never logged"
        )

    async def test_a_failed_open_does_not_mask_the_cancellation(self, tmp_path, monkeypatch):
        entered = threading.Event()
        release = threading.Event()

        class _FailingOpen:
            def __call__(self, fd: int, *args: Any, **kwargs: Any) -> Any:
                _REAL_FDOPEN(fd, *args, **kwargs).close()
                entered.set()
                release.wait(_RELEASE_SECONDS)
                raise OSError("open failed")

        monkeypatch.setattr(retention.os, "fdopen", _FailingOpen())
        download = asyncio.create_task(
            tool._create_download_path_and_write("https://x/file.csv", str(tmp_path / "out.csv"))
            if hasattr(tool, "_create_download_path_and_write")
            else stream._write_stream_to_tempfile(
                _FakeResponse("https://x/file.csv", chunks=[]), str(tmp_path / "out.csv")
            )
        )
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download

    async def test_a_failed_mkdtemp_does_not_mask_the_cancellation(self, monkeypatch):
        entered = threading.Event()
        release = threading.Event()

        def failing_mkdtemp(*args: Any, **kwargs: Any) -> str:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            raise OSError("mkdtemp failed")

        monkeypatch.setattr(tool.tempfile, "mkdtemp", failing_mkdtemp)
        creating = asyncio.create_task(tool._create_download_path())
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        creating.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await creating

    async def test_a_failed_download_does_not_schedule_an_unneeded_unregister(self, owned_registry, monkeypatch):
        async def too_large(profile_id: str, path: str, account_bytes: Any = None) -> None:
            raise stream.DownloadTooLargeError("too large")

        monkeypatch.setattr(tool.redirects, "_stream_download_to_path", too_large)
        calls: list[str] = []
        real_forget = retention._forget_download

        def watch_forget(path: str) -> None:
            calls.append(path)
            real_forget(path)

        monkeypatch.setattr(retention, "_forget_download", watch_forget)
        payload = await tool._download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.DOWNLOAD_TOO_LARGE
        assert not calls, f"a failed download paid for an unregister of a path it never registered: {calls}"

    def test_settle_task_is_reexported_from_the_package_surface(self):
        assert logs_module.settle_task is stream.settle_task


class TestRegistryFailureEdges:
    """The two registry error branches stay covered after failed downloads skip registration."""

    def test_forgetting_without_an_owner_is_a_no_op(self):
        retention._forget_download("/tmp/no-owner.csv")

    async def test_registering_an_unsuccessful_download_is_a_no_op(self):
        assert await tool._register_successful_download("/tmp/failed.csv", False) is None

    async def test_a_failing_registry_call_returns_a_rejection(self, monkeypatch):
        def explode(path: str, downloaded: bool) -> None:
            raise RuntimeError("registry down")

        monkeypatch.setattr(retention, "_note_successful_download", explode)
        with logs_module.downloads_owned():
            rejection = await tool._register_successful_download("/tmp/download.csv", True)
        assert rejection is not None
        assert rejection["code"] == ErrorCode.INTERNAL_ERROR


class TestCancellationAtRetentionCap:
    """A queued registration must not evict a CSV that was already handed out."""

    async def test_a_cancelled_registration_preserves_every_returned_csv(
        self, tmp_path, monkeypatch, unauthenticated, owned_api_client
    ):
        original = tool._register_successful_download
        started = asyncio.Event()
        gate: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()

        async def gated_register(path: str, downloaded: bool) -> dict[str, Any] | None:
            started.set()
            await gate
            return await original(path, downloaded)

        monkeypatch.setattr(tool, "_register_successful_download", gated_register)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned() as registry,
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            returned = []
            for index in range(retention.MAX_RETAINED_DOWNLOADS):
                csv = tmp_path / f"returned{index}.csv"
                csv.write_text("host,reason\na.com,blocked\n")
                registry.note(str(csv), True)
                returned.append(csv)
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS

            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
            await asyncio.wait_for(started.wait(), _WRITE_START_SECONDS)
            download.cancel()
            gate.set_result(None)
            with pytest.raises(asyncio.CancelledError):
                await download

            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS
            assert all(csv.exists() for csv in returned), "an abandoned registration evicted a returned CSV"
            assert created and not os.path.exists(created[0]), "the cancelled download left its own CSV behind"


class TestCancellationDuringCommit:
    """A cancellation delivered while the commit worker is parked aborts the handoff."""

    async def test_a_cancel_landing_in_eviction_keeps_the_committed_csv(
        self, tmp_path, monkeypatch, unauthenticated, owned_api_client
    ):
        entered = threading.Event()
        release = threading.Event()
        aborts: list[threading.Event] = []
        original_commit = retention._commit_download

        def parked_commit(path: str, abort: Any | None = None) -> bool:
            if abort is not None:
                aborts.append(abort)
            entered.set()
            release.wait(_RELEASE_SECONDS)
            if abort is None:
                original_commit(path)
                return True
            return original_commit(path, abort)

        monkeypatch.setattr(retention, "_commit_download", parked_commit)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned() as registry,
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            returned = []
            for index in range(retention.MAX_RETAINED_DOWNLOADS):
                csv = tmp_path / f"returned{index}.csv"
                csv.write_text("host,reason\na.com,blocked\n")
                registry.note(str(csv), True)
                returned.append(csv)

            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
            assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
            download.cancel()
            if aborts:
                assert await asyncio.to_thread(aborts[0].wait, _WRITE_START_SECONDS)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await download

            assert returned[0].exists(), "a cancelled handoff evicted an already returned CSV"
            assert created and not os.path.exists(os.path.join(created[0], "download.csv")), (
                "the cancelled download left its own CSV behind"
            )
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS


class TestFinalCleanupAwaits:
    """The last cleanup awaits must not be the ones that drop a cancellation or a handle."""

    async def test_an_interrupt_during_shutdown_is_logged_before_cancellation_wins(self, monkeypatch, caplog):
        from nextdns_mcp import lifespan as lifespan_module

        resources = lifespan_module.ServerResources()
        entered = threading.Event()
        release = threading.Event()
        real_cleanup = resources.downloads.cleanup

        def slow_cleanup() -> None:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            real_cleanup()

        async def good_close() -> None:
            return None

        async def interrupt_close() -> None:
            raise KeyboardInterrupt("user stopped shutdown")

        monkeypatch.setattr(resources.downloads, "cleanup", slow_cleanup)
        monkeypatch.setattr(resources.api_client, "aclose", good_close)
        monkeypatch.setattr(resources.probe_client, "aclose", good_close)
        monkeypatch.setattr(resources.doh_client, "aclose", good_close)
        monkeypatch.setattr(resources.redirect_client, "aclose", interrupt_close)
        closing = asyncio.create_task(resources.aclose())
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert "Releasing server resources failed during shutdown" in caplog.text, (
            "a BaseException from a close callback was neither propagated nor logged"
        )

    async def test_a_second_cancellation_during_close_still_closes_the_handle(self, tmp_path, monkeypatch):
        opened = threading.Event()
        closing = threading.Event()
        release = threading.Event()
        closed: list[bool] = []

        class _ParkingOpen:
            def __init__(self) -> None:
                self._file: Any = None

            def __call__(self, fd: int, *args: Any, **kwargs: Any) -> Self:
                self._file = _REAL_FDOPEN(fd, *args, **kwargs)
                opened.set()
                return self

            def write(self, raw: bytes) -> int:
                return self._file.write(raw)

            def close(self) -> None:
                closing.set()
                release.wait(_RELEASE_SECONDS)
                closed.append(True)
                self._file.close()

        monkeypatch.setattr(retention.os, "fdopen", _ParkingOpen())
        download = asyncio.create_task(
            stream._write_stream_to_tempfile(
                _FakeResponse("https://x/file.csv", chunks=["host,reason\na.com,blocked\n"]),
                str(tmp_path / "download.csv"),
            )
        )
        assert await asyncio.to_thread(opened.wait, _WRITE_START_SECONDS)
        download.cancel()
        assert await asyncio.to_thread(closing.wait, _WRITE_START_SECONDS)
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download
        assert closed, "a second cancellation skipped the abandoned handle's close"

    async def test_close_offloaded_awaits_close_before_reraising_cancellation(self):
        from nextdns_mcp.tools.logs import stream

        release = threading.Event()
        closed: list[bool] = []

        def parked_close() -> None:
            release.wait(_RELEASE_SECONDS)
            closed.append(True)

        closing_task = asyncio.create_task(stream._close_offloaded(parked_close))
        await asyncio.sleep(0.01)
        closing_task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing_task
        assert closed, "a cancellation skipped the abandoned handle's close"


class TestPlainShutdownCancellation:
    """A cancellation that reaches the stack directly is passed through, not logged as a failure."""

    async def test_a_cancellation_before_cleanup_is_not_treated_as_a_close_failure(self, monkeypatch, caplog):
        from nextdns_mcp import lifespan as lifespan_module

        resources = lifespan_module.ServerResources()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def parked_close() -> None:
            entered.set()
            await release.wait()

        monkeypatch.setattr(resources.api_client, "aclose", parked_close)
        closing = asyncio.create_task(resources.aclose())
        await asyncio.wait_for(entered.wait(), _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert "Releasing server resources failed during shutdown" not in caplog.text


class TestInFlightRegistrationsAreNotRetained:
    """Only committed handoffs count against the retention cap."""

    def test_an_in_flight_path_does_not_inflate_another_commits_eviction(self, tmp_path):
        with logs_module.downloads_owned() as registry:
            returned = []
            for index in range(retention.MAX_RETAINED_DOWNLOADS):
                csv = tmp_path / f"returned{index}.csv"
                csv.write_text("csv")
                registry.note(str(csv), True)
                returned.append(csv)

            in_flight = tmp_path / "in-flight.csv"
            in_flight.write_text("csv")
            registry.note(str(in_flight), True, evict=False)
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS + 1

            committed = tmp_path / "committed.csv"
            committed.write_text("csv")
            registry.note(str(committed), True, evict=False)
            retention._commit_download(str(committed))

            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS + 1
            assert not returned[0].exists(), "the committing download did not evict exactly one old CSV"
            assert all(csv.exists() for csv in returned[1:]), "an in-flight registration caused a second eviction"

            registry.forget(str(in_flight))
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS
            assert all(csv.exists() for csv in returned[1:])
            assert in_flight.exists(), "a cancelled in-flight path was evicted instead of reclaimed by its owner"


class TestRegistryEvictionEntryPoints:
    """The direct eviction entry points stay callable and idempotent."""

    def test_evicting_an_empty_registry_is_a_no_op(self):
        retention.DownloadRegistry().evict_excess()

    def test_committing_an_unknown_path_is_a_no_op(self):
        retention.DownloadRegistry().commit("/tmp/never-registered.csv")


class TestCleanupLeavesInFlightAlone:
    """Lifetime cleanup must not delete a CSV whose download still owns it."""

    def test_cleanup_only_reclaims_committed_paths(self, tmp_path):
        with logs_module.downloads_owned() as registry:
            committed = tmp_path / "committed.csv"
            committed.write_text("csv")
            registry.note(str(committed), True)

            in_flight = tmp_path / "in-flight.csv"
            in_flight.write_text("csv")
            registry.note(str(in_flight), True, evict=False)

            registry.cleanup()

            assert not committed.exists(), "cleanup skipped a committed CSV"
            assert in_flight.exists(), "cleanup deleted a CSV whose download had not handed it back"
            assert str(in_flight) in registry

            retention._commit_download(str(in_flight))
            assert in_flight.exists(), "a handoff committed after cleanup returned a deleted file"


class TestCancellationBeforeCommitStarts:
    """A cancelled handoff must not commit an eviction on its way out."""

    async def test_a_cancel_before_the_commit_worker_runs_preserves_every_returned_csv(
        self, tmp_path, monkeypatch, unauthenticated, owned_api_client
    ):
        entered = threading.Event()
        release = threading.Event()
        aborts: list[threading.Event] = []
        original_commit = retention._commit_download

        def parked_commit(path: str, abort: Any | None = None) -> bool:
            if abort is not None:
                aborts.append(abort)
            entered.set()
            release.wait(_RELEASE_SECONDS)
            if abort is None:
                original_commit(path)
                return True
            return original_commit(path, abort)

        monkeypatch.setattr(retention, "_commit_download", parked_commit)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with (
            logs_module.downloads_owned() as registry,
            owned_api_client(
                _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
            ),
        ):
            returned = []
            for index in range(retention.MAX_RETAINED_DOWNLOADS):
                csv = tmp_path / f"returned{index}.csv"
                csv.write_text("host,reason\na.com,blocked\n")
                registry.note(str(csv), True)
                returned.append(csv)

            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module._download_logs_to_tempfile("abc123"))
            assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
            download.cancel()
            if aborts:
                assert await asyncio.to_thread(aborts[0].wait, _WRITE_START_SECONDS)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await download

            assert all(csv.exists() for csv in returned), "an aborted commit evicted an already returned CSV"
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS
            assert created and not os.path.exists(created[0]), "the cancelled download left its own CSV behind"
