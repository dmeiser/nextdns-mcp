"""Shared doubles and fixtures for the five log-download guard suites.

``test_log_download_guard.py``, ``test_log_download_guard_streaming.py``,
``test_log_download_guard_download.py``, ``test_log_download_guard_retention.py``,
and ``test_log_download_guard_registry.py`` exercise different halves of
the download path but share the same scripted HTTP doubles and the same
fixture wiring: the fake-DNS autouse fixture, the
unauthenticated-redirect-client installer, and the serving-resources binder.
Keeping one copy here means a behaviour change in a fake lands in all five
suites at once instead of drifting between three hand-copied blocks.

The download path resolves its API client, download registry, and redirect
pool from the serving request's ``ServerResources`` - the same channel a
server lifespan uses - so the fixtures here bind one per test: the registry
the test inspects (if any) rides on the same resources object as the fake
client, and a test that wants the missing-registry refusal simply does not
bind one. The shared fixtures are named so they cannot be confused with a
lookalike. The owner-publishing fixture here is ``owned_fake_api_client`` because
``owned_api_client`` already means something else in this suite — a module-local
autouse fixture that publishes a real client owner, in
``test_access_controlled_client.py`` and ``test_error_contract.py``. One name,
one meaning: a conftest-wide copy of that other name would sit under those
definitions unseen, ready to break them the day someone deletes a duplicate
"because it is shared now".

SPDX-License-Identifier: MIT
"""

import codecs
import ipaddress
import socket
from collections.abc import AsyncIterator, Generator
from contextlib import contextmanager
from typing import Any, Self, cast

import httpx
import pytest

from nextdns_mcp import clients as client_module
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import guard
from tests.unit._serving import serving

# example.com: an address Python's ipaddress module reports as globally routable.
PUBLIC_IP = "93.184.216.34"
PRIVATE_IPS = ("127.0.0.1", "10.0.0.5", "169.254.169.254", "172.16.0.1", "fc00::1", "::1")


def is_ip_literal(host: str) -> bool:
    """Whether a URL's host is an address rather than a name to resolve."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class FakeResponse:
    """A streaming response shaped the way ``write_stream_to_tempfile`` reads one."""

    def __init__(
        self,
        url: str,
        *,
        chunks: list[str | bytes] | None = None,
        location: str | None = None,
        status_code: int = 200,
        content_type: str = "text/csv",
        set_cookie: str | None = None,
    ) -> None:
        self.request = httpx.Request("GET", url)
        self.status_code = status_code
        headers: dict[str, str] = {}
        if location:
            # A redirect hop carries its location and nothing else, exactly as the
            # per-module fakes this consolidates had it: a hop that only points at
            # the next URL serves no body, so it declares no media type, and
            # ``_follow_redirects_to_tempfile`` reads headers only off the final
            # non-redirect hop. Keeping the branches exclusive is what stops a
            # scripted hop from claiming a ``text/csv`` the real chain never sends.
            headers["location"] = location
        elif content_type:
            headers["content-type"] = content_type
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

    async def aiter_raw(self) -> AsyncIterator[bytes]:
        async for chunk in self.aiter_bytes():
            yield chunk

    async def aiter_text(self) -> AsyncIterator[str]:
        # One incremental UTF-8 decoder over the whole body, errors="replace":
        # that is what httpx's aiter_text does, so a codepoint split across chunks
        # still decodes and a truncated one yields U+FFFD instead of raising. A
        # chunk already scripted as text is handed through untouched.
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        for chunk in self._chunks:
            yield chunk if isinstance(chunk, str) else decoder.decode(chunk, False)
        tail = decoder.decode(b"", True)
        if tail:
            yield tail
        self._consumed = True

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class FakeClient:
    """Records the requests made through it, so the absence of a key is checkable."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def stream(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": method, "url": str(url), "kwargs": kwargs})
        if not self.responses:
            raise AssertionError(f"no scripted response left for {method} {url}")
        return self.responses.pop(0)


