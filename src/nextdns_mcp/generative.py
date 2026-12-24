"""FastMCP GenerativeUI provider with NextDNS compatibility and sizing guards.

The pure input and wire-tree validation this provider depends on lives in
``generative_validation`` (FastMCP-free); this module owns the provider, its
renderer resource, the sandbox worker pool lifecycle, and the tool factories.

SPDX-License-Identifier: MIT
"""

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any, cast

import prefab_ui.generative as prefab_generative
from fastmcp.apps.config import AppConfig, ResourceCSP, app_config_to_meta_dict
from fastmcp.resources.base import Resource
from fastmcp.server.providers.base import Provider
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.mime import UI_MIME_TYPE
from mcp.types import ToolAnnotations
from prefab_ui.app import PrefabApp
from pydantic import AnyUrl

from .catalog import generative_ui_content_tool_names, generative_ui_data_tool_names
from .chart_ui import rendered_app
from .config import is_read_only
from .constants import MAX_RESULT_BYTES, RENDERER_RESOURCE_URI
from .errors import ErrorCode, error_payload
from .generative_sandbox import (
    EXECUTION_TIMEOUT,
    SANDBOX_START_TIMEOUT,
    DenoPyodideSandbox,
    ResultTooLarge,
    SandboxFailure,
)
from .generative_validation import (
    CHART_PLACEMENT_NOTE,
    GENERATE_DOC,
    SANDBOX_PRELUDE,
    byte_limit_message,
    result_size_bytes,
    validate_generated_tree,
    validated_payload,
)
from .payload import code_sha256
from .renderer_resource import bundled_renderer_csp, bundled_renderer_html
from .typed_error_tool import TypedArgumentTool

logger = logging.getLogger(__name__)

# Each render owns a worker; its permit must cover the blocking reap so this
# bounds concurrent renders (issue #793). Idle pre-started workers wait outside
# the semaphore, so peak live Deno subprocesses per provider is
# WORKER_POOL_SIZE + MAX_CONCURRENT_SANDBOXES (issue #996).
MAX_CONCURRENT_SANDBOXES = 2
# Pre-started, never-executed workers keep the Deno/Pyodide cold start off the
# render path; each is still discarded after one render (issue #996).
WORKER_POOL_SIZE = MAX_CONCURRENT_SANDBOXES


def _build_renderer_resource(csp: ResourceCSP) -> Resource:
    """Build the lazily read renderer HTML resource the generative tool points at.

    Published at ``RENDERER_RESOURCE_URI``, the URI the composite app tools
    advertise too: upstream's ``prefab_generative.RESOURCE_URI`` resolves to a
    second URI over a byte-identical copy of this document, so a host that
    rendered a composite result and a generated result transferred the same
    multi-megabytes twice, with no URI its cache could deduplicate. Reading
    stays lazy and memoized in ``renderer_resource``, so a provider that is
    never read never touches the multi-megabyte bundle.
    """
    resource_config = AppConfig(csp=csp)
    return Resource.from_function(
        bundled_renderer_html,
        # RENDERER_RESOURCE_URI is the bare string this package declares, and
        # FunctionResource.uri is typed AnyUrl; pydantic coerces the string, so
        # the constructor would accept it as-is. Written as AnyUrl to keep that
        # coercion in the source instead of suppressing the report for it.
        uri=AnyUrl(RENDERER_RESOURCE_URI),
        name="Prefab Generative Renderer",
        mime_type=UI_MIME_TYPE,
        meta={"ui": app_config_to_meta_dict(resource_config)},
    )


async def _start_within_budget(worker: DenoPyodideSandbox) -> None:
    """Cold-start the worker on its own budget so Pyodide boot cannot eat EXECUTION_TIMEOUT (#541)."""
    try:
        await asyncio.wait_for(worker.start(), timeout=SANDBOX_START_TIMEOUT)
    except TimeoutError:
        logger.warning("Generative UI sandbox cold start exceeded %ss; the worker was discarded", SANDBOX_START_TIMEOUT)
        raise TimeoutError(f"Pyodide sandbox cold start exceeded {SANDBOX_START_TIMEOUT}s") from None


