"""The typed error codes and the payload builder every failure path starts from.

This module is a leaf: it reads no response, no header and no upstream document,
and imports nothing else from the package, so a caller that only needs a typed
``code`` (``client``, ``utils``, ``spec_tools``, ``charts`` and the tool modules)
executes no parsing code to get one.

SPDX-License-Identifier: MIT
"""

from typing import Any


class ErrorCode:
    """Codes stay stable strings so callers branch on the typed ``code`` field
    instead of parsing the free-form ``error`` message text."""

    INVALID_PROFILE_ID = "invalid_profile_id"
    INVALID_ENTRY_ID = "invalid_entry_id"
    INVALID_RECORD_TYPE = "invalid_record_type"
    READ_ACCESS_DENIED = "read_access_denied"
    WRITE_ACCESS_DENIED = "write_access_denied"
    ACCESS_DENIED = "access_denied"
    MISSING_REQUIRED_ARGUMENT = "missing_required_argument"
    INVALID_ARGUMENT = "invalid_argument"
    UNSUPPORTED_METRIC = "unsupported_metric"
    HTTP_ERROR = "http_error"
    DOWNLOAD_TOO_LARGE = "download_too_large"
    DOWNLOAD_BUDGET_EXCEEDED = "download_budget_exceeded"
    RESPONSE_TOO_LARGE = "response_too_large"
    INTERNAL_ERROR = "internal_error"
    NO_DATA = "no_data"
    TIMEOUT = "timeout"


def error_payload(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """Every failure path builds its payload here so the ``{"error", "code"}``
    shape is identical across tools; ``extra`` carries endpoint context without
    letting any caller drift the shape."""
    payload: dict[str, Any] = {"error": message, "code": code}
    payload.update(extra)
    return payload
