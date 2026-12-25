"""Caller-facing description strings for OpenAPI-generated tools.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from fastmcp.utilities.openapi import HTTPRoute

from ..utils import schema_required, truncate_at_boundary

DESCRIPTION_MAX_CHARS = 1200


def describe(route: HTTPRoute) -> str:
    """Upstream summaries can be long; trim at a sentence boundary rather than
    mid-word so a truncated description still reads cleanly to the model that
    selects tools from it."""
    summary = (route.summary or "").strip()
    detail = (route.description or "").strip()
    parts = [part for part in (summary, detail) if part]
    parts.append(f"NextDNS API: {route.method} {route.path}")
    return truncate_at_boundary("\n\n".join(parts), DESCRIPTION_MAX_CHARS, sentence=True)


def required(route: HTTPRoute) -> list[str]:
    """Reads the *published* schema as the single source of truth, so a missing-argument
    hint can never name an argument the client's validation would reject anyway."""
    return schema_required(route.flat_param_schema)
