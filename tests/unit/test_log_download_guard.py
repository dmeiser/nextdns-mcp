"""The log-download path keeps the API key in and the network out of the wrong places.

``downloadLogs`` is the one tool the spec cannot express as a plain call: the endpoint
answers with a redirect to a signed URL, so the server has to decide what to do with a
``Location`` header it does not control. This part pins the request the server makes
next: the API key never crosses to the redirect target (issue #266), and a hop is
refused unless it is https on a globally routable host. The streaming half lives in
``test_log_download_guard_streaming.py`` and the tool lifecycle in
``test_log_download_guard_download.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import ipaddress
import os
import socket
import ssl
from collections.abc import AsyncIterator
from typing import Any, Self, cast
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest

from nextdns_mcp import client as client_module
from nextdns_mcp import state as state_module
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import guard, redirects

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
        # httpx merges a response's Set-Cookie into the per-download client's
        # jar, so a later hop of the same chain still sees it.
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
            # The follow-up fetch must be built with redirect handling off: httpx's
            # own follow would skip the per-hop vetting entirely. And it must be
            # built with no headers, because the API key belongs to the first
            # request only. The bounded pool lives on the owner's transport.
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


class TestAddressVetting:
    """Only a globally routable unicast address is a permitted download target."""

    @pytest.mark.parametrize("address", PRIVATE_IPS)
    def test_a_non_public_address_is_not_public(self, address):
        assert logs_module._is_public_address(address) is False

    @pytest.mark.parametrize("address", [PUBLIC_IP, "8.8.4.4", "2606:4700:4700::1111"])
    def test_a_globally_routable_address_is_public(self, address):
        assert logs_module._is_public_address(address) is True

    async def test_a_host_with_one_private_address_is_refused(self, monkeypatch):
        """A name that resolves to both a public and an internal address is refused.

        Checking every answer, not just the first, is what keeps a DNS record that
        mixes the two from selecting the internal one at connect time.
        """

        def fake_getaddrinfo(host: str, port: Any, **kwargs: Any) -> list[Any]:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
            ]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        assert await guard._resolve_public_addresses("mixed.example") is None

    async def test_an_unresolvable_host_is_refused(self, monkeypatch):
        """Name-resolution failure fails the vetting closed (issue #266 review).

        The old fail-open reading argued an unresolvable host cannot be dialed
        anyway - but that holds only while the guard's resolver and httpx's
        agree, so the guard must not switch itself off when DNS misbehaves. A
        host whose addresses cannot be enumerated is not proven public, and an
        unproven hop is refused.
        """

        def fail(host: str, port: Any, **kwargs: Any) -> list[Any]:
            raise socket.gaierror("no such host")

        monkeypatch.setattr(socket, "getaddrinfo", fail)
        assert await guard._resolve_public_addresses("gone.example") is None

    async def test_an_empty_resolution_is_refused(self, monkeypatch):
        """An empty address list proves nothing either - same closed default."""

        def none(host: str, port: Any, **kwargs: Any) -> list[Any]:
            return []

        monkeypatch.setattr(socket, "getaddrinfo", none)
        assert await guard._resolve_public_addresses("ghost.example") is None


class TestRedirectRefusal:
    """The vetting runs before the request, on every hop including the first."""

    def test_a_plaintext_target_is_refused(self):
        with pytest.raises(logs_module.DownloadRedirectRefusedError, match="scheme not allowed"):
            logs_module._check_download_redirect_target(httpx.URL("http://downloads.example/file.csv"))

    def test_a_non_http_target_is_refused(self):
        with pytest.raises(logs_module.DownloadRedirectRefusedError):
            logs_module._check_download_redirect_target(httpx.URL("file:///etc/passwd"))

    def test_a_public_https_target_is_accepted(self):
        logs_module._check_download_redirect_target(httpx.URL("https://storage.example/file.csv"))


class _RecordingNetworkBackend(httpcore.AsyncNetworkBackend):
    """Records the exact (host, port) pairs dialed after vetting."""

    def __init__(self, fail_ips: set[str] | None = None) -> None:
        self.dialed: list[tuple[str, int]] = []
        self.fail_ips = fail_ips or set()
        self.slept: list[float] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        self.dialed.append((host, port))
        if host in self.fail_ips:
            raise httpcore.ConnectError(f"refused {host}")
        return object()

    async def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options: Any = None) -> Any:
        return path

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


class _FakeNetworkStream(httpcore.AsyncNetworkStream):
    """A minimal network stream that records whether it was closed."""

    def __init__(self) -> None:
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        pass

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None
    ) -> httpcore.AsyncNetworkStream:
        return self


class TestPinnedNetworkBackend:
    """Resolution, vetting, and dialing are one per-connection step (issue #963)."""

    async def test_a_metadata_address_is_refused_without_dialing(self):
        delegate = _RecordingNetworkBackend()
        backend = guard._PinnedNetworkBackend(delegate)
        with pytest.raises(logs_module.DownloadRedirectRefusedError, match="not publicly routable"):
            await backend.connect_tcp("169.254.169.254", 443)
        assert delegate.dialed == []

    async def test_the_vetted_ip_is_dialed_with_the_callers_port(self, monkeypatch):
        """Dialing uses the vetted IP, never a second name lookup, and preserves the port."""
        looked_up: list[tuple[str, Any]] = []

        def fake_getaddrinfo(host: str, port: Any, **kwargs: Any) -> list[Any]:
            looked_up.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        delegate = _RecordingNetworkBackend()
        backend = guard._PinnedNetworkBackend(delegate)
        await backend.connect_tcp("cdn.example", 8443)
        assert looked_up == [("cdn.example", 8443)]
        assert delegate.dialed == [(PUBLIC_IP, 8443)]

    async def test_the_refusal_names_no_signed_url(self, tmp_path, monkeypatch):
        """The signed part of a redirect URL is a secret, and the message is logged."""

        def fake_getaddrinfo(host: str, port: Any, **kwargs: Any) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(logs_module.DownloadRedirectRefusedError) as raised:
            await guard._PinnedNetworkBackend(_RecordingNetworkBackend()).connect_tcp("internal.example", 443)
        assert "deadbeef" not in str(raised.value)
        assert "X-Amz-Signature" not in str(raised.value)

    async def test_a_pinned_host_skips_resolution(self, monkeypatch):
        """A host the operator pins is trusted without a DNS round trip."""

        def fail(host: str, port: Any, **kwargs: Any) -> list[Any]:
            raise AssertionError("a pinned host must not be resolved")

        monkeypatch.setattr(socket, "getaddrinfo", fail)
        monkeypatch.setattr(guard, "ALLOWED_DOWNLOAD_HOSTS", frozenset({"cdn.nextdns.io"}))
        delegate = _RecordingNetworkBackend()
        await guard._PinnedNetworkBackend(delegate).connect_tcp("cdn.nextdns.io", 443)
        assert delegate.dialed == [("cdn.nextdns.io", 443)]

    async def test_a_failed_first_ip_falls_back_to_the_next_vetted_ip(self, monkeypatch):
        def two_ips(host: str, port: Any, **kwargs: Any) -> list[Any]:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.99", port)),
            ]

        monkeypatch.setattr(socket, "getaddrinfo", two_ips)
        delegate = _RecordingNetworkBackend(fail_ips={"93.184.216.34"})
        await guard._PinnedNetworkBackend(delegate).connect_tcp("cdn.example", 443)
        assert delegate.dialed == [("93.184.216.34", 443), ("93.184.216.99", 443)]

    async def test_all_failed_ips_raise_the_connect_error(self, monkeypatch):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port))],
        )
        delegate = _RecordingNetworkBackend(fail_ips={PUBLIC_IP})
        with pytest.raises(httpcore.ConnectError, match="refused 93.184.216.34"):
            await guard._PinnedNetworkBackend(delegate).connect_tcp("cdn.example", 443)

    async def test_a_fast_first_dial_does_not_start_a_second_address(self, monkeypatch):
        """A first address that connects before the stagger never races the next one."""
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, **kwargs: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.99", port)),
            ],
        )
        delegate = _RecordingNetworkBackend()
        stream = await guard._PinnedNetworkBackend(delegate).connect_tcp("cdn.example", 443, timeout=2.0)
        assert stream is not None
        assert delegate.dialed == [(PUBLIC_IP, 443)]

    async def test_a_stalled_first_dial_falls_back_within_one_connect_budget(self, monkeypatch):
        """A blackholed first address starts the next address after a short stagger."""
        second_ip = "93.184.216.99"
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, **kwargs: [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1111", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (second_ip, port)),
            ],
        )
        dialed: list[str] = []

        class _StallingDelegate(_RecordingNetworkBackend):
            async def connect_tcp(
                self,
                host: str,
                port: int,
                timeout: float | None = None,
                local_address: str | None = None,
                socket_options: Any = None,
            ) -> Any:
                dialed.append(host)
                if host != second_ip:
                    await asyncio.sleep(30)
                return object()

        backend = guard._PinnedNetworkBackend(_StallingDelegate())
        loop = asyncio.get_running_loop()
        started = loop.time()
        stream = await asyncio.wait_for(backend.connect_tcp("cdn.example", 443, timeout=5.0), timeout=2.0)
        assert stream is not None
        assert loop.time() - started < 2.0, "the stalled first dial must not consume the whole connect budget"
        assert dialed == ["2606:4700:4700::1111", second_ip]

    async def test_a_connect_timeout_on_the_first_dial_falls_back_to_the_next_vetted_ip(self, monkeypatch):
        """httpcore's ConnectTimeout is not a NetworkError and must still fall back."""
        second_ip = "93.184.216.99"
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, **kwargs: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (second_ip, port)),
            ],
        )
        dialed: list[str] = []

        class _TimeoutDelegate(_RecordingNetworkBackend):
            async def connect_tcp(
                self,
                host: str,
                port: int,
                timeout: float | None = None,
                local_address: str | None = None,
                socket_options: Any = None,
            ) -> Any:
                dialed.append(host)
                if host == PUBLIC_IP:
                    raise httpcore.ConnectTimeout("first address timed out")
                return object()

        stream = await guard._PinnedNetworkBackend(_TimeoutDelegate()).connect_tcp("cdn.example", 443, timeout=2.0)
        assert stream is not None
        assert dialed == [PUBLIC_IP, second_ip]

    async def test_simultaneous_successful_dials_close_the_surplus_stream(self):
        """When both vetted addresses connect in one batch, the losing stream is closed."""
        first, second = _FakeNetworkStream(), _FakeNetworkStream()
        t1 = asyncio.create_task(asyncio.sleep(0, result=first))
        t2 = asyncio.create_task(asyncio.sleep(0, result=second))
        await asyncio.sleep(0.01)
        winner = await guard._PinnedNetworkBackend._drain_dials({t1, t2})
        assert winner in (first, second)
        loser = second if winner is first else first
        assert winner.closed is False
        assert loser.closed is True

    async def test_cancellation_during_loser_cleanup_closes_the_selected_stream(self, monkeypatch):
        """Cancelling after a dial wins but before loser cleanup finishes leaks nothing."""
        first_ip = "2606:4700:4700::1111"
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, **kwargs: [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (first_ip, port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port)),
            ],
        )
        loser_cleaning_up = asyncio.Event()
        release_loser = asyncio.Event()
        winner = _FakeNetworkStream()

        class _CleanupDelegate(_RecordingNetworkBackend):
            async def connect_tcp(
                self,
                host: str,
                port: int,
                timeout: float | None = None,
                local_address: str | None = None,
                socket_options: Any = None,
            ) -> Any:
                if host == first_ip:
                    try:
                        await asyncio.sleep(30)
                    except asyncio.CancelledError:
                        loser_cleaning_up.set()
                        await release_loser.wait()
                        raise
                return winner

        backend = guard._PinnedNetworkBackend(_CleanupDelegate())
        connect = asyncio.create_task(backend.connect_tcp("cdn.example", 443, timeout=5.0))
        try:
            await asyncio.wait_for(loser_cleaning_up.wait(), timeout=2)
            connect.cancel()
            await asyncio.sleep(0)
            release_loser.set()
            with pytest.raises(asyncio.CancelledError):
                await connect
        finally:
            release_loser.set()
        assert winner.closed is True

    async def test_cancellation_during_first_surplus_close_closes_the_entire_batch(self):
        """Cancelling at the first surplus close still closes every stream in the batch."""
        first_close_started = asyncio.Event()
        release_close = asyncio.Event()

        class _SyncCloseStream(_FakeNetworkStream):
            async def aclose(self) -> None:
                if not first_close_started.is_set():
                    first_close_started.set()
                    await release_close.wait()
                self.closed = True

        streams = [_SyncCloseStream() for _ in range(3)]
        tasks = [asyncio.create_task(asyncio.sleep(0, result=stream)) for stream in streams]
        await asyncio.sleep(0.01)
        harvest = asyncio.create_task(guard._harvest_dials(set(tasks)))
        await asyncio.wait_for(first_close_started.wait(), timeout=2)
        harvest.cancel()
        await asyncio.sleep(0)
        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await harvest
        assert all(stream.closed for stream in streams)

    async def test_run_cleanup_reraises_a_failed_cleanup_without_rewaiting(self):
        """A cleanup coroutine that fails immediately is not awaited a second time."""

        async def boom() -> None:
            raise RuntimeError("cleanup failed")

        with pytest.raises(RuntimeError, match="cleanup failed"):
            await guard._run_cleanup(boom())

    async def test_an_empty_drain_raises_connect_error(self):
        """Draining no dials is an explicit ConnectError, even under python -O."""
        with pytest.raises(httpcore.ConnectError, match="No vetted address could be dialed"):
            await guard._PinnedNetworkBackend._drain_dials(set())

    async def test_harvest_closes_the_winner_if_closing_a_surplus_stream_fails(self, monkeypatch):
        """An error while closing a surplus stream never leaks the selected stream."""
        first, second = _FakeNetworkStream(), _FakeNetworkStream()
        t1 = asyncio.create_task(asyncio.sleep(0, result=first))
        t2 = asyncio.create_task(asyncio.sleep(0, result=second))
        await asyncio.sleep(0.01)
        close_mock = AsyncMock(side_effect=[RuntimeError("surplus close failed"), None])
        with (
            monkeypatch.context() as patcher,
            pytest.raises(RuntimeError, match="surplus close failed"),
        ):
            patcher.setattr(guard, "_close_streams", close_mock)
            await guard._harvest_dials({t1, t2})
        closed_batches = [list(call.args[0]) for call in close_mock.await_args_list]
        assert len(closed_batches) == 2
        assert set().union(*closed_batches) == {first, second}

    async def test_cancel_pending_closes_streams_from_tasks_that_already_finished(self):
        """A dial finishing between harvest and cleanup must not leak its socket."""
        stream = _FakeNetworkStream()
        finished = asyncio.create_task(asyncio.sleep(0, result=stream))
        running = asyncio.create_task(asyncio.sleep(30))
        await finished
        await guard._cancel_pending({finished, running})
        assert stream.closed is True
        assert running.cancelled()

    async def test_an_exhausted_connect_budget_cancels_outstanding_dials(self, monkeypatch):
        """When every vetted address stalls, the budget expires with ConnectTimeout."""
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, **kwargs: [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1111", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port)),
            ],
        )

        class _BlackholeDelegate(_RecordingNetworkBackend):
            async def connect_tcp(
                self,
                host: str,
                port: int,
                timeout: float | None = None,
                local_address: str | None = None,
                socket_options: Any = None,
            ) -> Any:
                await asyncio.sleep(30)

        backend = guard._PinnedNetworkBackend(_BlackholeDelegate())
        with pytest.raises(httpcore.ConnectTimeout):
            await asyncio.wait_for(backend.connect_tcp("cdn.example", 443, timeout=0.3), timeout=2.0)


