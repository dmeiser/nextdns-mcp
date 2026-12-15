"""Shared resolution for explicitly owned server state (issue #642).

The server's mutable state - the API client, the probe transport, the DoH
client, the download registry, and the redirect client - belongs to a
per-server ``ServerResources`` owner (see ``nextdns_mcp.server_factory``). A state
holder is reachable from a call in three ways, and all three are explicit:

- a caller published an owner into the current context with the owning
  module's ``*_owned()`` context manager (standalone scripts and tests), or
- FastMCP is serving an MCP request: the active tool ``Context`` reads the
  lifespan of the server that owns the tool, which stays the child's own
  lifespan when the server is mounted under a parent. Outside an active
  ``Context``, every request adapter also binds a transport-level context
  (``fastmcp_request_ctx``) in the request's own task. Both carry a lifespan
  context, and the lifespan yields the server's ``ServerResources`` under
  :data:`RESOURCES_LIFESPAN_KEY`, or
- the server's own lifespan published its ``ServerResources`` into
  :data:`ambient_resources` for the callers that run inside the lifespan task
  itself.

Precedence between the channels is fixed (issue #954): an explicit
``*_owned()`` owner wins, then the resources of the server actually serving
the request, and only then the ambient lifespan. The serving request must beat
the ambient lifespan because a host can enter two server lifespans in one task
(a nested ``async with``, or a Starlette ``combined_lifespan`` mounting two
``http_app()`` instances), where the ambient var names the last-entered server
rather than the one serving the call - which is how one server's requests used
to be sent with a sibling's credentials.

There is deliberately no process-global fallback. The lifespan's own task does
not propagate context variables to request tasks, so a module-level context
var alone cannot carry per-server state into served traffic - the lifespan
context is the channel FastMCP itself provides for exactly this.

SPDX-License-Identifier: MIT
"""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Any, Protocol

from fastmcp.server.context import Context
from fastmcp.server.dependencies import fastmcp_request_ctx, get_context

from .config import ServerConfig, get_http_timeout
from .errors import StateOwnershipAttributeError, StateOwnershipError

RESOURCES_LIFESPAN_KEY = "nextdns_resources"

# The ``ServerResources`` of the server lifespan the current task runs in.
# Published once per server by ``server_lifespan`` (``nextdns_mcp.lifespan``),
# never per state holder: a single var per server cannot be overwritten by a
# sibling server's lifespan in a way that makes a served request resolve that
# sibling's clients (issue #954). Readers that serve request traffic resolve
# through :func:`request_resources` first and treat this as the last resort.
ambient_resources: ContextVar[Any | None] = ContextVar("nextdns_ambient_server_resources", default=None)


def current_server_config() -> ServerConfig | None:
    """The config of the server serving this call, or ``None`` outside a server.

    Resolution order: the resources of the FastMCP server serving the current
    request, then the resources published by a server lifespan for same-task
    callers. A served request must win when both are present: a host can enter
    two server lifespans in one task, and the ambient context then names the
    last-entered server rather than the one actually serving the call.
    Standalone callers get ``None`` and keep using the process-environment
    getters. This deliberately does not use :func:`resolve_owner`: that helper
    gives a published owner priority over the served request and raises when
    neither exists, while a config snapshot must prefer the served server and
    stay optional for standalone callers.
    """
    resources = request_resources()
    if resources is None:
        resources = ambient_resources.get()
    return resources.config if resources is not None else None


def _resources_in(lifespan_context: Any) -> Any | None:
    """The resources a lifespan context yields, if it yields ours."""
    if isinstance(lifespan_context, dict):
        return lifespan_context.get(RESOURCES_LIFESPAN_KEY)
    return None


