"""SSRF vetting of the log-download redirect chain and per-connection dialing (issue #266).

The follow-up fetch is unauthenticated, so a ``Location`` from the API
response is checked before any request is made to it: a hop is refused when
its scheme is not https, or when its host resolves to a non-globally-routable
address (loopback, private, link-local and unique-local ranges, which is what
covers 127.0.0.1, 10/8-style ranges and the 169.254.169.254 metadata
endpoint). Any other public https destination is followed, including a host
other than the API origin. The scheme check applies to pinned hosts too, so a
pin can never allow a plaintext fetch.

Known properties of this reachability check:
- The vetted address IS the dialled address (issue #266 review, issue #963):
  ``_PinnedNetworkBackend.connect_tcp`` resolves a hop's host, refuses the
  connection if any answer is not globally routable, and dials one of those
  vetted addresses directly. Resolution and vetting happen per TCP connection
  with no process-global lock or ``socket.getaddrinfo`` monkeypatch, so
  concurrent downloads neither serialize across their CSV body streams nor
  park default-executor threads on a lock acquire. The request URL, TLS SNI,
  certificate verification and the Host header all stay hostname-based; only
  the dialled address is pinned.
- A resolution failure REFUSES the connection (fail closed, see
  ``_resolve_public_addresses``): the guard does not degrade to
  allow when DNS misbehaves.

Stdlib plus ``httpx``/``httpcore`` transport primitives; nothing here
streams a response body or touches disk.

SPDX-License-Identifier: MIT
"""

import asyncio
import ipaddress
import socket
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx

ALLOWED_DOWNLOAD_SCHEMES = {"https"}

ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset()


class DownloadRedirectRefusedError(Exception):
    """Raised when a log-download ``Location`` is not a public https destination.

    SSRF guard for the redirect chain: the unauthenticated follow-up fetch is
    never aimed at a non-https or non-globally-routable destination, so a
    compromised or malicious API response cannot use it to reach an internal
    service such as a cloud metadata endpoint (issue #266). Public destinations
    on any host remain reachable.
    """


def _is_public_address(address: str | int) -> bool:
    """Return whether a resolved address is a globally routable unicast address."""
    parsed = ipaddress.ip_address(address)
    return parsed.is_global and not parsed.is_multicast and not parsed.is_reserved


async def _resolve_public_addresses(host: str, port: int | None = None) -> list[Any] | None:
    """The vetted addrinfo entries for ``(host, port)``, or None when refused.

    Resolution runs off the event loop because it can block on DNS. Passing
    ``port`` through keeps the caller's port in every returned ``sockaddr``.

    Fails closed: a name that does not resolve - resolver down, NXDOMAIN,
    empty answer - is refused, not waved through. The old fail-open reading
    argued an unresolvable host cannot be connected to anyway; that argument
    holds only while this guard's resolver and httpx's answer the same
    question with the same result, and a guard that disables itself whenever
    DNS misbehaves is not a guard. The redirect can wait for a working
    resolver; the metadata endpoint cannot wait for anything.

    Returning the vetted entries (not just a bool) is what lets
    ``_PinnedNetworkBackend`` dial *these* addresses instead of resolving
    the name a second time and hoping the answer held still.
    """
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    if not infos or not all(_is_public_address(info[4][0]) for info in infos):
        return None
    return list(infos)


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Vet and dial only public addresses for each new TCP connection (issue #963).

    Resolution, vetting, and dialing happen together per connection, closing
    the DNS-rebinding window without a process-global lock or resolver patch.
    Pinned allow hosts skip resolution entirely; every other host must
    resolve to exclusively globally routable addresses, and the connection
    is opened against those vetted addresses rather than re-resolving the
    name.
    """

    def __init__(self, delegate: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._delegate = httpcore.AnyIOBackend() if delegate is None else delegate

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[tuple[Any, ...]] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host in ALLOWED_DOWNLOAD_HOSTS:
            return await self._delegate.connect_tcp(
                host, port, timeout=timeout, local_address=local_address, socket_options=socket_options
            )
        infos = await _resolve_public_addresses(host, port)
        if infos is None:
            raise DownloadRedirectRefusedError(
                f"Refusing log download redirect to https://{host}: host is not publicly routable"
            )
        return await self._dial_vetted(infos, port, timeout, local_address, socket_options)

    async def _dial_vetted(
        self,
        infos: list[Any],
        port: int,
        timeout: float | None,
        local_address: str | None,
        socket_options: Iterable[tuple[Any, ...]] | None,
    ) -> httpcore.AsyncNetworkStream:
        last_error: Exception | None = None
        for info in infos:
            try:
                return await self._delegate.connect_tcp(
                    info[4][0],
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (OSError, httpcore.NetworkError) as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[tuple[Any, ...]] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._delegate.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


class _PinnedTransport(httpx.AsyncHTTPTransport):
    """An httpx connection pool that vets and dials public IPs per TCP connection."""

    def __init__(self) -> None:
        super().__init__()
        # httpx takes no network_backend; install the pinned backend on the pool
        # before any connection is opened.
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)
        self._pool = httpcore.AsyncConnectionPool(
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            network_backend=_PinnedNetworkBackend(),
        )


class _BorrowedTransport(httpx.AsyncBaseTransport):
    """A per-download view of an owner's pool that leaves pool lifetime to the owner."""

    def __init__(self, shared: _PinnedTransport) -> None:
        self._shared = shared

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._shared.handle_async_request(request)

    async def aclose(self) -> None:
        """Per-download clients never close the shared pool."""


def _check_download_redirect_target(next_url: httpx.URL) -> None:
    """Vet one redirect hop's scheme before any request is made to it.

    Host resolution and public-address vetting happen per connection in
    ``_PinnedNetworkBackend.connect_tcp``, atomically with dialing.

    Raises:
        DownloadRedirectRefusedError: If the scheme is not in
            :data:`ALLOWED_DOWNLOAD_SCHEMES`.
    """
    if next_url.scheme not in ALLOWED_DOWNLOAD_SCHEMES:
        raise DownloadRedirectRefusedError(
            f"Refusing log download redirect to {next_url.scheme}://{next_url.host}: scheme not allowed"
        )
