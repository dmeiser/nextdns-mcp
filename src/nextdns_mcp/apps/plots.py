"""Analytics plotting entry tool returning ``RenderedView``.

Prefab fixes a chart's ``stacked`` mode at build time, so both chart variants are
pre-built and switched client-side through an ``Rx`` toggle - flipping the view
costs no refetch and no server round-trip.

SPDX-License-Identifier: MIT
"""

import logging
import math
from typing import Annotated, Any, NamedTuple

from fastmcp.tools.base import ToolResult
from pydantic import AliasChoices, Field

from ..charts import (
    extract_series_fields,
    prepare_chart_series,
    series_budget_error,
)
from ..constants import escape_control_chars
from ..errors import ErrorCode, error_payload
from ..transport import MAX_SERIES_RESPONSE_BYTES, fetch_analytics_payload
from ..utils import (
    PARTIALS_VALUES,
    build_series_params,
    is_usable_integer,
    normalize_partials,
    normalize_time_value,
    resolve_default_profile,
)
from .dashboard.formatters import cap_summary_markdown
from .metrics import PLOT_METRICS, PlotMetric
from .tool_base import RenderedView

logger = logging.getLogger(__name__)

PLOT_INTERVAL_MAX = 86400

# Exact ``operationId`` pairs from the OpenAPI spec for every plottable metric:
# (aggregate, time-series). Every key of ``PLOT_METRICS`` has one entry, so the
# ``no_data`` hint can name both operations without a fallback branch.
_METRIC_OPERATIONS: dict[str, tuple[str, str]] = {
    "status": ("getAnalyticsStatus", "getAnalyticsStatusSeries"),
    "devices": ("getAnalyticsDevices", "getAnalyticsDevicesSeries"),
    "protocols": ("getAnalyticsProtocols", "getAnalyticsProtocolsSeries"),
    "queryTypes": ("getAnalyticsQueryTypes", "getAnalyticsQueryTypesSeries"),
    "ipVersions": ("getAnalyticsIPVersions", "getAnalyticsIPVersionsSeries"),
    "dnssec": ("getAnalyticsDNSSEC", "getAnalyticsDNSSECSeries"),
    "encryption": ("getAnalyticsEncryption", "getAnalyticsEncryptionSeries"),
    "reasons": ("getAnalyticsReasons", "getAnalyticsReasonsSeries"),
    "ips": ("getAnalyticsIPs", "getAnalyticsIPsSeries"),
}


def _error_result(payload: dict[str, Any]) -> ToolResult:
    return ToolResult(structured_content=payload, is_error=True)


def _build_series_chart(
    metric: str,
    times: list[str],
    series_data: list[dict[str, Any]],
) -> RenderedView | ToolResult:
    """Both stacked variants are built up front and switched through ``If``/``Else``
    on the ``stacked`` state: Prefab renders ``stacked`` at build time, so a live
    toggle cannot re-stack a single chart."""
    from prefab_ui.actions import ToggleState
    from prefab_ui.app import PrefabApp
    from prefab_ui.components import Button, Column, Heading, Metric, Row
    from prefab_ui.components.control_flow import Else, If
    from prefab_ui.rx import Rx

    from .themes import (
        DASHBOARD_THEME,
        bounded_app_view,
        build_chart_series,
        build_timeseries_area_chart,
    )

    chart_data, chart_series_data, total_queries = prepare_chart_series(times, series_data)
    chart_series = build_chart_series(chart_series_data)

    with Column(gap=4, css_class="p-4") as view:
        with Row(justify="between", align="center"):
            Heading(f"NextDNS Analytics: {metric}", level=2)
            Button("Toggle Stacked", on_click=ToggleState("stacked"))
        with Row(gap=4):
            Metric(label="Total Queries", value=f"{total_queries:,}")
            Metric(label="Data Points", value=str(len(times)))
            Metric(label="Series Count", value=str(len(chart_series_data)))
        with If(Rx("stacked")):
            build_timeseries_area_chart(chart_data, chart_series, stacked=True)
        with Else():
            build_timeseries_area_chart(chart_data, chart_series, stacked=False)

    summary = cap_summary_markdown(
        f"NextDNS Analytics: {metric} ({total_queries:,} total queries across {len(times)} intervals)"
    )
    app = PrefabApp(
        state={"stacked": False, "summary": summary},
        view=view,
        theme=DASHBOARD_THEME,
    )
    return bounded_app_view(app, summary, "analytics chart")