class FakeRedirectClients:
    """Shared record of the per-download clients built over one owner's pool."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []
        self.jars: list[dict[str, str]] = []
        self.timeouts: list[Any] = []
        self.clients: list[FakeUnauthenticatedClient] = []

    @property
    def constructions(self) -> int:
        return len(self.clients)

    @property
    def closed(self) -> bool:
        return bool(self.clients) and all(client.closed for client in self.clients)


class FakeUnauthenticatedClient:
    """Stands in for one per-download unauthenticated client with its own cookie jar."""

    def __init__(self, shared: FakeRedirectClients) -> None:
        self._shared = shared
        self.closed = False
        self.cookies: dict[str, str] = {}

    def stream(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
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


class _GuardSession:
    """The per-test bag the guard fixtures share: the registry, if one was bound."""

    def __init__(self) -> None:
        self.downloads: logs_module.DownloadRegistry | None = None


@pytest.fixture
def guard_session() -> _GuardSession:
    """A fresh session bag for one guard test."""
    return _GuardSession()


@pytest.fixture
def unauthenticated(monkeypatch: pytest.MonkeyPatch, guard_session: _GuardSession):
    """Route per-download redirect clients through fakes sharing one pool record.

    The redirect chain resolves its owner from the serving request's
    resources, so a test that drives the chain directly outside any server
    binds one here - together with the test's session registry, if
    ``owned_registry`` bound one, so a post-block ``cleanup`` still resolves.
    The installer below patches the client factory the owner's pool builds
    from, so the chain runs on fakes.
    """

    def _install(responses: list[FakeResponse]) -> FakeRedirectClients:
        shared = FakeRedirectClients(responses)

        def factory(*args: Any, **kwargs: Any) -> FakeUnauthenticatedClient:
            # The follow-up fetch must be built with redirect handling off: httpx's
            # own follow would skip the per-hop vetting entirely. And it must be
            # built with no headers, because the API key belongs to the first
            # request only. The bounded pool lives on the owner's transport.
            assert kwargs.get("follow_redirects") is False
            assert kwargs.get("trust_env") is False, "the chain must not read ambient proxy/credential settings"
            assert not kwargs.get("headers")
            assert isinstance(kwargs.get("transport"), guard.BorrowedTransport)
            client = FakeUnauthenticatedClient(shared)
            shared.clients.append(client)
            return client

        monkeypatch.setattr(httpx, "AsyncClient", factory)
        return shared

    with serving(
        ServerResources(redirect_client_owner=logs_module.RedirectClientOwner(), downloads=guard_session.downloads)
    ):
        yield _install


@contextmanager
def bound_registry() -> Generator[logs_module.DownloadRegistry, None, None]:
    """Bind a fresh download registry as the serving server's, as a lifespan would.

    A download with no owning registry is refused before any disk is touched,
    so a test that inspects the registry binds one the way a server lifespan
    does: on the request's ``ServerResources``.
    """
    registry = logs_module.DownloadRegistry()
    with serving(ServerResources(downloads=registry)):
        yield registry


@pytest.fixture
def owned_fake_api_client(monkeypatch: pytest.MonkeyPatch, guard_session: _GuardSession):
    """Bind a serving server's resources around a fake API client.

    The download path resolves the client, the registry, and the redirect
    pool from the serving request's ``ServerResources`` (the same channel a
    server lifespan uses), so a test installs the fake as the owner's lazy
    build and binds one resources object carrying it - together with the
    registry the test's ``owned_registry`` fixture bound, if any, so the
    download registers where the test can inspect it. Enter the context
    around the download call: the binding is scoped to the calling context.
    A ``downloads`` registry may be passed in for tests that build their
    own; with neither, the download is refused exactly as outside any server.
    """

    def _serving(fake: Any, *, downloads: logs_module.DownloadRegistry | None = None) -> Any:
        monkeypatch.setattr(client_module, "create_nextdns_client", lambda: fake)
        registry = downloads if downloads is not None else guard_session.downloads
        resources = ServerResources(
            api_client=client_module.ApiClientOwner(),
            downloads=registry,
            redirect_client_owner=logs_module.RedirectClientOwner(),
        )
        return serving(resources)

    return _serving


@pytest.fixture
def owned_registry(guard_session: _GuardSession):
    """Bind a download registry as the serving server's for the whole test.

    The registry also rides on the test's session bag, so the fake-client
    binder puts the same registry on the resources it binds and a download
    registers where this fixture can inspect it.
    """
    registry = logs_module.DownloadRegistry()
    guard_session.downloads = registry
    with serving(ServerResources(downloads=registry)) as bound:
        yield bound.downloads


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch):
    """Resolve every name to a public address unless a test says otherwise.

    A literal IP resolves to itself: the vetting has to see the address the URL
    actually names, or a test about a metadata address would pass by accident of
    the fake resolver rather than of the guard.
    """

    def fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        address = host if is_ip_literal(host) else PUBLIC_IP
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        # Faithful to the real resolver: the caller's port comes back in every
        # sockaddr (_resolve_public_addresses passes it through and says so), and
        # an AF_INET6 sockaddr is the 4-tuple (host, port, flowinfo, scopeid).
        resolved_port = 0 if port is None else port
        sockaddr: Any
        sockaddr = (address, resolved_port, 0, 0) if family == socket.AF_INET6 else (address, resolved_port)
        return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