def _worker_stop_task(worker: DenoPyodideSandbox) -> asyncio.Task[None] | None:
    """Start one blocking reap off the event loop, or ``None`` when the worker is fully stopped.

    A closed sandbox whose reap already finished has nothing left to take, which
    is the state ``DenoPyodideSandbox.run`` leaves behind in its ``finally`` — a
    second offload there would only re-take an empty slot. A closed sandbox with
    a reap still in flight must still be stopped: ``stop()`` is what waits on the
    in-flight reap, so skipping it returns teardown over a live subprocess (#996).
    """
    if worker.closed and worker.reap_finished:
        return None
    return asyncio.create_task(asyncio.to_thread(worker.stop))


async def _await_worker_stop(stop_task: asyncio.Task[None]) -> bool:
    """Wait uninterruptibly for one stop task and log any failure; return whether cancelled.

    A task the loop cancelled on shutdown counts as cancelled rather than
    failed: ``Task.exception()`` raises for it, and letting that escape would
    abort the sweep part-way and abandon the reaps already started (#996).
    """
    cancelled = await _await_uninterruptibly(stop_task)
    if stop_task.cancelled():
        return True
    error = stop_task.exception()
    if error is not None:
        logger.warning("Failed to stop the Generative UI sandbox subprocess", exc_info=error)
    return cancelled


async def _await_uninterruptibly(task: asyncio.Future[Any]) -> bool:
    """Wait for ``task`` to finish even if this caller is cancelled repeatedly.

    Teardown work that owns a subprocess cannot be abandoned part-way: the
    thread running it outlives the await. Returns ``True`` when a cancellation
    reached the caller, so the caller can finish its work and re-raise it
    afterwards instead of swallowing it (issue #996).
    """
    cancelled = False
    while not task.done():
        try:
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


async def _execute_within_budget(code: str, data: dict[str, Any] | None, worker: DenoPyodideSandbox) -> PrefabApp:
    """Run the generated code on the execution timeout, and tag the app it rendered.

    The tag anchors the render's single response serialization: the app prefab-ui
    returns is the one it built from the worker's wire frame, which is what
    :class:`~nextdns_mcp.chart_ui.RenderedApp` requires (see there).
    """
    try:
        app = await asyncio.wait_for(
            prefab_generative.execute(code, data=data, sandbox=worker),
            timeout=EXECUTION_TIMEOUT,
        )
    except TimeoutError:
        # asyncio.wait_for cancels the inner task; DenoPyodideSandbox.run
        # discards the worker on CancelledError, so the lock is released.
        logger.warning("generate_prefab_ui execution exceeded %ss; the worker was discarded", EXECUTION_TIMEOUT)
        raise TimeoutError(f"generate_prefab_ui execution exceeded {EXECUTION_TIMEOUT}s") from None
    return rendered_app(app)


def _resolve_tool_names(tool_name: str | None, components_tool_name: str | None) -> tuple[str, str]:
    """The names one provider registers: the caller's, or the catalog's.

    ``catalog`` owns these names, so a default read from it cannot go stale when
    the catalog is renamed, and the provider never publishes a name the catalog
    does not. A caller that names a tool explicitly still chooses it.
    """
    return (
        tool_name if tool_name is not None else generative_ui_content_tool_names()[0],
        components_tool_name if components_tool_name is not None else generative_ui_data_tool_names()[0],
    )


