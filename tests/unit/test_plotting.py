"""Tests for the analytics plotting helpers and tool wrappers."""

import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastmcp.tools.base import ToolResult
from prefab_ui.components.charts import ChartSeries

from nextdns_mcp import charts as charts_module
from nextdns_mcp import clients as client_module
from nextdns_mcp import spec as spec_tools
from nextdns_mcp import utils as utils_module
from nextdns_mcp.apps import plots as plots_module
from nextdns_mcp.apps import themes as chart_ui_module
from nextdns_mcp.apps.plots import plotAnalytics
from nextdns_mcp.apps.tool_base import RenderedView as _RenderedView
from nextdns_mcp.resources import ServerResources
from tests.unit._import_isolation_support import assert_import_excludes


def _wire(res):
    """Convert RenderedView to ToolResult and unwrap error ToolResult payload dicts."""
    if isinstance(res, _RenderedView):
        return ToolResult(content=res.summary_markdown, structured_content=res.app.to_json())
    if isinstance(res, ToolResult) and res.is_error:
        return res.structured_content
    return res


def _make_response(json_data):
    """Build a mock httpx.Response returning ``json_data``."""
    response = MagicMock()
    response.status_code = 200
    response.content = b'{"dummy": true}'
    response.json.return_value = json_data
    return response


class TestNoMatplotlibDependency:
    """Regression tests (issue #165): matplotlib is replaced by Prefab and not imported."""

    def test_importing_server_does_not_import_matplotlib(self):
        assert_import_excludes(["import nextdns_mcp.server", "import nextdns_mcp.tools"], "matplotlib")


class TestNoPrefabInGeneratedToolPath:
    """The generated-tool door stays UI-free (issue #550).

    ``spec_tools`` prices series requests through ``charts``; the Prefab
    builders that need the component tree live in ``chart_ui``. A ``prefab_ui``
    import back in ``charts`` pulls that tree into every process that imports
    the spec tool surface and renders nothing.
    """

    def test_importing_spec_tools_does_not_import_prefab_ui(self):
        assert_import_excludes(["import nextdns_mcp.spec"], "prefab_ui")


class TestExtractSeriesLabel:
    """Tests for _extract_series_label."""

    def test_name_label(self):
        assert chart_ui_module._extract_series_label({"name": "example.com"}, 0) == "example.com"

    def test_status_label(self):
        assert chart_ui_module._extract_series_label({"status": "blocked"}, 0) == "blocked"

    def test_protocol_label(self):
        assert chart_ui_module._extract_series_label({"protocol": "DoH"}, 0) == "DoH"

    def test_version_label(self):
        assert chart_ui_module._extract_series_label({"version": "IPv4"}, 0) == "IPv4"

    def test_id_label(self):
        assert chart_ui_module._extract_series_label({"id": "device1"}, 0) == "device1"

    def test_validated_true_label(self):
        assert chart_ui_module._extract_series_label({"validated": True}, 0) == "validated"

    def test_validated_false_label(self):
        assert chart_ui_module._extract_series_label({"validated": False}, 0) == "not_validated"

    def test_encrypted_true_label(self):
        assert chart_ui_module._extract_series_label({"encrypted": True}, 0) == "encrypted"

    def test_encrypted_false_label(self):
        assert chart_ui_module._extract_series_label({"encrypted": False}, 0) == "unencrypted"

    def test_fallback_index_label(self):
        assert chart_ui_module._extract_series_label({"queries": []}, 3) == "series_3"

    def test_series_label_strips_control_characters(self):
        assert chart_ui_module._extract_series_label({"name": "example.com\r\nINJECTED"}, 0) == ("example.comINJECTED")

    def test_series_label_caps_oversized_names(self):
        result = chart_ui_module._extract_series_label({"name": "n" * 300}, 0)
        assert len(result) == 80

    def test_chart_series_uses_sanitized_labels(self):
        series = chart_ui_module.build_chart_series([{"name": "a\x00b"}])
        assert series[0].label == "ab"


class TestPaletteConstants:
    """The shared palette lives once, in the UI-free ``charts`` (issue #1262)."""

    def test_constants_are_the_dashboard_palette(self):
        assert charts_module.DEFAULT_BAR_COLOR == "#3b82f6"
        assert charts_module.BLOCKED_BAR_COLOR == "#ef4444"

    def test_surfaces_reuse_the_charts_constants(self):
        from nextdns_mcp.apps.dashboard import components as components_module

        assert components_module.DEFAULT_BAR_COLOR == charts_module.DEFAULT_BAR_COLOR
        assert chart_ui_module._STATUS_COLORS["blocked"] == charts_module.BLOCKED_BAR_COLOR
        assert chart_ui_module._STATUS_COLORS["default"] == charts_module.DEFAULT_BAR_COLOR
        assert chart_ui_module._STATUS_COLORS["allowed"] == charts_module.DEFAULT_BAR_COLOR
        assert charts_module.DEFAULT_BAR_COLOR in chart_ui_module.DASHBOARD_THEME.css
        assert charts_module.BLOCKED_BAR_COLOR in chart_ui_module.DASHBOARD_THEME.css


class TestSeriesColor:
    """Tests for series color determination."""

    def test_series_color(self):
        assert chart_ui_module._series_color({"status": "blocked"}) == "#ef4444"
        assert chart_ui_module._series_color({"status": "default"}) == "#3b82f6"
        assert chart_ui_module._series_color({"name": "allowed"}) == "#3b82f6"
        assert chart_ui_module._series_color({"name": "something_else"}) is None


class TestParseSeriesTimestamp:
    """Tests for _parse_series_timestamp."""

    def test_parses_z_timestamp(self):
        ts = charts_module._parse_series_timestamp("2024-01-15T10:30:00Z")
        assert ts.year == 2024
        assert ts.month == 1
        assert ts.day == 15
        assert ts.hour == 10
        assert ts.minute == 30
        assert ts.tzinfo is not None
        assert ts.utcoffset() == timedelta(0)

    def test_parses_offset_timestamp(self):
        ts = charts_module._parse_series_timestamp("2024-01-15T10:30:00+00:00")
        assert ts.year == 2024

    def test_parses_microseconds_with_z(self):
        ts = charts_module._parse_series_timestamp("2024-01-15T10:30:00.123456Z")
        assert ts.microsecond == 123456
        assert ts.tzinfo is not None
        assert ts.utcoffset() == timedelta(0)

    def test_parses_microseconds_fallback(self):
        ts = charts_module._parse_series_timestamp("2024-01-15T10:30:00.123456+00:00")
        assert ts.year == 2024
        assert ts.microsecond == 123456

    def test_parses_whole_second_without_timezone(self):
        # Regression (issue #186): the old single %f-bearing strptime fallback
        # could not match a whole-second timestamp, so it leaked a bare
        # ValueError from strptime.
        ts = charts_module._parse_series_timestamp("2024-01-15T10:30:00")
        assert ts.year == 2024
        assert ts.hour == 10
        assert ts.minute == 30
        assert ts.second == 0
        # A zone-less value is anchored to UTC so it denotes the same instant
        # regardless of the host's local timezone.
        assert ts.utcoffset() == timedelta(0)

    def test_parses_colonless_offset(self):
        ts = charts_module._parse_series_timestamp("2024-01-15T10:30:00+0000")
        assert (ts.hour, ts.minute) == (10, 30)
        assert ts.utcoffset() == timedelta(0)

        ts_fractional = charts_module._parse_series_timestamp("2024-01-15T10:30:00.123456+0000")
        assert ts_fractional.microsecond == 123456
        assert ts_fractional.utcoffset() == timedelta(0)

    def test_malformed_timestamp_raises_value_error(self):
        with pytest.raises(ValueError):
            charts_module._parse_series_timestamp("not-a-timestamp")


