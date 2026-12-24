"""Function tools that share ``normalize_arguments`` and return typed error payloads.

SPDX-License-Identifier: MIT
"""

from typing import Any

from fastmcp.exceptions import ValidationError
from fastmcp.tools.base import ToolResult
from fastmcp.tools.function_tool import FunctionTool

from .config import current_server_config
from .errors import ErrorCode, error_payload
from .spec.normalize import normalize_arguments, with_ignored_arguments
from .utils import parameters_properties


def _window_aliases(properties: dict[str, Any]) -> dict[str, str] | None:
    aliases = {short: f"{short}_time" for short in ("from", "to") if f"{short}_time" in properties}
    return aliases or None


class TypedArgumentTool(FunctionTool):
    """A function tool using shared argument normalization and typed ``invalid_argument`` refusals."""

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
        try:
            result = await super().run(normalized.arguments)
        except ValidationError as exc:
            result = ToolResult(
                structured_content=error_payload(ErrorCode.INVALID_ARGUMENT, str(exc)),
                is_error=True,
            )
        if normalized.ignored:
            return with_ignored_arguments(result, normalized.ignored, normalized.ignored_hint)
        return result