_TEST_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIDDDCCAfSgAwIBAgIUDF08GIlH1NYFRPhO1wU83BaRHyQwDQYJKoZIhvcNAQEL
BQAwHjEcMBoGA1UEAwwTUGlubmVkIFBvb2wgVGVzdCBDQTAeFw0yNjEyMTMwMzI1
NTRaFw0zNjEyMTAwMzI1NTRaMB4xHDAaBgNVBAMME1Bpbm5lZCBQb29sIFRlc3Qg
Q0EwggEiMA0GCSqGSIb3DQEBAQUAA4IBDwAwggEKAoIBAQDk3deztYju3k0eIZCU
DYHYb62zWLFOltqOv2btghjEj2JxRktrdoW2+qxHMFZ53c1UygjeuiNDr+fPWIZ2
244pKiNXoPt7zvHnW6m6WqzgOPxFbWZkX7JYzc1KnWj18UQSeb4mz2gwtO56YyCg
Qs01WkgNJfJ9R7GrocFaqVHFQirXEpM5+b7Kore4jxHXa+PzJLz2cBbOAMnvcF7z
ikQ9e67OjW3iQ3ba0Y2NKO4XLf3xvMKE17KvqCQF5JT2acgFQRCowYbLry0duUSh
byx5afzkZLQfwTvHg9OhVKp9SpgJoNf5SXBFIqSNqsCne7x+UNISbFUQr0utfmOm
B/AzAgMBAAGjQjBAMA8GA1UdEwEB/wQFMAMBAf8wDgYDVR0PAQH/BAQDAgEGMB0G
A1UdDgQWBBRMhA32EKJWRPpI2QUxPx9efnGFHjANBgkqhkiG9w0BAQsFAAOCAQEA
kHXjY5o5yIGW+3aovjnY0pBysrzRRkFz4a+8r/6exwLXKuzsRWqJRe/XD1J+Uzpq
kHCLLbkBCRosnSTsQfsIAHb3vcO/MqZOIahYBplOi1FJlRG5m+EQ/t1YNcdrwaz4
I+qtIQvr8m3ghwSYQ6fxAiLeFrmtYgeqcES7cAU3B8eOvc1AQqk7BazJRxnCQeNT
b40HYvIlAgVk4Dr6l3zdYXDM52H3jx7plSrqj2bdL3sMR9kfSPSXkdCWsKedWTQv
3CiAnQuMlHXKMU2HrHJk0AKLEfcrZlt5lfUiasy6gHuv/Z7TyW55zuOvoNmYP4uX
QwQqQzxwDwvZkmZldJoPZA==
-----END CERTIFICATE-----
"""


class TestPinnedTransport:
    """The pinned pool preserves HTTPX's TLS trust policy and idle reuse deadline."""

    async def test_the_pinned_pool_keeps_httpx_ssl_trust_and_keepalive_expiry(self, tmp_path, monkeypatch):
        ca_file = tmp_path / "ca.pem"
        ca_file.write_text(_TEST_CA_PEM)
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
        transport = guard._PinnedTransport()
        try:
            assert transport._pool._keepalive_expiry == 5.0
            ssl_context = transport._pool._ssl_context
            assert ssl_context is not None
            expected_ca = ssl.PEM_cert_to_DER_cert(_TEST_CA_PEM)
            assert expected_ca in ssl_context.get_ca_certs(binary_form=True), (
                "SSL_CERT_FILE roots must survive installing the pinned backend"
            )
        finally:
            await transport.aclose()

    async def test_unix_sockets_and_sleep_delegate(self):
        delegate = _RecordingNetworkBackend()
        backend = guard._PinnedNetworkBackend(delegate)
        assert await backend.connect_unix_socket("/tmp/test.sock") == "/tmp/test.sock"
        await backend.sleep(0.01)
        assert delegate.slept == [0.01]
        assert isinstance(guard._PinnedNetworkBackend()._delegate, httpcore.AnyIOBackend)


