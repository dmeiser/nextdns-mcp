"""Caller-facing description strings for OpenAPI-generated tools.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from fastmcp.utilities.openapi import HTTPRoute

from ..utils import schema_required, truncate_at_boundary

DESCRIPTION_MAX_CHARS = 1200


def describe(route: HTTPRoute) -> str:
    """Render summary, detail, and endpoint line truncated to ``DESCRIPTION_MAX_CHARS``."""
    summary = (route.summary or "").strip()
    detail = (route.description or "").strip()
    parts = [part for part in (summary, detail) if part]
    parts.append(f"NextDNS API: {route.method} {route.path}")
    return truncate_at_boundary("\n\n".join(parts), DESCRIPTION_MAX_CHARS, sentence=True)


def required(route: HTTPRoute) -> list[str]:
    """Return the argument names the published schema marks required."""
    return schema_required(route.flat_param_schema)
