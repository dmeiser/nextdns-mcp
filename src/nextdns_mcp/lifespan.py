"""Server lifespan and the per-server state it owns.

``create_mcp_server`` (``nextdns_mcp.server_factory``) registers one
``ServerResources`` — the API client owner, probe transport owner, DoH
client owner, download registry, and redirect client owner — to each
``FastMCP`` instance (in :data:`_server_resources`, a weak-key registry, so
the state never hangs off the third-party object and is reachable exactly as
long as the server that owns it) and hands ``server_lifespan`` to FastMCP as the
server's lifespan. The lifespan publishes the resources two ways, both
explicit: as the one ambient owner of the current task (:data:`state.ambient_resources`),
and into the lifespan context FastMCP hands every request this server serves
(issue #642). It never publishes the per-holder owner context vars: those
belong to a caller's explicit ``*_owned()`` override, and a lifespan writing
them made a second server entered in the same task answer a first server's
requests with the second server's clients (issue #954). Shutdown releases
everything the server owns through ``ServerResources.aclose()``, which attempts
every close even when one fails (issue #774).

This module has no dependency on the optional ``generative`` module: the
lazily-started Pyodide/Deno sandbox subprocess (issue #408) is stopped by
``PrefabGenerativeUI.lifespan()``, which FastMCP unwinds before this
lifespan, and one server's shutdown no longer reaches into its siblings'
sandboxes (issue #542).

SPDX-License-Identifier: MIT
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any
from weakref import WeakKeyDictionary

from fastmcp import FastMCP

from .client import ApiClientOwner, ProbeClientOwner
from .config import ServerConfig
from .state import RESOURCES_LIFESPAN_KEY, ambient_resources
from .tools.doh import DohClientOwner
from .tools.logs import (
    DownloadRegistry,
    RedirectClientOwner,
    settle_task,
)

logger = logging.getLogger(__name__)


async def _cleanup_downloads(registry: DownloadRegistry, absorbed: list[bool]) -> None:
    """Reclaim tracked CSVs off the loop, even if shutdown is cancelled.

    A plain ``await asyncio.to_thread(...)`` hands the cleanup to the pool but
    abandons it when the shutdown task is cancelled before the worker starts.
    Settling the worker first keeps the reclaim exact. The absorbed flag is
    recorded by ``settle_task`` at the moment it absorbs a cancellation, so a
    worker failure on the same path cannot lose the flag. It is reported to
    the caller instead of raised here: an ``AsyncExitStack`` keeps only the
    last callback exception, so another close failing after this one would
    otherwise hide the cancellation.
    """
    cleanup = asyncio.ensure_future(asyncio.to_thread(registry.cleanup))
    await settle_task(cleanup, absorbed)


class ServerResources:
    """One server instance's explicitly owned state.

    Owns the immutable configuration snapshot, API client owner, probe
    transport owner, DoH client owner, download registry, and redirect client
    owner a server serves: the state that used to live in process-global
    module singletons any caller could reach. Every client and download
    consumer reads the snapshot this server was created with rather than the
    process environment. ``create_mcp_server()`` builds one per ``FastMCP``
    instance and registers it for that instance in the weak-key registry, so two embedded servers never
    read or reset each other's state. :meth:`aclose` closes the clients and
    reclaims the downloads - one server's shutdown cannot reach into a
    sibling server's connections or tracked CSVs.
    """

    def __init__(self, config: ServerConfig | None = None) -> None:
        snapshot = config if config is not None else ServerConfig.from_env()
        self.config = snapshot
        self.api_client = ApiClientOwner(config=snapshot)
        self.probe_client = ProbeClientOwner(config=snapshot)
        self.doh_client = DohClientOwner(config=snapshot)
        self.downloads = DownloadRegistry()
        self.redirect_client = RedirectClientOwner(config=snapshot)

    async def aclose(self) -> None:
        """Release everything this server owns, attempting every step.

        Matches the shutdown order the lifespan has always used - API client,
        probe transport, DoH client, downloads, redirect client - but every
        close is pushed onto an ``AsyncExitStack``, so a close that raises
        cannot skip the ones after it: the stack runs every callback and
        re-raises the failure only after the last one has run. Never leave
        this server's tracked CSVs behind because an unrelated client close
        failed (issue #774).
        """
        absorbed: list[bool] = []
        try:
            async with AsyncExitStack() as stack:
                stack.push_async_callback(self.redirect_client.aclose)
                stack.push_async_callback(_cleanup_downloads, self.downloads, absorbed)
                stack.push_async_callback(self.doh_client.aclose)
                stack.push_async_callback(self.probe_client.aclose)
                stack.push_async_callback(self.api_client.aclose)
        except asyncio.CancelledError:
            raise
        except BaseException:
            # Log before deferred cancellation reduces this failure to __context__, which asyncio suppresses
            # (issue #774). Close callbacks can also raise interrupts, so Exception would be too narrow.
            logger.exception("Releasing server resources failed during shutdown")
            raise
        finally:
            # Deliver cancellation only after every close, so a later callback failure cannot replace it.
            if any(absorbed):
                raise asyncio.CancelledError()


_server_resources: WeakKeyDictionary[FastMCP, ServerResources] = WeakKeyDictionary()


def register_server_resources(mcp: FastMCP, resources: ServerResources) -> None:
    """Record that ``mcp`` owns ``resources`` for as long as ``mcp`` lives.

    Called once per server by ``create_mcp_server``; :func:`server_resources`
    is how the lifespan reads it back.
    """
    _server_resources[mcp] = resources


def server_resources(mcp: FastMCP) -> ServerResources:
    """The resources registered for this FastMCP instance at creation.

    Raises:
        RuntimeError: When no resources are registered for the instance -
            every server this package creates registers them in
            ``create_mcp_server``.
    """
    resources = _server_resources.get(mcp)
    if resources is None:
        raise RuntimeError("No nextdns_mcp ServerResources registered for this FastMCP instance")
    return resources


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    """Manage server lifespan: own the server's state explicitly, release it on shutdown.

    Own the state THIS server hands out: the API client, probe transport, DoH
    client, download registry, and redirect client registered for the instance
    by ``create_mcp_server``. The
    lifespan publishes them two ways, both explicit: as this task's one
    ambient :class:`ServerResources` for callers that run inside the lifespan
    itself, and into the lifespan context FastMCP hands every request this
    server serves (issue #642: the lifespan task does not propagate context
    variables into request tasks, so the lifespan context is the only channel
    served traffic can resolve owners through). A second embedded server owns
    its own resources, so one server's shutdown closes only its own clients
    and reclaims only its own downloads (issues #277, #642). The state used to
    be process-global singletons that every embedded server's lifespan emptied
    or closed, killing a live sibling's connections and deleting its tracked
    CSVs mid-read.

    The publication is one var for the whole ``ServerResources``, never the
    five per-holder ``*_owned()`` vars (issue #954): a nested or combined
    lifespan then cannot overwrite the explicit override a caller published,
    and a request served by this server resolves this server's owners through
    the lifespan context even while a sibling's lifespan is also entered in
    the same task.
    """
    resources = server_resources(server)
    token = ambient_resources.set(resources)
    try:
        yield {RESOURCES_LIFESPAN_KEY: resources}
    finally:
        try:
            await resources.aclose()
        finally:
            ambient_resources.reset(token)