def request_resources() -> Any | None:
    """The ``ServerResources`` of the FastMCP server serving this request.

    The active tool ``Context`` is authoritative: its lifespan context is the
    owning server's own result even when that server is mounted, where the
    transport request context belongs to the parent instead. Callers outside
    an active ``Context`` fall back to the transport request context.
    """
    context: Context | None = None
    try:
        context = get_context()
    except RuntimeError:
        pass
    if context is not None:
        resources = _resources_in(context.lifespan_context)
        if resources is not None:
            return resources

    request_ctx = fastmcp_request_ctx.get()
    if request_ctx is None:
        return None
    return _resources_in(request_ctx.lifespan_context)


def _attribute_or_none[OwnerT](resources: Any, attribute: Callable[[Any], OwnerT]) -> OwnerT | None:
    """``attribute(resources)`` when a channel resolved resources, otherwise ``None``."""
    return attribute(resources) if resources is not None else None


def resolve_owner[OwnerT](
    var: ContextVar[OwnerT | None], attribute: Callable[[Any], OwnerT], error: Callable[[], Exception]
) -> OwnerT:
    """The explicitly owned state holder for the current context (issue #804).

    The one resolution every state holder shares, in the order the module
    docstring fixes: an owner published into ``var`` by the owning module's
    ``*_owned()`` context manager takes precedence, then
    ``attribute(resources)`` of the FastMCP server serving this request, then
    the same attribute of :data:`ambient_resources` for callers running inside
    a server lifespan's own task. The lifespan never publishes into ``var``,
    so a sibling server entered in the same task cannot make this call resolve
    that sibling's owner (issue #954). An accessor instead of a string keeps
    the owner type tied to the resources field it comes from; a typo is then a
    typing error rather than an attribute lookup that silently bypasses the
    generic. An absent owner raises the caller's ``error()`` - built only on
    the failure path, so successful per-call resolutions allocate nothing, and
    each holder keeps its exact failure type and message.
    """
    owned = var.get(None)
    if owned is None:
        owned = _attribute_or_none(request_resources(), attribute)
    if owned is None:
        owned = _attribute_or_none(ambient_resources.get(), attribute)
    if owned is None:
        raise error()
    return owned


@contextmanager
def publish_owner[OwnerT](var: ContextVar[OwnerT | None], owner: OwnerT) -> Iterator[OwnerT]:
    """Publish ``owner`` into ``var`` for the block, restoring the previous owner on exit."""
    token = var.set(owner)
    try:
        yield owner
    finally:
        var.reset(token)


class SupportsAclose(Protocol):
    """The close contract every lazily owned async client implements."""

    async def aclose(self) -> None: ...


