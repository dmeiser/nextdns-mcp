"""Stock FastMCP BM25 progressive disclosure and ``call_tool`` wrapper repair (ADR 0003).

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.tools.base import Tool, ToolResult

from .constants import SYNTHETIC_TOOL_NAMES
from .errors import ErrorCode, error_payload
from .spec.normalize import ignored_arguments_hint, with_ignored_arguments
from .utils import parameters_properties

MAX_DESCRIPTION_CHARS = 1400
MAX_SEARCH_BYTES = 8192

__all__ = [
    "SYNTHETIC_TOOL_NAMES",
    "CallToolShapeMiddleware",
    "build_search_transform",
    "compact_serializer",
]


def build_search_transform() -> BM25SearchTransform:
    """Construct the stock FastMCP BM25 search transform through public hooks only."""
    return BM25SearchTransform(
        max_results=6,
        always_visible=["overviewDashboard", "plotAnalytics"],
        search_result_serializer=compact_serializer,
    )


def _zero_hit_guidance() -> dict[str, Any]:
    return {
        "matches": [],
        "domains": [
            "profiles and settings",
            "denylists and allowlists",
            "analytics series",
            "DNS rewrites",
            "security policies",
            "dashboards and logs",
        ],
        "example_queries": ["denylist", "analytics series", "rewrite", "security", "dashboard"],
        "hint": (
            "No tools matched. Retry search_tools with broader keywords or an exact "
            "OpenAPI operation name (for example getDenylist), then call it directly or via call_tool."
        ),
    }


def _compact_entry(tool: Tool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "title": tool.title or tool.name,
        "description": (tool.description or "")[:MAX_DESCRIPTION_CHARS],
        "inputSchema": tool.parameters,
    }


def compact_serializer(tools: Sequence[Tool]) -> list[dict[str, Any]]:
    """Serialize ranked matches into at most 8 KiB of bounded JSON-ready entries.

    Zero-hit queries get compact domain/query guidance rather than the catalog.
    """
    if not tools:
        return [_zero_hit_guidance()]
    entries: list[dict[str, Any]] = []
    for tool in tools:
        candidate = _compact_entry(tool)
        trial = [*entries, candidate]
        if len(json.dumps(trial).encode("utf-8")) <= MAX_SEARCH_BYTES:
            entries.append(candidate)
    return entries


def _invalid_call(message: str) -> ToolResult:
    hint = (
        "Pass call_tool({'name': '<exact registered tool name>', 'arguments': {...}}). "
        "Use search_tools with broader keywords to find exact names and inputSchema; "
        "never pass a multi-result search answer or a guessed write name."
    )
    return ToolResult(
        structured_content=error_payload(ErrorCode.INVALID_ARGUMENT, message, hint=hint),
        is_error=True,
    )


def _is_ready_call(inner: Any, wrapper: Mapping[str, Any]) -> bool:
    return isinstance(inner, dict) and set(wrapper) <= {"name", "arguments"}


def _wrapper_name(supplied: Any) -> str:
    if not isinstance(supplied, str):
        return ""
    name: str = supplied.strip()
    if not name or name in SYNTHETIC_TOOL_NAMES:
        return ""
    return name


def _lift_siblings(
    inner: Mapping[str, Any], siblings: Mapping[str, Any], properties: Mapping[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    lifted = {key: value for key, value in siblings.items() if key in properties and key not in inner}
    ignored = sorted(key for key in siblings if key not in lifted)
    return {**inner, **lifted}, ignored


class CallToolShapeMiddleware(Middleware):
    """Shape-repair only the outer ``call_tool`` proxy; never fuzzy re-target names."""

    def __init__(self, call_tool_name: str = "call_tool") -> None:
        super().__init__()
        self._call_tool_name = call_tool_name

    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext) -> Any:
        message = context.message
        if message.name != self._call_tool_name:
            return await call_next(context)
        if not isinstance(message.arguments, dict):
            return _invalid_call("call_tool arguments must be an object containing 'name'.")
        wrapper = message.arguments

        name = _wrapper_name(wrapper.get("name"))
        if not name:
            return _invalid_call(
                "call_tool requires a non-empty exact registered tool name string in 'name' "
                "(not a search-answer list/object, blank string, or synthetic tool)."
            )
        inner = wrapper.get("arguments")
        if inner is not None and not isinstance(inner, dict):
            return _invalid_call(f"call_tool 'arguments' for {name!r} must be a dict object.")

        fastmcp_context = context.fastmcp_context
        if fastmcp_context is None:
            return await call_next(context)
        tool = await fastmcp_context.fastmcp.get_tool(name)
        if tool is None:
            return _invalid_call(f"{name!r} is not a registered callable tool name on this server.")

        if _is_ready_call(inner, wrapper):
            return await call_next(context)

        properties = parameters_properties(tool.parameters)
        siblings = {key: value for key, value in wrapper.items() if key not in ("name", "arguments")}
        shaped_inner, ignored = _lift_siblings(inner or {}, siblings, properties)
        new_wrapper = {"name": tool.name, "arguments": shaped_inner}
        downstream = context.copy(message=message.model_copy(update={"arguments": new_wrapper}))
        result = await call_next(downstream)
        if ignored:
            return with_ignored_arguments(result, ignored, ignored_arguments_hint(ignored, properties))
        return result
