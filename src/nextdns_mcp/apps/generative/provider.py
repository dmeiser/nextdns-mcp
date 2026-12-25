"""Opt-in FastMCP provider for sandboxed Generative UI (ADR 0002).

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Annotated, Any, cast

import prefab_ui.generative as prefab_generative
from fastmcp.apps.config import AppConfig, app_config_to_meta_dict
from fastmcp.resources.base import Resource
from fastmcp.server.providers.base import Provider
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult
from mcp.types import ToolAnnotations
from pydantic import Field

from ...catalog import generative_ui_content_tool_names, generative_ui_data_tool_names
from ...config import current_access_control
from ...constants import MAX_RESULT_BYTES
from ...errors import ErrorCode, error_payload
from ...payload import code_sha256
from ...utils import await_uninterruptibly
from ..renderer import build_renderer_resource, canonical_renderer_uri
from ..tool_base import TypedArgumentTool
from .components import SANDBOX_PRELUDE
from .guide import COMPATIBILITY_FOOTER, GENERATE_DOC
from .sandbox import (
    EXECUTION_TIMEOUT,
    SANDBOX_START_TIMEOUT,
    DenoPyodideSandbox,
    ResultTooLarge,
    SandboxFailure,
    cleanup_orphan_sandbox_dirs,
)
from .validator import (
    ValidatedPayload,
    byte_limit_message,
    validate_generated_tree,
    validated_payload,
    wire_size_bytes,
)

logger = logging.getLogger("nextdns_mcp.generative")

# Peak live Deno workers per provider is WORKER_POOL_SIZE + MAX_CONCURRENT_SANDBOXES = 3.
WORKER_POOL_SIZE = 1
MAX_CONCURRENT_SANDBOXES = 2
_SANDBOX_FAILURE_MESSAGE = "Generative UI sandbox failed"


async def _start_within_budget(worker: DenoPyodideSandbox) -> None:
    try:
        await asyncio.wait_for(worker.start(), timeout=SANDBOX_START_TIMEOUT)
    except TimeoutError:
        logger.warning("Generative UI sandbox cold start exceeded %ss; the worker was discarded", SANDBOX_START_TIMEOUT)
        raise TimeoutError(f"Pyodide sandbox cold start exceeded {SANDBOX_START_TIMEOUT}s") from None


def _worker_stop_task(worker: DenoPyodideSandbox) -> asyncio.Task[None] | None:
    if worker.closed and worker.reap_finished:
        return None
    return asyncio.create_task(asyncio.to_thread(worker.stop))


async def _await_worker_stop(stop_task: asyncio.Task[None]) -> bool:
    cancelled = await await_uninterruptibly(stop_task)
    if stop_task.cancelled():
        return True
    error = stop_task.exception()
    if error is not None:
        logger.warning("Failed to stop the Generative UI sandbox subprocess", exc_info=error)
    return cancelled


async def _execute_within_budget(
    code: str, data: ValidatedPayload | dict[str, Any] | None, worker: DenoPyodideSandbox
) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(worker.run(code, data=data), timeout=EXECUTION_TIMEOUT)
    except TimeoutError:
        logger.warning("generate_prefab_ui execution exceeded %ss; the worker was discarded", EXECUTION_TIMEOUT)
        raise TimeoutError(f"generate_prefab_ui execution exceeded {EXECUTION_TIMEOUT}s") from None


def _resolve_tool_names(tool_name: str | None, components_tool_name: str | None) -> tuple[str, str]:
    return (
        tool_name if tool_name is not None else generative_ui_content_tool_names()[0],
        components_tool_name if components_tool_name is not None else generative_ui_data_tool_names()[0],
    )


def _wire_summary(wire: dict[str, Any]) -> str:
    view = wire.get("view")
    view_type = view.get("type") if isinstance(view, dict) else "PrefabApp"
    return f"Rendered generated Prefab UI ({view_type})."


class PrefabGenerativeUI(Provider):
    """Opt-in Generative UI provider with disposable 1+2 worker pool and closed wire validation.

    The composition layer (``server``) injects the normalization-wired tool
    base through ``tool_cls`` so both published tools strip unknown arguments
    and report the dropped names exactly like the rest of the hand-written
    tools. The default base still refuses an unknown argument with the typed
    validation payload - it just has no normalizer to strip and report with.
    """

    def __init__(
        self,
        *,
        tool_name: str | None = None,
        include_components_tool: bool = True,
        components_tool_name: str | None = None,
        include_generate_tool: bool = True,
        renderer_uri: str | None = None,
        include_renderer_resource: bool = True,
        tool_cls: type[TypedArgumentTool] = TypedArgumentTool,
    ) -> None:
        super().__init__()
        tool_name, components_tool_name = _resolve_tool_names(tool_name, components_tool_name)
        uri = renderer_uri if renderer_uri is not None else canonical_renderer_uri()
        app_config = AppConfig(resource_uri=uri)
        self._tools: list[Tool] = []
        if include_generate_tool:
            self._tools.append(_build_generate_tool(tool_name, app_config, self._run_in_sandbox, tool_cls))
        if include_components_tool:
            self._tools.append(_build_components_tool(components_tool_name, tool_cls))
        self._resources: list[Resource] = [build_renderer_resource(uri=uri)] if include_renderer_resource else []
        self._include_generate_tool = include_generate_tool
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
        # A read-only provider (include_generate_tool=False) manages no sandboxes,
        # so it has no orphan scratch dirs to sweep.
        if self._include_generate_tool:
            removed = await asyncio.to_thread(cleanup_orphan_sandbox_dirs)
            if removed:
                logger.info("Removed %d orphaned sandbox temp director%s", removed, "y" if removed == 1 else "ies")
        self._pool_open = True
        self._fill_pool()
        try:
            yield
        finally:
            self._pool_open = False
            await self._stop_workers()

    def _fill_pool(self) -> None:
        if not self._pool_open:
            return
        self._warm_tasks = self._pending_warm_tasks()
        missing = self._pool_size - len(self._ready_workers) - len(self._warm_tasks)
        for _ in range(missing):
            self._warm_tasks.add(asyncio.create_task(self._warm_worker()))

    def _pending_warm_tasks(self) -> set[asyncio.Task[None]]:
        pending: set[asyncio.Task[None]] = set()
        for task in self._warm_tasks:
            if not task.done():
                pending.add(task)
            elif not task.cancelled() and task.exception() is not None:
                logger.warning("Generative UI sandbox warm-up task failed", exc_info=task.exception())
        return pending

    async def _warm_worker(self) -> None:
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

    async def _checkout_worker(self) -> tuple[DenoPyodideSandbox, bool]:
        if self._ready_workers:
            return self._ready_workers.popleft(), True
        self._warm_tasks = self._pending_warm_tasks()
        if self._warm_tasks:
            pending = next(iter(self._warm_tasks))
            await asyncio.shield(pending)
            self._warm_tasks = self._pending_warm_tasks()
            if self._ready_workers:
                return self._ready_workers.popleft(), True
        return self._new_worker(), False

    async def _discard_worker(self, worker: DenoPyodideSandbox) -> None:
        stop_task = _worker_stop_task(worker)
        if stop_task is None:
            self._active_workers.discard(worker)
            return
        cancelled = await await_uninterruptibly(stop_task)
        self._active_workers.discard(worker)
        if not cancelled:
            stop_task.result()
            return
        error = stop_task.exception()
        if error is not None:
            logger.warning("Failed to stop the Generative UI sandbox subprocess", exc_info=error)
        raise asyncio.CancelledError

    def _new_worker(self) -> DenoPyodideSandbox:
        worker = DenoPyodideSandbox()
        self._active_workers.add(worker)
        return worker

    async def _join_warm_tasks(self, warm_tasks: set[asyncio.Task[None]]) -> bool:
        if not warm_tasks:
            return False
        join = asyncio.ensure_future(asyncio.gather(*warm_tasks, return_exceptions=True))
        cancelled = await await_uninterruptibly(join)
        for result in join.result():
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                logger.warning("Failed to stop a Generative UI sandbox warm-up worker", exc_info=result)
        return cancelled

    async def _stop_workers(self) -> None:
        warm_tasks, self._warm_tasks = self._warm_tasks, set()
        for task in warm_tasks:
            task.cancel()
        cancelled = await self._join_warm_tasks(warm_tasks)
        self._ready_workers.clear()
        workers, self._active_workers = self._active_workers, set()
        stop_tasks = [t for worker in workers if (t := _worker_stop_task(worker)) is not None]
        for task in stop_tasks:
            if await _await_worker_stop(task):
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def _run_in_sandbox(self, code: str, data: ValidatedPayload | dict[str, Any] | None) -> dict[str, Any]:
        try:
            async with self._semaphore:
                worker, prestarted = await self._checkout_worker()
                try:
                    if prestarted and not worker.has_live_worker():
                        logger.warning("Pooled Generative UI sandbox worker died while idle; it was re-started")
                    await _start_within_budget(worker)
                    return await _execute_within_budget(code, data, worker)
                finally:
                    await self._discard_worker(worker)
        finally:
            self._fill_pool()


def _is_sandbox_infrastructure_failure(exc: BaseException) -> bool:
    return isinstance(exc, (OSError, SandboxFailure)) or isinstance(exc.__cause__, SandboxFailure)


def _internal_error_message(exc: BaseException) -> str:
    return _SANDBOX_FAILURE_MESSAGE if _is_sandbox_infrastructure_failure(exc) else str(exc)


def _generation_error(code: str, message: str) -> ToolResult:
    return ToolResult(structured_content=error_payload(code, message), is_error=True)


async def _run_guarded(
    run: Callable[[str, ValidatedPayload | dict[str, Any] | None], Awaitable[dict[str, Any]]],
    code: str,
    payload: ValidatedPayload,
) -> dict[str, Any] | ToolResult:
    try:
        wire = await run(f"{SANDBOX_PRELUDE}\n{code}", payload)
        size = wire_size_bytes(wire)
    except TimeoutError as exc:
        logger.warning("generate_prefab_ui timed out: %s", exc)
        return _generation_error(ErrorCode.TIMEOUT, str(exc))
    except ResultTooLarge as exc:
        logger.warning("generate_prefab_ui refused its own result: %s", exc)
        return _generation_error(ErrorCode.RESPONSE_TOO_LARGE, str(exc))
    except (RuntimeError, ValueError, OSError) as exc:
        logger.warning("generate_prefab_ui execution failed: %s", exc, exc_info=True)
        return _generation_error(ErrorCode.INTERNAL_ERROR, _internal_error_message(exc))
    too_large = byte_limit_message(size, MAX_RESULT_BYTES, "result")
    if too_large is not None:
        logger.warning(
            "generate_prefab_ui refused its own result: %d bytes exceeds the %d byte cap", size, MAX_RESULT_BYTES
        )
        return _generation_error(ErrorCode.RESPONSE_TOO_LARGE, too_large)
    return wire


def _build_generate_tool(
    name: str,
    app_config: AppConfig,
    run: Callable[[str, ValidatedPayload | dict[str, Any] | None], Awaitable[dict[str, Any]]],
    tool_cls: type[TypedArgumentTool] = TypedArgumentTool,
) -> Tool:
    async def generate_ui(code: str, data: str | dict[str, Any] | None = None) -> ToolResult:
        if current_access_control().read_only:
            logger.warning("generate_prefab_ui refused: read-only mode denies every operation that changes state")
            return _generation_error(
                ErrorCode.WRITE_ACCESS_DENIED,
                "generate_prefab_ui is unavailable while NEXTDNS_READ_ONLY is enabled",
            )
        try:
            payload = validated_payload(code, data)
        except ValueError as exc:
            return _generation_error(ErrorCode.INVALID_ARGUMENT, str(exc))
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
            return _generation_error(ErrorCode.INVALID_ARGUMENT, str(exc))
        return ToolResult(content=_wire_summary(result), structured_content=result)

    return tool_cls.from_function(
        generate_ui,
        name=name,
        description=GENERATE_DOC,
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False),
        meta={"ui": app_config_to_meta_dict(app_config)},
    )


def _build_components_tool(name: str, tool_cls: type[TypedArgumentTool] = TypedArgumentTool) -> Tool:
    def search_prefab_components(
        query: str = "",
        detail: bool | None = None,
        limit: Annotated[int | None, Field(ge=1, le=50)] = None,
    ) -> str:
        """Search the Prefab component library (see the tool description)."""
        if limit is not None and not (1 <= limit <= 50):
            return cast(
                str, _generation_error(ErrorCode.INVALID_ARGUMENT, f"limit must be between 1 and 50, got {limit}")
            )
        return prefab_generative.search_components(query, detail=detail, limit=limit) + COMPATIBILITY_FOOTER

    doc = (prefab_generative.search_components.__doc__ or "") + COMPATIBILITY_FOOTER
    return tool_cls.from_function(
        search_prefab_components,
        name=name,
        description=doc,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
    )
