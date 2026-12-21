"""What one row says about one call.

SPDX-License-Identifier: MIT

The row's columns and their semantics live here and nowhere else: the tool,
the endpoint it executed, whether the call changed state (a write route, or a
tool whose own readOnlyHint says it is not a read), the bounded arguments and
result, the digest of any submitted code, and the evidence column. Pure apart
from ``time.time()``.
"""

import logging
import time
from collections.abc import Collection, Mapping
from typing import Any

from ..constants import COMPOSITE_TOOL_NAMES, GENERATIVE_UI_CONTENT_TOOL_NAMES, is_write_operation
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


def _is_missing_profile_id(raw: Any) -> bool:
    """True when a profile id is omitted or blank (``0`` is present, not missing)."""
    return raw is None or (isinstance(raw, str) and not raw.strip())


def _fallback_profile_id(tool: str, default_profile: str) -> str:
    """The default to record for a composite call that named no profile, or ``''``."""
    if tool in COMPOSITE_TOOL_NAMES and not _is_missing_profile_id(default_profile):
        return default_profile
    return ""


def _bounded_profile_id(arguments: Mapping[str, Any], tool: str = "", default_profile: str = "") -> str:
    """An unbounded profile_id must not land in the log whole (#766)."""
    raw = arguments.get("profile_id")
    if _is_missing_profile_id(raw):
        raw = _fallback_profile_id(tool, default_profile) or raw
    return "" if raw is None else str(raw)[:EVIDENCE_MAX_ID_CHARS]


def _code_digest(
    tool: str, arguments: Mapping[str, Any], code_tool_names: Collection[str] = GENERATIVE_UI_CONTENT_TOOL_NAMES
) -> str:
    """Hash ``code`` only for generative-UI content tools that execute it."""
    return code_sha256(arguments) if tool in code_tool_names else ""


def build_row(
    tool: str,
    args: Any,
    ok: bool,
    error: str,
    result: Any,
    endpoints: Mapping[str, tuple[str, str]],
    *,
    annotation_write: bool = False,
    default_profile: str = "",
    code_tool_names: Collection[str] = GENERATIVE_UI_CONTENT_TOOL_NAMES,
) -> dict[str, Any]:
    """The one JSON row describing this call (``endpoints`` is the middleware's map)."""
    arguments = args if isinstance(args, dict) else {}
    endpoint = endpoints.get(tool)
    digest = _code_digest(tool, arguments, code_tool_names)
    write = annotation_write or (endpoint is not None and is_write_operation(endpoint[0]))
    row = {
        "ts": time.time(),
        "tool": tool,
        "profile_id": _bounded_profile_id(arguments, tool, default_profile),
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