def _validate_interval(interval: int) -> dict[str, Any] | None:
    if not is_usable_integer(interval):
        safe_interval: Any = str(interval) if isinstance(interval, float) and not math.isfinite(interval) else interval
        return error_payload(
            ErrorCode.INVALID_ARGUMENT,
            f"interval must be an integer number of seconds, got {interval}",
            minimum_interval=60,
            max_interval=PLOT_INTERVAL_MAX,
            interval=safe_interval,
        )

    if interval < 60:
        return error_payload(
            ErrorCode.INVALID_ARGUMENT,
            "interval must be at least 60 seconds",
            minimum_interval=60,
        )

    if interval > PLOT_INTERVAL_MAX:
        return error_payload(
            ErrorCode.INVALID_ARGUMENT,
            f"interval must not exceed {PLOT_INTERVAL_MAX} seconds, got {interval}",
            max_interval=PLOT_INTERVAL_MAX,
            interval=interval,
        )

    return None


class _PlotParams(NamedTuple):
    profile_id: str


class _PlotParamsError(NamedTuple):
    error: dict[str, Any]


def _validate_plot_params(
    metric: str,
    interval: int,
    profile_id: str | None,
    from_time: str | int = "-1d",
    to_time: str | int = "now",
) -> _PlotParams | _PlotParamsError:
    if metric not in PLOT_METRICS:
        return _PlotParamsError(
            error_payload(
                ErrorCode.UNSUPPORTED_METRIC,
                f"Unsupported metric: {metric}",
                supported_metrics=sorted(PLOT_METRICS),
            )
        )

    bounds_error = _validate_interval(interval)
    if bounds_error:
        return _PlotParamsError(bounds_error)

    budget_error = series_budget_error(from_time, to_time, interval)
    if budget_error:
        return _PlotParamsError(budget_error)

    resolved = resolve_default_profile(profile_id)
    if resolved[1] is not None:
        return _PlotParamsError(resolved[1])
    return _PlotParams(profile_id=resolved[0])