class TestBuildSeriesChart:
    """Tests for Prefab chart construction helpers."""

    def test_build_chart_point_validates_and_aligns(self):
        query_lists = charts_module._extract_series_queries(
            [
                {"name": "blocked", "queries": [10, 20]},
                {"name": "allowed", "queries": [5]},
            ]
        )
        series_keys = ["series_0", "series_1"]
        point0 = charts_module._build_chart_point("2024-01-15T10:00:00Z", 0, query_lists, series_keys)
        assert point0 == {"time": "2024-01-15T10:00:00Z", "series_0": 10, "series_1": 5}

        point1 = charts_module._build_chart_point("2024-01-15T11:00:00Z", 1, query_lists, series_keys)
        assert point1 == {"time": "2024-01-15T11:00:00Z", "series_0": 20, "series_1": 0}

    def test_build_chart_point_raises_for_invalid_timestamp(self):
        with pytest.raises(ValueError):
            charts_module._build_chart_point("bad-timestamp", 0, [[1]], ["series_0"])

    def test_extract_series_queries_coalesces_missing_queries(self):
        lists = charts_module._extract_series_queries(
            [{"name": "a"}, {"name": "b", "queries": None}, {"name": "c", "queries": [7]}]
        )
        assert lists == [[], [], [7]]

    def test_build_chart_data_reads_each_series_query_list_once(self):
        # The defect: the query list was re-read from every series for every
        # timestamp, so a 2,000-point chart over 10 series cost 20,000 lookups.
        class _CountingSeries(dict):
            get_calls = 0

            def get(self, key, default=None):
                if key == "queries":
                    self.get_calls += 1
                return super().get(key, default)

        blocked, allowed = (
            _CountingSeries(name="blocked", queries=[10, 20, 30]),
            _CountingSeries(name="allowed", queries=[5, 6]),
        )
        times = [f"2024-01-15T10:0{idx}:00Z" for idx in range(3)]
        data = charts_module.build_chart_data(times, [blocked, allowed])

        assert data == [
            {"time": "2024-01-15T10:00:00Z", "series_0": 10, "series_1": 5},
            {"time": "2024-01-15T10:01:00Z", "series_0": 20, "series_1": 6},
            {"time": "2024-01-15T10:02:00Z", "series_0": 30, "series_1": 0},
        ]
        assert blocked.get_calls == 1, "query list read once per series, not per timestamp"
        assert allowed.get_calls == 1, "query list read once per series, not per timestamp"

    def test_build_chart_data_parses_each_timestamp_once(self, monkeypatch):
        calls: list[str] = []

        def _counting_parse(value: str):
            calls.append(value)
            return real_parse(value)

        real_parse = charts_module._parse_series_timestamp
        monkeypatch.setattr(charts_module, "_parse_series_timestamp", _counting_parse)
        times = [f"2024-01-15T10:0{idx}:00Z" for idx in range(3)]
        charts_module.build_chart_data(times, [{"queries": [1, 2, 3]}, {"queries": [4, 5, 6]}])
        assert calls == times

    def test_build_chart_series_extracts_labels(self):
        series_data = [
            {"name": "blocked", "queries": [10]},
            {"status": "allowed", "queries": [5]},
            {"queries": [1]},
        ]
        series = chart_ui_module.build_chart_series(series_data)
        assert len(series) == 3
        assert series[0].data_key == "series_0" and series[0].label == "blocked"
        assert series[1].data_key == "series_1" and series[1].label == "allowed"
        assert series[2].data_key == "series_2" and series[2].label == "series_2"

    def test_build_series_chart_returns_tool_result_with_prefab(self):
        times = ["2024-01-15T10:00:00Z", "2024-01-15T11:00:00Z"]
        series_data = [
            {"name": "blocked", "queries": [10, 20]},
            {"name": "allowed", "queries": [5, 8]},
        ]
        result = _wire(plots_module._build_series_chart("status", times, series_data))
        assert isinstance(result, ToolResult)
        assert len(result.content) == 1
        assert result.content[0].text == "NextDNS Analytics: status (43 total queries across 2 intervals)"
        assert isinstance(result.structured_content, dict)
        assert "$prefab" in result.structured_content
        assert "view" in result.structured_content


class TestTimeseriesAreaChartFactory:
    """The shared AreaChart configuration both analytics surfaces render (issue #439)."""

    @staticmethod
    def _serialized(component):
        """The component dict as it reaches structured_content: aliases on, nulls off."""
        return {k: v for k, v in component.model_dump(exclude={"id"}, by_alias=True).items() if v is not None}

    def test_build_timeseries_area_chart_carries_the_shared_config(self):
        chart = chart_ui_module.build_timeseries_area_chart(
            [{"time": "2024-01-15T10:00:00Z", "series_0": 10}],
            [ChartSeries(dataKey="series_0", label="blocked", color=None)],
        )
        config = self._serialized(chart)
        assert config["type"] == "AreaChart"
        assert config["xAxis"] == "time"
        assert config["curve"] == "smooth"
        assert config["showDots"] is False
        assert config["height"] == 260
        assert config["showLegend"] is True
        assert config["showTooltip"] is True
        assert config["showGrid"] is True

    def test_plot_call_site_renders_the_factory_chart(self):
        times = ["2024-01-15T10:00:00Z", "2024-01-15T11:00:00Z"]
        series_data = [
            {"name": "blocked", "queries": [10, 20]},
            {"name": "allowed", "queries": [5, 8]},
        ]
        result = _wire(plots_module._build_series_chart("status", times, series_data))
        rendered = result.structured_content["view"]["children"][0]["children"][2]["else"][0]
        assert rendered == self._serialized(
            chart_ui_module.build_timeseries_area_chart(
                charts_module.build_chart_data(times, series_data),
                chart_ui_module.build_chart_series(series_data),
            )
        )


