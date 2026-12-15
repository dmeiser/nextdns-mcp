"""The unauthenticated redirect-chain fetch for log downloads.

The download endpoint answers with a redirect to a signed URL, and the
follow-up fetch must not carry the ``X-Api-Key`` header to a host the API
does not control: each chain is fetched with a fresh unauthenticated client
borrowing its owner's persistent, bounded connection pool, so repeated
downloads reuse eligible keep-alive connections (issue #656) without sharing
a cookie jar across concurrent downloads. Every hop is checked by
:mod:`.guard` before any request is made to it, and the pool's TCP
connections resolve, vet, and dial only globally routable addresses per
connection (issue #963).

The client carries no credentials and no default headers, so the API key
still never crosses to a redirect target. Its cookie jar is created empty
for the chain, so a ``Set-Cookie`` from one hop still reaches the next hop
of the same download and never reaches another download. The per-request
timeout comes from the resolved owner's own config snapshot, which is the
serving server's snapshot for served traffic and the caller's snapshot for
a standalone owner (issue #954).

The connection pool is owned per server, not per process: a
``RedirectClientOwner`` lives on the server's ``ServerResources`` (see
``nextdns_mcp.lifespan``), so one embedded server's shutdown closes only its
own pool. Shutdown waits for that owner's own in-flight chains to finish
streaming before closing the pool (issue #774), without holding any
process-global lock across a body stream.

SPDX-License-Identifier: MIT
"""

import asyncio
import contextvars
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import httpx

from ... import client
from ...config import ServerConfig
from ...errors import StateOwnershipError
from ...state import publish_owner, resolve_http_timeout, resolve_owner
from . import guard, stream

_MAX_DOWNLOAD_REDIRECTS = 5


class _PoolGeneration:
    """One shared pool plus the chains that borrowed it, drained on its own.

    Tracking in-flight chains per pool (rather than per owner) means a chain
    started on a replacement pool after ``aclose()`` never delays retirement
    of the pool it replaced (issue #963 review).
    """

    def __init__(self) -> None:
        self.transport = guard._PinnedTransport()
        self.in_flight = 0
        self.drained = asyncio.Event()
        self.drained.set()
        self.retirement: asyncio.Task[None] | None = None

    def chain_started(self) -> None:
        self.in_flight += 1
        self.drained.clear()

    def chain_finished(self) -> None:
        self.in_flight -= 1
        if self.in_flight == 0:
            self.drained.set()


class RedirectClientOwner:
    """Owns one persistent redirect connection pool for one explicit lifetime.

    Explicit owner for the client state that used to live in the module-global
    ``_redirect_client`` singleton (mirrors ``client.ApiClientOwner`` and
    ``tools.doh.DohClientOwner``): a server lifespan owns one owner per server
    on its ``ServerResources``, and standalone callers build their own. The
    pool is created lazily on first use and reused until :meth:`aclose`, so
    repeated downloads keep their keep-alive connection reuse per owner - and
    two owners in one process never share a pool, so one owner's shutdown
    cannot close another owner's connections.

    Every chain opened through :meth:`open_chain` gets a fresh client over
    that shared pool: no credentials or default headers, so the API key can
    never cross to a redirect target, and an isolated cookie jar per chain.
    Its timeout is taken from this owner's own config snapshot when it has
    one, falling back to the process environment for an owner built without
    one (issue #954).

    Clients are built with ``trust_env=False`` so the client never reads
    environment proxy settings at all: an ambient ``HTTPS_PROXY`` or
    ``ALL_PROXY`` must never stand between this client and the shared pool
    that resolves, vets and dials each connection (``guard._PinnedTransport``).
    httpx 0.29 ignores environment proxies once a transport is supplied
    (``allow_env_proxies = trust_env and transport is None``), and the flag is
    set regardless so the guarantee does not rest on that internal. Proxy
    egress for download redirects is not supported (see ``docs/safety.md``).
    """

    def __init__(self, config: ServerConfig | None = None) -> None:
        self.config = config
        self._generation: _PoolGeneration | None = None
        self._retiring: set[asyncio.Task[None]] = set()

    @property
    def _transport(self) -> guard._PinnedTransport | None:
        return self._generation.transport if self._generation is not None else None

    def _ensure_generation(self) -> _PoolGeneration:
        if self._generation is None:
            self._generation = _PoolGeneration()
        return self._generation

    def _get_transport(self) -> guard._PinnedTransport:
        return self._ensure_generation().transport

    def _client_for(self, transport: guard._PinnedTransport) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=guard._BorrowedTransport(transport),
            timeout=resolve_http_timeout(self.config),
            follow_redirects=False,
            trust_env=False,
        )

    def get(self) -> httpx.AsyncClient:
        """Return an unauthenticated client borrowing this owner's shared pool.

        Untracked: the returned client is not counted in the pool generation's
        in-flight total, so ``aclose()`` may close the pool while it is still in
        use. Callers that must survive an owner close must use :meth:`open_chain`.
        """
        return self._client_for(self._get_transport())

    def _chain_started(self) -> _PoolGeneration:
        generation = self._ensure_generation()
        generation.chain_started()
        return generation

    @asynccontextmanager
    async def open_chain(self) -> AsyncIterator[httpx.AsyncClient]:
        """Open one redirect chain with its own cookie jar, tracked until its body finishes."""
        generation = self._chain_started()
        try:
            async with self._client_for(generation.transport) as unauthenticated:
                yield unauthenticated
        finally:
            generation.chain_finished()

    async def _retire(self, generation: _PoolGeneration) -> None:
        await generation.drained.wait()
        await generation.transport.aclose()

    async def aclose(self) -> None:
        """Close this owner's pool after its own in-flight chains have finished.

        Waiting is scoped to the pool being closed rather than a process-global
        lock: a sibling server's active download never delays this close. The
        pool reference is detached first so a chain started during the wait
        builds a fresh pool instead of reusing the closing one. Retirement runs
        in a shielded task so cancelling a caller's wait never cancels the pool
        close, and a later ``aclose()`` still awaits any in-flight retirement.
        """
        generation = self._generation
        self._generation = None
        if generation is not None and generation.retirement is None:
            generation.retirement = asyncio.create_task(self._retire(generation))
            self._retiring.add(generation.retirement)
            generation.retirement.add_done_callback(self._retiring.discard)
        for retirement in tuple(self._retiring):
            await asyncio.shield(retirement)


