"""Shared UI tool bases: typed argument validation and digest-preserving Prefab conversion.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar

from fastmcp.exceptions import ValidationError
from fastmcp.tools.base import ToolResult
from fastmcp.tools.function_tool import FunctionTool

from ..config import current_server_config
from ..errors import ErrorCode, error_payload
from ..normalize import normalize_arguments, with_ignored_arguments
from ..utils import format_validation_entries, parameters_properties


def _window_aliases(properties: dict[str, Any]) -> dict[str, str] | None:
    aliases = {short: f"{short}_time" for short in ("from", "to") if f"{short}_time" in properties}
    return aliases or None


# Pydantic names an absent required argument ``missing`` (and the argument-shape
# validators ``missing_argument``); both are the same refusal: a required argument
# the caller never sent (ADR 0010 §3).
_MISSING_ARGUMENT_TYPES = frozenset({"missing", "missing_argument"})


def _pydantic_validation_entries(exc: BaseException) -> list[dict[str, Any]]:
    """The structured pydantic violations behind a caught tool-call validation failure.

    FastMCP re-raises signature validation as its own ``ValidationError`` whose
    text carries the internal call-shape wrapper (``call[toolName]``) and the
    validator's documentation URL, so the typed refusal is rendered from the
    structured entries - never from ``str(exc)`` - reading them off the exception
    itself or the pydantic error chained behind it. An unreadable chain reports
    no entries rather than leaking the wrapper text.
    """
    reader = getattr(exc, "errors", None)
    if not callable(reader):
        for link in (exc.__cause__, exc.__context__):
            candidate = getattr(link, "errors", None) if link is not None else None
            if callable(candidate):
                reader = candidate
                break
    if not callable(reader):
        return []
    try:
        return list(reader(include_input=False, include_url=False))
    except TypeError:
        return list(reader())


def _validation_refusal(name: str, entries: list[dict[str, Any]]) -> ToolResult:
    """The bounded, wrapper-free typed refusal for one failed tool-call validation."""
    code = (
        ErrorCode.MISSING_REQUIRED_ARGUMENT
        if any(err.get("type") in _MISSING_ARGUMENT_TYPES for err in entries)
        else ErrorCode.INVALID_ARGUMENT
    )
    detail = format_validation_entries(entries)
    message = f"{name} arguments failed validation: {detail}" if detail else f"{name} arguments failed validation"
    return ToolResult(structured_content=error_payload(code, message), is_error=True)


@dataclass(frozen=True)
class RenderedView:
    """Pair a compact Markdown digest with a ``PrefabApp`` for native FastMCP conversion."""

    summary_markdown: str
    app: Any


class TypedArgumentTool(FunctionTool):
    """A function tool using shared argument normalization and typed ``invalid_argument`` refusals."""

    reject_extra: ClassVar[bool] = False

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Normalize arguments, run validation/body, and attach immutable ignored annotations."""
        properties = parameters_properties(self.parameters)
        normalized = normalize_arguments(
            self.parameters,
            arguments or {},
            config=current_server_config(),
            aliases=_window_aliases(properties),
            tool_name=self.name,
        )
        if self.reject_extra and normalized.ignored:
            return ToolResult(
                structured_content=error_payload(
                    ErrorCode.INVALID_ARGUMENT,
                    f"Unexpected argument(s) for {self.name}: {', '.join(normalized.ignored)}",
                    ignored_arguments=list(normalized.ignored),
                    hint=normalized.ignored_hint,
                ),
                is_error=True,
            )
        try:
            result = await super().run(normalized.arguments)
        except ValidationError as exc:
            result = _validation_refusal(self.name, _pydantic_validation_entries(exc))
        if normalized.ignored:
            return with_ignored_arguments(result, normalized.ignored, normalized.ignored_hint)
        return result


class CallbackTool(TypedArgumentTool):
    """App-only callback tool rejecting unknown/extra arguments with typed ``invalid_argument``."""

    reject_extra: ClassVar[bool] = True


class DigestTool(TypedArgumentTool):
    """Preserves ``summary_markdown`` alongside FastMCP's native ``_meta.fastmcp.toolNames`` binding."""

    def convert_result(self, raw_value: Any) -> ToolResult:
        if isinstance(raw_value, RenderedView):
            base = super().convert_result(raw_value.app)
            return ToolResult(
                content=raw_value.summary_markdown,
                structured_content=base.structured_content,
                meta=base.meta,
                is_error=False,
            )
        return super().convert_result(raw_value)