class PrefabGenerativeUI(Provider):
    """Generative UI provider for this server: guarded Prefab tools plus the renderer resource.

    Composition, not inheritance from FastMCP's ``GenerativeUI``: this class
    builds its own tools and resource, starts a sandbox worker per render, and
    reaps those workers itself. What it uses from upstream is ``Provider``'s
    documented extension points (``_list_tools``, ``_list_resources``,
    ``lifespan``) and prefab-ui's public ``generative`` and ``renderer``
    functions.

    Tool names, descriptions, annotations, the renderer resource, the size and
    placement guards, the separate cold-start and execution timeouts, and the
    per-server teardown are the contract this class owns. The default names it
    registers come from ``catalog``, so a catalog rename cannot leave this
    provider advertising a name the published catalog never carries.
    """

    def __init__(
        self,
        *,
        tool_name: str | None = None,
        include_components_tool: bool = True,
        components_tool_name: str | None = None,
        include_generate_tool: bool = True,
    ) -> None:
        super().__init__()
        tool_name, components_tool_name = _resolve_tool_names(tool_name, components_tool_name)
        app_config = AppConfig(resource_uri=RENDERER_RESOURCE_URI)
        self._tools: list[Tool] = []
        if include_generate_tool:
            self._tools.append(_build_generate_tool(tool_name, app_config, self._run_in_sandbox))
        if include_components_tool:
            self._tools.append(_build_components_tool(components_tool_name))
        self._resources: list[Resource] = [_build_renderer_resource(bundled_renderer_csp())]
        self._active_workers: set[DenoPyodideSandbox] = set()
        self._ready_workers: deque[DenoPyodideSandbox] = deque()
        self._warm_tasks: set[asyncio.Task[None]] = set()
        self._pool_open = False
        self._pool_size = WORKER_POOL_SIZE if include_generate_tool else 0
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_SANDBOXES)

    async def _list_tools(self) -> Sequence[Tool]:
        return list(self._tools)

    async def _list_resources(self) -> Sequence[Resource]:
        return list(self._resources)

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        """Own every worker this provider starts for exactly one server runtime.

        FastMCP enters each provider's lifespan inside the lifespan of the
        server it was added to, so teardown here stops only this instance's
        subprocesses - the server that is shutting down. Registering instances in
        a process-global set instead (issue #542) made one embedded server's
        shutdown kill the sandboxes of every live sibling.
        """
        self._pool_open = True
        self._fill_pool()
        try:
            yield
        finally:
            self._pool_open = False
            await self._stop_workers()

    def _fill_pool(self) -> None:
        """Start background warm-up tasks up to the idle pool bound."""
        if not self._pool_open:
            return
        self._warm_tasks = self._pending_warm_tasks()
        missing = self._pool_size - len(self._ready_workers) - len(self._warm_tasks)
        for _ in range(missing):
            self._warm_tasks.add(asyncio.create_task(self._warm_worker()))

    def _pending_warm_tasks(self) -> set[asyncio.Task[None]]:
        """Return unfinished warm-up tasks, logging any failure a finished task left unretrieved."""
        pending: set[asyncio.Task[None]] = set()
        for task in self._warm_tasks:
            if not task.done():
                pending.add(task)
            elif not task.cancelled() and task.exception() is not None:
                logger.warning("Generative UI sandbox warm-up task failed", exc_info=task.exception())
        return pending

    async def _warm_worker(self) -> None:
        """Pre-start one worker for the idle pool, or discard it if boot fails or teardown begins."""
        worker = self._new_worker()
        try:
            await _start_within_budget(worker)
            if self._pool_open:
                self._ready_workers.append(worker)
                return
        except (RuntimeError, OSError, TimeoutError) as exc:
            logger.warning("Generative UI sandbox warm-up failed: %s", exc)
        finally:
            if worker not in self._ready_workers:
                await self._discard_worker(worker)

    def _checkout_worker(self) -> tuple[DenoPyodideSandbox, bool]:
        """Return a ready pooled worker (already started) or a fresh one (needs cold start)."""
        prestarted = bool(self._ready_workers)
        worker = self._ready_workers.popleft() if prestarted else self._new_worker()
        self._fill_pool()
        return worker, prestarted

    async def _discard_worker(self, worker: DenoPyodideSandbox) -> None:
        """Reap one worker off the event loop, owning it until the reap ends.

        The reap survives repeated cancellation and the worker stays tracked
        until its thread ends, so no teardown can return over a subprocess still
        being stopped. A stop failure reached through a cancellation is logged
        rather than allowed to replace that cancellation; on an uncancelled
        render it still propagates to the caller's typed error contract (#996).
        """
        stop_task = _worker_stop_task(worker)
        if stop_task is None:
            # `DenoPyodideSandbox.run` stopped and reaped this worker in its
            # own finally; a second offload would only re-take an empty slot.
            self._active_workers.discard(worker)
            return
        cancelled = await _await_uninterruptibly(stop_task)
        self._active_workers.discard(worker)
        if not cancelled:
            stop_task.result()
            return
        error = stop_task.exception()
        if error is not None:
            logger.warning("Failed to stop the Generative UI sandbox subprocess", exc_info=error)
        raise asyncio.CancelledError

    def _new_worker(self) -> DenoPyodideSandbox:
        """Create a hardened, bounded Pyodide worker owned by exactly one render.

        Registered in ``_active_workers`` so server shutdown still reaps a
        render that is in flight, and dropped by that render as soon as it ends.
        """
        worker = DenoPyodideSandbox()
        self._active_workers.add(worker)
        return worker

    async def _join_warm_tasks(self, warm_tasks: set[asyncio.Task[None]]) -> bool:
        """Join cancelled warm-ups uninterruptibly; ``True`` when a cancel reached us."""
        if not warm_tasks:
            return False
        join = asyncio.ensure_future(asyncio.gather(*warm_tasks, return_exceptions=True))
        cancelled = await _await_uninterruptibly(join)
        for result in join.result():
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                logger.warning("Failed to stop a Generative UI sandbox warm-up worker", exc_info=result)
        return cancelled

    async def _stop_workers(self) -> None:
        """Cancel warm-up tasks and stop every worker this provider owns, off the event loop.

        ``DenoPyodideSandbox.stop`` terminates the process and waits up to 5s
        for it, which is blocking I/O: it runs in a worker thread so a slow
        teardown cannot stall the rest of the server's shutdown. It is also what
        closes a sandbox whose cold start is still in flight, so that start
        reclaims its own worker instead of leaving it running (#746). A warm-up
        cancelled during that join whose own reap fails is logged: the join
        swallows cancellations, and a lost reap failure would leave the pooled
        path as the only teardown reap with no trace (#996).
        """
        warm_tasks, self._warm_tasks = self._warm_tasks, set()
        for task in warm_tasks:
            task.cancel()
        cancelled = await self._join_warm_tasks(warm_tasks)
        self._ready_workers.clear()
        workers, self._active_workers = self._active_workers, set()
        if await self._stop_active_workers(workers):
            cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def _stop_active_workers(self, workers: set[DenoPyodideSandbox]) -> bool:
        """Stop each worker uninterruptibly and concurrently; ``True`` when a cancel reached us."""
        stop_tasks = [task for worker in workers if (task := _worker_stop_task(worker)) is not None]
        cancelled = False
        for stop_task in stop_tasks:
            if await _await_worker_stop(stop_task):
                cancelled = True
        return cancelled

    async def _run_in_sandbox(self, code: str, data: dict[str, Any] | None) -> PrefabApp:
        """Execute on a pooled pre-started worker or cold-start one, then discard it.

        A worker is never returned to the pool after its single render, so no
        interpreter state survives a call (ADR 0002). The semaphore is held
        through the reap, bounding concurrent renders while up to
        ``WORKER_POOL_SIZE`` idle pre-started workers wait outside it (peak
        ``WORKER_POOL_SIZE + MAX_CONCURRENT_SANDBOXES`` live processes).
        """
        async with self._semaphore:
            worker, prestarted = self._checkout_worker()
            try:
                # _start is idempotent while the worker is live and decides
                # liveness under the same lock _execute takes, so a boot is
                # always charged to SANDBOX_START_TIMEOUT, never to
                # EXECUTION_TIMEOUT; a pool worker that died idle is logged and
                # re-started here. A death in the window between this call and
                # dispatch takes the published worker once and never re-polls
                # it, so a death in that window answers with the exchange's
                # dead-worker error: _execute never re-boots, because a cold
                # start does not fit inside EXECUTION_TIMEOUT (#996).
                if prestarted and not worker.has_live_worker():
                    logger.warning("Pooled Generative UI sandbox worker died while idle; it was re-started")
                await _start_within_budget(worker)
                return await _execute_within_budget(code, data, worker)
            finally:
                await self._discard_worker(worker)


