"""SSRF vetting of the log-download redirect chain and per-connection dialing.

The follow-up fetch is unauthenticated, so a ``Location`` from the API
response is checked before any request is made to it: a hop is refused when
its scheme is not https, or when its host resolves to a non-globally-routable
address (loopback, private, link-local and unique-local ranges, which is what
covers 127.0.0.1, 10/8-style ranges and the 169.254.169.254 metadata
endpoint). Any other public https destination is followed, including a host
other than the API origin. The scheme check applies to pinned hosts too, so a
pin can never allow a plaintext fetch.

Known properties of this reachability check:
- The vetted address IS the dialled address:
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
import ssl
from collections.abc import Coroutine, Iterable
from typing import Any, cast

import httpcore
import httpx

ALLOWED_DOWNLOAD_SCHEMES = {"https"}

ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset()

_DIAL_STAGGER_SECONDS = 0.25


class DownloadRedirectRefusedError(Exception):
    """Raised when a log-download ``Location`` is not a public https destination.

    SSRF guard for the redirect chain: the unauthenticated follow-up fetch is
    never aimed at a non-https or non-globally-routable destination, so a
    compromised or malicious API response cannot use it to reach an internal
    service such as a cloud metadata endpoint. Public destinations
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


async def _harvest_dials(
    done: set[asyncio.Task[httpcore.AsyncNetworkStream | Exception]],
) -> tuple[httpcore.AsyncNetworkStream | None, Exception | None]:
    """Return the first connected stream in ``done``, closing any surplus ones."""
    streams: list[httpcore.AsyncNetworkStream] = []
    last_error: Exception | None = None
    for finished in done:
        result = finished.result()
        if isinstance(result, Exception):
            last_error = result
        else:
            streams.append(result)
    try:
        await _close_streams(streams[1:])
    except BaseException:
        await _close_streams(streams[:1])
        raise
    return (streams[0] if streams else None), last_error


async def _close_streams(streams: Iterable[httpcore.AsyncNetworkStream]) -> None:
    """Close every stream in the batch, finishing the batch even if cancelled."""
    batch = list(streams)
    if not batch:
        return
    await _run_cleanup(_close_all(batch))


async def _close_all(streams: list[httpcore.AsyncNetworkStream]) -> None:
    """Close a batch of streams concurrently."""
    async with asyncio.TaskGroup() as group:
        for stream in streams:
            group.create_task(stream.aclose())


async def _run_cleanup(cleanup: Coroutine[Any, Any, None]) -> None:
    """Run a cleanup coroutine to completion before propagating caller cancellation."""
    task = asyncio.create_task(cleanup)
    try:
        await asyncio.shield(task)
    except BaseException:
        if not task.done():
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)
        raise


async def _cancel_pending(tasks: set[asyncio.Task[httpcore.AsyncNetworkStream | Exception]]) -> None:
    """Cancel running dials and close any stream from an already-finished task."""
    for task in tasks:
        if not task.done():
            task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    await _close_streams(result for result in results if isinstance(result, httpcore.AsyncNetworkStream))


async def _abort_dials(
    pending: set[asyncio.Task[httpcore.AsyncNetworkStream | Exception]],
    winner: httpcore.AsyncNetworkStream | None,
) -> None:
    """Clean up every acquired stream when a connect never returns one."""
    if winner is None:
        await _cancel_pending(pending)
        return
    await _run_cleanup(_abort_all(pending, winner))