class TestChartSeriesDownsampling:
    """Tests for charts.downsample_chart_series and payload bounding in _build_series_chart."""

    def test_downsample_at_or_below_budget_retains_full_resolution(self):
        """At or below PLOT_CHART_MAX_POINTS, data is returned unchanged."""
        times = [f"2024-01-01T{i:02d}:00:00Z" for i in range(10)]
        series_data = [{"name": "example.com", "queries": list(range(10))}]
        out_times, out_series = charts_module.downsample_chart_series(times, series_data)
        assert out_times == times
        assert out_series == series_data

        times_250 = [f"2024-01-01T{i:05d}" for i in range(250)]
        series_250 = [{"name": "example.com", "queries": [1] * 250}]
        out_times_250, out_series_250 = charts_module.downsample_chart_series(times_250, series_250)
        assert len(out_times_250) == 250
        assert out_times_250 == times_250
        assert out_series_250 == series_250

    def test_downsample_above_budget_bounds_points_and_preserves_totals(self):
        """Above PLOT_CHART_MAX_POINTS, series is downsampled into <= 250 buckets with sums."""
        times_251 = [f"2024-01-01T{i:05d}" for i in range(251)]
        series_251 = [{"name": "s1", "queries": [3] * 251}]
        out_times_251, out_series_251 = charts_module.downsample_chart_series(times_251, series_251)
        assert len(out_times_251) == 126
        assert len(out_times_251) <= charts_module.PLOT_CHART_MAX_POINTS
        assert sum(out_series_251[0]["queries"]) == 251 * 3

        times_2000 = [f"2024-01-01T{i:05d}" for i in range(2000)]
        series_2000 = [
            {"name": "s1", "queries": [2] * 2000},
            {"name": "s2", "queries": [5] * 2000},
        ]
        out_times_2000, out_series_2000 = charts_module.downsample_chart_series(times_2000, series_2000)
        assert len(out_times_2000) == 250
        assert sum(out_series_2000[0]["queries"]) == 2000 * 2
        assert sum(out_series_2000[1]["queries"]) == 2000 * 5

        times_2001 = [f"2024-01-01T{i:05d}" for i in range(2001)]
        series_2001 = [{"name": "s1", "queries": [3] * 2001}]
        out_times_2001, out_series_2001 = charts_module.downsample_chart_series(times_2001, series_2001)
        assert len(out_times_2001) == 223
        assert sum(out_series_2001[0]["queries"]) == 2001 * 3

        times_5000 = [f"2024-01-01T{i:05d}" for i in range(5000)]
        series_5000 = [{"name": f"s{i}", "queries": [i + 1] * 5000} for i in range(4)]
        out_times_5000, out_series_5000 = charts_module.downsample_chart_series(times_5000, series_5000)
        assert len(out_times_5000) == 250
        for i in range(4):
            assert sum(out_series_5000[i]["queries"]) == 5000 * (i + 1)

    def test_downsample_handles_missing_or_short_queries(self):
        """Missing or shorter queries lists sum gracefully without error."""
        times = [f"2024-01-01T{i:05d}" for i in range(252)]
        series_data = [
            {"name": "none_queries", "queries": None},
            {"name": "missing_queries"},
            {"name": "short_queries", "queries": [10, 20]},
        ]
        out_times, out_series = charts_module.downsample_chart_series(times, series_data)
        assert len(out_times) == 126
        assert out_series[0]["queries"] == [0] * 126
        assert out_series[1]["queries"] == [0] * 126
        assert out_series[2]["queries"][:2] == [30, 0]
        assert sum(out_series[2]["queries"]) == 30

    def test_build_series_chart_payload_bounded_and_totals_preserved(self):
        """_build_series_chart downsamples structured_content data when points exceed budget."""
        n_points = 2001
        times = [f"2024-01-01T{(i // 3600) % 24:02d}:{(i // 60) % 60:02d}:{i % 60:02d}" for i in range(n_points)]
        data = [{"name": "qname:example.com", "queries": [3] * n_points}]
        result = _wire(plots_module._build_series_chart("by_qname", times, data))

        assert isinstance(result, ToolResult)
        chart = result.structured_content["view"]["children"][0]["children"][2]["else"][0]
        rows = chart["data"]
        assert len(rows) <= charts_module.PLOT_CHART_MAX_POINTS
        assert len(rows) == 223

        metrics = {
            c["label"]: c["value"]
            for c in result.structured_content["view"]["children"][0]["children"][1]["children"]
            if c.get("type") == "Metric"
        }
        assert metrics["Total Queries"] == "6,003"
        # The true upstream interval count, not the downsampled row count (issue #550):
        # the chart carries 223 buckets, the series carried 2001 intervals.
        assert metrics["Data Points"] == "2001"
        assert "6,003 total queries across 2001 intervals" in result.content[0].text


class TestChartSeriesRenderCap:
    """The series render cap: busiest kept, the rest rolled up, the whole answer still counted.

    A ``;series`` answer carries one series per grouped value, so the series count
    is the one dimension the range budget does not bound: chart rows are dense, and
    100 series cost 250 x 100 point values before anything was drawn (issue #789).
    """

    def test_within_budget_the_series_come_back_untouched(self):
        series_data = [{"name": f"s{i}", "queries": [i, i]} for i in range(charts_module.CHART_MAX_SERIES)]
        assert charts_module.cap_chart_series(series_data) is series_data

    def test_busiest_series_are_kept_and_the_rest_rolled_into_one(self):
        series_data = [{"name": f"s{i}", "queries": [i, 1]} for i in range(100)]
        capped = charts_module.cap_chart_series(series_data)

        assert len(capped) == charts_module.CHART_MAX_SERIES
        assert [series["name"] for series in capped[:3]] == ["s99", "s98", "s97"]
        rollup = capped[-1]
        assert rollup["name"] == charts_module.CHART_ROLLUP_LABEL
        assert rollup["queries"] == [sum(range(76)), 76]
        assert sum(sum(series["queries"]) for series in capped) == sum(sum(s["queries"]) for s in series_data)

    def test_rollup_pads_short_series_and_prices_a_null_series_at_zero(self):
        series_data = [{"name": f"s{i}", "queries": [10]} for i in range(charts_module.CHART_MAX_SERIES)] + [
            {"name": "short", "queries": [1, 2]},
            {"name": "none", "queries": None},
        ]
        rollup = charts_module.cap_chart_series(series_data)[-1]
        assert rollup["queries"] == [11, 2]

    def test_rollup_zeroes_the_whole_interval_after_overflow(self):
        max_float = 1.7976931348623157e308
        series_data = [
            {"name": "kept", "queries": [max_float, 0]},
            {"name": "a", "queries": [1e308, 0]},
            {"name": "b", "queries": [1e308, 0]},
            {"name": "late", "queries": [5, 0]},
        ]
        capped = charts_module.cap_chart_series(series_data, max_series=2)
        assert [series["name"] for series in capped] == ["kept", charts_module.CHART_ROLLUP_LABEL]
        # All omitted values for interval 0 are summed at once: a late small
        # series cannot resurrect a bucket that already overflowed.
        assert capped[-1]["queries"] == [0, 0]

    def test_non_numeric_counts_do_not_break_ranking_or_rollup(self):
        series_data = [
            {"name": "kept", "queries": [10, 1]},
            {"name": "bad", "queries": ["oops", None, float("inf")]},
        ]
        capped = charts_module.cap_chart_series(series_data, max_series=1)
        assert [series["name"] for series in capped] == [charts_module.CHART_ROLLUP_LABEL]
        assert capped[-1]["queries"] == [10, 1, 0]

    def test_build_series_chart_caps_series_before_building_rows(self):
        """The dense rows are built from the capped series, so 100 series cost 26 columns."""
        times = [f"2024-01-{(i // 24) + 1:02d}T{i % 24:02d}:00:00Z" for i in range(250)]
        data = [{"name": f"dev{i}", "queries": [i + 1] * 250} for i in range(100)]
        result = _wire(plots_module._build_series_chart("by_qname", times, data))

        assert isinstance(result, ToolResult)
        chart = result.structured_content["view"]["children"][0]["children"][2]["else"][0]
        series_keys = [key for key in chart["data"][0] if key != "time"]
        assert len(series_keys) == charts_module.CHART_MAX_SERIES
        assert len(chart["series"]) == charts_module.CHART_MAX_SERIES
        assert chart["series"][-1]["label"] == charts_module.CHART_ROLLUP_LABEL
        assert sum(sum(row[key] for key in series_keys) for row in chart["data"]) == sum(range(1, 101)) * 250

        metrics = {
            c["label"]: c["value"]
            for c in result.structured_content["view"]["children"][0]["children"][1]["children"]
            if c.get("type") == "Metric"
        }
        assert metrics["Series Count"] == str(charts_module.CHART_MAX_SERIES)
        assert f"{sum(range(1, 101)) * 250:,} total queries" in result.content[0].text

    def test_build_series_chart_over_the_result_ceiling_is_refused(self, monkeypatch):
        """A chart that still breaches the byte ceiling is a typed refusal, not a trimmed chart."""
        monkeypatch.setattr(chart_ui_module, "MAX_RESULT_BYTES", 1)
        result = _wire(
            plots_module._build_series_chart("status", ["2024-01-15T10:00:00Z"], [{"name": "blocked", "queries": [10]}])
        )
        assert result["code"] == "response_too_large"
        assert result["max_result_bytes"] == 1
        assert result["result_bytes"] > 1

    def test_a_full_series_answer_stays_under_the_result_ceiling(self):
        """100 series x 250 intervals: the worst case the range budget allows, rendered."""
        times = [f"2024-01-{(i // 24) + 1:02d}T{i % 24:02d}:00:00Z" for i in range(250)]
        data = [{"name": f"dev{i}", "queries": list(range(i + 1, i + 251))} for i in range(100)]
        result = _wire(plots_module._build_series_chart("devices", times, data))

        assert isinstance(result, ToolResult)
        wire = json.dumps(result.structured_content, separators=(",", ":")).encode("utf-8")
        assert len(wire) <= chart_ui_module.MAX_RESULT_BYTES