# Static client-facing message for host/worker-infrastructure failures whose
# raw exception text may contain host paths or Deno stderr (issue #1246).
_SANDBOX_FAILURE_MESSAGE = "Generative UI sandbox failed"


def _is_sandbox_infrastructure_failure(exc: BaseException) -> bool:
    """True for spawn/startup/worker failures whose text must stay in server logs.

    ``prefab_ui.generative.execute`` wraps a sandbox ``RuntimeError`` in a
    ``ValueError`` chained ``from`` it, so a wrapped :class:`SandboxFailure`
    is found on ``__cause__``; a spawn ``OSError`` propagates unwrapped.
    """
    return isinstance(exc, (OSError, SandboxFailure)) or isinstance(exc.__cause__, SandboxFailure)


def _internal_error_message(exc: BaseException) -> str:
    """Client-facing text for a runtime failure: static for infrastructure failures."""
    return _SANDBOX_FAILURE_MESSAGE if _is_sandbox_infrastructure_failure(exc) else str(exc)


async def _run_guarded(
    run: Callable[[str, dict[str, Any] | None], Awaitable[PrefabApp]], code: str, payload: dict[str, Any] | None
) -> PrefabApp | ToolResult:
    """Execute validated code in the sandbox, mapping every failure class to the typed contract.

    The sandbox surfaces a cold start or execution timeout as ``TimeoutError``,
    an answer past the wire cap as ``ResultTooLarge``, and a dead worker, a
    missing Deno, a failed spawn, a serializer failure, or the generated
    code's own failure as ``RuntimeError``/``ValueError``/``OSError`` — each
    becomes the flagged typed payload callers branch on instead of a bare
    exception FastMCP renders as text. The runtime classes are logged:
    returning a payload instead of raising means FastMCP's own error logging
    no longer sees them. Host and worker-infrastructure failures (``OSError``
    and :class:`SandboxFailure`, including when wrapped by
    ``prefab_ui.generative.execute``) return a static client-facing message so
    host filesystem paths and Deno stderr stay in server logs (issue #1246).
    """
    try:
        result = await run(f"{SANDBOX_PRELUDE}\n{code}", payload)
        result_size = result_size_bytes(result)
    except TimeoutError as exc:
        logger.warning("generate_prefab_ui timed out: %s", exc)
        return _generation_error(ErrorCode.TIMEOUT, str(exc))
    except ResultTooLarge as exc:
        logger.warning("generate_prefab_ui refused its own result: %s", exc)
        return _generation_error(ErrorCode.RESPONSE_TOO_LARGE, str(exc))
    except (RuntimeError, ValueError, OSError) as exc:
        logger.warning("generate_prefab_ui execution failed: %s", exc, exc_info=True)
        return _generation_error(ErrorCode.INTERNAL_ERROR, _internal_error_message(exc))
    too_large = byte_limit_message(result_size, MAX_RESULT_BYTES, "result")
    if too_large is not None:
        # A result inside the wire slack never raises ResultTooLarge; log the
        # cap refusal here too so neither branch is invisible to the audit log.
        logger.warning(
            "generate_prefab_ui refused its own result: %d bytes exceeds the %d byte cap", result_size, MAX_RESULT_BYTES
        )
        return _generation_error(ErrorCode.RESPONSE_TOO_LARGE, too_large)
    return result


