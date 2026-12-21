"""The FastMCP hook: one row per executed call, successful or failed.

SPDX-License-Identifier: MIT

The only module in the package that knows FastMCP exists. It skips the
synthetic ``search_tools`` / ``call_tool`` so one disclosed call is not
double-counted, keeps the call safe (a recording fault is a warning), and
delegates row construction to ``record.build_row`` and the write to ``store``.
"""

import asyncio
import logging
from collections.abc import Collection, Mapping
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from ..constants import GENERATIVE_UI_CONTENT_TOOL_NAMES, SYNTHETIC_TOOL_NAMES, is_write_operation, is_write_tool
from .record import build_row, result_error
from .store import append_row, call_log_path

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

    def _needs_write_lookup(self, name: str) -> bool:
        """Whether this row still needs the tool's own classification."""
        return bool(self._path) and name not in self._writes

    def _cache_endpoint_write(self, name: str) -> None:
        """A write route settles the flag; a read route leaves it to the tool.

        A write method is a write whatever the tool claims; a read method is not:
        ``downloadLogs`` is a GET annotated ``read_only_hint=False`` because it
        writes a CSV, so caching a GET as a read logs a mutation as a read.
        """
        endpoint = self._endpoints.get(name)
        if endpoint is not None and is_write_operation(endpoint[0]):
            self._writes[name] = True

    async def _note_annotation_write(self, context: MiddlewareContext, name: str) -> None:
        """Resolve and cache the write flag for a tool with no endpoint.

        The route map cannot speak for local tools; the live catalog can, via
        the same public classifier the tool-search gate uses. A missing catalog
        or unknown tool leaves the name uncached so a later call can try again.
        """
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
        """Record a failed call; a recording fault never masks the original error.

        The call's own raise happens in the caller after this returns, so a
        defect in row construction surfaces as a warning, not a replacement.
        """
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
        """Build the row and append it; both off the event loop (``_record`` offloads here)."""
        append_row(path, self._record_row(tool, args, ok, error, result))

    async def _record(self, tool: str, args: Any, ok: bool, error: str, result: Any = None) -> None:
        """Append one row off the event loop; a failed write never fails the call.

        The whole row is built on the worker thread: projecting a 2,000-point
        series is the expensive part, and doing it inline made the log slow the
        call it merely observes.
        """
        if not self._path:
            return
        await asyncio.to_thread(self._record_row_into, self._path, tool, args, ok, error, result)