async def _fetch_series_payload(
    url: str,
    params: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    return await fetch_analytics_payload(url, params, max_response_bytes=MAX_SERIES_RESPONSE_BYTES)


def _normalize_and_validate_partials(partials: str | bool) -> tuple[Any, dict[str, Any] | None]:
    partials = normalize_partials(partials)
    if partials is not None and partials not in PARTIALS_VALUES:
        return partials, error_payload(
            ErrorCode.INVALID_ARGUMENT,
            f"partials must be one of: {', '.join(PARTIALS_VALUES)}; got {partials!r}",
            allowed=list(PARTIALS_VALUES),
            partials=partials,
        )
    return partials, None


async def _fetch_plot_series(metric: str, target_profile: str, params: dict[str, Any]) -> RenderedView | ToolResult:
    url = f"/profiles/{target_profile}/analytics/{metric};series"
    logger.info(
        "Plotting analytics series: %s for profile %s",
        escape_control_chars(metric),
        escape_control_chars(target_profile),
    )

    payload, fetch_error = await _fetch_series_payload(url, params)
    if fetch_error:
        return _error_result(fetch_error)
    if payload is None:
        return _error_result(
            error_payload(ErrorCode.INTERNAL_ERROR, f"{metric} series fetch returned no payload or error")
        )
    return _plot_rendered_series(metric, target_profile, payload)


def _plot_rendered_series(metric: str, target_profile: str, payload: dict[str, Any]) -> RenderedView | ToolResult:
    try:
        times, series_data = extract_series_fields(payload)

        if not times or not series_data:
            agg_op, series_op = _METRIC_OPERATIONS[metric]
            return _error_result(
                error_payload(
                    ErrorCode.NO_DATA,
                    "No time-series data available to plot",
                    metric=metric,
                    profile_id=target_profile,
                    hint=(
                        f"plotAnalytics only renders visual charts when time-series data is present. "
                        f"For raw time-series JSON for '{metric}' (including empty profiles), call "
                        f"{series_op} directly (or via call_tool/search_tools when tool search is enabled); "
                        f"for aggregate totals, call {agg_op} directly (or via call_tool/search_tools)."
                    ),
                )
            )

        return _build_series_chart(metric, times, series_data)
    except (ValueError, TypeError, KeyError, AttributeError):
        logger.error("Error rendering chart")
        return _error_result(error_payload(ErrorCode.INTERNAL_ERROR, "Error rendering chart"))


async def plotAnalytics(
    metric: PlotMetric,
    profile_id: str | None = None,
    from_time: Annotated[str | int, Field(validation_alias=AliasChoices("from_time", "from"))] = "-1d",
    to_time: Annotated[str | int, Field(validation_alias=AliasChoices("to_time", "to"))] = "now",
    interval: Annotated[int, Field(ge=60, le=86400)] = 3600,
    alignment: str = "end",
    timezone: str = "GMT",
    partials: str | bool = "none",
) -> RenderedView | ToolResult:
    """Render an interactive visual time-series chart (Prefab UI) for a NextDNS analytics metric.

    Use ONLY when the user asks to plot, chart, or visualize a time series — NOT for raw
    analytics or time-series data queries (for raw JSON aggregate or time-series analytics,
    call getAnalytics* or getAnalytics*Series directly when listed, or discover and invoke
    them via search_tools/call_tool when tool search is enabled).

    The profile should have recent query history; otherwise the tool returns a ``no_data``
    error whose ``hint`` routes the caller to the matching raw analytics endpoint.

    This tool names its window parameters ``from_time``/``to_time`` in its
    published schema and also accepts ``from``/``to`` as window aliases for
    them. Either spelling sets the window, matching the ``from``/``to`` names
    on the generated ``getAnalytics*Series`` tools.

    Supported metrics: ``status``, ``devices``, ``protocols``, ``queryTypes``,
    ``ipVersions``, ``dnssec``, ``encryption``, ``reasons``, ``ips``.

    Time values can be Unix timestamps or relative strings like ``-1d``.

    Default window: ``from_time="-1d"`` to ``to_time="now"`` (1 day).

    ``partials`` accepts the endpoint's ``none``/``all`` spellings or a boolean
    (``false`` means ``none``, ``true`` means ``all``).

    The ``;series`` endpoint takes no ``limit`` parameter, so this tool
    publishes none: the requested range is the only thing that bounds the
    response. Two server-side limits are enforced before the request is built,
    and each is rejected with an ``invalid_argument`` error naming the limit
    rather than silently adjusted:

    - ``interval`` must be between 60 and 86400 seconds.
    - The range must be interpretable (a Unix timestamp, an ISO 8601
      timestamp, ``now``, or a relative offset such as ``-7d``; a relative
      unit letter is read case-sensitively and a timestamp with no timezone is
      read as UTC), must end after it starts, and spans at most 2000 intervals
      (at most 2000 points per series), so a wide range needs a proportionally
      larger ``interval``.

    What is plotted is bounded independently of what is fetched: the chart draws
    at most 250 downsampled intervals and at most 25 series - the busiest ones,
    with every omitted series summed interval by interval into one ``Other``
    series, so the chart still accounts for the query totals the summary reports.
    A rendered chart over the 262144-byte result ceiling is refused with a
    ``response_too_large`` payload naming its size rather than delivered trimmed.

    Examples:
        - ``plotAnalytics(metric="status", profile_id="<profile id>", from_time="-1d")``
        - ``plotAnalytics(metric="devices", profile_id="<profile id>", from_time="-7d", interval=86400)``
        - a year of data: ``plotAnalytics(metric="status", profile_id="<profile id>", from_time="-1y", interval=43200)``

    Returns:
        A ``RenderedView`` converted by ``DigestTool`` into a Prefab chart with
        a compact Markdown digest, or a typed error ``ToolResult``.
    """
    from_time = normalize_time_value(from_time)
    to_time = normalize_time_value(to_time)
    normalized_partials, partials_error = _normalize_and_validate_partials(partials)
    if partials_error:
        return _error_result(partials_error)

    validated = _validate_plot_params(metric, interval, profile_id, from_time, to_time)
    if isinstance(validated, _PlotParamsError):
        return _error_result(validated.error)

    params: dict[str, Any] = build_series_params(
        from_time=from_time,
        to_time=to_time,
        interval=interval,
        alignment=alignment,
        timezone=timezone,
        partials=normalized_partials,
    )

    return await _fetch_plot_series(metric, validated.profile_id, params)
