"""Bind test doubles as the serving server's resources (the request channel).

Tool code resolves its API client, download registry, and redirect pool from
the ``ServerResources`` of the serving request - the same channel a server
lifespan uses - so a test outside any lifespan binds one the same way,
instead of publishing per-state context variables that no longer exist.

SPDX-License-Identifier: MIT
"""

from collections.abc import Generator
from contextlib import contextmanager

from fastmcp.server.dependencies import fastmcp_request_ctx

from nextdns_mcp.config import RESOURCES_LIFESPAN_KEY
from nextdns_mcp.resources import ServerResources


class _BoundRequest:
    """Stands in for FastMCP's request context so ``request_resources()`` binds."""

    def __init__(self, lifespan_context: dict[object, object]) -> None:
        self.lifespan_context = lifespan_context


@contextmanager
def serving(resources: ServerResources) -> Generator[ServerResources, None, None]:
    """Publish ``resources`` as the serving server's resources for the block.

    Yields the bound resources so the test can reach them (and their owners)
    after the block. The binding is withdrawn on exit, so a client created in
    one test can never leak into the next - exactly what the per-state
    publisher context variables used to guarantee.
    """
    token = fastmcp_request_ctx.set(_BoundRequest({RESOURCES_LIFESPAN_KEY: resources}))  # type: ignore[arg-type]
    try:
        yield resources
    finally:
        fastmcp_request_ctx.reset(token)
