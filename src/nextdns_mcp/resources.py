"""Per-server resources and FastMCP server lifespan (ADR 0004).

Every per-server mutable dependency lives on ``ServerResources``, created once
per ``FastMCP`` instance and published under one key in the lifespan context
(``Context.lifespan_context`` for tool calls, transport ``lifespan_context`` for
non-tool HTTP routes). No module ``__getattr__`` shims or ambient resource
context variables are used.

The two client owners this module builds (API, probe) come from ``clients``;
the three tool-owned dependencies (DoH client, download registry, redirect
pool) are injected by the composition layer - ``server_factory`` builds them
from ``tools`` - so this module never imports the feature layer it sits beside.

SPDX-License-Identifier: MIT
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from fastmcp import FastMCP

from .clients import ApiClientOwner, ProbeClientOwner
from .config import (
    RESOURCES_LIFESPAN_KEY as RESOURCES_LIFESPAN_KEY,
)
from .config import ServerConfig
from .config import current_server_config as current_server_config
from .config import request_resources as request_resources
from .utils import settle_task

if TYPE_CHECKING:
    from .tools.doh import DohClientOwner
    from .tools.logs import DownloadRegistry, RedirectClientOwner

__all__ = [
    "RESOURCES_LIFESPAN_KEY",
    "ServerResources",
    "current_server_config",
    "register_server_resources",
    "request_resources",
    "server_lifespan",
    "server_resources",
]

logger = logging.getLogger(__name__)


async def _cleanup_downloads(registry: Any, absorbed: list[bool]) -> None:
    """Reclaim tracked CSVs off the loop, even if shutdown is cancelled.

    ``settle_task`` records absorbed cancellations into ``absorbed`` so a later
    failure or cancellation does not skip the remaining close callbacks.
    """
    cleanup = asyncio.ensure_future(asyncio.to_thread(registry.cleanup))
    await settle_task(cleanup, absorbed)


class ServerResources:
    """One server instance's explicitly owned mutable dependencies and immutable config."""

    def __init__(
        self,
        config: ServerConfig | None = None,
        *,
        api_client: ApiClientOwner | None = None,
        probe_client: ProbeClientOwner | None = None,
        doh_client_owner: "DohClientOwner | None" = None,
        downloads: "DownloadRegistry | None" = None,
        redirect_client_owner: "RedirectClientOwner | None" = None,
    ) -> None:
        snapshot = config if config is not None else ServerConfig.from_env()
        self.config = snapshot
        self.api_client = api_client if api_client is not None else ApiClientOwner(config=snapshot)
        self.probe_client = probe_client if probe_client is not None else ProbeClientOwner(config=snapshot)
        self.doh_client = doh_client_owner
        self.downloads = downloads
        self.redirect_client = redirect_client_owner
        self.call_log_middleware: Any = None

    async def aclose(self) -> None:
        """Release everything this server owns via ``AsyncExitStack``, attempting every close.

        Redirect clients close last after in-flight redirect chains drain and
        downloads finish reclaiming; only this instance's clients, registries,
        and downloads are touched. Dependencies this instance was built without
        (``None``) have nothing to close.
        """
        absorbed: list[bool] = []
        try:
            async with AsyncExitStack() as stack:
                if self.call_log_middleware is not None:
                    stack.push_async_callback(self.call_log_middleware.aclose)
                if self.redirect_client is not None:
                    stack.push_async_callback(self.redirect_client.aclose)
                if self.downloads is not None:
                    stack.push_async_callback(_cleanup_downloads, self.downloads, absorbed)
                if self.doh_client is not None:
                    stack.push_async_callback(self.doh_client.aclose)
                stack.push_async_callback(self.probe_client.aclose)
                stack.push_async_callback(self.api_client.aclose)
        except asyncio.CancelledError:
            raise
        except BaseException:
            logger.exception("Releasing server resources failed during shutdown")
            raise
        finally:
            if any(absorbed):
                raise asyncio.CancelledError


_server_resources: WeakKeyDictionary[Any, ServerResources] = WeakKeyDictionary()


def register_server_resources(mcp: Any, resources: ServerResources) -> None:
    """Record that ``mcp`` owns ``resources`` for as long as ``mcp`` lives."""
    _server_resources[mcp] = resources


def server_resources(mcp: Any) -> ServerResources:
    """The ``ServerResources`` registered for this ``FastMCP`` instance at creation."""
    resources = _server_resources.get(mcp)
    if resources is None:
        raise RuntimeError("No nextdns_mcp ServerResources registered for this FastMCP instance")
    return resources


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncGenerator[dict[str, Any]]:
    """Yield this server's resources into ``Context.lifespan_context`` and close them on exit."""
    resources = server_resources(server)
    try:
        yield {RESOURCES_LIFESPAN_KEY: resources}
    finally:
        await resources.aclose()