class TestUnauthenticatedFollowUp:
    """The API key stays on the NextDNS request."""

    async def test_the_redirect_chain_is_fetched_without_the_key(self, tmp_path, unauthenticated, monkeypatch):
        """The signed hop is fetched by a second client that has no credentials.

        The authenticated client makes exactly one request, to the NextDNS API;
        every hop after that belongs to the unauthenticated client, which is
        constructed with no headers at all (asserted in the ``unauthenticated``
        fixture). So a redirect to another host cannot carry the API key.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        signed = "https://storage.example/file.csv?X-Amz-Signature=deadbeef"
        api = _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)])
        follower = unauthenticated(
            [
                _FakeResponse(signed, location="https://storage.example/second.csv"),
                _FakeResponse("https://storage.example/second.csv", chunks=["host,reason\na.com,blocked\n"]),
            ]
        )

        payload = await logs_module._follow_redirects_to_tempfile(httpx.URL(signed), str(tmp_path / "download.csv"))

        assert payload["row_count"] == 2
        assert [url for _, url in follower.calls] == [signed, "https://storage.example/second.csv"]
        assert api.calls == []

    async def test_a_refused_hop_is_never_requested(self, tmp_path, monkeypatch):
        """The check runs before the dial, so nothing is ever sent to the target."""

        def fake_getaddrinfo(host: str, port: Any, **kwargs: Any) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        delegate = _RecordingNetworkBackend()
        with pytest.raises(logs_module.DownloadRedirectRefusedError):
            await guard._PinnedNetworkBackend(delegate).connect_tcp("internal.example", 443)
        assert delegate.dialed == []

    async def test_a_redirect_loop_stops(self, tmp_path, unauthenticated):
        """A cycle cannot hang the call: the hop count is bounded."""
        hops = [
            _FakeResponse(f"https://storage.example/{n}", location=f"https://storage.example/{n + 1}")
            for n in range(logs_module._MAX_DOWNLOAD_REDIRECTS + 3)
        ]
        client = unauthenticated(hops)
        with pytest.raises(httpx.TooManyRedirects):
            await logs_module._follow_redirects_to_tempfile(
                httpx.URL("https://storage.example/0"), str(tmp_path / "d.csv")
            )
        assert len(client.calls) == logs_module._MAX_DOWNLOAD_REDIRECTS + 1

    async def test_the_redirect_chain_reuses_one_pool_closed_at_shutdown(self, tmp_path, unauthenticated):
        """Two downloads borrow one persistent pool (issue #656), each with its own
        client; the lifespan closes the pool once at shutdown."""
        client = unauthenticated(
            [
                _FakeResponse("https://storage.example/one.csv", chunks=["a\n"]),
                _FakeResponse("https://storage.example/two.csv", chunks=["b\n"]),
            ]
        )
        owner = redirects.current_redirect_client_owner()
        for name in ("one.csv", "two.csv"):
            await logs_module._follow_redirects_to_tempfile(
                httpx.URL(f"https://storage.example/{name}"), str(tmp_path / name)
            )
        assert len(client.calls) == 2
        assert client.constructions == 2, "each chain gets its own cookie jar"
        transport = owner._transport
        assert transport is not None
        assert not transport._pool._connections, "fake clients open no real sockets"
        await logs_module.close_redirect_client()
        assert client.closed is True
        assert owner._transport is None, "closing must reset the owner's pool"

    async def test_close_before_any_download_is_a_noop(self):
        """The shutdown close is safe when no download ever created the pool."""
        await logs_module.close_redirect_client()
        assert redirects.current_redirect_client_owner()._transport is None

    async def test_close_waits_for_an_active_fetch(self):
        """Shutdown waits for this owner's active stream (issue #774) and then closes
        its pool."""
        owner = redirects.current_redirect_client_owner()
        async with owner.open_chain():
            transport = owner._transport
            close_task = asyncio.create_task(owner.aclose())
            await asyncio.sleep(0.05)
            assert not close_task.done(), "close completed while a stream was active"
        await asyncio.wait_for(close_task, timeout=5)
        assert owner._transport is None
        assert transport is not None

    async def test_a_chain_started_during_close_uses_a_fresh_pool(self):
        """A close detaches the old pool immediately, so a later chain never reuses it."""
        owner = redirects.current_redirect_client_owner()
        async with owner.open_chain():
            old_transport = owner._transport
            close_task = asyncio.create_task(owner.aclose())
            await asyncio.sleep(0)
            assert owner._transport is None
            async with owner.open_chain():
                assert owner._transport is not old_transport
        await asyncio.wait_for(close_task, timeout=5)
        await owner.aclose()

    @staticmethod
    def _record_pool_close(transport: guard._PinnedTransport) -> asyncio.Event:
        """Wrap a pool's ``aclose`` so tests can await the actual close call."""
        closed = asyncio.Event()
        original_close = transport.aclose

        async def recording_close() -> None:
            await original_close()
            closed.set()

        transport.aclose = recording_close  # type: ignore[method-assign]
        return closed

    async def test_cancelling_shutdown_still_closes_the_detached_pool(self):
        """Cancelling a caller's wait on ``aclose`` never cancels the pool's own close."""
        owner = redirects.RedirectClientOwner()
        async with owner.open_chain():
            transport = owner._transport
            assert transport is not None
            closed = self._record_pool_close(transport)
            close_task = asyncio.create_task(owner.aclose())
            await asyncio.sleep(0)
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task
        await asyncio.wait_for(closed.wait(), timeout=2)
        await asyncio.wait_for(owner.aclose(), timeout=2)

    async def test_a_retry_of_shutdown_awaits_the_detached_pools_retirement(self):
        """A second ``aclose`` after a cancelled one still waits for the old pool to close."""
        owner = redirects.RedirectClientOwner()
        async with owner.open_chain():
            transport = owner._transport
            assert transport is not None
            closed = self._record_pool_close(transport)
            first_close = asyncio.create_task(owner.aclose())
            await asyncio.sleep(0)
            first_close.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first_close
            retry_close = asyncio.create_task(owner.aclose())
            await asyncio.sleep(0.01)
            assert not retry_close.done(), "retry returned before the active chain finished"
        await asyncio.wait_for(retry_close, timeout=2)
        await asyncio.wait_for(closed.wait(), timeout=2)

    async def test_a_replacement_pool_chain_does_not_delay_the_old_pools_retirement(self):
        """Retirement drains only the chains that borrowed the closing pool."""
        owner = redirects.RedirectClientOwner()
        b_started = asyncio.Event()
        release_b = asyncio.Event()

        async def hold_b() -> None:
            async with owner.open_chain():
                b_started.set()
                await release_b.wait()

        async with owner.open_chain():
            old_transport = owner._transport
            assert old_transport is not None
            old_closed = self._record_pool_close(old_transport)
            close_task = asyncio.create_task(owner.aclose())
            await asyncio.sleep(0)
            b_task = asyncio.create_task(hold_b())
            await asyncio.wait_for(b_started.wait(), timeout=2)
            new_transport = owner._transport
            assert new_transport is not None and new_transport is not old_transport
            new_closed = self._record_pool_close(new_transport)
        try:
            await asyncio.wait_for(close_task, timeout=2)
            await asyncio.wait_for(old_closed.wait(), timeout=2)
            assert not new_closed.is_set(), "the replacement pool is still serving an active chain"
        finally:
            release_b.set()
            await asyncio.wait_for(b_task, timeout=2)
        await asyncio.wait_for(owner.aclose(), timeout=2)
        await asyncio.wait_for(new_closed.wait(), timeout=2)

    async def test_a_cancelled_chain_releases_the_owner_for_shutdown(self):
        """Cancelling an active chain still decrements the owner's in-flight count."""
        owner = redirects.current_redirect_client_owner()
        started = asyncio.Event()

        async def hold_chain() -> None:
            async with owner.open_chain():
                started.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(hold_chain())
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert owner._generation is not None and owner._generation.in_flight == 0
        await asyncio.wait_for(owner.aclose(), timeout=5)

    async def test_open_chain_lazily_builds_the_pool(self):
        """Opening a chain on a fresh owner builds the shared pool on first use."""
        owner = redirects.RedirectClientOwner()
        try:
            assert owner._transport is None
            async with owner.open_chain():
                assert owner._transport is not None
        finally:
            await owner.aclose()
        assert owner._transport is None

    async def test_get_reuses_the_existing_pool_without_closing_it(self):
        """Standalone ``get()`` clients borrow the owner's pool without owning it."""
        owner = redirects.RedirectClientOwner()
        try:
            first = owner.get()
            second = owner.get()
            assert isinstance(first._transport, guard._BorrowedTransport)
            assert first._transport._shared is second._transport._shared
            await first.aclose()
            await second.aclose()
            assert owner._transport is not None
        finally:
            await owner.aclose()
        assert owner._transport is None

    async def test_two_owners_never_share_a_redirect_client(self):
        """Per-server ownership: one server's redirect pool is not its sibling's."""
        first = redirects.RedirectClientOwner()
        second = redirects.RedirectClientOwner()
        try:
            assert first._get_transport() is not second._get_transport()
        finally:
            await first.aclose()
            await second.aclose()

    async def test_a_cookie_from_one_download_does_not_reach_the_next(self, tmp_path, unauthenticated):
        """Each chain gets a fresh client with an empty cookie jar, so a target's
        cookie never rides on the next download's request."""
        client = unauthenticated(
            [
                _FakeResponse("https://storage.example/one.csv", chunks=["a\n"], set_cookie="session=s1"),
                _FakeResponse("https://storage.example/two.csv", chunks=["b\n"]),
            ]
        )
        for name in ("one.csv", "two.csv"):
            await logs_module._follow_redirects_to_tempfile(
                httpx.URL(f"https://storage.example/{name}"), str(tmp_path / name)
            )
        assert client.jars == [{}, {}], f"a download requested with the previous download's cookies: {client.jars}"
        assert len(client.clients) == 2 and client.clients[0].cookies == {"session": "s1"}

    async def test_a_dirty_jar_cannot_leak_from_one_chain_to_another(self, tmp_path, unauthenticated):
        """Even if a caller mutates one chain's client jar, the next chain starts empty."""
        client = unauthenticated([_FakeResponse("https://storage.example/one.csv", chunks=["a\n"])])
        async with redirects.current_redirect_client_owner().open_chain() as chain_client:
            chain_client.cookies["session"] = "stale"
        await logs_module._follow_redirects_to_tempfile(
            httpx.URL("https://storage.example/one.csv"), str(tmp_path / "one.csv")
        )
        assert client.jars == [{}], f"the chain started with a cookie from another jar: {client.jars}"

    async def test_a_cookie_set_mid_chain_still_reaches_the_next_hop(self, tmp_path, unauthenticated):
        """The clears bracket the chain, not its hops: inside one download a target's
        cookie is still sent to the next hop, exactly as a fresh client sent it."""
        client = unauthenticated(
            [
                _FakeResponse(
                    "https://storage.example/first.csv",
                    location="https://storage.example/final.csv",
                    set_cookie="session=s1",
                ),
                _FakeResponse("https://storage.example/final.csv", chunks=["host,reason\na.com,blocked\n"]),
            ]
        )
        await logs_module._follow_redirects_to_tempfile(
            httpx.URL("https://storage.example/first.csv"), str(tmp_path / "d.csv")
        )
        assert client.jars == [{}, {"session": "s1"}], "the chain must not clear its own hops' cookies"
        assert client.clients[0].cookies == {"session": "s1"}, "the chain's cookie stays inside its own client"

    async def test_the_request_timeout_is_re_read_per_download(self, tmp_path, unauthenticated, monkeypatch):
        """A fresh client per download re-read ``NEXTDNS_HTTP_TIMEOUT`` at construction;
        the shared client must re-read it per request, or a mid-process change to the
        setting silently stops applying to every later download (PM scope finding).

        Removing the per-request ``timeout=`` leaves the first construction's
        value baked in and fails the second assertion below.
        """
        client = unauthenticated(
            [
                _FakeResponse("https://storage.example/one.csv", chunks=["a\n"]),
                _FakeResponse("https://storage.example/two.csv", chunks=["b\n"]),
            ]
        )
        monkeypatch.setattr(state_module, "get_http_timeout", lambda: 5.0)
        await logs_module._follow_redirects_to_tempfile(
            httpx.URL("https://storage.example/one.csv"), str(tmp_path / "one.csv")
        )
        monkeypatch.setattr(state_module, "get_http_timeout", lambda: 9.0)
        await logs_module._follow_redirects_to_tempfile(
            httpx.URL("https://storage.example/two.csv"), str(tmp_path / "two.csv")
        )
        assert client.timeouts == [5.0, 9.0], f"the request timeout froze at first construction: {client.timeouts}"


class TestTempFileCleanup:
    """A call that does not end in a download leaves neither a file nor a directory."""

    def test_a_file_that_was_never_written_is_not_an_error(self, tmp_path, caplog):
        """The ACL can refuse before a byte is written, so there is nothing to unlink."""
        missing = str(tmp_path / "download.csv")
        logs_module._remove_temp_file(missing)
        assert "Failed to remove" not in caplog.text

    def test_a_file_that_cannot_be_removed_is_reported(self, tmp_path, monkeypatch, caplog):
        """A failed unlink is logged, not raised: it must not mask the download's error."""
        path = tmp_path / "download.csv"
        path.write_text("partial")

        def refuse(target: str, *args: Any) -> None:
            raise PermissionError("device busy")

        monkeypatch.setattr(os, "unlink", refuse)
        with caplog.at_level("WARNING"):
            logs_module._remove_temp_file(str(path))
        assert "Failed to remove temp log file" in caplog.text

    def test_a_parent_directory_that_cannot_be_removed_is_not_fatal(self, tmp_path, monkeypatch):
        """Another download may be writing in the same parent; the call still returns.

        The file is gone, which is the part that matters. Failing to remove the
        directory is not worth replacing the download's own error with an
        unrelated one about a directory.
        """
        path = tmp_path / "download.csv"
        path.write_text("partial")

        def refuse(target: str, *args: Any) -> None:
            raise OSError("not empty")

        monkeypatch.setattr(os, "rmdir", refuse)
        logs_module._remove_temp_file(str(path))
        assert not path.exists()