_redirect_client_owner: contextvars.ContextVar[RedirectClientOwner | None] = contextvars.ContextVar(
    "nextdns_redirect_client_owner", default=None
)


def current_redirect_client_owner() -> RedirectClientOwner:
    """Return the owner of the redirect-chain client state for the current context.

    Resolution order - the shared :func:`resolve_owner`, never a hand-rolled
    one (issue #954): an owner published with :func:`redirect_client_owned`,
    then the resources of the FastMCP server serving this request, then the
    resources of the server lifespan this task runs in.

    Raises:
        StateOwnershipError: When no owner is active. Code reached outside a
            server lifespan must publish one with :func:`redirect_client_owned`.
    """
    owner = resolve_owner(
        _redirect_client_owner,
        lambda resources: resources.redirect_client,
        lambda: StateOwnershipError(
            "No redirect client owner is active in this context. Server code runs inside a server "
            "lifespan, which publishes one; standalone callers must wrap the work in "
            "`with redirects.redirect_client_owned(redirects.RedirectClientOwner()):`."
        ),
    )
    return owner


@contextmanager
def redirect_client_owned(owner: RedirectClientOwner) -> Iterator[RedirectClientOwner]:
    """Publish ``owner`` as the current context's redirect client owner for the block."""
    with publish_owner(_redirect_client_owner, owner) as published:
        yield published


async def close_redirect_client() -> None:
    """Close the current owner's redirect pool once its in-flight chains finish.

    Called by the server lifespan at shutdown (see
    :meth:`RedirectClientOwner.aclose`). The next download after a close
    builds a fresh pool with the serving server's snapshot (or from the
    process environment for a standalone caller).
    """
    await current_redirect_client_owner().aclose()


async def _follow_redirects_to_tempfile(
    next_url: httpx.URL, path: str, account_bytes: Callable[[int], None] | None = None
) -> dict[str, Any]:
    """Follow a redirect chain to the final CSV, streaming it to ``path``.

    The ``Location`` chain is fetched with a per-chain unauthenticated client
    over the owner's shared pool so the ``X-Api-Key`` header never crosses
    to a redirect target. Relative ``Location`` headers are resolved against
    the origin of the current URL. Redirects are bounded so a loop cannot
    hang the call, and every hop (the first included) is checked to be https
    on a globally routable host, so a redirect cannot aim the fetch at an
    internal or metadata service.

    Chains run concurrently with no process-global lock: each chain starts
    with an empty cookie jar, and a cookie one hop sets still reaches the
    next hop of the same download. The owner's in-flight count covers the
    whole body stream so ``aclose()`` waits for this owner's active streams.
    """
    redirects = 0
    owner = current_redirect_client_owner()
    timeout = resolve_http_timeout(owner.config)
    async with asyncio.timeout(timeout * (_MAX_DOWNLOAD_REDIRECTS + 1)):
        async with owner.open_chain() as unauthenticated:
            while True:
                guard._check_download_redirect_target(next_url)
                async with unauthenticated.stream(
                    "GET",
                    next_url,
                    headers={"Accept-Encoding": "identity"},
                    timeout=timeout,
                ) as response:
                    if response.has_redirect_location:
                        redirects += 1
                        if redirects > _MAX_DOWNLOAD_REDIRECTS:
                            raise httpx.TooManyRedirects(
                                f"Exceeded {_MAX_DOWNLOAD_REDIRECTS} redirects", request=response.request
                            )
                        next_url = response.request.url.join(response.headers["location"])
                        continue
                    return await stream._write_stream_to_tempfile(response, path, account_bytes)


async def _stream_download_to_path(
    profile_id: str, path: str, account_bytes: Callable[[int], None] | None = None
) -> dict[str, Any]:
    """Stream the log download for ``profile_id`` into ``path`` and return the payload."""
    async with (await client.get_api_client_async()).stream(
        "GET", f"/profiles/{profile_id}/logs/download", headers={"Accept-Encoding": "identity"}
    ) as initial:
        if not initial.has_redirect_location or initial.is_error:
            return await stream._write_stream_to_tempfile(initial, path, account_bytes)
        redirect_url = initial.request.url.join(initial.headers["location"])
    return await _follow_redirects_to_tempfile(redirect_url, path, account_bytes)
