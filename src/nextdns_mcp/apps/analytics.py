"""Curated ``FastMCPApp("analytics")`` provider registration (ADR 0005).

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from fastmcp.apps.app import FastMCPApp
from fastmcp.apps.config import AppConfig, app_config_to_meta_dict
from fastmcp.tools.base import ToolResult
from mcp.types import ToolAnnotations

from .renderer import canonical_renderer_uri
from .tool_base import CallbackTool, DigestTool, bind_normalization

ANALYTICS_APP_NAME = "analytics"
_READ_ONLY_ANNOTATIONS = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)

ANALYTICS_TOOL_DECLARATIONS: tuple[tuple[str, str], ...] = (
    ("plotAnalytics", "model"),
    ("overviewDashboard", "model"),
    ("refreshDashboardSection", "app"),
    ("domainLookup", "app"),
)


def analytics_model_tool_names() -> tuple[str, ...]:
    """Model-visible entry tools registered on ``FastMCPApp("analytics")``."""
    return tuple(name for name, visibility in ANALYTICS_TOOL_DECLARATIONS if visibility == "model")


def analytics_app_only_tool_names() -> tuple[str, ...]:
    """App-only read-only callback tools registered on ``FastMCPApp("analytics")``."""
    return tuple(name for name, visibility in ANALYTICS_TOOL_DECLARATIONS if visibility == "app")


def _tool_builders(doh_lookup: Callable[..., Awaitable[dict[str, Any]]]) -> dict[str, Callable[[], Any]]:
    from .dashboard.callbacks import make_domain_lookup, refreshDashboardSection
    from .dashboard.tool import overviewDashboard
    from .plots import plotAnalytics

    return {
        "plotAnalytics": lambda: plotAnalytics,
        "overviewDashboard": lambda: overviewDashboard,
        "refreshDashboardSection": lambda: refreshDashboardSection,
        "domainLookup": lambda: make_domain_lookup(doh_lookup),
    }


def build_analytics_app(
    renderer_uri: str | None = None,
    *,
    title_fn: Callable[[str], str] | None = None,
    doh_lookup: Callable[..., Awaitable[dict[str, Any]]],
    normalizer: Callable[..., Any],
    with_ignored_fn: Callable[[ToolResult, Sequence[str], str], ToolResult],
) -> FastMCPApp:
    """Build the single curated ``FastMCPApp("analytics")`` provider via public ``add_tool``.

    The DoH lookup, the argument normalizer, and the dropped-argument reporter
    are injected by the composition layer (``server``): this module sits in
    the apps layer and never imports the tools or spec layers itself. The
    normalizer and reporter are bound onto dedicated tool subclasses through
    :func:`~nextdns_mcp.apps.tool_base.bind_normalization`.
    """
    uri = renderer_uri if renderer_uri is not None else canonical_renderer_uri()
    resolve_title = title_fn if title_fn is not None else (lambda name: name)
    digest_base = bind_normalization(DigestTool, normalizer=normalizer, with_ignored_fn=with_ignored_fn)
    callback_base = bind_normalization(CallbackTool, normalizer=normalizer, with_ignored_fn=with_ignored_fn)
    app = FastMCPApp(ANALYTICS_APP_NAME)
    builders = _tool_builders(doh_lookup=doh_lookup)
    for name, visibility in ANALYTICS_TOOL_DECLARATIONS:
        fn = builders[name]()
        if visibility == "model":
            meta = {"ui": app_config_to_meta_dict(AppConfig(resource_uri=uri, visibility=["model"]))}
            tool = digest_base.from_function(
                fn,
                name=name,
                title=resolve_title(name),
                description=inspect.getdoc(fn) or "",
                annotations=_READ_ONLY_ANNOTATIONS,
                meta=meta,
            )
        else:
            meta = {"ui": app_config_to_meta_dict(AppConfig(visibility=["app"]))}
            tool = callback_base.from_function(
                fn,
                name=name,
                title=resolve_title(name),
                description=inspect.getdoc(fn) or "",
                annotations=_READ_ONLY_ANNOTATIONS,
                meta=meta,
            )
        app.add_tool(tool)
    return app
