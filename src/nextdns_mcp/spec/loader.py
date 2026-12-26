"""Offerable OpenAPI route catalog parsed once per process.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from fastmcp.utilities.openapi import HTTPRoute, parse_openapi_to_http_routes

SPEC_PATH = Path(__file__).resolve().parent.parent / "nextdns-openapi.yaml"
WITHHELD_OPERATIONS = frozenset({"streamLogs"})


def load_spec(path: Path = SPEC_PATH) -> dict[str, Any]:
    """The spec is data, never code: CSafeLoader (the C-backed safe loader)
    refuses to construct arbitrary Python objects, so a tampered document
    cannot execute anything while loading."""
    with path.open(encoding="utf-8") as handle:
        spec: dict[str, Any] = yaml.load(handle, Loader=yaml.CSafeLoader)
    return spec


_OFFERABLE_ROUTES: tuple[HTTPRoute, ...] | None = None


def _is_offerable(route: HTTPRoute) -> bool:
    return bool(route.operation_id) and route.operation_id not in WITHHELD_OPERATIONS


def spec_routes(spec: dict[str, Any] | None = None) -> list[HTTPRoute]:
    """Return every offerable operation ordered by ``operationId``.

    Caches the shipped document parse as an immutable tuple and returns a fresh
    list per call so callers cannot mutate shared state.
    """
    global _OFFERABLE_ROUTES
    if spec is None and _OFFERABLE_ROUTES is not None:
        return list(_OFFERABLE_ROUTES)
    parsed = parse_openapi_to_http_routes(load_spec() if spec is None else spec)
    offerable = tuple(sorted(filter(_is_offerable, parsed), key=lambda route: str(route.operation_id)))
    if spec is None:
        _OFFERABLE_ROUTES = offerable
    return list(offerable)


def endpoints_for_routes(routes: list[HTTPRoute] | None = None) -> dict[str, tuple[str, str]]:
    """Map ``operationId -> (method, path template)`` for call-log attribution."""
    return {
        str(route.operation_id): (str(route.method), str(route.path))
        for route in (spec_routes() if routes is None else routes)
    }


def spec_tool_names() -> list[str]:
    """Return the offerable operation names without registering tools."""
    return [str(route.operation_id) for route in spec_routes()]