def _generation_error(code: str, message: str) -> ToolResult:
    """A generation failure as the typed, flagged error payload callers branch on.

    A raised exception reaches the caller as bare text with no structured
    content; the server's error contract is ``{"error": ..., "code": ...}``
    with ``isError`` set, so every refusal and failure here answers that shape.
    """
    return ToolResult(structured_content=error_payload(code, message), is_error=True)


def _build_generate_tool(
    name: str, app_config: AppConfig, run: Callable[[str, dict[str, Any] | None], Awaitable[PrefabApp]]
) -> Tool:
    """The generate_prefab_ui tool: size and placement guards, the sandbox run, then tree validation."""

    async def generate_ui(code: str, data: str | dict[str, Any] | None = None) -> PrefabApp | ToolResult:
        if is_read_only():
            # The catalog withholds this tool in read-only mode; this refusal covers a
            # server that registers the provider directly, so the gate is not bypassable.
            logger.warning("generate_prefab_ui refused: read-only mode denies every operation that changes state")
            return _generation_error(
                ErrorCode.WRITE_ACCESS_DENIED,
                "generate_prefab_ui is unavailable while NEXTDNS_READ_ONLY is enabled",
            )
        try:
            payload = validated_payload(code, data)
        except ValueError as exc:
            return _generation_error(ErrorCode.INVALID_ARGUMENT, str(exc))
        # Logged after validation: a refused submission never reaches the sandbox,
        # and must not be described as an execution.
        logger.info(
            "generate_prefab_ui executing submitted code (sha256=%s, %d bytes)",
            code_sha256(code),
            len(code.encode("utf-8")),
        )
        result = await _run_guarded(run, code, payload)
        if isinstance(result, ToolResult):
            return result
        try:
            validate_generated_tree(result)
        except ValueError as exc:
            # Rejection reasons can quote a caller-supplied URL with a query
            # string; the safe rule is already logged by _reject_tree, and the
            # caller-facing payload carries the full reason.
            return _generation_error(ErrorCode.INVALID_ARGUMENT, str(exc))
        return result

    # Plain Tool.from_function would reject wrong-typed arguments (e.g.
    # data=["value"]) before generate_ui could return a typed error payload.
    # The subclass preserves that contract and the signature-derived input schema.
    return TypedArgumentTool.from_function(
        generate_ui,
        name=name,
        description=GENERATE_DOC,
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False),
        meta={"ui": app_config_to_meta_dict(app_config)},
    )


