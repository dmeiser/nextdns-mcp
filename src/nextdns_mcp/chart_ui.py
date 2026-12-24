"""The Prefab UI chart builders both hand-written analytics surfaces render.

This module is the UI half of the split of the old ``charts`` module (issue
#550): everything here constructs a Prefab component, and ``charts`` - the
range-resolution, payload-shape and series-budget primitives - constructs
nothing. The split exists because ``spec_tools``, the door every generated tool
stands behind, reads only the budgets from ``charts``; a ``prefab_ui`` import in
that module's dependency chain pulled the whole component tree into every
process that never renders a chart.

Like ``charts``, neither analytics surface owns this module: ``tools.plots``
plots one series, ``tools.dashboard`` renders many, and both build their
time-series chart through ``build_timeseries_area_chart`` here. The dashboard
package may not construct an ``AreaChart`` itself - ``tests/unit/test_dashboard_boundaries.py``
holds that line.

What is common to both surfaces but is not a chart - the ceiling on the whole
rendered ``PrefabApp`` they answer with - is guarded here too, by
``bounded_app_result``. The payload cache behind that ceiling -
:class:`RenderedApp`, wrapped by :func:`rendered_app` - lives here as well,
and ``generative`` wraps its renders with the same pair; it sits on this side
of the package so the lazy generative-UI gate in ``catalog`` keeps
``prefab_ui.generative`` and the sandbox out of servers that never render
generated UI.

SPDX-License-Identifier: MIT
"""

from collections.abc import Callable
from typing import Any

from fastmcp.tools.base import ToolResult
from prefab_ui.app import PrefabApp
from prefab_ui.components.charts import AreaChart, ChartSeries
from prefab_ui.themes import Theme
from pydantic import PrivateAttr

from .charts import BLOCKED_BAR_COLOR, DEFAULT_BAR_COLOR
from .constants import MAX_RESULT_BYTES, json_wire_bytes
from .errors import ErrorCode, error_payload
from .utils import sanitize_label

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


def _series_boolean_label(series: dict[str, Any], index: int) -> str:
    """Label a status-shaped entry by its boolean flag, or by position when it has neither."""
    if "validated" in series:
        return "validated" if series["validated"] else "not_validated"
    if "encrypted" in series:
        return "encrypted" if series["encrypted"] else "unencrypted"
    return f"series_{index}"


def _extract_series_label(series: dict[str, Any], index: int) -> str:
    """Return a human-readable label for a time-series data entry.

    Series names come from the upstream API, so the label is sanitized here -
    the single extraction point every chart series passes through.
    """
    for key in ("name", "status", "protocol", "version", "id"):
        value = series.get(key)
        if value is not None and value != "":
            return sanitize_label(value)
    return _series_boolean_label(series, index)


_STATUS_COLORS = {
    "blocked": BLOCKED_BAR_COLOR,
    "default": DEFAULT_BAR_COLOR,
    "allowed": DEFAULT_BAR_COLOR,
}


def _series_color(series: dict[str, Any]) -> str | None:
    """Color blocked queries red and allowed/default queries blue."""
    for key in ("status", "name"):
        val = str(series.get(key) or "").lower()
        if val in _STATUS_COLORS:
            return _STATUS_COLORS[val]
    return None


def build_chart_series(series_data: list[dict[str, Any]]) -> list[ChartSeries]:
    """Build the series metadata list for the Prefab AreaChart."""
    return [
        ChartSeries(
            dataKey=f"series_{idx}",
            label=_extract_series_label(series, idx),
            color=_series_color(series),
        )
        for idx, series in enumerate(series_data)
    ]


def build_timeseries_area_chart(
    data: list[dict[str, Any]],
    series: list[ChartSeries],
) -> AreaChart:
    """Build the time-series ``AreaChart`` both hand-written surfaces render.

    ``tools.plots`` and the dashboard's queries card each carried their own copy
    of the same component kwargs - smooth curve, no dots, 260px tall, legend,
    tooltip and grid on, x-axis the ``time`` key of ``build_chart_data`` rows -
    alongside the shared data and series builders (issue #439). Copies of
    a configuration can only drift, and a drift here would show up as the two
    surfaces rendering the same series differently; this module, which neither
    surface owns, is where that configuration lives.
    """
    return AreaChart(
        data=data,
        series=series,
        xAxis="time",
        curve="smooth",
        showDots=False,
        height=260,
        showLegend=True,
        showTooltip=True,
        showGrid=True,
    )


def rendered_app_bytes(app: PrefabApp) -> int:
    """UTF-8 size of a rendered app as the MCP wire carries it.

    Measured on ``PrefabApp.to_json`` - the document ``structured_content``
    holds once the tool result is built - with :func:`json_wire_bytes`, the one
    measure every result ceiling in this package uses: compact JSON with raw
    UTF-8, no ``\\uXXXX`` escapes. Escaping non-ASCII labels charges up to six
    bytes per character and overstates the ceiling decision; the MCP wire does
    not pay those bytes.
    """
    return json_wire_bytes(app.to_json())