async def _abort_all(
    pending: set[asyncio.Task[httpcore.AsyncNetworkStream | Exception]],
    winner: httpcore.AsyncNetworkStream,
) -> None:
    """Cancel remaining dials and close the selected stream."""
    await _cancel_pending(pending)
    await winner.aclose()


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Vet and dial only public addresses for each new TCP connection.

    Resolution, vetting, and dialing happen together per connection, closing
    the DNS-rebinding window without a process-global lock or resolver patch.
    Pinned allow hosts skip resolution entirely; every other host must
    resolve to exclusively globally routable addresses, and the connection
    is opened against those vetted addresses rather than re-resolving the
    name.
    """

    def __init__(self, delegate: httpcore.AsyncNetworkBackend | None = None) -> None:
        # ty unions httpcore's conditional AnyIOBackend export with its anyio-less
        # fallback stub; anyio is a locked runtime dependency, so the cast pins the
        # real backend the base-class interface describes.
        self._delegate: httpcore.AsyncNetworkBackend = cast(
            httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend() if delegate is None else delegate
        )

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
        """Dial vetted addresses with a short stagger inside one connect budget.

        An immediate refusal (including ``ConnectTimeout``) moves straight to the
        next address; a stalled first dial starts the next address after
        ``_DIAL_STAGGER_SECONDS`` so one blackholed address cannot consume the
        whole timeout before a reachable alternate is tried.
        """
        addresses = list(dict.fromkeys(info[4][0] for info in infos))
        try:
            async with asyncio.timeout(timeout):
                return await self._dial_staggered(addresses, port, timeout, local_address, socket_options)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"Timed out connecting to {addresses!r}") from exc

    async def _dial_staggered(
        self,
        addresses: list[str],
        port: int,
        timeout: float | None,
        local_address: str | None,
        socket_options: Iterable[tuple[Any, ...]] | None,
    ) -> httpcore.AsyncNetworkStream:
        pending = {asyncio.create_task(self._dial_address(addresses[0], port, timeout, local_address, socket_options))}
        winner: httpcore.AsyncNetworkStream | None = None
        try:
            for address in addresses[1:]:
                done, _ = await asyncio.wait(
                    pending, timeout=_DIAL_STAGGER_SECONDS, return_when=asyncio.FIRST_COMPLETED
                )
                pending.difference_update(done)
                stream, _ = await _harvest_dials(done)
                if stream is not None:
                    winner = stream
                    break
                pending.add(
                    asyncio.create_task(self._dial_address(address, port, timeout, local_address, socket_options))
                )
            if winner is None:
                winner = await self._drain_dials(pending)
            await _cancel_pending(pending)
            return winner
        except BaseException:
            await _abort_dials(pending, winner)
            raise

    @staticmethod
    async def _drain_dials(
        pending: set[asyncio.Task[httpcore.AsyncNetworkStream | Exception]],
    ) -> httpcore.AsyncNetworkStream:
        last_error: Exception | None = None
        while pending:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            pending.difference_update(done)
            stream, error = await _harvest_dials(done)
            last_error = error or last_error
            if stream is not None:
                return stream
        if last_error is None:
            raise httpcore.ConnectError("No vetted address could be dialed")
        raise last_error

    async def _dial_address(
        self,
        address: str,
        port: int,
        timeout: float | None,
        local_address: str | None,
        socket_options: Iterable[tuple[Any, ...]] | None,
    ) -> httpcore.AsyncNetworkStream | Exception:
        """Dial one vetted address, returning retryable connect failures as values."""
        try:
            return await self._delegate.connect_tcp(
                address,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
        except (OSError, httpcore.NetworkError, httpcore.ConnectTimeout) as exc:
            return exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[tuple[Any, ...]] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._delegate.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


class PinnedTransport(httpx.AsyncHTTPTransport):
    """An httpx connection pool that vets and dials public IPs per TCP connection."""

    def __init__(self) -> None:
        super().__init__()
        # httpx takes no network_backend; rebuild its pool with the pinned
        # backend before any connection is opened, using stdlib default TLS
        # roots (honoring SSL_CERT_FILE / SSL_CERT_DIR) and idle expiry.
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)
        ssl_context = ssl.create_default_context()
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=_PinnedNetworkBackend(),
        )


class BorrowedTransport(httpx.AsyncBaseTransport):
    """A per-download view of an owner's pool that leaves pool lifetime to the owner."""

    def __init__(self, shared: PinnedTransport) -> None:
        self._shared = shared

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._shared.handle_async_request(request)

    async def aclose(self) -> None:
        """Per-download clients never close the shared pool."""


def check_download_redirect_target(next_url: httpx.URL) -> None:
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
