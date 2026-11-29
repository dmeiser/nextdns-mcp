"""Server lifespan and the per-server state it owns.

``create_mcp_server`` (``nextdns_mcp.openapi``) registers one
``ServerResources`` — the API client owner, probe transport owner, DoH
client owner, download registry, and redirect client owner — to each
``FastMCP`` instance (in :data:`_server_resources`, a weak-key registry, so
the state never hangs off the third-party object and is reachable exactly as
long as the server that owns it) and hands ``server_lifespan`` to FastMCP as the
server's lifespan. The lifespan publishes the resources two ways, both
explicit: into each module's owner context var for same-task callers, and
into the lifespan context FastMCP hands every request this server serves
(issue #642). Shutdown releases everything the server owns through
``ServerResources.aclose()``, which attempts every close even when one
fails (issue #774).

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

from .client import ApiClientOwner, ProbeClientOwner, api_client_owner
from .config import ServerConfig
from .state import RESOURCES_LIFESPAN_KEY, server_config
from .tools.doh import DohClientOwner, doh_client_owner
from .tools.logs import (
    DownloadRegistry,
    RedirectClientOwner,
    _redirect_client_owner,
    download_registry,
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
        self.probe_client = ProbeClientOwner()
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
                # Reclaiming tracked CSVs unlinks files that can be hundreds of
                # megabytes; shutdown pushes that work to a worker thread and
                # settles it even if cancellation lands mid-unwind.
                stack.push_async_callback(_cleanup_downloads, self.downloads, absorbed)
                stack.push_async_callback(self.doh_client.aclose)
                stack.push_async_callback(self.probe_client.aclose)
                stack.push_async_callback(self.api_client.aclose)
        except asyncio.CancelledError:
            raise
        except BaseException:
            # An absorbed cancellation is re-raised below and would reduce a
            # genuine close failure to __context__, which asyncio suppresses.
            # Record the failure before that happens (issue #774). BaseException,
            # not Exception: an interrupt raised by a close callback is also
            # replaced by the CancelledError below.
            logger.exception("Releasing server resources failed during shutdown")
            raise
        finally:
            # Every close has been attempted. Only now deliver the cancellation,
            # so a later callback's exception cannot replace it, and an
            # AsyncExitStack re-raise cannot skip this path either.
            if any(absorbed):
                raise asyncio.CancelledError()


# The state each server this package creates owns, keyed on the server itself.
# Keyed WEAKLY on purpose: the package keeps no strong handle on a server's
# resources, so an embedded server that goes out of scope takes its clients and
# its download registry with it instead of parking them for the life of the
# process. The alternative - hanging the resources on the ``FastMCP`` object as
# a private attribute of ours - widened a third-party class, and that is what
# this registry replaces.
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
    lifespan publishes them two ways, both explicit: into each module's owner
    context var for same-task callers, and into the lifespan context FastMCP
    hands every request this server serves (issue #642: the lifespan task
    does not propagate context variables into request tasks, so the lifespan
    context is the only channel served traffic can resolve owners through).
    A second embedded server owns its own resources, so one server's shutdown
    closes only its own clients and reclaims only its own downloads
    (issues #277, #642). The state used to be process-global singletons that
    every embedded server's lifespan emptied or closed, killing a live
    sibling's connections and deleting its tracked CSVs mid-read.
    """
    resources = server_resources(server)
    api_token = api_client_owner.set(resources.api_client)
    doh_token = doh_client_owner.set(resources.doh_client)
    registry_token = download_registry.set(resources.downloads)
    redirect_token = _redirect_client_owner.set(resources.redirect_client)
    config_token = server_config.set(resources.config)
    try:
        yield {RESOURCES_LIFESPAN_KEY: resources}
    finally:
        try:
            await resources.aclose()
        finally:
            _redirect_client_owner.reset(redirect_token)
            download_registry.reset(registry_token)
            doh_client_owner.reset(doh_token)
            api_client_owner.reset(api_token)
            server_config.reset(config_token)
