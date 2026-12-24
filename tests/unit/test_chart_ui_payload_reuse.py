"""Single-serialization probes for the bounded analytics result (WORK-449 / #1001).

``bounded_app_result`` used to walk the rendered app with ``to_json`` for the
byte ceiling, discard the dict, and hand the raw app to FastMCP's Prefab
conversion, which walked the same tree again for the wire payload. These tests
pin that the app is serialized once, that the shared payload is byte-for-byte
what the untagged conversion produced, and that the ceiling still refuses at
the same boundary.
"""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastmcp.tools.base import ToolResult
from prefab_ui.app import PrefabApp
from prefab_ui.components import Card, CardContent, CardHeader, CardTitle, Column, Text

from nextdns_mcp import chart_ui
from nextdns_mcp.chart_ui import bounded_app_result
from nextdns_mcp.constants import MAX_RESULT_BYTES


def _analytics_app() -> PrefabApp:
    """A representative analytics page: a text card and the shared time-series chart."""
    chart = chart_ui.build_timeseries_area_chart(
        [
            {"time": "2026-12-01", "queries": 10},
            {"time": "2026-12-02", "queries": 20},
        ],
        chart_ui.build_chart_series([{"name": "queries"}]),
    )
    with Column(gap=4, css_class="p-6") as view, Card(css_class="w-full"):
        with CardHeader():
            CardTitle("Queries")
        with CardContent():
            Column(children=[Text("10 queries"), chart])
    return PrefabApp(view=view)


def _resolver_double() -> Callable[..., Any]:
    """A tool_resolver double that records every reference it was asked about."""

    def resolve(ref: Any) -> Any:
        resolve.seen.append(ref)  # type: ignore[attr-defined]
        return SimpleNamespace(name="__h_peer", local_name="peer", unwrap_result=False)

    resolve.seen = []  # type: ignore[attr-defined]
    return resolve


def test_bounded_app_result_serializes_the_app_once():
    calls: list[dict[str, Any]] = []
    real_to_json = PrefabApp.to_json

    def counting_to_json(self: PrefabApp, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return real_to_json(self, **kwargs)

    with patch.object(PrefabApp, "to_json", counting_to_json):
        result = bounded_app_result(_analytics_app(), "summary", "analytics chart")

    assert result.structured_content is not None
    assert len(calls) == 1, f"the response payload serialized {len(calls)} times"
    assert calls[0].get("tool_resolver") is None, "the size guard should be the single resolver-free serialization"


def test_bounded_app_result_wraps_the_app_and_matches_the_untagged_conversion():
    baseline = ToolResult(content="summary", structured_content=_analytics_app())
    app = _analytics_app()

    result = bounded_app_result(app, "summary", "analytics chart")

    assert type(app) is PrefabApp, "the wrap must leave the caller's app untouched"
    assert isinstance(result, ToolResult)
    assert result.structured_content == baseline.structured_content
    assert result.content == baseline.content


def test_analytics_app_hands_the_resolver_nothing_to_rewrite():
    """The cache-with-resolver shortcut rests here: nothing in an analytics app resolves."""
    resolve = _resolver_double()
    resolver_aware = _analytics_app().to_json(tool_resolver=resolve)
    assert resolve.seen == [], "an analytics app handed the resolver something to rewrite"

    tagged = chart_ui.rendered_app(_analytics_app())
    assert tagged.to_json() == resolver_aware
    assert tagged.to_json(tool_resolver=resolve) == resolver_aware


@pytest.mark.parametrize(("delta", "accepted"), [(0, True), (1, False)])
def test_bounded_app_result_ceiling_boundary_holds(delta: int, accepted: bool):
    probe = PrefabApp(view=Text("x"))
    overhead = chart_ui.rendered_app_bytes(probe) - 1
    app = PrefabApp(view=Text("x" * (MAX_RESULT_BYTES - overhead + delta)))
    assert chart_ui.rendered_app_bytes(app) == MAX_RESULT_BYTES + delta

    result = bounded_app_result(app, "summary", "KPI cards")

    if accepted:
        assert isinstance(result, ToolResult)
        assert result.structured_content is not None
    else:
        assert isinstance(result, dict)
        assert result["code"] == "response_too_large"
        assert result["result_bytes"] == MAX_RESULT_BYTES + delta
        assert result["max_result_bytes"] == MAX_RESULT_BYTES