class RenderedApp(PrefabApp):
    """The app one render produced, holding the payload its size guard serialized.

    Both guarded surfaces read one rendered payload more than once:
    ``generate_prefab_ui`` serializes the rendered app to measure
    ``MAX_RESULT_BYTES``, again to walk it for blocked content, and FastMCP's
    Prefab conversion then asks that same app for the same payload to build the
    tool result; ``bounded_app_result`` measures against the ceiling and then
    hands the app to ``ToolResult`` (issue #1001). This class keeps the payload
    from the first serialization, so every reader shares one serialized response
    instead of each asking for its own.

    Prefab's serializer consults ``tool_resolver`` for callable tool references.
    Instances are made only by :func:`rendered_app`, from apps that carry no
    callable reference for a resolver to rewrite: the app ``generate_prefab_ui``
    gets back was built out of the worker's wire frame — every value in it was
    parsed out of JSON — and a hand-built analytics app wires no tool actions.
    In both, the cached payload is what ``to_json`` would have returned with a
    resolver. Those premises are pinned by
    ``test_wire_built_payload_ignores_the_tool_resolver`` and
    ``test_analytics_app_hands_the_resolver_nothing_to_rewrite``.

    The cache lives in a Pydantic private attribute, not in a field, so it
    reaches neither ``model_dump`` nor the wire payload. Only a serialization
    without a resolver is cached: that is the one the size guard measures. A
    caller that brings a resolver before the guard does (nothing in this server
    does) still reaches Prefab's serializer with it forwarded.
    """

    _wire_payload: dict[str, Any] | None = PrivateAttr(default=None)

    @classmethod
    def from_app(cls, app: PrefabApp) -> "RenderedApp":
        """Build a fresh ``RenderedApp`` carrying ``app``'s fields, leaving ``app`` untouched."""
        return cls.model_construct(**{name: getattr(app, name) for name in app.model_fields_set})

    def to_json(self, *, tool_resolver: Callable[..., Any] | None = None) -> dict[str, Any]:
        """Serialize on the first call; give every reader its own top-level dict.

        FastMCP annotates the payload it receives with tool-reference identities
        and middleware may attach more metadata, so every call hands out a fresh
        shallow copy of the cached payload: a consumer's edits cannot change the
        bytes the guard measured or what a later reader sees. Nested values
        remain shared, so those must not be mutated by consumers.
        """
        payload = self._wire_payload
        if payload is None:
            payload = super().to_json(tool_resolver=tool_resolver)
            if tool_resolver is None:
                self._wire_payload = payload
        return dict(payload)


def rendered_app(app: PrefabApp) -> PrefabApp:
    """Wrap the app one render produced, so its payload is serialized once.

    A fresh :class:`RenderedApp` carries the app's fields across explicitly,
    rather than re-tagging ``app``'s class in place or writing into its instance
    dictionary. Anything that is not a plain :class:`PrefabApp` (a stub injected
    by a test, or an app already wrapped) is handed on untouched.
    """
    if type(app) is not PrefabApp:
        return app
    return RenderedApp.from_app(app)


def bounded_app_result(app: PrefabApp, summary: str, surface: str) -> ToolResult | dict[str, Any]:
    """Wrap a rendered app in a ToolResult, or refuse it when it breaches the byte ceiling.

    Both analytics surfaces end here, so the ceiling is one gate rather than a
    check each surface remembers to write. Over it, the answer is the typed
    ``response_too_large`` payload the transport already uses for an oversized
    upstream document, naming the size and the limit; the caller lowers ``limit``
    or renders one section instead of getting a page that was quietly cut down.

    The app is wrapped in a :class:`RenderedApp` before it is measured, so the
    payload the ceiling serializes is the payload ``ToolResult`` later hands to
    FastMCP's Prefab conversion (issue #1001): the tree is walked and dumped
    once, not once for the guard and again for the wire. Why the wrap is sound
    for an analytics app is stated on :class:`RenderedApp`.
    """
    app = rendered_app(app)
    size = rendered_app_bytes(app)
    if size > MAX_RESULT_BYTES:
        return error_payload(
            ErrorCode.RESPONSE_TOO_LARGE,
            (
                f"Rendered {surface} is {size:,} bytes, over the {MAX_RESULT_BYTES:,}-byte result ceiling; "
                "request fewer rows or series, or render one section at a time"
            ),
            result_bytes=size,
            max_result_bytes=MAX_RESULT_BYTES,
        )
    return ToolResult(content=summary, structured_content=app)
