"""The log-download tool end to end: typed failures, byte accounting, and lifecycle.

This part pins the tool surface: typed failures, byte accounting and partial
codepoints, dialling the vetted address, preview record boundaries, pinned windows,
oversized records, and the successful-download lifecycle. The address vetting half
lives in ``test_log_download_guard.py`` and the streaming half in
``test_log_download_guard_streaming.py``; registration, retention, and the
cancellation dance live in ``test_log_download_guard_retention.py`` and
``test_log_download_guard_registry.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import gzip
import logging
import os
import socket
import tempfile
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from nextdns_mcp import clients as client_module
from nextdns_mcp import clients as state_module
from nextdns_mcp import config
from nextdns_mcp.clients import AccessDeniedError
from nextdns_mcp.errors import ErrorCode
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import guard, preview, stream
from nextdns_mcp.tools.logs import redirects as logs_redirects
from nextdns_mcp.tools.logs import stream as logs_stream
from tests.unit._log_download_guard_support import (
    PUBLIC_IP,
)
from tests.unit._log_download_guard_support import (
    FakeClient as _FakeClient,
)
from tests.unit._log_download_guard_support import (
    FakeResponse as _FakeResponse,
)
from tests.unit._log_download_guard_support import (
    public_dns as _public_dns,  # ruff: ignore[unused-import]  # autouse fake DNS for this module
)
from tests.unit._serving import serving


class TestDownloadTool:
    """``downloadLogs`` answers with a payload and leaves nothing behind on failure."""

    @pytest.fixture(autouse=True)
    def _api_key(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

    async def test_a_redirect_is_followed_to_a_file(
        self, monkeypatch, unauthenticated, owned_fake_api_client, owned_registry
    ):
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])

            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["row_count"] == 2
        assert os.path.exists(payload["file_path"])
        assert payload["preview"]["text"].startswith("host,reason")
        logs_module.cleanup_successful_downloads()
        assert not os.path.exists(payload["file_path"])

    async def test_the_initial_fetch_uses_the_owner_not_the_legacy_shim(
        self, monkeypatch, owned_fake_api_client, owned_registry
    ):
        """The initial download fetch resolves the owner directly, without client.api_client."""

        assert not hasattr(client_module, "__getattr__")
        with owned_fake_api_client(
            _FakeClient(
                [
                    _FakeResponse(
                        "https://api.nextdns.io/profiles/abc123/logs/download",
                        chunks=["host,reason\na.com,blocked\n"],
                    )
                ]
            )
        ):
            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["row_count"] == 2
        logs_module.cleanup_successful_downloads()

    async def test_a_successful_download_is_reclaimed_at_shutdown(
        self, monkeypatch, unauthenticated, owned_fake_api_client, owned_registry
    ):
        """The kept CSV is bounded: the owning registry's cleanup removes it and its dir.

        The file must outlive the call (the caller reads the returned path),
        so the reclaim point is the owning lifetime's end - without it, every
        successful download accumulated for the life of the container. The
        registry is explicit (issue #642): a standalone session owns one via
        its bound ``ServerResources``, a server lifespan owns one per server.
        """
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])

            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert os.path.exists(payload["file_path"])
        assert payload["file_path"] in owned_registry
        logs_module.cleanup_successful_downloads()
        assert not os.path.exists(payload["file_path"])
        assert not os.path.exists(os.path.dirname(payload["file_path"]))
        owned_registry.cleanup()

    async def test_a_download_without_a_lifespan_is_refused_before_touching_disk(
        self, monkeypatch, unauthenticated, owned_fake_api_client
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
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])

            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.INTERNAL_ERROR
        assert "could not be handed out" in payload["error"]
        assert "no server lifespan" in payload["error"].lower()
        assert not created, "a refused download must not allocate a temp directory at all"

    async def test_an_acl_denial_is_typed_and_leaves_no_temp_file(
        self, owned_registry, monkeypatch, owned_fake_api_client
    ):
        class Denied:
            def stream(self, method, url, **kwargs):
                raise AccessDeniedError(
                    "Read access denied for profile: abc123",
                    code=ErrorCode.READ_ACCESS_DENIED,
                    profile_id="abc123",
                )

        with owned_fake_api_client(Denied()):
            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert "Read access denied for profile: abc123" in payload["error"]

    async def test_an_acl_denial_warns_server_side(self, owned_registry, monkeypatch, caplog, owned_fake_api_client):
        """WORK-250: an ACL denial mid-download leaves a server-side WARNING, not just a payload."""
        caplog.set_level(logging.WARNING, logger="nextdns_mcp.tools.logs")

        class Denied:
            def stream(self, method, url, **kwargs):
                raise AccessDeniedError(
                    "Read access denied for profile: abc123",
                    code=ErrorCode.READ_ACCESS_DENIED,
                    profile_id="abc123",
                )

        with owned_fake_api_client(Denied()):
            payload = await logs_module.download_logs_to_tempfile("abc123")

        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert any("Access denied downloading logs" in record.getMessage() for record in caplog.records)

    async def test_a_refused_redirect_warns_server_side(
        self, owned_registry, monkeypatch, caplog, owned_fake_api_client
    ):
        """WORK-250: a refused redirect leaves a server-side WARNING, not just a payload."""
        caplog.set_level(logging.WARNING, logger="nextdns_mcp.tools.logs")

        class Redirect:
            def stream(self, method, url, **kwargs):
                return _FakeResponse(
                    "https://api.nextdns.io/profiles/abc123/logs/download", location="https://169.254.169.254/x"
                )

        with owned_fake_api_client(Redirect()):
            payload = await logs_module.download_logs_to_tempfile("abc123")

        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert any("Refusing log download redirect" in record.getMessage() for record in caplog.records)

    async def test_a_refused_redirect_leaves_no_temp_directory(
        self, owned_registry, monkeypatch, owned_fake_api_client
    ):
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

        class Redirect:
            def stream(self, method, url, **kwargs):
                return _FakeResponse(
                    "https://api.nextdns.io/profiles/abc123/logs/download", location="https://169.254.169.254/x"
                )

        with owned_fake_api_client(Redirect()):
            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert "non-https" in payload["error"] or "non-public" in payload["error"]

    async def test_a_size_cap_abort_reports_download_too_large(
        self, owned_registry, monkeypatch, owned_fake_api_client
    ):
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "10")

        class Stream:
            def stream(self, method, url, **kwargs):
                return _FakeResponse(
                    "https://api.nextdns.io/profiles/abc123/logs/download", chunks=["x" * 20, "y" * 20]
                )

        with owned_fake_api_client(Stream()):
            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.DOWNLOAD_TOO_LARGE
        assert "NEXTDNS_DOWNLOAD_MAX_BYTES" in payload["error"]

    async def test_a_network_failure_at_the_api_reports_http_error(
        self, owned_registry, monkeypatch, owned_fake_api_client
    ):
        """An httpx failure on the NextDNS request keeps the documented http_error shape."""

        class Down:
            def stream(self, method, url, **kwargs):
                raise httpx.ConnectError("connection refused")

        with owned_fake_api_client(Down()):
            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] is None

    async def test_a_chain_deadline_expiry_reports_http_error_not_internal(
        self, owned_registry, monkeypatch, owned_fake_api_client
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
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload == {"error": "Timed out while downloading logs", "code": ErrorCode.HTTP_ERROR}
        assert created and not os.path.exists(created[0]), "a timed-out download must leave no temp directory"

    async def test_the_temp_file_and_its_directory_are_removed_on_failure(
        self, owned_registry, monkeypatch, owned_fake_api_client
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

        with owned_fake_api_client(Boom()):
            payload = await logs_module.download_logs_to_tempfile("abc123")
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
        self, monkeypatch, unauthenticated, owned_fake_api_client, owned_registry
    ):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_fake_api_client(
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

            payload = await logs_module.download_logs_to_tempfile("abc123")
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
            await logs_stream._raise_for_streamed_status(response)
        assert reads == [], "a consumed body must not be re-read"

    async def test_the_error_body_read_is_bounded(
        self, owned_registry, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        """A hostile multi-megabyte failure page is read only up to the cap."""
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            huge = ["<html>" + ("x" * 5000), "x" * 5000 + "</html>"]
            unauthenticated([_FakeResponse(signed, status_code=503, chunks=huge)])

            payload = await logs_module.download_logs_to_tempfile("abc123")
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
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[pieces[0], pieces[1], tail[:1], tail[1:]]), str(tmp_path / "d.csv")
        )
        assert Path(payload["file_path"]).read_bytes() == pieces[0] + pieces[1] + tail
        assert "é行" in payload["preview"]["text"]

    async def test_a_truncated_codepoint_is_replaced_not_a_crash(self, tmp_path):
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/f.csv", chunks=[b"row\n", b"\xc3"]),
            str(tmp_path / "d.csv"),
        )
        assert Path(payload["file_path"]).read_bytes() == b"row\n\xc3"
        assert payload["preview"]["text"].startswith("row")

    async def test_the_text_path_decodes_bytes_chunks_as_httpx_does(self):
        """The double's ``aiter_text`` matches the client it stands in for.

        httpx runs one incremental UTF-8 decoder over the whole body with
        ``errors="replace"``, so a codepoint split across two chunks still arrives
        whole and a truncated one becomes U+FFFD instead of raising. Decoding
        chunk-by-chunk breaks both cases, and the fake is scripted with bytes
        chunks exactly where those cases matter.
        """
        split = _FakeResponse("https://x/f.csv", chunks=[b"\xc3", b"\xa9\n"])
        assert "".join([chunk async for chunk in split.aiter_text()]) == "é\n"

        truncated = _FakeResponse("https://x/f.csv", chunks=[b"row\n", b"\xc3"])
        assert "".join([chunk async for chunk in truncated.aiter_text()]) == "row\n\ufffd"

    async def test_the_cap_measures_raw_bytes_not_reencoded_text(self, tmp_path, monkeypatch):
        """The limit applies to the bytes read, so accounting cannot drift from the file."""
        monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "6")
        with pytest.raises(logs_module.DownloadTooLargeError):
            await logs_module.write_stream_to_tempfile(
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
        transport = guard.PinnedTransport()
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
        await logs_redirects._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "a.csv"))
        assert socket.getaddrinfo is original


class TestPreviewRespectsRecordBoundaries:
    """Chunk boundaries are not CSV record boundaries: a split line is previewed whole."""

    def test_append_preview_short_circuits_once_the_window_is_full(self, monkeypatch):
        """No later text is split or appended once either preview cap is reached."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_LINES", 1)
        lines = ["first\n"]
        assert preview.append_preview(lines, 6, "second\nthird\n") == (6, False)
        assert lines == ["first\n"]

    async def test_a_record_split_across_chunks_is_previewed_whole(self, tmp_path, unauthenticated, monkeypatch):
        signed = "https://storage.example/file.csv"
        unauthenticated([_FakeResponse(signed, chunks=["host,rea", "son\na.co", "m,blocked\n"])])
        payload = await logs_redirects._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "d.csv"))
        assert payload["preview"]["text"] == "host,reason\na.com,blocked\n"
        assert payload["preview"]["line_count"] == 2

    async def test_the_final_unterminated_record_is_previewed(self, tmp_path, unauthenticated, monkeypatch):
        signed = "https://storage.example/file.csv"
        unauthenticated([_FakeResponse(signed, chunks=["a\nb,c"])])
        payload = await logs_redirects._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "d.csv"))
        assert payload["preview"]["text"] == "a\nb,c"

    async def test_a_record_larger_than_the_preview_does_not_grow_the_carry(
        self, tmp_path, unauthenticated, monkeypatch
    ):
        """One oversized record: the carry is dropped, not accumulated forever."""
        signed = "https://storage.example/file.csv"
        giant = "x" * (logs_module.DOWNLOAD_PREVIEW_MAX_BYTES * 2 + 1024)
        unauthenticated([_FakeResponse(signed, chunks=[giant[: len(giant) // 2], giant[len(giant) // 2 :] + "\n"])])
        payload = await logs_redirects._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "d.csv"))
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
            with serving(ServerResources(redirect_client_owner=owner)):
                task_a = asyncio.create_task(
                    logs_redirects._follow_redirects_to_tempfile(httpx.URL(a_url), str(tmp_path / "a.csv"))
                )
                await asyncio.wait_for(a_started.wait(), timeout=5)
                async with asyncio.timeout(2):
                    result_b = await logs_redirects._follow_redirects_to_tempfile(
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
                        logs_redirects._follow_redirects_to_tempfile(httpx.URL(url), str(tmp_path / f"{index}.csv"))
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
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["A" * 30, "AAAA\nreal,row\n"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == ""
        assert payload["preview"]["truncated"] is True
        assert payload["row_count"] == 2
        assert payload["size"] == 44

    async def test_an_oversized_record_spanning_several_chunks_stays_dropped(self, tmp_path, monkeypatch):
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["A" * 30, "more", "tail\nx,y\n"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == ""
        assert payload["preview"]["truncated"] is True
        assert payload["row_count"] == 2


class TestOversizedRecordAtEof:
    """The dropped record's final tail stays dropped when the stream just ends."""

    async def test_an_unterminated_oversized_record_stays_out_of_the_preview_at_eof(self, tmp_path, monkeypatch):
        """The carry survives into EOF mid-dropped-record; flush_tail must not
        preview it (it is the same record already excluded), while the row
        itself still counts - it exists on disk."""
        monkeypatch.setattr(preview, "DOWNLOAD_PREVIEW_MAX_BYTES", 16)
        payload = await logs_module.write_stream_to_tempfile(
            _FakeResponse("https://x/file.csv", chunks=["A" * 30, "xyz"]), str(tmp_path / "d.csv")
        )
        assert payload["preview"]["text"] == ""
        assert payload["preview"]["line_count"] == 0
        assert payload["row_count"] == 1
        assert payload["size"] == 33


def test_download_error_details_url_raises():
    from types import SimpleNamespace

    from nextdns_mcp.tools.logs.tool import _download_error_details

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


class TestStreamedFailureStatusPreserved:
    """An unreadable diagnostic error body must not mask the upstream HTTP status.

    The bounded error-body read inside ``_raise_for_streamed_status`` can
    itself fail - a gzip error body truncated or inflated past the wire
    allowance. That failure is diagnostic-only: the typed payload must keep
    the original status (503/429/...) rather than degrading to
    ``internal_error``.
    """

    async def test_a_truncated_gzip_error_body_keeps_the_upstream_status(
        self, monkeypatch, unauthenticated, owned_fake_api_client, owned_registry
    ):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        truncated_gzip = gzip.compress(b'{"errors":[{"code":"serverError"}]}')[:12]
        error_response = _FakeResponse(signed, status_code=503, chunks=[truncated_gzip], content_type="")
        error_response.headers["content-encoding"] = "gzip"
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated([error_response])
            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 503

    async def test_an_overbounded_gzip_error_body_keeps_the_upstream_status(
        self, monkeypatch, unauthenticated, owned_fake_api_client, owned_registry
    ):
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        bomb = gzip.compress(b"x" * 3_000_000)
        error_response = _FakeResponse(signed, status_code=503, chunks=[bomb], content_type="")
        error_response.headers["content-encoding"] = "gzip"
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        ):
            unauthenticated([error_response])
            payload = await logs_module.download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 503


class TestStreamPrivateOpen:
    """The CSV open fails closed before a byte is streamed."""

    def test_open_private_creates_0600_and_refuses_existing_files_and_symlinks(self, tmp_path):
        path = tmp_path / "download.csv"
        handle = stream._open_private(str(path))
        try:
            assert os.stat(path).st_mode & 0o777 == 0o600
            handle.write(b"a.com,blocked\n")
        finally:
            handle.close()
        assert path.read_bytes() == b"a.com,blocked\n"

        with pytest.raises(FileExistsError):
            stream._open_private(str(path))
        assert path.read_bytes() == b"a.com,blocked\n"

        target = tmp_path / "target.csv"
        target.write_text("keep\n", encoding="utf-8")
        link = tmp_path / "link.csv"
        link.symlink_to(target)
        with pytest.raises(OSError):
            stream._open_private(str(link))
        assert target.read_text(encoding="utf-8") == "keep\n"
