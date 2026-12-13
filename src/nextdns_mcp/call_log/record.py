"""What one row says about one call.

SPDX-License-Identifier: MIT

The row's columns and their semantics live here and nowhere else: the tool,
the endpoint it executed, whether the call changed state (the endpoint's HTTP
method, or the tool's own readOnlyHint when it has no endpoint), the bounded
arguments and result, the digest of any submitted code, and the evidence
column. Pure apart from ``time.time()``.
"""

import logging
import time
from collections.abc import Mapping
from typing import Any

from ..constants import is_write_operation
from ..payload import code_sha256, typed_error_text
from .evidence import EVIDENCE_MAX_ID_CHARS, result_evidence
from .projection import ERROR_CHARS, args_text, result_text

logger = logging.getLogger(__name__)


def result_error(res: Any) -> str:
    """Error text of a tool result: raised, or a typed error payload in the body.

    ``res`` is the public parameter name: this function is re-exported by
    ``nextdns_mcp.call_log``, so external keyword callers pass ``res=``.

    The server's error contract returns ``{"code": ..., "error": ...}`` bodies
    rather than raising, so ``is_error`` alone is not enough to tell success
    from failure. A body carrying no ``code`` or carrying ``data`` is data,
    matching ``transport.is_error_payload`` (ADR 0010).
    """
    result = res
    text = typed_error_text(getattr(result, "structured_content", None))
    if text is not None:
        return text
    if getattr(result, "is_error", False):
        return "tool reported an error"
    return ""


def _attach_derived_fields(
    row: dict[str, Any], endpoint: tuple[str, str] | None, result: Any, ok: bool, write: bool
) -> None:
    """The endpoint line and the evidence column, both derived from the call."""
    if endpoint:
        row["endpoint"] = f"{endpoint[0]} {endpoint[1]}"
    evidence = {}
    if ok:
        try:
            evidence = result_evidence(result, write)
        except (
            RuntimeError,
            TypeError,
            ValueError,
            KeyError,
            RecursionError,
            AttributeError,
        ) as exc:  # never let evidence extraction fail the call
            logger.warning("call log evidence extraction failed: %s", exc)
            evidence = {"degraded": True}
    if evidence:
        row["evidence"] = evidence


def _bounded_profile_id(arguments: Mapping[str, Any]) -> str:
    """An unbounded profile_id must not land in the log whole (#766)."""
    raw = arguments.get("profile_id")
    return "" if raw is None else str(raw)[:EVIDENCE_MAX_ID_CHARS]


def build_row(
    tool: str,
    args: Any,
    ok: bool,
    error: str,
    result: Any,
    endpoints: Mapping[str, tuple[str, str]],
    *,
    annotation_write: bool = False,
) -> dict[str, Any]:
    """The one JSON row describing this call (``endpoints`` is the middleware's map)."""
    arguments = args if isinstance(args, dict) else {}
    endpoint = endpoints.get(tool)
    digest = code_sha256(arguments)
    write = is_write_operation(endpoint[0]) if endpoint else annotation_write
    row = {
        "ts": time.time(),
        "tool": tool,
        "profile_id": _bounded_profile_id(arguments),
        "args": args_text(arguments, digest),
        "ok": ok,
        "error": error[:ERROR_CHARS],
        "result": result_text(result),
        "write": write,
    }
    if digest:
        row["code_sha256"] = digest
    _attach_derived_fields(row, endpoint, result, ok, write)
    return row