def _build_components_tool(name: str) -> Tool:
    """The search_prefab_components tool.

    A server-owned wrapper publishes only the caller's three parameters:
    upstream's ``components`` argument is test dependency injection, and a
    client that supplied a registry would never reach the sandbox the search
    actually runs in.
    """

    # The ``-> str`` annotation is load-bearing: it makes FastMCP wrap the
    # markdown answer as the structured ``{"result": ...}`` payload the
    # catalog pins. A ``str | ToolResult`` union drops that wrapper. The
    # error branch returns a ToolResult, which FastMCP passes through
    # unchanged regardless of the declared output type.
    def search_prefab_components(query: str = "", detail: bool | None = None, limit: int | None = None) -> str:
        """Search the Prefab component library (see the tool description)."""
        # Upstream slices ``matches[:limit]`` unchecked: a negative limit
        # bypasses its default 8-item cap and dumps nearly the whole catalog,
        # and an unbounded positive limit does the same. Bound it here.
        if limit is not None and not (1 <= limit <= 50):
            return cast(
                str, _generation_error(ErrorCode.INVALID_ARGUMENT, f"limit must be between 1 and 50, got {limit}")
            )
        return prefab_generative.search_components(query, detail=detail, limit=limit)

    doc = (prefab_generative.search_components.__doc__ or "") + CHART_PLACEMENT_NOTE
    # Plain Tool.from_function would reject wrong-typed arguments before the
    # body runs with bare ValidationError text; keep the typed error contract.
    return TypedArgumentTool.from_function(
        search_prefab_components,
        name=name,
        description=doc,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
    )