class TestChartSeriesPreparation:
    """Shared validation, summary totals, and JSON-safe integer bounds (issue #976)."""

    @staticmethod
    def _metrics(result):
        return {
            c["label"]: c["value"]
            for c in result.structured_content["view"]["children"][0]["children"][1]["children"]
            if c.get("type") == "Metric"
        }

    def test_build_series_chart_sanitizes_invalid_counts_before_totalling(self):
        times = ["2024-01-15T10:00:00Z", "2024-01-15T11:00:00Z"]
        series_data = [
            {"name": "none", "queries": [None, 10]},
            {"name": "text", "queries": ["bad", 7]},
            {"name": "nonfinite", "queries": [float("nan"), float("inf")]},
            {"name": "bool", "queries": [True, 3]},
        ]
        result = _wire(plots_module._build_series_chart("status", times, series_data))

        assert isinstance(result, ToolResult)
        assert "20 total queries across 2 intervals" in result.content[0].text
        assert self._metrics(result)["Total Queries"] == "20"
        chart = result.structured_content["view"]["children"][0]["children"][2]["else"][0]
        assert [row["series_0"] for row in chart["data"]] == [0, 10]
        assert [row["series_1"] for row in chart["data"]] == [0, 7]
        assert [row["series_2"] for row in chart["data"]] == [0, 0]
        assert [row["series_3"] for row in chart["data"]] == [0, 3]

    def test_build_series_chart_bounds_unsafe_integer_totals(self):
        times = ["2024-01-15T10:00:00Z", "2024-01-15T11:00:00Z"]
        series_data = [
            {"name": "a", "queries": [2**53 - 1, 1]},
            {"name": "b", "queries": [2**53 - 1, 5]},
        ]
        result = _wire(plots_module._build_series_chart("status", times, series_data))

        assert isinstance(result, ToolResult)
        assert "0 total queries across 2 intervals" in result.content[0].text
        assert self._metrics(result)["Total Queries"] == "0"
        chart = result.structured_content["view"]["children"][0]["children"][2]["else"][0]
        assert [row["series_0"] for row in chart["data"]] == [2**53 - 1, 1]
        assert [row["series_1"] for row in chart["data"]] == [2**53 - 1, 5]

    def test_bucket_sums_above_js_safe_integer_fall_back_to_zero(self):
        assert charts_module._sum_query_bucket([2**53 - 1, 1]) == 0
        assert charts_module._sum_query_bucket([2**53 - 1, 0]) == 2**53 - 1
        times = ["2024-01-01T00:00:00Z", "2024-01-01T01:00:00Z"]
        _, out_series = charts_module.downsample_chart_series(times, [{"queries": [2**53 - 1, 1]}], max_points=1)
        assert out_series[0]["queries"] == [0]

    def test_series_total_queries_sanitizes_and_bounds(self):
        assert (
            charts_module.series_total_queries([{"queries": [1, 2.5, None, "3", True, float("inf"), float("nan")]}])
            == 3.5
        )
        assert charts_module.series_total_queries([{"queries": [2**53 - 1, 1]}]) == 0
        assert charts_module.series_total_queries([{"queries": [1e308, 1e308]}]) == 0
        assert charts_module.series_total_queries([{"queries": [10**400, 1.5]}]) == 1.5

    def test_prepare_chart_series_validates_each_series_once(self, monkeypatch):
        class _CountingSeries(dict):
            get_calls = 0

            def get(self, key, default=None):
                if key == "queries":
                    self.get_calls += 1
                return super().get(key, default)

        times = [f"2024-01-{i // 24 + 1:02d}T{i % 24:02d}:00:00Z" for i in range(300)]
        series_data = [_CountingSeries(name=f"s{i}", queries=[i + 1] * 300) for i in range(30)]
        validations = 0
        real_finite = charts_module._finite_query_count

        def _counting_finite(value):
            nonlocal validations
            validations += 1
            return real_finite(value)

        monkeypatch.setattr(charts_module, "_finite_query_count", _counting_finite)
        result = _wire(plots_module._build_series_chart("status", times, series_data))

        expected_total = sum(sum([i + 1] * 300) for i in range(30))
        assert isinstance(result, ToolResult)
        assert validations == 30 * 300
        assert [s.get_calls for s in series_data] == [1] * 30
        assert self._metrics(result)["Total Queries"] == f"{expected_total:,}"
        chart = result.structured_content["view"]["children"][0]["children"][2]["else"][0]
        assert len(chart["series"]) == charts_module.CHART_MAX_SERIES
        assert len(chart["data"]) == 150
        series_keys = [key for key in chart["data"][0] if key != "time"]
        assert sum(sum(row[key] for key in series_keys) for row in chart["data"]) == expected_total

    def test_prepare_chart_series_keeps_busiest_series_past_safe_integer_sum(self):
        times = ["2024-01-15T10:00:00Z", "2024-01-15T11:00:00Z"]
        series_data = [{"name": "busiest", "queries": [2**53 - 1, 1]}] + [
            {"name": f"s{i}", "queries": [1, 0]} for i in range(25)
        ]
        chart_data, chart_series_data, total_queries = charts_module.prepare_chart_series(times, series_data)

        assert chart_series_data[0]["name"] == "busiest"
        assert [row["series_0"] for row in chart_data] == [2**53 - 1, 1]
        assert chart_series_data[-1]["name"] == charts_module.CHART_ROLLUP_LABEL
        assert [row["series_24"] for row in chart_data] == [2, 0]
        assert total_queries == 0


@pytest.fixture
def now():
    """A fixed clock so relative from/to values resolve deterministically."""
    return 1_700_000_000.0


class _StreamedResponse:
    """Async-CM stand-in for a streaming httpx response (the capped path)."""

    is_stream_consumed = False

    def __init__(self, status_code: int, body: bytes, request: httpx.Request) -> None:
        self.status_code = status_code
        self.headers = httpx.Headers()
        self.request = request
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def aiter_bytes(self):
        yield self._body

    async def aiter_raw(self):
        yield self._body


@pytest.fixture
def mock_api_client(monkeypatch):
    """Replace the module-level api_client with an AsyncMock.

    Both the generated ``;series`` tools and ``plotAnalytics`` STREAM under a
    response cap - so ``.stream`` returns a real async-CM over a canned body
    (``stream_state``) and records the call.
    """
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-api-key")
    client = AsyncMock()
    client.stream_state = {"body": json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()}
    client.stream_calls: list[dict] = []

    def _stream(method, url, params=None, json=None, **kwargs):
        client.stream_calls.append({"method": method, "url": url, "params": params})
        return _StreamedResponse(200, client.stream_state["body"], httpx.Request(method, url))

    client.stream = _stream
    monkeypatch.setattr(client_module, "create_nextdns_client", lambda: client)
    # Bind only the owner channel: these tests set config (the default
    # profile) from the process environment after this fixture runs, so the
    # serving server's config snapshot must stay unbound for those reads -
    # the same split the response-ceiling tests use.
    resources = ServerResources(api_client=client_module.ApiClientOwner())
    monkeypatch.setattr(client_module, "request_resources", lambda: resources)
    return client


@pytest.fixture
def sample_series_payload():
    """Return a sample time-series API payload."""
    return {
        "meta": {
            "series": {
                "times": ["2024-01-15T10:00:00Z", "2024-01-15T11:00:00Z"],
            }
        },
        "data": [
            {"name": "blocked", "queries": [10, 20]},
        ],
    }


