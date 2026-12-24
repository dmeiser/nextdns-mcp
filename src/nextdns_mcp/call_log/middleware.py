"""The FastMCP hook: one row per executed call, successful or failed.

SPDX-License-Identifier: MIT

The only module that knows FastMCP exists. It skips synthetic tools, keeps
recording faults from failing calls, and delegates to ``record`` and ``store``.
"""

import asyncio
import logging
from collections.abc import Collection, Mapping
from contextlib import suppress
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from ..constants import GENERATIVE_UI_CONTENT_TOOL_NAMES, SYNTHETIC_TOOL_NAMES, is_write_operation, is_write_tool
from ..utils import await_uninterruptibly
from .record import build_row, result_error
from .store import CallLogWriter, call_log_path

logger = logging.getLogger(__name__)


def _normalize_default_profile(default_profile: str | None) -> str:
    """The configured default to record, or ``''`` when blank (tools treat blank as missing)."""
    return default_profile if default_profile and default_profile.strip() else ""


def _resolve_code_tool_names(code_tool_names: Collection[str] | None) -> tuple[str, ...]:
    """The tools whose ``code`` argument is hashed: caller's names, or the canonical content tools."""
    return GENERATIVE_UI_CONTENT_TOOL_NAMES if code_tool_names is None else tuple(code_tool_names)


class CallLogMiddleware(Middleware):
    """Append one record per tool call this server executes.

    ``endpoints`` maps a generated tool name to the ``(method, path template)``
    it executes; the server builds it once from the parsed routes, so the log
    is a view of that parse and not a registry this module populates.
    """

    def __init__(
        self,
        path: str | None = None,
        endpoints: Mapping[str, tuple[str, str]] | None = None,
        default_profile: str | None = None,
        code_tool_names: Collection[str] | None = None,
    ) -> None:
        self._path = call_log_path() if path is None else path
        self._endpoints: dict[str, tuple[str, str]] = {
            name: (method.upper(), template) for name, (method, template) in (endpoints or {}).items()
        }
        self._default_profile = _normalize_default_profile(default_profile)
        self._code_tool_names = _resolve_code_tool_names(code_tool_names)
        self._writes: dict[str, bool] = {}
        self._writer = CallLogWriter(self._path)
        self._lock = asyncio.Lock()

    def _needs_write_lookup(self, name: str) -> bool:
        """Whether this row still needs the tool's own classification."""
        return bool(self._path) and name not in self._writes

    def _cache_endpoint_write(self, name: str) -> None:
        """A write route settles the flag; a read route leaves it to the tool (a GET can still write)."""
        endpoint = self._endpoints.get(name)
        if endpoint is not None and is_write_operation(endpoint[0]):
            self._writes[name] = True

    async def _note_annotation_write(self, context: MiddlewareContext, name: str) -> None:
        """Cache the write flag from the live catalog; leave unknown tools uncached to retry later."""
        self._cache_endpoint_write(name)
        if not self._needs_write_lookup(name):
            return
        fastmcp_context = getattr(context, "fastmcp_context", None)
        if fastmcp_context is None:
            return
        try:
            tool = await fastmcp_context.fastmcp.get_tool(name)
            if tool is None:
                return
            self._writes[name] = is_write_tool(name, self._endpoints, tool)
        except Exception:
            # Classifying is observation, not participation: a catalog read or
            # an annotations accessor that fails must never abort the call.
            logger.debug("could not read the tool catalog for the call log", exc_info=True)

    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext) -> Any:
        name = str(getattr(context.message, "name", ""))
        if name in SYNTHETIC_TOOL_NAMES:
            return await call_next(context)
        await self._note_annotation_write(context, name)
        args = getattr(context.message, "arguments", None) or {}
        try:
            result = await call_next(context)
        except Exception as exc:
            await self._record_failure(name, args, exc)
            raise
        error = result_error(result)
        try:
            await self._record(name, args, ok=not error, error=error, result=result)
        # Logging is optional and must never fail the call.
        except Exception as exc:
            logger.warning("call log recording failed: %s", exc)
        return result

    async def _record_failure(self, name: str, args: Any, exc: Exception) -> None:
        """Record a failed call; a recording fault never masks the original error."""
        try:
            await self._record(name, args, ok=False, error=f"{type(exc).__name__}: {exc}")
        # Logging is optional and must never fail the call.
        except Exception as record_exc:
            logger.warning("call log recording failed: %s", record_exc)

    def _record_row(self, tool: str, args: Any, ok: bool, error: str, result: Any) -> dict[str, Any]:
        """Bind this middleware's endpoint map to ``record.build_row`` (row construction lives there)."""
        return build_row(
            tool,
            args,
            ok,
            error,
            result,
            self._endpoints,
            annotation_write=self._writes.get(tool, False),
            default_profile=self._default_profile,
            code_tool_names=self._code_tool_names,
        )

    def _record_row_into(self, path: str, tool: str, args: Any, ok: bool, error: str, result: Any) -> None:
        """Build the row and append it through the persistent handle (``_record`` offloads here)."""
        self._writer.write_row(self._record_row(tool, args, ok, error, result))

    async def _record(self, tool: str, args: Any, ok: bool, error: str, result: Any = None) -> None:
        """Append one row off the event loop under ``self._lock``; a failed write never fails the call."""
        if not self._path:
            return
        async with self._lock:
            write = asyncio.to_thread(self._record_row_into, self._path, tool, args, ok, error, result)
            write_task = asyncio.create_task(write)
            cancelled = await await_uninterruptibly(write_task)
            if cancelled:
                with suppress(Exception, asyncio.CancelledError):
                    write_task.result()
                raise asyncio.CancelledError
            write_task.result()

    async def aclose(self) -> None:
        """Close the persistent log handle after any in-flight write completes."""
        async with self._lock:
            await asyncio.to_thread(self._writer.close)
