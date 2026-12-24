"""Curated ``FastMCPApp("analytics")`` provider registration (ADR 0005).

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from fastmcp.apps.app import FastMCPApp
from fastmcp.apps.config import AppConfig, app_config_to_meta_dict
from mcp.types import ToolAnnotations

from .renderer import canonical_renderer_uri
from .tool_base import CallbackTool, DigestTool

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


def _tool_builders() -> dict[str, Callable[[], Any]]:
    from .dashboard.callbacks import domainLookup, refreshDashboardSection
    from .dashboard.tool import overviewDashboard
    from .plots import plotAnalytics

    return {
        "plotAnalytics": lambda: plotAnalytics,
        "overviewDashboard": lambda: overviewDashboard,
        "refreshDashboardSection": lambda: refreshDashboardSection,
        "domainLookup": lambda: domainLookup,
    }


def build_analytics_app(
    renderer_uri: str | None = None,
    *,
    title_fn: Callable[[str], str] | None = None,
) -> FastMCPApp:
    """Build the single curated ``FastMCPApp("analytics")`` provider via public ``add_tool``."""
    uri = renderer_uri if renderer_uri is not None else canonical_renderer_uri()
    resolve_title = title_fn if title_fn is not None else (lambda name: name)
    app = FastMCPApp(ANALYTICS_APP_NAME)
    builders = _tool_builders()
    for name, visibility in ANALYTICS_TOOL_DECLARATIONS:
        fn = builders[name]()
        if visibility == "model":
            meta = {"ui": app_config_to_meta_dict(AppConfig(resource_uri=uri, visibility=["model"]))}
            tool = DigestTool.from_function(
                fn,
                name=name,
                title=resolve_title(name),
                description=inspect.getdoc(fn) or "",
                annotations=_READ_ONLY_ANNOTATIONS,
                meta=meta,
            )
        else:
            meta = {"ui": app_config_to_meta_dict(AppConfig(visibility=["app"]))}
            tool = CallbackTool.from_function(
                fn,
                name=name,
                title=resolve_title(name),
                description=inspect.getdoc(fn) or "",
                annotations=_READ_ONLY_ANNOTATIONS,
                meta=meta,
            )
        app.add_tool(tool)
    return app