class TestPlotAnalyticsSeriesImpl:
    """Tests for plotAnalytics."""

    @pytest.mark.asyncio
    async def test_unsupported_metric_returns_error(self, clean_env):
        result = _wire(await plots_module.plotAnalytics("notametric"))
        assert "error" in result
        assert "Unsupported metric" in result["error"]

    @pytest.mark.asyncio
    async def test_domains_metric_returns_error(self, clean_env):
        result = _wire(await plots_module.plotAnalytics("domains"))
        assert "error" in result
        assert "Unsupported metric" in result["error"]

    @pytest.mark.asyncio
    async def test_interval_too_small_returns_error(self, clean_env):
        result = _wire(await plots_module.plotAnalytics("status", interval=30))
        assert "error" in result
        assert "interval must be at least 60" in result["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_interval", [3600.5, True, float("nan")])
    async def test_non_integer_interval_returns_typed_error(self, clean_env, bad_interval):
        from typing import Any, cast

        result = _wire(await plots_module.plotAnalytics("status", interval=cast(Any, bad_interval)))
        assert isinstance(result, dict)
        assert result["code"] == "invalid_argument"
        assert "integer number of seconds" in result["error"]

    def test_docstring_documents_from_to_window_aliases(self):
        doc = plotAnalytics.__doc__ or ""
        assert "``from``/``to`` as window aliases" in doc
        assert "drops them" not in doc
        assert "does not set the window" not in doc

    def test_docstring_routes_raw_analytics_away_from_the_chart(self) -> None:
        """The published description opens with the visual-only contract (Nemotron E2E).

        Live runs kept sending raw analytics JSON queries to ``plotAnalytics``; the
        first lines of the description now say in plain terms that this tool renders
        charts and nothing else, and name the raw ``getAnalytics*``/``getAnalytics*Series``
        endpoints first — called directly when listed, or discovered through
        ``search_tools``/``call_tool`` only when tool search is enabled.
        """
        doc = " ".join((plotAnalytics.__doc__ or "").split())
        assert "Render an interactive visual time-series chart" in doc
        assert "Use ONLY when the user asks to plot, chart, or visualize a time series" in doc
        assert "NOT for raw analytics or time-series data queries" in doc
        assert "call getAnalytics* or getAnalytics*Series directly when listed" in doc
        assert "via search_tools/call_tool when tool search is enabled" in doc

    @pytest.mark.asyncio
    async def test_request_within_budget_forwarded_unchanged(self, clean_env, mock_api_client, monkeypatch):
        """A request that already fits the point budget is sent exactly as asked."""
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        monkeypatch.setattr(charts_module, "current_time", lambda: 1_700_000_000.0)
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()
        _wire(await plots_module.plotAnalytics("status", from_time="-1d", interval=3600))
        params = mock_api_client.stream_calls[-1]["params"]
        assert params["interval"] == 3600
        assert params["from"] == "-1d"
        # The ;series endpoint takes no limit parameter, so none is invented.
        assert "limit" not in params

    @pytest.mark.asyncio
    async def test_the_plot_and_the_generated_series_tool_ask_for_the_same_window(
        self, clean_env, mock_api_client, monkeypatch
    ):
        """Both ``;series`` callers put identical query params on the wire (issue #267).

        Two paths read that endpoint now: ``plotAnalytics``, which builds the series
        query itself, and the generated tool, which passes the caller's arguments
        through. A chart and the numbers under it have to be answers to the same
        question, so this asserts the observable request each one actually issues.
        """
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()
        window = {
            # `partials` is `all`, not `both`: the endpoint answers 400 for `both`,
            # and the tool now rejects that value by name instead of forwarding it.
            "from": 1_700_000_000 - 86_400,
            "to": 1_700_000_000,
            "interval": 3600,
            "alignment": "start",
            "timezone": "UTC",
            "partials": "all",
        }

        _wire(
            await plots_module.plotAnalytics(
                "status",
                profile_id="abc123",
                from_time=window["from"],
                to_time=window["to"],
                interval=window["interval"],
                alignment=window["alignment"],
                timezone=window["timezone"],
                partials=window["partials"],
            )
        )
        plot_call = mock_api_client.stream_calls[-1] if mock_api_client.stream_calls else None

        route = next(r for r in spec_tools.spec_routes() if r.operation_id == "getAnalyticsStatusSeries")
        await spec_tools.SpecApiTool(route).run({"profile_id": "abc123", **window})
        assert mock_api_client.stream_calls, "the capped series call must stream, not buffer"
        series_call = mock_api_client.stream_calls[-1]

        assert plot_call["url"] == series_call["url"] == "/profiles/abc123/analytics/status;series"
        assert plot_call["params"] == series_call["params"]
        assert plot_call["params"] == {
            "from": 1_700_000_000 - 86_400,
            "to": 1_700_000_000,
            "interval": 3600,
            "alignment": "start",
            "timezone": "UTC",
            "partials": "all",
        }

    @pytest.mark.asyncio
    async def test_issue_scenario_one_year_minute_interval_is_rejected(self, clean_env, mock_api_client, monkeypatch):
        """The issue scenario - a 1y range at a 1-minute interval - never reaches the API.

        Without the point budget the API would return ~525,600 points, all
        buffered by ``_api_request`` and then plotted (issue #267).
        """
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        monkeypatch.setattr(charts_module, "current_time", lambda: 1_700_000_000.0)
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()

        result = _wire(await plots_module.plotAnalytics("status", from_time="-1y", interval=60))

        assert result["code"] == "invalid_argument"
        assert result["max_points"] == charts_module.PLOT_MAX_POINTS
        assert result["interval"] == 60
        assert not mock_api_client.stream_calls

    @pytest.mark.asyncio
    async def test_coarse_request_is_never_refined(self, clean_env, mock_api_client, monkeypatch):
        """A monthly interval over 10y is rejected, not silently refined into a denser series.

        The reviewer trace from issue #267: clamping the interval to a maximum
        moved 2592000s (monthly) down to 86400s, which would have *increased*
        the number of points returned and rendered.
        """
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        now = 1_700_000_000.0
        monkeypatch.setattr(charts_module, "current_time", lambda: now)
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()

        result = _wire(await plots_module.plotAnalytics("status", from_time="-10y", interval=2592000))

        assert result["code"] == "invalid_argument"
        assert result["max_interval"] == plots_module.PLOT_INTERVAL_MAX
        assert result["interval"] == 2592000
        assert not mock_api_client.stream_calls

    @pytest.mark.asyncio
    async def test_interval_at_ceiling_is_accepted(self, clean_env, mock_api_client, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        monkeypatch.setattr(charts_module, "current_time", lambda: 1_700_000_000.0)
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()
        _wire(await plots_module.plotAnalytics("status", from_time="-1y", interval=86400))
        assert mock_api_client.stream_calls[-1]["params"]["interval"] == 86400

    @pytest.mark.parametrize(
        ("from_time", "to_time", "interval", "over_budget"),
        [
            ("-1y", "now", 60, True),
            ("-10y", "now", 2592000, False),
            ("-1d", "now", 3600, False),
            ("-1y", "now", 86400, False),
        ],
    )
    def test_series_budget_error(self, now, from_time, to_time, interval, over_budget):
        error = charts_module.series_budget_error(from_time, to_time, interval, now=now)
        assert (error is not None) == over_budget
        if over_budget:
            assert error["max_points"] == charts_module.PLOT_MAX_POINTS

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("now", 1_700_000_000.0),
            ("-1d", 1_700_000_000.0 - 86400),
            ("-10y", 1_700_000_000.0 - 10 * 31536000),
            ("-7d", 1_700_000_000.0 - 7 * 86400),
            ("-30m", 1_700_000_000.0 - 1800),
            ("-1w", 1_700_000_000.0 - 604800),
            (1_600_000_000, 1_600_000_000.0),
            ("1600000000", 1_600_000_000.0),
            ("2024-01-15T10:00:00Z", 1705312800.0),
        ],
    )
    def test_resolve_time_point(self, value, expected):
        assert charts_module.resolve_time_point(value, 1_700_000_000.0) == expected

    @pytest.mark.parametrize("value", ["not-a-time", "2024-13-45T99:99:99Z", True, "-1M", "-1D"])
    def test_resolve_time_point_unparseable_returns_none(self, value):
        assert charts_module.resolve_time_point(value, 1_700_000_000.0) is None

    def test_resolve_time_point_uppercase_unit_is_not_folded_onto_its_lowercase_twin(self, now):
        """``-1M`` is months upstream and must never be sized as the 60s of ``-1m``.

        Folding case here would make a months-long range look like a one-minute
        one, so the point budget would pass a request the API answers with tens
        of thousands of points. The helper refuses the value instead.
        """
        assert charts_module.resolve_time_point("-1m", now) == now - 60
        assert charts_module.resolve_time_point("-1M", now) is None

    @pytest.mark.asyncio
    async def test_uppercase_relative_unit_is_rejected_not_sized_as_minutes(
        self, clean_env, mock_api_client, monkeypatch
    ):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        monkeypatch.setattr(charts_module, "current_time", lambda: 1_700_000_000.0)
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()

        result = _wire(await plots_module.plotAnalytics("status", from_time="-1M", to_time="now", interval=60))

        assert result["code"] == "invalid_argument"
        assert "Could not interpret the requested time range" in result["error"]
        assert not mock_api_client.stream_calls

    @pytest.mark.parametrize("tz", ["UTC", "Asia/Tokyo", "America/New_York"])
    def test_naive_iso_timestamp_is_read_as_utc(self, tz, monkeypatch):
        """A zone-less ISO value denotes the same instant on every host."""
        import time

        monkeypatch.setenv("TZ", tz)
        time.tzset()
        try:
            resolved = charts_module.resolve_time_point("2024-01-15T10:00:00", 1_700_000_000.0)
        finally:
            monkeypatch.undo()
            time.tzset()
        assert resolved == 1_705_312_800.0

    def test_limit_is_not_on_the_published_surface(self):
        """The ``;series`` endpoint takes no ``limit``, so the plot tool publishes none.

        A ``limit`` argument used to sit on the tool with nothing behind it:
        validated on every call and never forwarded (issue #787).
        """
        import inspect

        assert "limit" not in inspect.signature(plots_module.plotAnalytics).parameters
        assert "limit" not in inspect.signature(plots_module.plotAnalytics).parameters

    @pytest.mark.asyncio
    async def test_a_boolean_partials_is_sent_as_the_value_it_means(self, clean_env, mock_api_client, monkeypatch):
        """``partials=False`` is the endpoint's ``none``, and the schema takes the boolean."""
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()

        _wire(await plots_module.plotAnalytics("status", from_time="-1d", interval=3600, partials=False))

        assert mock_api_client.stream_calls[-1]["params"]["partials"] == "none"

    @pytest.mark.asyncio
    async def test_unknown_partials_is_refused_by_name_before_any_request(self, clean_env: None) -> None:
        """An unaccepted ``partials`` spelling names the values that work, not a raw 400."""
        result = _wire(await plots_module.plotAnalytics("status", partials="sometimes"))
        assert result["code"] == "invalid_argument"
        assert "partials must be one of: none, all" in result["error"]
        assert result["allowed"] == ["none", "all"]
        assert result["partials"] == "sometimes"

    @pytest.mark.asyncio
    async def test_uninterpretable_range_is_rejected(self, clean_env, mock_api_client, monkeypatch):
        """A range the tool cannot size is rejected, not forwarded unchecked.

        Failing open here would issue the very unbounded request the point
        budget exists to stop, so an unparseable ``from``/``to`` value is a
        typed error rather than a pass-through.
        """
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        monkeypatch.setattr(charts_module, "current_time", lambda: 1_700_000_000.0)
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()

        result = _wire(await plots_module.plotAnalytics("status", from_time="-1 month", to_time="now"))

        assert result["code"] == "invalid_argument"
        assert "Could not interpret the requested time range" in result["error"]
        assert not mock_api_client.stream_calls

    @pytest.mark.parametrize(
        ("from_time", "to_time", "interval"),
        [
            ("not-a-time", "now", 60),
            ("now", "not-a-time", 60),
        ],
    )
    def test_series_budget_error_unparseable_range_is_rejected(self, now, from_time, to_time, interval):
        error = charts_module.series_budget_error(from_time, to_time, interval, now=now)
        assert error is not None
        assert error["code"] == "invalid_argument"
        assert "-7d" in error["error"]
        assert error["from_time"] == from_time
        assert error["to_time"] == to_time

    @pytest.mark.parametrize(("from_time", "to_time"), [("now", "-1d"), ("-1d", "-1d"), ("now", "now")])
    def test_series_budget_error_non_positive_span_is_rejected(self, now, from_time, to_time):
        error = charts_module.series_budget_error(from_time, to_time, 60, now=now)
        assert error is not None
        assert error["code"] == "invalid_argument"
        assert "must end after it starts" in error["error"]

    def test_series_budget_error_names_the_range_it_resolved(self, now):
        """A bare number is absolute, and the error has to say so.

        Seen live: the model passed from_time=-86400 meaning "a day ago", the
        budget check read it as 1969 and rejected a 57-year span, and nothing
        in the message said which argument was at fault - so it retried three
        different intervals with the same broken range.
        """
        error = charts_module.series_budget_error(-86400, "now", 3600, now=now)
        assert error is not None
        assert "1969-12-31" in error["error"]
        assert "absolute Unix timestamp" in error["error"]
        assert error["resolved_from"].startswith("1969-12-31")

    @pytest.mark.asyncio
    async def test_no_profile_returns_error(self, clean_env):
        result = _wire(await plots_module.plotAnalytics("status"))
        assert "error" in result
        assert "No profile_id provided" in result["error"]

    @pytest.mark.asyncio
    async def test_http_error_returns_payload(self, clean_env, mock_api_client, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        wrapped = AsyncMock(return_value={"error": "boom", "code": "http_error"})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)
        result = _wire(await plots_module.plotAnalytics("status"))
        assert result["code"] == "http_error"

    @pytest.mark.asyncio
    async def test_unexpected_error_returns_payload(self, clean_env, mock_api_client, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        wrapped = AsyncMock(return_value={"error": "boom", "code": "internal_error"})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)
        result = _wire(await plots_module.plotAnalytics("status"))
        assert result["code"] == "internal_error"

    @pytest.mark.asyncio
    async def test_empty_data_returns_error(self, clean_env, mock_api_client, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()
        result = _wire(await plots_module.plotAnalytics("status"))
        assert "error" in result
        assert "No time-series data available" in result["error"]

    @pytest.mark.asyncio
    async def test_no_data_payload_carries_a_routing_hint(
        self, clean_env: None, mock_api_client: AsyncMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The zero-data payload routes raw-analytics callers onward, not to a retry.

        Live E2E runs with a small model kept re-calling ``plotAnalytics`` for raw
        analytics JSON on profiles with no traffic; the metric-aware ``no_data``
        payload now carries a ``hint`` naming the exact ``getAnalytics*Series`` and
        aggregate ``getAnalytics*`` operationIds for the metric that was plotted,
        phrased so the route holds with tool search on or off.
        """
        metric = "status"
        agg_op, series_op = plots_module._METRIC_OPERATIONS[metric]
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps({"meta": {"series": {"times": []}}, "data": []}).encode()
        result = _wire(await plots_module.plotAnalytics(metric))
        assert result["code"] == "no_data"
        assert result["hint"] == (
            f"plotAnalytics only renders visual charts when time-series data is present. "
            f"For raw time-series JSON for '{metric}' (including empty profiles), call "
            f"{series_op} directly (or via call_tool/search_tools when tool search is enabled); "
            f"for aggregate totals, call {agg_op} directly (or via call_tool/search_tools)."
        )

    def test_metric_operations_name_exact_published_tools(self) -> None:
        """The hint's operation table is exact: one pair per metric, all published.

        Every ``PLOT_METRICS`` key maps to the real OpenAPI ``operationId`` pair
        (aggregate + series) and both names ship in ``published_tool_names()``, so
        a spec rename cannot leave the ``no_data`` hint pointing at a tool the
        server never publishes.
        """
        from nextdns_mcp.server import published_tool_names

        assert plots_module._METRIC_OPERATIONS.keys() == plots_module.PLOT_METRICS
        published = set(published_tool_names())
        for agg_op, series_op in plots_module._METRIC_OPERATIONS.values():
            assert agg_op in published
            assert series_op in published

    @pytest.mark.parametrize(
        "payload",
        [
            {"data": [{"name": "x", "queries": [1]}], "meta": None},
            {"data": [{"name": "x", "queries": [1]}], "meta": {"series": None}},
            {"data": [{"name": "x", "queries": [1]}], "meta": {"series": {"times": None}}},
        ],
        ids=["meta-null", "series-null", "times-null"],
    )
    @pytest.mark.asyncio
    async def test_null_payload_fields_return_error_payload(self, payload, clean_env, mock_api_client, monkeypatch):
        # Regression (issue #286): ``dict.get(key, default)`` only falls back
        # when a key is absent, so a JSON ``null`` from the API used to make
        # ``meta.get(...)`` raise AttributeError out of the tool, breaking the
        # standardized {"error", "code"} contract every other failure path uses.
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps(payload).encode()
        result = _wire(await plots_module.plotAnalytics("status"))
        assert result["code"] == "no_data"

    @pytest.mark.asyncio
    async def test_unexpected_payload_shape_returns_internal_error(self, clean_env, mock_api_client, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps(
            {
                "meta": ["not-a-mapping"],
                "data": [{"name": "x", "queries": [1]}],
            }
        ).encode()
        result = _wire(await plots_module.plotAnalytics("status"))
        assert result["code"] == "internal_error"

    @pytest.mark.asyncio
    async def test_rendering_error_returns_error(self, clean_env, mock_api_client, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps(
            {
                "meta": {"series": {"times": ["bad-timestamp"]}},
                "data": [{"name": "x", "queries": [1]}],
            }
        ).encode()
        result = _wire(await plots_module.plotAnalytics("status"))
        assert "error" in result
        assert "Error rendering chart" in result["error"]

    @pytest.mark.asyncio
    async def test_success_returns_chart_result(self, clean_env, mock_api_client, sample_series_payload, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps(sample_series_payload).encode()

        result = _wire(await plots_module.plotAnalytics("status"))

        assert isinstance(result, ToolResult)
        assert "NextDNS Analytics: status" in result.content[0].text
        assert isinstance(result.structured_content, dict)
        assert "$prefab" in result.structured_content
        assert "view" in result.structured_content


class TestPlotRenderedSeriesErrorHandling:
    """The render catch is narrowed to payload-shape errors (FUNC-5 / WORK-324)."""

    def test_payload_shape_error_returns_internal_error(self, monkeypatch):
        monkeypatch.setattr(plots_module, "extract_series_fields", MagicMock(side_effect=ValueError("bad series")))
        result = _wire(plots_module._plot_rendered_series("status", "abc123", {"meta": {}, "data": []}))
        assert result["code"] == "internal_error"
        assert "Error rendering chart" in result["error"]

    def test_unexpected_error_propagates(self, monkeypatch):
        # A RuntimeError is a programming error, not a payload-shape problem;
        # it must not hide behind the typed internal_error fallback.
        monkeypatch.setattr(
            plots_module, "extract_series_fields", MagicMock(side_effect=RuntimeError("unexpected failure"))
        )
        with pytest.raises(RuntimeError, match="unexpected failure"):
            _wire(plots_module._plot_rendered_series("status", "abc123", {"meta": {}, "data": []}))


class TestPlotAnalyticsToolWrapper:
    """Smoke tests for the generic plotAnalytics wrapper."""

    @pytest.mark.asyncio
    async def test_plot_analytics_wrapper(self, clean_env):
        result = _wire(await plotAnalytics("status"))
        assert "error" in result
        assert "No profile_id provided" in result["error"]

    @pytest.mark.asyncio
    async def test_plot_analytics_wrapper_with_default_profile(self, clean_env, monkeypatch, mock_api_client):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        wrapped = AsyncMock(return_value={"error": "boom", "code": "http_error"})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)
        result = _wire(await plotAnalytics("status"))
        assert result["code"] == "http_error"


class TestPlotAnalyticsEndToEndRendering:
    """End-to-end coverage of the public ``plotAnalytics`` tool (issue #186).

    These drive the tool the way a user/agent does: the NextDNS API returns a
    series payload, the tool parses the timestamps and returns an interactive
    Prefab chart in a ToolResult.
    """

    @pytest.mark.asyncio
    async def test_renders_chart_for_non_microsecond_timestamps(self, clean_env, mock_api_client, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        # Real series payloads are not guaranteed to carry fractional seconds:
        # a mix of whole-second, timezone-offset, fractional and 'Z' stamps
        # must all render a chart rather than surfacing a parse error.
        payload = {
            "meta": {
                "series": {
                    "times": [
                        "2024-01-15T10:00:00",
                        "2024-01-15T11:00:00Z",
                        "2024-01-15T12:00:00+00:00",
                        "2024-01-15T13:00:00.250",
                    ],
                },
            },
            "data": [
                {"status": "blocked", "queries": [12, 20, 15, 9]},
                {"status": "allowed", "queries": [88, 80, 85, 91]},
            ],
        }
        mock_api_client.stream_state["body"] = json.dumps(payload).encode()

        result = _wire(await plotAnalytics("status"))

        assert isinstance(result, ToolResult)
        assert result.content[0].text == "NextDNS Analytics: status (400 total queries across 4 intervals)"
        assert isinstance(result.structured_content, dict)
        assert "$prefab" in result.structured_content
        assert "view" in result.structured_content

    @pytest.mark.asyncio
    async def test_unparseable_timestamp_returns_error_not_exception(self, clean_env, mock_api_client, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        mock_api_client.stream_state["body"] = json.dumps(
            {
                "meta": {"series": {"times": ["15 January 2024"]}},
                "data": [{"status": "blocked", "queries": [1]}],
            }
        ).encode()

        result = _wire(await plotAnalytics("status"))

        assert isinstance(result, dict)
        assert result["code"] == "internal_error"
        assert "Error rendering chart" in result["error"]


class TestPlotFetchUsesSharedWrapper:
    """Regression (issue #183): the plot series fetch must route through the payload wrapper.

    Before the fix ``_fetch_series_payload`` called the raw
    ``client.api_client.get(...)`` directly, bypassing the transport's payload
    wrapper (``api_request_payload``) and its error handling/logging - a
    parallel wrapper of its own stayed a second copy of that contract (and any
    future retry/rate-limit/telemetry). These
    mock-level assertions pin the wrapped path so a raw-client regression is
    caught: the shared wrapper is awaited and the raw transport is not.
    """

    @pytest.mark.asyncio
    async def test_fetch_series_payload_uses_api_request(
        self, clean_env, monkeypatch, mock_api_client, sample_series_payload
    ):
        wrapped = AsyncMock(return_value=sample_series_payload)
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)

        params = {"from": "-1d", "to": "now", "interval": 3600}
        payload, error = await plots_module._fetch_series_payload("/profiles/abc123/analytics/status;series", params)

        wrapped.assert_awaited_once_with(
            "GET", "/profiles/abc123/analytics/status;series", params=params, max_response_bytes=512000
        )
        mock_api_client.request.assert_not_awaited()
        assert error is None
        assert payload is sample_series_payload

    @pytest.mark.asyncio
    async def test_fetch_series_payload_surfaces_wrapper_error(self, clean_env, monkeypatch, mock_api_client):
        wrapped = AsyncMock(return_value={"error": "upstream failure", "code": "http_error", "status_code": 500})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)

        payload, error = await plots_module._fetch_series_payload("/profiles/abc123/analytics/status;series", {})

        assert payload is None
        assert error is not None
        assert error["code"] == "http_error"
        assert error["status_code"] == 500

    @pytest.mark.asyncio
    async def test_plot_analytics_series_impl_uses_api_request(self, clean_env, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        wrapped = AsyncMock(return_value={"meta": {"series": {"times": []}}, "data": []})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)

        result = _wire(await plots_module.plotAnalytics("status"))

        assert result["code"] == "no_data"
        wrapped.assert_awaited_once()
        args, kwargs = wrapped.await_args
        assert args[0] == "GET"
        assert args[1] == "/profiles/abc123/analytics/status;series"
        assert kwargs["params"]["interval"] == 3600


class TestRangeReportingAndProfileGuard:
    """What a rejected range says, and what happens when no profile comes back."""

    def test_an_unresolved_time_point_is_named_as_unresolved(self):
        """The budget error names the range it computed.

        A point that could not be parsed has to read as unresolved rather than as a
        timestamp invented from None, or the error blames the wrong argument.
        """
        assert charts_module._format_resolved(None) == "unresolved"
        assert charts_module._format_resolved(1_700_000_000).endswith("+00:00")

    @pytest.mark.asyncio
    async def test_a_plot_with_no_resolved_profile_does_not_request_a_series(self, clean_env, monkeypatch):
        """``(None, None)`` from the resolver would otherwise build /profiles//analytics/..."""
        monkeypatch.setattr(utils_module, "resolve_profile_id", lambda profile_id, **kwargs: (None, None))

        wrapped = AsyncMock(return_value={"meta": {"series": {"times": []}}, "data": []})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)

        result = _wire(await plots_module.plotAnalytics("status", profile_id="abc123"))
        assert result["code"] == "internal_error"
        assert "profile resolution failed" in result["error"].lower()
        wrapped.assert_not_awaited()


class TestReporterIsTotal:
    """The error paths of the plotter answer as payloads, never as crashes.

    Two shapes used to escape as exceptions instead of typed errors: a time
    value outside the platform's convertible range (the reporter formats the
    very value it is reporting a refusal about), and a fetcher that returns
    neither payload nor error (the old code trusted its own contract and
    would have plotted None). Both are pinned here as payloads.
    """

    def test_a_time_point_beyond_the_platform_range_is_named_not_formatted(self):
        """``fromtimestamp`` raises on the value; the reporter names it instead.

        1e30 is a valid float but no platform can turn it into a date; an
        error path that crashes with OverflowError while describing a bad
        timestamp turns the caller's typed error into an internal one. The
        value must appear in the string exactly as the caller sent it.
        """
        assert charts_module._format_resolved(1e30) == "out of range (1e+30)"
        assert charts_module._format_resolved(-1e30).startswith("out of range (")

    @pytest.mark.asyncio
    async def test_a_fetch_returning_nothing_at_all_is_an_internal_error(self, clean_env, monkeypatch):
        """``(None, None)`` from the fetcher must not reach the renderer.

        The fetcher's contract is payload-or-error; a violation answers as
        the typed internal error naming the metric, rather than a TypeError
        on None inside the chart renderer several frames away from the truth.
        """
        monkeypatch.setattr(plots_module, "_fetch_series_payload", AsyncMock(return_value=(None, None)))

        result = _wire(await plots_module.plotAnalytics("status", profile_id="abc123"))
        assert result["code"] == "internal_error"
        assert "status" in result["error"]
        assert "no payload" in result["error"].lower()


class TestUnresolvableExtremeTimes:
    """Time resolution is total: an extreme value answers None, never OverflowError.

    A 400-digit timestamp and a 400-digit relative offset both used to raise out
    of the resolution helpers - a crash where the typed "unresolved range"
    refusal is the contract (issue #267 range bounding).
    """

    def test_an_absolute_int_past_the_float_range_is_unresolved(self):
        assert charts_module.resolve_time_point(10**400, now=1_700_000_000.0) is None

    def test_a_relative_offset_past_the_float_range_is_unresolved(self):
        assert charts_module.resolve_time_point("-" + "9" * 400 + "d", now=1_700_000_000.0) is None

    def test_a_relative_offset_past_the_int_string_limit_is_unresolved(self):
        """Past CPython's 4300-digit limit ``int()`` raises ValueError, not OverflowError.

        A 5000-digit relative offset used to escape as an unhandled ValueError
        (only OverflowError was caught), crashing the caller instead of
        answering the typed "unresolved range" refusal (issue #544).
        """
        assert charts_module.resolve_time_point("-" + "9" * 5000 + "d", now=1_700_000_000.0) is None

    @pytest.mark.parametrize("offset", ["-" + "9" * 305 + "y", "9" * 305 + "y", "-" + "9" * 305 + "d", "9" * 307 + "y"])
    def test_a_relative_offset_that_overflows_the_float_range_is_unresolved(self, offset):
        """A ~305-digit offset used to answer ``inf``, not None, because the sign was a float.

        ``int()`` succeeded under CPython's 4300-digit limit and the multiply
        finished in double precision, so past the float range Python answers
        ``inf``/``-inf`` instead of raising the ``OverflowError`` the except
        clause watched for (issue #979). The whole offset now stays an ``int``
        and only the final addition can overflow.
        """
        assert charts_module.resolve_time_point(offset, now=1_700_000_000.0) is None

    def test_an_offset_inside_the_float_range_that_overflows_the_addition_is_unresolved(self):
        """The ``isfinite`` read-back is the second half of the same bound.

        ``now`` is the caller's float and a 308-digit offset is still inside the
        double range, so the addition answers ``inf`` with no exception at all.
        """
        assert charts_module.resolve_time_point("9" * 308 + "s", now=1.7e308) is None

    def test_the_inf_window_is_rejected_as_an_unreadable_range(self):
        """The overflowed window reaches the callers as the typed refusal, never as ``inf``.

        Before the fix ``analytics_range_error`` saw a finite-looking ``-inf``
        window and answered None (no error), and ``series_budget_error`` built
        budget diagnostics around an infinite span (issue #979).
        """
        from_time = "-" + "9" * 305 + "y"
        assert charts_module.analytics_range_error(from_time, "now", now=1_700_000_000.0) is not None

        budget = charts_module.series_budget_error(from_time, "now", 3600, now=1_700_000_000.0)
        assert budget is not None
        assert budget["code"] == "invalid_argument"
        assert "Could not interpret the requested time range" in budget["error"]
        assert "resolved_from" not in budget and "resolved_to" not in budget
        assert "inf" not in budget["error"]

    def test_finite_endpoints_with_an_infinite_span_are_rejected_without_inf(self):
        """Two finite endpoints can still subtract to ``inf``.

        ``-1e308`` and ``+1e308`` both survive int-to-float conversion, but
        ``end - start`` answers ``inf`` in double precision, and the budget
        diagnostic used to read ``Requested range spans infs`` (issue #979).
        """
        from_time = "-" + "1" + "0" * 308 + "s"
        to_time = "1" + "0" * 308 + "s"
        assert charts_module.analytics_range_error(from_time, to_time, now=1_700_000_000.0) is None

        budget = charts_module.series_budget_error(from_time, to_time, 3600, now=1_700_000_000.0)
        assert budget is not None
        assert budget["code"] == "invalid_argument"
        assert "Requested range spans more than 1e308s" in budget["error"]
        assert "inf" not in budget["error"]
        assert budget["resolved_from"] == "out of range (-1e+308)"
        assert budget["resolved_to"] == "out of range (1e+308)"

    def test_a_numeric_string_past_the_float_range_is_unresolved(self):
        assert charts_module.resolve_time_point("1" + "0" * 400, now=1_700_000_000.0) is None