class LazyAsyncClientOwner[ClientT: SupportsAclose]:
    """One async client built on first use and cleared before it is closed.

    The shared lifecycle behind the per-server state holders (issue #1053): an
    owner keeps a single client slot, creates its client lazily through the
    factory it is given, and :meth:`aclose` takes the slot and empties it
    *before* closing what it held, so a second close is a no-op and a later
    :meth:`get` builds a fresh client (an adopted or a newly built one). The
    config snapshot each holder is created with stays on the owner and is
    handed to the factory on every rebuild; what creation means - an
    authenticated API client, an ACL-free probe, a DoH transport - stays with
    the holder that owns it, so two owners in one process never share a
    client and one owner's shutdown cannot close another's connections.
    """

    def __init__(
        self,
        factory: Callable[[ServerConfig | None], ClientT],
        config: ServerConfig | None = None,
        client: ClientT | None = None,
    ) -> None:
        self.config = config
        self._factory = factory
        self._client: ClientT | None = client
        self._build_lock = asyncio.Lock()
        self._pending_builds: set[asyncio.Task[ClientT]] = set()

    def get(self) -> ClientT:
        """Return this owner's client, creating it on first use (synchronously).

        A warm slot is always returned: a pending build cannot race a read, only
        a competing build, so this refuses nothing once the owner holds a client.

        Raises:
            StateOwnershipError: When the slot is empty and an async build is
                pending on this owner. A synchronous build then would put the
                factory's blocking ``NEXTDNS_API_KEY_FILE`` read back on the
                calling thread, and the pending build would later overwrite the
                slot and orphan this client, so no :meth:`aclose` could ever close
                it. Async code calls :meth:`get_async` instead.
        """
        if self._client is None and self._pending_builds:
            raise StateOwnershipError(
                "An async client build is in flight on this owner; call get_async() instead of get()."
            )
        if self._client is None:
            self._client = self._factory(self.config)
        return self._client

    async def get_async(self) -> ClientT:
        """Return this owner's client, building it off the event loop on first use.

        The factory reads a file-backed ``NEXTDNS_API_KEY_FILE`` synchronously, so
        the build runs in a worker thread - and a worker thread cannot be
        interrupted. The build therefore runs as its own shielded task instead of
        inline in the caller: cancelling a caller stops that caller and never
        abandons a build mid-flight, so what the thread produced is stored and can
        still be closed. The build is registered in :attr:`_pending_builds`
        synchronously, before this coroutine yields, so a close scheduled in the
        same event-loop turn as this call can see it and synchronize; :meth:`aclose`
        waits for pending builds before it detaches the slot, so it can never
        return ahead of a client a build is about to store. That pending set is
        also what :meth:`get` checks, so a sync caller cannot build a second client
        into the same slot while a build runs.
        """
        task = asyncio.create_task(self._build_under_lock())
        self._pending_builds.add(task)
        task.add_done_callback(self._pending_builds.discard)
        return await asyncio.shield(task)

    async def _build_under_lock(self) -> ClientT:
        """Build once under the owner's build lock and hand the client to the slot."""
        async with self._build_lock:
            if self._client is None:
                self._client = await self._build_off_loop()
            return self._client

    async def _build_off_loop(self) -> ClientT:
        """Run one factory call in a worker thread, keeping its call shape."""
        return await asyncio.to_thread(self._factory, self.config)

    def _detach_client(self) -> ClientT | None:
        """Take this owner's client slot and clear it, so a later :meth:`get` rebuilds."""
        client = self._client
        self._client = None
        return client

    async def aclose(self) -> None:
        """Close this owner's client if one exists; the next :meth:`get` rebuilds.

        Waits for every build registered at the moment of the close - the snapshot
        is taken once, so an unbroken stream of getters cannot hold shutdown open.
        A build that was registered but has not been scheduled yet holds neither the
        build lock nor a client, so detaching the slot then would miss a client
        landing a moment later: open, and owned by an owner already shut down. A
        build that failed leaves nothing to close, and its error belongs to whoever
        awaited it, not to this close.
        """
        for task in tuple(self._pending_builds):
            with suppress(Exception):
                await asyncio.shield(task)
        async with self._build_lock:
            client = self._detach_client()
        if client is not None:
            await client.aclose()


def resolve_http_timeout(config: ServerConfig | None) -> float:
    """The HTTP timeout for ``config``, or the process environment when there is none.

    The one snapshot-versus-environment selection for clients built from an
    owner's own config snapshot (issue #1053): a server-owned holder uses its
    creation-time snapshot, a standalone holder keeps reading the process
    environment at creation.
    """
    return config.http_timeout if config is not None else get_http_timeout()


def resolve_state_attribute[ValueT](accessor: Callable[[], ValueT], name: str, module_name: str) -> ValueT:
    """Resolve one owned-state compatibility attribute so the module stays introspectable.

    ``accessor`` is the explicit ``get_*()`` accessor. With no active owner it
    raises :class:`StateOwnershipError`, which a module ``__getattr__`` shim would
    let escape ``hasattr()`` and ``getattr(module, name, default)``. Reporting that
    failure as :class:`StateOwnershipAttributeError` keeps a plain attribute read
    loud while a probe gets ``False`` or its default; nothing is constructed on
    that path. The explicit accessor keeps its own exception type.
    """
    try:
        return accessor()
    except StateOwnershipError as err:
        raise StateOwnershipAttributeError(f"module {module_name!r} has no attribute {name!r}: {err}") from err
