"""Shared Prefab UI theme, chart builders, label sanitization, and payload size guard.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import re
from typing import Any

from fastmcp.tools.base import ToolResult
from prefab_ui.app import PrefabApp
from prefab_ui.components.charts import AreaChart, ChartSeries
from prefab_ui.themes import Theme

from ..charts import BLOCKED_BAR_COLOR, DEFAULT_BAR_COLOR
from ..constants import MAX_RESULT_BYTES, json_wire_bytes
from ..errors import ErrorCode, error_payload
from .dashboard.constants import sanitize_curated_label as sanitize_curated_label
from .tool_base import RenderedView

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

DASHBOARD_THEME = Theme(
    accent=220,
    css=f"""
:root, .dark {{
  --chart-1: {DEFAULT_BAR_COLOR};
  --chart-2: #10b981;
  --chart-3: #f59e0b;
  --chart-4: {BLOCKED_BAR_COLOR};
  --chart-5: #8b5cf6;
}}
""",
)


def hex_color_or_default(color: str | None, default: str = DEFAULT_BAR_COLOR) -> str:
    """Return ``color`` only when it matches ``#RRGGBB``, otherwise ``default``."""
    if isinstance(color, str) and _HEX_COLOR_RE.fullmatch(color):
        return color
    return default


def _series_boolean_label(series: dict[str, Any], index: int) -> str:
    if "validated" in series:
        return "validated" if series["validated"] else "not_validated"
    if "encrypted" in series:
        return "encrypted" if series["encrypted"] else "unencrypted"
    return f"series_{index}"


def _extract_series_label(series: dict[str, Any], index: int) -> str:
    for key in ("name", "status", "protocol", "version", "id"):
        value = series.get(key)
        if value is not None and value != "":
            return sanitize_curated_label(value)
    return _series_boolean_label(series, index)


_STATUS_COLORS = {
    "blocked": BLOCKED_BAR_COLOR,
    "default": DEFAULT_BAR_COLOR,
    "allowed": DEFAULT_BAR_COLOR,
}


def _series_color(series: dict[str, Any]) -> str | None:
    for key in ("status", "name"):
        val = str(series.get(key) or "").lower()
        if val in _STATUS_COLORS:
            return hex_color_or_default(_STATUS_COLORS[val])
    return None


def build_chart_series(series_data: list[dict[str, Any]]) -> list[ChartSeries]:
    """Build series metadata with sanitized labels and ``#RRGGBB`` hex-only colors."""
    return [
        ChartSeries(
            dataKey=f"series_{idx}",
            label=_extract_series_label(series, idx),
            color=_series_color(series),
        )
        for idx, series in enumerate(series_data)
    ]


def build_timeseries_area_chart(
    data: Any,
    series: list[ChartSeries],
    *,
    stacked: bool = False,
) -> AreaChart:
    """Build the shared time-series ``AreaChart`` used by ``plotAnalytics`` and dashboard."""
    return AreaChart(
        data=data,
        series=series,
        xAxis="time",
        curve="smooth",
        showDots=False,
        stacked=stacked,
        height=260,
        showLegend=True,
        showTooltip=True,
        showGrid=True,
    )


def rendered_app_bytes(app: PrefabApp) -> int:
    """Measure UTF-8 wire size of ``app.to_json()``."""
    return json_wire_bytes(app.to_json())


def bounded_app_view(app: PrefabApp, summary_markdown: str, surface: str) -> RenderedView | ToolResult:
    """Enforce ``MAX_RESULT_BYTES`` and return ``RenderedView`` or typed ``response_too_large`` refusal."""
    size = rendered_app_bytes(app)
    if size > MAX_RESULT_BYTES:
        return ToolResult(
            structured_content=error_payload(
                ErrorCode.RESPONSE_TOO_LARGE,
                (
                    f"Rendered {surface} is {size:,} bytes, over the {MAX_RESULT_BYTES:,}-byte result ceiling; "
                    "request fewer rows or series, or render one section at a time"
                ),
                result_bytes=size,
                max_result_bytes=MAX_RESULT_BYTES,
            ),
            is_error=True,
        )
    return RenderedView(summary_markdown=summary_markdown, app=app)
