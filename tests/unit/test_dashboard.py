"""Unit tests for the NextDNS interactive analytics dashboard tools.

Covers the dashboard helpers, render caps, fetch and validation, and tool
execution. The section/widget behaviour lives in ``test_dashboard_sections.py``.
"""

import asyncio
import inspect
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.tools.base import ToolResult
from prefab_ui.components import Card, CardContent, CardDescription, CardHeader, CardTitle, Column, DataTableColumn, P

from nextdns_mcp import charts as charts_module
from nextdns_mcp.apps import dashboard as dash_module
from nextdns_mcp.apps import plots as plots_module
from nextdns_mcp.apps import themes as chart_ui_module
from nextdns_mcp.apps.dashboard import components as ui
from nextdns_mcp.apps.dashboard import data as data_mod
from nextdns_mcp.apps.dashboard import formatters as fmt
from nextdns_mcp.apps.dashboard import tool as tool_mod
from nextdns_mcp.apps.dashboard.data import MAX_DASHBOARD_RESPONSE_BYTES
from nextdns_mcp.apps.tool_base import RenderedView as _RenderedView
from nextdns_mcp.transport import MAX_SERIES_RESPONSE_BYTES


def _wire(res):
    """Convert RenderedView to ToolResult and unwrap error ToolResult payload dicts."""
    if isinstance(res, _RenderedView):
        return ToolResult(content=res.summary_markdown, structured_content=res.app.to_json())
    if isinstance(res, ToolResult) and res.is_error:
        return res.structured_content
    return res


def _find_component(node, comp_type):
    """First component of ``comp_type`` in a builder's component tree, or None."""
    if getattr(node, "type", None) == comp_type:
        return node
    for child in getattr(node, "children", None) or []:
        found = _find_component(child, comp_type)
        if found is not None:
            return found
    return None


def _find_all_components(node, comp_type):
    """Every component of ``comp_type`` in a builder's component tree, in document order."""
    found = []
    if getattr(node, "type", None) == comp_type:
        found.append(node)
    for child in getattr(node, "children", None) or []:
        found.extend(_find_all_components(child, comp_type))
    return found


class TestDashboardHelpers:
    """Tests for unit formatting and component builder helpers."""

    def test_wrap_card_result_uses_documented_composition(self):
        """The card is the view's direct child, and wrapping never mutates the card."""
        card = Card(title="Card title")
        snapshot = card.model_dump(exclude={"id"})
        result = _wire(tool_mod._wrap_card_result(card, "Summary text"))
        assert isinstance(result, ToolResult)
        assert result.content[0].text == "Summary text"
        view = result.structured_content["view"]
        (column,) = view["children"]
        assert column["type"] == "Column"
        (child,) = column["children"]
        assert child["type"] == "Card"
        assert card.model_dump(exclude={"id"}) == snapshot

    def test_wrap_card_result_wire_document_matches_pre_refactor_base(self):
        """The rendered document equals the one captured before the Column refactor."""
        card = Card(
            children=[
                CardHeader(children=[CardTitle(content="Title"), CardDescription(content="Description")]),
                CardContent(children=[P("Body")]),
            ]
        )
        result = _wire(tool_mod._wrap_card_result(card, "Summary text"))
        assert result.structured_content == {
            "$prefab": {"version": "0.3"},
            "view": {
                "cssClass": "pf-app-root",
                "type": "Div",
                "children": [
                    {
                        "cssClass": "gap-4 p-6",
                        "type": "Column",
                        "children": [
                            {
                                "type": "Card",
                                "children": [
                                    {
                                        "type": "CardHeader",
                                        "children": [
                                            {"type": "CardTitle", "content": "Title"},
                                            {"type": "CardDescription", "content": "Description"},
                                        ],
                                    },
                                    {
                                        "type": "CardContent",
                                        "children": [{"type": "P", "content": "Body"}],
                                    },
                                ],
                            }
                        ],
                    }
                ],
            },
            "css": [
                (
                    ":root {\n"
                    "  --accent-hue: 220.0;\n"
                    "}\n"
                    ".dark {\n"
                    "  --accent-hue: 220.0;\n"
                    "}\n"
                    ":root, .dark {\n"
                    "  --chart-1: #3b82f6;\n"
                    "  --chart-2: #10b981;\n"
                    "  --chart-3: #f59e0b;\n"
                    "  --chart-4: #ef4444;\n"
                    "  --chart-5: #8b5cf6;\n"
                    "}\n"
                )
            ],
        }

    def test_build_analytics_params(self):
        p = data_mod.build_analytics_params("-1d", "now", limit=5, extra_key="val", none_key=None)
        assert p["from"] == "-1d"
        assert p["to"] == "now"
        assert p["limit"] == 5
        assert p["extra_key"] == "val"
        assert "none_key" not in p

    def test_share_ratio(self):
        assert data_mod._share_ratio(25, 100) == 0.25
        assert data_mod._share_ratio(0, 0) == 0.0

    def test_item_and_blocked_queries(self):
        assert data_mod.item_queries({"queries": 42}) == 42
        assert data_mod.item_queries({}) == 0
        assert data_mod.item_queries({"queries": "abc"}) == 0
        assert data_mod.item_queries({"queries": {"nested": 1}}) == 0
        assert data_mod.item_queries({"queries": [1, 2]}) == 0
        assert data_mod.item_queries({"queries": "123"}) == 123
        assert data_mod.item_queries({"queries": True}) == 0
        assert data_mod.item_queries({"queries": False}) == 0
        assert data_mod.item_queries({"queries": float("inf")}) == 0
        assert data_mod.item_queries({"queries": float("-inf")}) == 0
        assert data_mod.item_queries({"queries": json.loads("1e400")}) == 0
        assert data_mod._blocked_queries({"status": "blocked", "queries": 10}) == 10
        assert data_mod._blocked_queries({"status": "allowed", "queries": 10}) == 0

    def test_calculate_status_kpis(self):
        data = [
            {"status": "default", "queries": 80},
            {"status": "blocked", "queries": 20},
        ]
        kpis = data_mod.calculate_status_kpis(data)
        assert kpis["total"] == 100
        assert kpis["blocked"] == 20
        assert kpis["rate"] == 20.0

        empty_kpis = data_mod.calculate_status_kpis([])
        assert empty_kpis["total"] == 0
        assert empty_kpis["rate"] == 0.0

    def test_build_kpi_row(self):
        kpis = {"total": 1000, "blocked": 100, "rate": 10.0}
        row = ui._build_kpi_row(kpis)
        assert len(row.children) == 3

    def test_build_queries_series_card(self):
        assert data_mod.prepare_queries_series({}) is None

        valid_payload = {
            "meta": {"series": {"times": ["2024-01-01T00:00:00Z"]}},
            "data": [{"name": "blocked", "queries": [5]}],
        }
        prepared = data_mod.prepare_queries_series(valid_payload)
        assert prepared is not None
        card = ui._build_queries_series_card(*prepared)
        assert card is not None

    def test_build_queries_series_card_uses_the_shared_factory(self):
        times = ["2024-01-15T10:00:00Z", "2024-01-15T11:00:00Z"]
        series_data = [
            {"name": "blocked", "queries": [10, 20]},
            {"name": "allowed", "queries": [5, 8]},
        ]
        prepared = data_mod.prepare_queries_series({"meta": {"series": {"times": times}}, "data": series_data})
        assert prepared is not None
        card = ui._build_queries_series_card(*prepared)
        chart = _find_component(card, "AreaChart")
        assert chart is not None
        assert chart.model_dump(exclude={"id"}, by_alias=True) == chart_ui_module.build_timeseries_area_chart(
            charts_module.build_chart_data(times, series_data),
            chart_ui_module.build_chart_series(series_data),
        ).model_dump(exclude={"id"}, by_alias=True)

    def test_build_queries_series_card_downsamples_to_the_chart_budget(self):
        # A multi-year overview answers up to 1,999 intervals; the card must
        # render under the shared chart budget, like plotAnalytics does, or the
        # raw rows inflate every other card on the page (issue #550).
        n = 1999
        times = [f"2024-01-01T{(i // 3600) % 24:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z" for i in range(n)]
        series_data = [{"name": "blocked", "queries": [2] * n}]
        prepared = data_mod.prepare_queries_series({"meta": {"series": {"times": times}}, "data": series_data})
        assert prepared is not None
        card = ui._build_queries_series_card(*prepared)
        chart = _find_component(card, "AreaChart")
        assert chart is not None
        assert len(chart.data) <= charts_module.PLOT_CHART_MAX_POINTS
        assert len(chart.data) == 250
        assert sum(row["series_0"] for row in chart.data) == 2 * n

    def test_build_domains_card(self):
        data = [{"domain": "example.com", "queries": 50}, {}]
        items = [(data_mod.domain_label(item), data_mod.item_queries(item)) for item in data]
        card = ui.build_domains_card("Title", "Desc", items)
        assert card is not None
        assert ui.build_domains_card("Title", "Desc", items, view_type="bar") is not None
        assert ui.build_domains_card("Title", "Desc", items, view_type="pie") is not None

    def test_reasons_card(self):
        data = [{"name": "List A", "queries": 50}, {"id": "list-b", "queries": 50}]
        items = [(data_mod.reason_label(item), data_mod.item_queries(item)) for item in data]
        card = ui.build_reasons_card(items)
        assert card is not None
        assert ui.build_reasons_card(items, view_type="table") is not None
        assert ui.build_reasons_card(items, view_type="pie") is not None

        empty_row = data_mod.reason_row(data_mod.reason_label({}), 0, 0)
        assert empty_row["name"] == "Unknown"
        assert empty_row["share"] == 0.0

    def test_devices_card(self):
        data = [
            {"id": "__UNIDENTIFIED__", "queries": 100},
            {"id": "dev1", "name": "iPhone", "model": "16 Pro", "queries": 200},
            {"id": "dev2"},
            {},
        ]
        items = [(data_mod.device_label(item), data_mod.item_queries(item)) for item in data]
        card = ui.build_devices_card(data, items)
        assert card is not None
        assert ui.build_devices_card(data, items, view_type="bar") is not None
        assert ui.build_devices_card(data, items, view_type="pie") is not None

    def test_batch_row_helpers_reuse_shaped_labels(self):
        reasons = data_mod.reason_rows([("List A", 2), ("list-b", 8)], 10)
        assert [row["name"] for row in reasons] == ["List A", "list-b"]
        assert [row["share"] for row in reasons] == [0.2, 0.8]

        devices = [{"name": "Phone", "model": "Pro", "queries": 3}]
        items = [(data_mod.device_label(devices[0]), data_mod.item_queries(devices[0]))]
        rows = data_mod.device_rows(devices, items, 3)
        assert rows[0]["device"] == "Phone (Pro)"
        assert rows[0]["model"] == "Pro"
        assert rows[0]["queries"] == 3
        assert rows[0]["share"] == 1.0

        with pytest.raises(ValueError, match=r"zip\(\) argument 2 is shorter than argument 1"):
            data_mod.device_rows(devices, [], 3)

    def test_location_string_and_ips_card(self):
        assert data_mod._location_string({"city": "City", "country": "Country"}) == "City, Country"
        assert data_mod._location_string({"city": "City"}) == "City"
        assert data_mod._location_string({"country": "Country"}) == "Country"
        assert data_mod._location_string({}) == "-"

        data = [
            {
                "ip": "1.2.3.4",
                "network": {"isp": "ISP"},
                "geo": {"city": "Paris", "country": "France"},
                "queries": 10,
            },
            {},
        ]
        card = ui.build_ips_card(data, fmt.ip_summary_items(data))
        assert card is not None

    def test_gafam_card(self):
        data = [{"company": "google", "queries": 100}, {}]
        chart_data, table_rows = data_mod.gafam_rows(data)
        card = ui.build_gafam_card(chart_data, table_rows)
        assert card is not None
        assert ui.build_gafam_card(chart_data, table_rows, view_type="bar") is not None
        assert ui.build_gafam_card(chart_data, table_rows, view_type="table") is not None

    def test_gafam_card_pie_view_renders_only_the_chart(self):
        data = [{"company": "google", "queries": 100}]
        chart_data, table_rows = data_mod.gafam_rows(data)
        pie_card = ui.build_gafam_card(chart_data, table_rows, view_type="pie")
        assert _find_component(pie_card, "PieChart") is not None
        assert _find_component(pie_card, "DataTable") is None
        auto_card = ui.build_gafam_card(chart_data, table_rows, view_type="auto")
        assert _find_component(auto_card, "PieChart") is not None
        assert _find_component(auto_card, "DataTable") is not None

    def test_pie_chart_clamps_negative_counts(self):
        # A negative upstream count used to raise ValidationError from the
        # pie's aggregation check (FUNC-5 / WORK-324); it clamps to zero.
        chart = ui._pie_chart([{"label": "a", "queries": -1}, {"label": "b", "queries": 20}])
        assert [row["queries"] for row in chart.data] == [0, 20]

    def test_pie_chart_reads_a_null_count_as_zero(self):
        # A row can carry "queries" present but null; ``max(None, 0)`` raised
        # TypeError inside the card builder (issue #979). The count is read
        # through the dashboard's own coercion, so it prices at zero.
        chart = ui._pie_chart([{"label": "a", "queries": None}, {"label": "b", "queries": 12}])
        assert [row["queries"] for row in chart.data] == [0, 12]

    def test_share_cells_sort_numerically_in_every_share_table(self):
        # Issue #800: the Share cells carried pre-formatted ``"10.0%"`` strings,
        # so an ascending sort put 10.0% before 2.0%. The cells now carry the
        # ratio and the column formats it, so the sort is the numeric one.
        counts = [("alpha", 2), ("bravo", 10), ("charlie", 88)]
        _, gafam_table_rows = data_mod.gafam_rows([{"company": n, "queries": q} for n, q in counts])
        devices = [{"name": n, "queries": q} for n, q in counts]
        device_items = [(data_mod.device_label(item), data_mod.item_queries(item)) for item in devices]
        tables = {
            "reasons": ui._reasons_table(counts),
            "devices": ui._devices_table(devices, device_items),
            "gafam": ui._gafam_table(gafam_table_rows),
        }
        for name, table in tables.items():
            (share_col,) = [c for c in table.columns if c.key == "share"]
            assert share_col.sortable, name
            assert share_col.format == "percent:1", name
            rows = list(table.rows)
            assert [r["share"] for r in sorted(rows, key=lambda r: r["share"])] == [0.02, 0.1, 0.88], name

    def test_security_card(self):
        enc = [{"encrypted": True, "queries": 90}, {"encrypted": False, "queries": 10}]
        dnssec = [{"validated": True, "queries": 20}, {"validated": False, "queries": 80}]
        card = ui.build_security_card(data_mod.calc_rate(enc, "encrypted"), data_mod.calc_rate(dnssec, "validated"))
        assert card is not None

        empty_card = ui.build_security_card(data_mod.calc_rate([], "encrypted"), data_mod.calc_rate([], "validated"))
        assert empty_card is not None

    @pytest.mark.parametrize(
        ("matching", "nonmatching", "expected"),
        [(-20, 120, 0.0), (120, -20, 100.0), (50, 50, 50.0)],
    )
    def test_security_progress_stays_inside_the_bar_range(self, matching: int, nonmatching: int, expected: float):
        # Issue #800: ``calc_rate`` answers whatever the API counted, and a count
        # outside 0-100 reached ``Progress`` unclamped. The bar clamps; the text
        # still reports the rate the API gave.
        items = [{"encrypted": True, "queries": matching}, {"encrypted": False, "queries": nonmatching}]
        val, total, pct = data_mod.calc_rate(items, "encrypted")
        section = ui._build_security_section("Encrypted DNS", val, total, pct)
        (progress,) = _find_all_components(section, "Progress")
        assert progress.value == expected

    def test_destinations_card(self):
        data = [
            {"name": "United States", "code": "US", "queries": 100, "domains": ["google.com"]},
            {},
        ]
        items = [(data_mod.destination_label(item), data_mod.item_queries(item)) for item in data]
        card = ui.build_destinations_card(data, items)
        assert card is not None
        assert ui.build_destinations_card(data, items, view_type="bar") is not None
        assert ui.build_destinations_card(data, items, view_type="pie") is not None

    def test_accumulate_domains_budgeted(self):
        assert data_mod._accumulate_domains(["a.com", "b.com"], budget=60) == "a.com, b.com"
        long_list = ["verylongdomainnamethatisoverlimit.example.com"] * 100
        assert (
            data_mod.destination_row({"domains": long_list}, "United States")["sample_domains"]
            == "verylongdomainnamethatisoverlimit.example.com"
        )
        assert (
            data_mod.destination_row({"domains": ["a" * 30, "b" * 40]}, "United States")["sample_domains"] == "a" * 30
        )
        assert (
            data_mod.destination_row({"domains": ["a" * 28, "b" * 30]}, "United States")["sample_domains"]
            == "a" * 28 + ", " + "b" * 30
        )
        assert data_mod.destination_row({"domains": []}, "United States")["sample_domains"] == "-"
        # A stray string is not a domain list: it must not split char-by-char.
        assert data_mod._accumulate_domains("example.com") == ""
        assert data_mod.destination_row({"domains": "example.com"}, "United States")["sample_domains"] == "-"
        over = "x" * 100
        assert data_mod.destination_row({"domains": [over]}, "United States")["sample_domains"] == over[:60]


class TestDashboardRenderCaps:
    """Render caps: paginated tables, rolled-up charts, and one byte ceiling per page.

    ``limit`` bounds what an analytics endpoint answers - up to 500 rows - and
    every one of those rows used to be serialized into the returned ``PrefabApp``:
    ``section="all"`` at ``limit=500`` embedded thousands of rows in the document
    handed back to the model (issue #789). These tests pin the caps that keep the
    rendered page bounded while its totals stay the caller's.
    """

    @pytest.fixture
    def mock_fat_endpoints(self, monkeypatch):
        """Every endpoint answers 500 rows, and the series answers 100 series x 250 points."""
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")

        async def fake_fetch(pid, endpoint, params=None):
            if endpoint == "status;series":
                return (
                    {
                        "meta": {"series": {"times": [f"2024-01-01T{i:05d}" for i in range(250)]}},
                        "data": [{"name": f"dev{i}", "queries": [1] * 250} for i in range(100)],
                    },
                    None,
                )
            return (
                {
                    "data": [
                        {
                            "domain": f"sub{i:04d}.example-domain.com",
                            "name": f"Name {i}",
                            "id": f"dev{i}",
                            "model": f"Model {i}",
                            "ip": f"10.{i // 65536 % 256}.{i // 256 % 256}.{i % 256}",
                            "company": f"corp{i % 5}",
                            "code": f"C{i % 50:02d}",
                            "domains": [f"sample{i}.example.com"],
                            "queries": 500 - (i % 400),
                        }
                        for i in range(500)
                    ]
                },
                None,
            )

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)

    def test_a_large_table_is_capped_and_paginated(self):
        data = [{"domain": f"d{i:03d}.example.com", "queries": 500 - i} for i in range(500)]
        items = [(data_mod.domain_label(item), data_mod.item_queries(item)) for item in data]
        table = _find_component(ui.build_domains_card("Resolved Domains", "desc", items), "DataTable")
        assert table is not None
        assert len(table.rows) == ui.MAX_TABLE_ROWS
        assert table.paginated is True
        assert table.page_size == ui.TABLE_PAGE_SIZE
        assert table.rows[0]["domain"] == "d000.example.com"
        assert table.rows[-1]["queries"] == 500 - (ui.MAX_TABLE_ROWS - 1)

    def test_a_table_inside_the_page_size_is_not_paginated(self):
        data = [{"domain": f"d{i}.example.com", "queries": 5} for i in range(3)]
        items = [(data_mod.domain_label(item), data_mod.item_queries(item)) for item in data]
        table = _find_component(ui.build_domains_card("Resolved Domains", "desc", items), "DataTable")
        assert table is not None
        assert table.paginated is False
        assert len(table.rows) == 3

    def test_a_large_devices_table_formats_only_the_rendered_rows(self, monkeypatch):
        """The devices table formats 100 rows out of 500 and still shares over all 500.

        ``_data_table`` already refused to render more than ``MAX_TABLE_ROWS``, but
        every fetched device was formatted on the way to that slice (issue #1042).
        The share each row reports is the aggregate that must keep covering the
        whole section, so it is checked here as well.
        """
        data = [{"name": f"dev{i}", "model": f"Model {i}", "queries": 500 - i} for i in range(500)]
        items = [(data_mod.device_label(item), data_mod.item_queries(item)) for item in data]
        formatted: list[str] = []
        real_row = data_mod.device_row

        def counting_row(item, device_total, device, queries):
            formatted.append(device)
            return real_row(item, device_total, device, queries)

        monkeypatch.setattr(data_mod, "device_row", counting_row)
        table = _find_component(ui.build_devices_card(data, items, view_type="table"), "DataTable")
        assert table is not None
        assert len(table.rows) == ui.MAX_TABLE_ROWS
        assert len(formatted) == ui.MAX_TABLE_ROWS

        total = sum(queries for _, queries in items)
        assert total == 125_250
        assert table.rows[0]["share"] == pytest.approx(500 / total)
        assert table.rows[-1]["queries"] == 500 - (ui.MAX_TABLE_ROWS - 1)
        assert table.rows[-1]["share"] == pytest.approx((500 - (ui.MAX_TABLE_ROWS - 1)) / total)

    def test_a_large_ip_table_formats_only_the_rendered_rows(self, monkeypatch):
        """An IP row sanitizes its ISP and location, so 400 of them are pure waste."""
        data = [
            {
                "ip": f"10.{i // 65536 % 256}.{i // 256 % 256}.{i % 256}",
                "network": {"isp": f"ISP {i}"},
                "geo": {"city": f"City {i}", "country": "Country"},
                "queries": 5,
            }
            for i in range(500)
        ]
        items = [(data_mod.ip_label(item), data_mod.item_queries(item)) for item in data]
        formatted: list[str] = []
        real_row = data_mod.ip_row

        def counting_row(item, ip):
            formatted.append(ip)
            return real_row(item, ip)

        monkeypatch.setattr(ui, "ip_row", counting_row)
        table = _find_component(ui.build_ips_card(data, items), "DataTable")
        assert table is not None
        assert len(table.rows) == ui.MAX_TABLE_ROWS
        assert len(formatted) == ui.MAX_TABLE_ROWS
        assert table.rows[0]["ip"] == data_mod.ip_label(data[0])

    def test_a_large_destinations_table_formats_only_the_rendered_rows(self, monkeypatch):
        """A destination row joins its sample domains per row, and only the window renders."""
        data = [
            {"name": f"Country {i}", "code": f"C{i % 50:02d}", "domains": [f"sample{i}.example.com"], "queries": 5}
            for i in range(500)
        ]
        items = [(data_mod.destination_label(item), data_mod.item_queries(item)) for item in data]
        formatted: list[str] = []
        real_row = data_mod.destination_row

        def counting_row(item, country):
            formatted.append(country)
            return real_row(item, country)

        monkeypatch.setattr(ui, "destination_row", counting_row)
        table = _find_component(ui.build_destinations_card(data, items, view_type="table"), "DataTable")
        assert table is not None
        assert len(table.rows) == ui.MAX_TABLE_ROWS
        assert len(formatted) == ui.MAX_TABLE_ROWS
        assert table.rows[-1]["country"] == f"Country {ui.MAX_TABLE_ROWS - 1}"

    def test_a_large_domains_table_formats_only_the_rendered_rows(self, monkeypatch):
        """A domain row is a dict built per fetched item, and only the window renders.

        ``_data_table`` already capped the render at ``MAX_TABLE_ROWS``, but the card
        handed it 500 formatted rows to cap (issue #1042). Counting the rows that
        reach ``_data_table`` is counting the rows that were built.
        """
        built: list[int] = []
        real_table = ui._data_table

        def counting_table(columns, rows):
            built.append(len(rows))
            return real_table(columns, rows)

        monkeypatch.setattr(ui, "_data_table", counting_table)
        items = [(f"d{i:03d}.example.com", 500 - i) for i in range(500)]
        table = _find_component(
            ui.build_domains_card("Resolved Domains", "desc", items, view_type="table"), "DataTable"
        )
        assert table is not None
        assert len(table.rows) == ui.MAX_TABLE_ROWS
        assert built == [ui.MAX_TABLE_ROWS]
        assert table.rows[-1]["queries"] == 500 - (ui.MAX_TABLE_ROWS - 1)

    def test_a_large_reasons_table_formats_only_the_rendered_rows(self, monkeypatch):
        """The reasons table formats 100 rows out of 500 and still shares over all 500.

        The share is the aggregate that must keep covering the whole section, so the
        total is taken before the window is cut (issue #1042).
        """
        formatted: list[str] = []
        real_row = data_mod.reason_row

        def counting_row(name: str, queries: int, total: int):
            formatted.append(name)
            return real_row(name, queries, total)

        monkeypatch.setattr(data_mod, "reason_row", counting_row)
        items = [(f"Filter {i}", 500 - i) for i in range(500)]
        table = _find_component(ui.build_reasons_card(items, view_type="table"), "DataTable")
        assert table is not None
        assert len(table.rows) == ui.MAX_TABLE_ROWS
        assert len(formatted) == ui.MAX_TABLE_ROWS

        total = sum(queries for _, queries in items)
        assert total == 125_250
        assert table.rows[0]["share"] == pytest.approx(500 / total)
        assert table.rows[-1]["queries"] == 500 - (ui.MAX_TABLE_ROWS - 1)
        assert table.rows[-1]["share"] == pytest.approx((500 - (ui.MAX_TABLE_ROWS - 1)) / total)

    def test_bar_and_pie_charts_roll_up_their_categories(self):
        data = [{"domain": f"d{i:03d}.example.com", "queries": 500 - i} for i in range(500)]
        items = [(data_mod.domain_label(item), data_mod.item_queries(item)) for item in data]
        total = sum(item["queries"] for item in data)
        for view_type, comp_type in (("bar", "BarChart"), ("pie", "PieChart")):
            chart = _find_component(
                ui.build_domains_card("Resolved Domains", "desc", items, view_type=view_type), comp_type
            )
            assert chart is not None
            assert len(chart.data) == charts_module.CHART_MAX_CATEGORIES
            assert chart.data[-1]["label"] == charts_module.CHART_ROLLUP_LABEL
            assert sum(row["queries"] for row in chart.data) == total

    def test_categories_within_the_budget_come_back_untouched(self):
        rows = [{"label": f"c{i}", "queries": i} for i in range(charts_module.CHART_MAX_CATEGORIES)]
        assert charts_module.cap_chart_categories(rows) is rows

    def test_categories_are_ranked_and_a_null_count_prices_at_zero(self):
        rows = [{"label": f"c{i}", "queries": 10} for i in range(charts_module.CHART_MAX_CATEGORIES)] + [
            {"label": "null", "queries": None}
        ]
        capped = charts_module.cap_chart_categories(rows)
        assert len(capped) == charts_module.CHART_MAX_CATEGORIES
        assert capped[0]["label"] == "c0"
        assert capped[-1] == {"label": charts_module.CHART_ROLLUP_LABEL, "queries": 10}

    def test_the_queries_card_caps_its_series(self):
        payload = {
            "meta": {"series": {"times": ["2024-01-01T00:00:00Z"]}},
            "data": [{"name": f"dev{i}", "queries": [i + 1]} for i in range(100)],
        }
        prepared = data_mod.prepare_queries_series(payload)
        assert prepared is not None
        chart = _find_component(ui._build_queries_series_card(*prepared), "AreaChart")
        assert chart is not None
        assert len(chart.series) == charts_module.CHART_MAX_SERIES
        assert chart.series[-1].label == charts_module.CHART_ROLLUP_LABEL
        assert sum(row[f"series_{i}"] for row in chart.data for i in range(charts_module.CHART_MAX_SERIES)) == sum(
            range(1, 101)
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("view_type", ["table", "bar", "pie"])
    async def test_all_sections_at_the_maximum_limit_stay_under_the_result_ceiling(self, mock_fat_endpoints, view_type):
        """The reported shape: ``section="all"``, ``limit=500``, 500 rows per card (issue #789)."""
        res = _wire(
            await dash_module.overviewDashboard(profile_id="abc123", section="all", limit=500, view_type=view_type)
        )
        assert isinstance(res, ToolResult)
        wire = json.dumps(res.structured_content, separators=(",", ":")).encode("utf-8")
        assert len(wire) <= chart_ui_module.MAX_RESULT_BYTES


class TestDashboardFetchAndValidation:
    """Tests for data validation and fetching error paths."""

    def test_validate_card_data(self):
        data, err = data_mod._validate_card_data({"data": [{"x": 1}]}, "test", "p1")
        assert err is None
        assert data == [{"x": 1}]

        data, err = data_mod._validate_card_data(None, "test", "p1")
        assert data is None
        assert err["code"] == "no_data"

        data, err = data_mod._validate_card_data({"data": []}, "test", "p1")
        assert err is None
        assert data == []

    @pytest.mark.asyncio
    async def test_fetch_card_data_error_paths(self, clean_env, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        upstream_err = {"code": "http_error", "error": "failed"}
        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", AsyncMock(return_value=(None, upstream_err)))
        data, err = await data_mod.fetch_card_data("abc123", "endpoint")
        assert err == upstream_err

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", AsyncMock(return_value=({"data": []}, None)))
        data, err = await data_mod.fetch_card_data("abc123", "endpoint")
        assert err is None
        assert data == []

    @pytest.mark.asyncio
    async def test_fetch_analytics_payload_error_classification(self, monkeypatch):
        monkeypatch.setattr(
            "nextdns_mcp.transport.api_request_payload",
            AsyncMock(return_value={"code": "http_error", "error": "upstream"}),
        )
        payload, err = await data_mod._fetch_analytics_payload("p1", "status")
        assert payload is None and err["code"] == "http_error"

        monkeypatch.setattr(
            "nextdns_mcp.transport.api_request_payload", AsyncMock(return_value={"data": [{"ok": True}]})
        )
        payload, err = await data_mod._fetch_analytics_payload("p1", "status")
        assert payload == {"data": [{"ok": True}]} and err is None

    @pytest.mark.asyncio
    async def test_fetch_analytics_payload_caps_series_and_bounded_endpoints(self, monkeypatch):
        """`;series` runs under the series ceiling, every other endpoint under the dashboard cap."""
        stub = AsyncMock(return_value={"data": []})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", stub)

        payload, err = await data_mod._fetch_analytics_payload("p1", "status")
        assert payload == {"data": []} and err is None
        _, kwargs = stub.call_args
        assert kwargs["max_response_bytes"] == MAX_DASHBOARD_RESPONSE_BYTES

        stub.reset_mock()
        payload, err = await data_mod._fetch_analytics_payload("p1", "status;series")
        assert payload == {"data": []} and err is None
        _, kwargs = stub.call_args
        assert kwargs["max_response_bytes"] == MAX_SERIES_RESPONSE_BYTES


class TestDashboardToolsExecution:
    """Tests executing each public tool end-to-end with mock data."""

    @pytest.fixture
    def mock_all_endpoints(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        calls: list[tuple[str, dict[str, object]]] = []

        async def fake_fetch(pid, endpoint, params=None):
            calls.append((endpoint, dict(params or {})))
            if endpoint == "status":
                return ({"data": [{"status": "default", "queries": 90}, {"status": "blocked", "queries": 10}]}, None)
            if endpoint == "status;series":
                return (
                    {
                        "meta": {"series": {"times": ["2024-01-01T00:00:00Z"]}},
                        "data": [{"name": "blocked", "queries": [10]}],
                    },
                    None,
                )
            if endpoint == "destinations":
                return (
                    {"data": [{"company": "google", "queries": 50}, {"name": "US", "code": "US", "queries": 50}]},
                    None,
                )
            if endpoint == "encryption":
                return ({"data": [{"encrypted": True, "queries": 80}, {"encrypted": False, "queries": 20}]}, None)
            if endpoint == "dnssec":
                return ({"data": [{"validated": True, "queries": 30}, {"validated": False, "queries": 70}]}, None)
            return ({"data": [{"domain": "test.com", "name": "Test", "ip": "1.1.1.1", "queries": 10}]}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        return calls

    @pytest.mark.asyncio
    async def test_analytics_dashboard_overview(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123", section="overview"))
        assert isinstance(res, ToolResult)
        assert "Rendered NextDNS Dashboard" in res.content[0].text
        assert "$prefab" in res.structured_content

    @pytest.mark.asyncio
    async def test_overview_dashboard_domain_view_bar(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123", domain_view="bar"))
        assert isinstance(res, ToolResult)
        assert "$prefab" in res.structured_content
        # Full-tree substring is insufficient - check resolved domains explicitly
        content = str(res.structured_content)
        assert content.count("BarChart") >= 2

    @pytest.mark.asyncio
    async def test_analytics_dashboard_all_sections(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123", section="all", view_type="bar"))
        assert isinstance(res, ToolResult)
        assert "Rendered NextDNS Dashboard" in res.content[0].text
        assert "$prefab" in res.structured_content
        content = str(res.structured_content)
        assert content.count("BarChart") >= 7
        requested = {(endpoint, params.get("type")) for endpoint, params in mock_all_endpoints}
        assert ("destinations", "countries") in requested
        assert ("destinations", "gafam") in requested
        rendered = json.dumps(res.structured_content, default=str)
        assert "Traffic Destination" in rendered
        assert "US" in rendered

    @pytest.mark.asyncio
    async def test_overview_dashboard_all_sections_single_stage_bounded_concurrency(self, monkeypatch):
        """Assert section='all' gathers all 12 calls in one stage with max concurrency <= 4."""

        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")

        current_concurrency = 0
        max_concurrency = 0
        active_endpoints: list[str] = []
        started_calls: list[str] = []
        extra_started_while_overview_active: list[str] = []

        overview_endpoints = {"status", "status;series", "domains"}
        extra_endpoints = {"reasons", "devices", "ips", "destinations", "encryption", "dnssec"}

        async def fake_fetch(pid, endpoint, params=None):
            nonlocal current_concurrency, max_concurrency
            current_concurrency += 1
            max_concurrency = max(max_concurrency, current_concurrency)
            active_endpoints.append(endpoint)
            started_calls.append(endpoint)

            if endpoint in extra_endpoints and any(ep in active_endpoints for ep in overview_endpoints):
                extra_started_while_overview_active.append(endpoint)

            sleep_time = 0.005 if endpoint == "status" else 0.02
            await asyncio.sleep(sleep_time)

            active_endpoints.remove(endpoint)
            current_concurrency -= 1

            if endpoint == "status":
                return ({"data": [{"status": "default", "queries": 90}, {"status": "blocked", "queries": 10}]}, None)
            if endpoint == "status;series":
                return (
                    {
                        "meta": {"series": {"times": ["2024-01-01T00:00:00Z"]}},
                        "data": [{"name": "blocked", "queries": [10]}],
                    },
                    None,
                )
            if endpoint == "destinations":
                return (
                    {"data": [{"company": "google", "queries": 50}, {"name": "US", "code": "US", "queries": 50}]},
                    None,
                )
            if endpoint == "encryption":
                return ({"data": [{"encrypted": True, "queries": 80}, {"encrypted": False, "queries": 20}]}, None)
            if endpoint == "dnssec":
                return ({"data": [{"validated": True, "queries": 30}, {"validated": False, "queries": 70}]}, None)
            return ({"data": [{"domain": "test.com", "name": "Test", "ip": "1.1.1.1", "queries": 10}]}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)

        res = _wire(await dash_module.overviewDashboard(profile_id="abc123", section="all"))
        assert isinstance(res, ToolResult)
        assert "Rendered NextDNS Dashboard" in res.content[0].text
        assert "$prefab" in res.structured_content

        assert len(started_calls) == 12
        assert max_concurrency <= data_mod.OVERVIEW_FANOUT_CONCURRENCY
        assert max_concurrency == 4
        assert len(extra_started_while_overview_active) > 0

    @pytest.mark.asyncio
    async def test_overview_dashboard_all_sections_status_error(self, monkeypatch):
        """Assert section='all' surfaces status error payload."""
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")

        async def fake_status_err(pid, endpoint, params=None):
            if endpoint == "status":
                return None, {"code": "http_error", "error": "status error"}
            return ({"data": []}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_status_err)
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123", section="all"))
        assert isinstance(res, dict)
        assert res["code"] == "http_error"

    @pytest.mark.asyncio
    async def test_overview_dashboard_overview_concurrency_bounded(self, monkeypatch):
        """Assert section='overview' issues only 4 calls and respects concurrency limit."""

        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")

        current_concurrency = 0
        max_concurrency = 0
        started_calls: list[str] = []

        async def fake_fetch(pid, endpoint, params=None):
            nonlocal current_concurrency, max_concurrency
            current_concurrency += 1
            max_concurrency = max(max_concurrency, current_concurrency)
            started_calls.append(endpoint)
            await asyncio.sleep(0.01)
            current_concurrency -= 1
            if endpoint == "status":
                return ({"data": [{"status": "default", "queries": 90}]}, None)
            if endpoint == "status;series":
                return ({"meta": {"series": {"times": ["2024-01-01T00:00:00Z"]}}, "data": []}, None)
            return ({"data": [{"domain": "test.com", "queries": 10}]}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123", section="overview"))
        assert isinstance(res, ToolResult)
        assert len(started_calls) == 4
        assert max_concurrency <= data_mod.OVERVIEW_FANOUT_CONCURRENCY

    @pytest.mark.asyncio
    async def test_analytics_dashboard_status_fetch_error(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")

        async def fake_status_err(pid, endpoint, params=None):
            if endpoint == "status":
                return None, {"code": "http_error", "error": "status error"}
            return {}, None

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_status_err)
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123"))
        assert isinstance(res, dict)
        assert res["code"] == "http_error"

    @pytest.mark.asyncio
    async def test_gafam_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="gafam"))
        assert isinstance(res, ToolResult)
        assert "GAFAM Dominance" in res.content[0].text
        assert "$prefab" in res.structured_content

    @pytest.mark.asyncio
    async def test_gafam_analytics_error(self, clean_env, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        monkeypatch.setattr(
            data_mod, "_fetch_analytics_payload", AsyncMock(return_value=(None, {"code": "err", "error": "fail"}))
        )
        res = _wire(await dash_module.overviewDashboard(section="gafam"))
        assert isinstance(res, dict)
        assert res["code"] == "err"

    @pytest.mark.asyncio
    async def test_security_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="security"))
        assert isinstance(res, ToolResult)
        assert "Security Analytics" in res.content[0].text
        assert "$prefab" in res.structured_content

    @pytest.mark.asyncio
    async def test_security_analytics_error_paths(self, clean_env, monkeypatch):
        res = _wire(await dash_module.overviewDashboard(section="security"))
        assert isinstance(res, dict)
        assert res["code"] == "missing_required_argument"

        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        monkeypatch.setattr(
            data_mod,
            "_fetch_analytics_payload",
            AsyncMock(side_effect=[(None, {"code": "enc_err", "error": "enc"}), ({}, None)]),
        )
        res = _wire(await dash_module.overviewDashboard(section="security"))
        assert res["code"] == "enc_err"

        monkeypatch.setattr(
            data_mod,
            "_fetch_analytics_payload",
            AsyncMock(side_effect=[({}, None), (None, {"code": "sec_err", "error": "sec"})]),
        )
        res = _wire(await dash_module.overviewDashboard(section="security"))
        assert res["code"] == "sec_err"

    @pytest.mark.asyncio
    async def test_reasons_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="reasons"))
        assert isinstance(res, ToolResult)
        assert "Reasons for Blocking" in res.content[0].text

    @pytest.mark.asyncio
    async def test_device_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="devices"))
        assert isinstance(res, ToolResult)
        assert "Device Analytics" in res.content[0].text

    @pytest.mark.asyncio
    async def test_ip_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="ips"))
        assert isinstance(res, ToolResult)
        assert "IP Analytics" in res.content[0].text

    @pytest.mark.asyncio
    async def test_root_domain_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="root_domains"))
        assert isinstance(res, ToolResult)
        assert "Root Domains" in res.content[0].text

    @pytest.mark.asyncio
    async def test_analytics_dashboard_profile_error(self, clean_env):
        res = _wire(await dash_module.overviewDashboard())
        assert isinstance(res, dict)
        assert res["code"] == "missing_required_argument"

    @pytest.mark.asyncio
    async def test_analytics_dashboard_empty_series(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")

        async def fake_empty_series(pid, endpoint, params=None):
            if endpoint == "status;series":
                return ({}, None)
            return ({"data": [{"status": "default", "queries": 10}]}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_empty_series)
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123"))
        assert isinstance(res, ToolResult)

    @pytest.mark.asyncio
    async def test_kpi_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="kpi"))
        assert isinstance(res, ToolResult)
        assert "KPI Metrics" in res.content[0].text

    @pytest.mark.asyncio
    async def test_domains_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="domains"))
        assert isinstance(res, ToolResult)
        assert "Resolved Domains" in res.content[0].text

    @pytest.mark.asyncio
    async def test_blocked_domains_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="blocked_domains"))
        assert isinstance(res, ToolResult)
        assert "Blocked Domains" in res.content[0].text

    @pytest.mark.asyncio
    async def test_destination_analytics(self, mock_all_endpoints):
        res = _wire(await dash_module.overviewDashboard(section="countries"))
        assert isinstance(res, ToolResult)
        assert "Traffic Destinations" in res.content[0].text

    @pytest.mark.asyncio
    async def test_tools_view_type_arguments(self, mock_all_endpoints):
        assert isinstance(_wire(await dash_module.overviewDashboard(section="domains", view_type="bar")), ToolResult)
        assert isinstance(
            _wire(await dash_module.overviewDashboard(section="blocked_domains", view_type="bar")), ToolResult
        )
        assert isinstance(_wire(await dash_module.overviewDashboard(section="reasons", view_type="bar")), ToolResult)
        assert isinstance(_wire(await dash_module.overviewDashboard(section="devices", view_type="bar")), ToolResult)
        assert isinstance(
            _wire(await dash_module.overviewDashboard(section="root_domains", view_type="bar")), ToolResult
        )
        assert isinstance(_wire(await dash_module.overviewDashboard(section="countries", view_type="bar")), ToolResult)
        assert isinstance(_wire(await dash_module.overviewDashboard(section="gafam", view_type="bar")), ToolResult)
        assert isinstance(_wire(await dash_module.overviewDashboard(view_type="bar")), ToolResult)

    @pytest.mark.asyncio
    async def test_overview_dashboard_invalid_args(self) -> None:
        res = _wire(await dash_module.overviewDashboard(section="domain"))
        assert isinstance(res, dict)
        assert res["code"] == "invalid_argument"
        res = _wire(await dash_module.overviewDashboard(view_type="bars"))
        assert isinstance(res, dict)
        assert res["code"] == "invalid_argument"
        res = _wire(await dash_module.overviewDashboard(domain_view="line"))
        assert isinstance(res, dict)
        assert res["code"] == "invalid_argument"
        # A direct Python caller bypasses the tool schema's ``ge=1, le=500``
        # bound, so the body's own typed limit refusal has to answer it.
        for bad_limit in (0, 501):
            res = _wire(await dash_module.overviewDashboard(limit=bad_limit))
            assert isinstance(res, dict)
            assert res["code"] == "invalid_argument"
            assert res["limit"] == bad_limit

    @pytest.mark.asyncio
    async def test_specialized_tools_error_paths(self, clean_env, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        monkeypatch.setattr(
            data_mod, "_fetch_analytics_payload", AsyncMock(return_value=(None, {"code": "err", "error": "fail"}))
        )

        for sec in (
            "kpi",
            "domains",
            "blocked_domains",
            "reasons",
            "devices",
            "ips",
            "root_domains",
            "countries",
        ):
            res = _wire(await dash_module.overviewDashboard(section=sec))
            assert isinstance(res, dict)
            assert res["code"] == "err"

    def test_overview_interval_and_budget(self):
        assert data_mod._overview_interval("-1d", "now") == 3600
        assert data_mod._overview_interval("-30d", "now") == 86400

    def test_overview_interval_uses_the_shared_clock(self, monkeypatch):
        """The interval reads charts.current_time, not time.time directly."""
        assert data_mod.current_time is charts_module.current_time
        ticks = []

        def clock():
            ticks.append(True)
            return 1_700_000_000.0

        monkeypatch.setattr(data_mod, "current_time", clock)
        assert data_mod._overview_interval("-1d", "now") == 3600
        assert ticks

    @pytest.mark.asyncio
    async def test_overview_dashboard_budget_error(self, clean_env, monkeypatch):
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        res = _wire(await dash_module.overviewDashboard(from_time=1, to_time="now"))
        assert isinstance(res, dict)
        assert res["code"] == "invalid_argument"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("section", sorted(tool_mod._WIDGET_DISPATCH))
    async def test_widget_sections_reject_invalid_time_ranges(self, clean_env, monkeypatch, section):
        """Every single-widget section must reject invalid ranges without an upstream call."""
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        calls: list[tuple] = []

        async def fake_fetch(pid, endpoint, params=None):
            calls.append((endpoint, params))
            return ({"data": [{"status": "default", "queries": 10}]}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        bad_ranges = [
            ("2026-11-02T00:00:00Z", "2026-11-01T00:00:00Z"),
            ("definitely-not-a-time", "now"),
        ]
        for from_time, to_time in bad_ranges:
            calls.clear()
            res = _wire(
                await tool_mod.overviewDashboard(
                    profile_id="abc123", from_time=from_time, to_time=to_time, section=section
                )
            )
            assert isinstance(res, dict), section
            assert res["code"] == "invalid_argument", section
            assert calls == [], section

    @pytest.mark.asyncio
    @pytest.mark.parametrize("section", sorted(tool_mod._WIDGET_DISPATCH))
    async def test_widget_sections_still_dispatch_valid_ranges(self, clean_env, monkeypatch, section):
        """Valid ranges must still dispatch to the widget after validation."""
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        calls: list[tuple] = []

        async def fake_fetch(pid, endpoint, params=None):
            calls.append((endpoint, params))
            if endpoint == "status":
                return ({"data": [{"status": "default", "queries": 90}, {"status": "blocked", "queries": 10}]}, None)
            if endpoint == "status;series":
                return (
                    {
                        "meta": {"series": {"times": ["2024-01-01T00:00:00Z"]}},
                        "data": [{"name": "blocked", "queries": [10]}],
                    },
                    None,
                )
            if endpoint == "destinations":
                return (
                    {"data": [{"company": "google", "queries": 50}, {"name": "US", "code": "US", "queries": 50}]},
                    None,
                )
            if endpoint == "encryption":
                return ({"data": [{"encrypted": True, "queries": 80}, {"encrypted": False, "queries": 20}]}, None)
            if endpoint == "dnssec":
                return ({"data": [{"validated": True, "queries": 30}, {"validated": False, "queries": 70}]}, None)
            return ({"data": [{"domain": "test.com", "name": "Test", "ip": "1.1.1.1", "queries": 10}]}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        res = _wire(
            await tool_mod.overviewDashboard(profile_id="abc123", from_time="-1d", to_time="now", section=section)
        )
        assert calls, section
        assert isinstance(res, ToolResult), section

    @pytest.mark.asyncio
    @pytest.mark.parametrize("section", sorted(tool_mod._WIDGET_DISPATCH))
    async def test_widget_sections_accept_ranges_past_the_series_budget(self, clean_env, monkeypatch, section):
        """A ten-year window is not an error for a single widget: it never asks for ``;series``.

        A widget's rows are capped by ``limit``, so the 2000-point budget that
        bounds a series response rejected calls whose response could never
        breach it, and named an ``interval`` the widget never sends.
        """
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        calls: list[tuple] = []

        async def fake_fetch(pid, endpoint, params=None):
            calls.append((endpoint, params))
            if endpoint == "destinations":
                return ({"data": [{"company": "google", "queries": 50}]}, None)
            if endpoint == "encryption":
                return ({"data": [{"encrypted": True, "queries": 80}, {"encrypted": False, "queries": 20}]}, None)
            if endpoint == "dnssec":
                return ({"data": [{"validated": True, "queries": 30}, {"validated": False, "queries": 70}]}, None)
            return ({"data": [{"domain": "test.com", "name": "Test", "ip": "1.1.1.1", "queries": 10}]}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        res = _wire(
            await tool_mod.overviewDashboard(profile_id="abc123", from_time="-3650d", to_time="now", section=section)
        )
        assert calls, section
        assert isinstance(res, ToolResult), section

    @pytest.mark.asyncio
    async def test_overview_pages_keep_the_series_budget(self, clean_env, monkeypatch):
        """The sections that fetch ``status;series`` still refuse a window past the 2000-point budget."""
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        calls: list[tuple] = []

        async def fake_fetch(pid, endpoint, params=None):
            calls.append((endpoint, params))
            return ({"data": []}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        for section in ("overview", "all"):
            calls.clear()
            res = _wire(
                await tool_mod.overviewDashboard(
                    profile_id="abc123", from_time="-3650d", to_time="now", section=section
                )
            )
            assert isinstance(res, dict), section
            assert res["code"] == "invalid_argument", section
            assert "2000-point series budget" in res["error"], section
            assert calls == [], section

    @pytest.mark.asyncio
    async def test_overview_budget_error_answers_empty_named_payloads(self, clean_env, monkeypatch):
        """The producer's own contract: named fields, and every payload emptied beside an error.

        ``fetch_overview_payloads`` answers ``OverviewPayloads``, so the caller reads
        ``payloads.error`` and each payload by name. The budget rejection is the one path
        that answers without an upstream call, and it must empty every field rather than
        hand back half a page.
        """
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        calls: list[tuple] = []

        async def fake_fetch(pid, endpoint, params=None):
            calls.append((endpoint, params))
            return ({"data": []}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        payloads = await data_mod.fetch_overview_payloads("abc123", "-3650d", "now", 10, include_extra=True)
        err = payloads.error
        assert err is not None
        assert err["code"] == "invalid_argument"
        assert "2000-point series budget" in err["error"]
        assert (payloads.status, payloads.series) == ({}, {})
        assert (payloads.resolved_domains, payloads.blocked_domains, payloads.extra) == ([], [], None)
        assert calls == []

    @pytest.mark.asyncio
    async def test_overview_page_reads_each_payload_by_name(self, clean_env, monkeypatch):
        """Each field carries rows only its own card may render, so a rotated field cannot pass.

        The caller used to destructure an anonymous six-tuple positionally, which made a
        swapped pair of ``OverviewPayloads`` fields a silent wrong page. The summary line
        names which rows were resolved and which were blocked, and the KPI totals come
        from ``status``, so a rotation fails here.
        """
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        payloads = data_mod.OverviewPayloads(
            status={"data": [{"status": "default", "queries": 90}, {"status": "blocked", "queries": 10}]},
            series={"meta": {"series": {"times": []}}, "data": []},
            resolved_domains=[{"domain": "resolved.test", "queries": 7}],
            blocked_domains=[{"domain": "blocked.test", "queries": 3}],
            extra=None,
            error=None,
        )
        monkeypatch.setattr(tool_mod, "fetch_overview_payloads", AsyncMock(return_value=payloads))
        res = _wire(await tool_mod.overviewDashboard(profile_id="abc123", section="overview"))
        assert isinstance(res, ToolResult)
        assert "Top resolved: resolved.test (7); Top blocked: blocked.test (3)" in res.content[0].text
        assert "100 queries, 10 blocked" in res.content[0].text

    def test_prepare_queries_series_exception_handling(self, monkeypatch):
        monkeypatch.setattr(data_mod, "extract_series_fields", MagicMock(side_effect=ValueError("bad data")))
        assert data_mod.prepare_queries_series({"meta": {}}) is None

    def test_prepare_queries_series_unexpected_error_propagates(self, monkeypatch):
        # Only payload-shape errors degrade to a missing card; anything else
        # is a programming error and must surface (FUNC-5 / WORK-324).
        monkeypatch.setattr(
            data_mod, "extract_series_fields", MagicMock(side_effect=RuntimeError("unexpected failure"))
        )
        with pytest.raises(RuntimeError, match="unexpected failure"):
            data_mod.prepare_queries_series({"meta": {}})

    def test_empty_cards_rendering(self):
        assert fmt.format_items_summary("Test", "items", [], 0) == "[Rendered Test (0 items, 0 queries)]"
        assert fmt.format_items_summary("GAFAM Dominance", None, [], 0) == "[Rendered GAFAM Dominance (0 queries)]"

        assert ui.build_domains_card("Domains", "desc", [], view_type="table") is not None
        assert ui.build_domains_card("Domains", "desc", [], view_type="bar") is not None
        assert ui.build_reasons_card([], view_type="table") is not None
        assert ui.build_reasons_card([], view_type="bar") is not None
        assert ui.build_devices_card([], [], view_type="table") is not None
        assert ui.build_devices_card([], [], view_type="bar") is not None
        assert ui.build_devices_card([], [], view_type="pie") is not None
        assert (
            ui.build_devices_card([{"name": "iPhone", "queries": 10}], [("iPhone", 10)], view_type="table") is not None
        )
        assert ui.build_ips_card([], []) is not None
        assert ui.build_gafam_card([], [], view_type="table") is not None
        assert ui.build_gafam_card([], [], view_type="bar") is not None
        assert ui.build_destinations_card([], [], view_type="table") is not None
        assert ui.build_destinations_card([], [], view_type="bar") is not None
        assert ui.build_destinations_card([], [], view_type="pie") is not None
        assert ui.build_destinations_card([{"name": "US", "queries": 10}], [("US", 10)], view_type="table") is not None
        assert data_mod._overview_interval("invalid", "now") == 86400

    @pytest.mark.asyncio
    async def test_overview_dashboard_bounds_concurrent_fanout(self, clean_env, monkeypatch):
        """overviewDashboard(section='all') must cap concurrent upstream analytics requests."""

        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        in_flight = 0
        max_in_flight = 0
        calls: list[str] = []

        async def _tracking_fetch(pid: str, endpoint: str, params=None):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            calls.append(endpoint)
            try:
                await asyncio.sleep(0.01)
                if endpoint == "status;series":
                    return {"data": [{"status": "default", "queries": [1, 2]}], "meta": {"pagination": {}}}, None
                if endpoint == "status":
                    return {"data": [{"status": "default", "queries": 3}]}, None
                return {"data": [{"domain": "example.com", "queries": 1}]}, None
            finally:
                in_flight -= 1

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", _tracking_fetch)
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123", section="all"))
        assert isinstance(res, ToolResult)
        assert len(calls) == 12
        assert 1 <= max_in_flight <= data_mod.OVERVIEW_FANOUT_CONCURRENCY

    @pytest.mark.asyncio
    @pytest.mark.parametrize("section", ["overview", "all", "domains", "kpi"])
    async def test_a_page_over_the_result_ceiling_is_refused(self, mock_all_endpoints, monkeypatch, section):
        """Every page surface ends at the same gate: no oversized app reaches the caller."""
        monkeypatch.setattr(chart_ui_module, "MAX_RESULT_BYTES", 1)
        res = _wire(await dash_module.overviewDashboard(profile_id="abc123", section=section, limit=500))
        assert res["code"] == "response_too_large"
        assert res["max_result_bytes"] == 1
        assert res["result_bytes"] > 1

    def test_rendered_app_bytes_counts_raw_utf8_not_ascii_escapes(self):
        """The ceiling must charge what the stdio wire carries, not ``\\uXXXX`` escapes."""
        label = "münchen-例え.jp" * 5
        rows = [{"domain": label, "queries": 100} for _ in range(100)]
        table = ui._data_table([DataTableColumn(key="domain", header="Domain")], rows)
        with Column(gap=4, css_class="p-6", children=[Card(title="Non-ASCII", children=[table])]) as view:
            pass
        app = ui.build_page_app(view)
        measured = chart_ui_module.rendered_app_bytes(app)
        wire = len(json.dumps(app.to_json(), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        escaped = len(json.dumps(app.to_json(), separators=(",", ":")).encode("utf-8"))
        assert measured == wire
        assert escaped > wire

    def test_model_facing_cap_claims_match_the_renderer(self):
        """Published descriptions state the totals the caps actually render."""
        dash_doc = inspect.getdoc(dash_module.overviewDashboard) or ""
        plot_doc = inspect.getdoc(plots_module.plotAnalytics) or ""
        assert "24 busiest entries" in dash_doc
        assert "25 series including" in dash_doc
        assert "at most 25 series" in plot_doc

    def test_dashboard_description_routes_raw_data_and_settings_away(self) -> None:
        """The published description says visual-only up front and reroutes raw data/settings.

        Live E2E runs kept sending raw analytics JSON and security-settings reads to
        ``overviewDashboard``; the opening paragraph and the ``security`` bullet now
        name the raw endpoints first and phrase the ``search_tools``/``call_tool``
        route as the fallback, so the wording is accurate both with tool search off
        (those two tools absent) and with bm25 (both listed).
        """
        doc = " ".join((inspect.getdoc(dash_module.overviewDashboard) or "").split())
        assert "visual dashboards and interactive UI widgets ONLY" in doc
        assert "NOT for raw analytics JSON" in doc
        assert "NOT for reading or updating profile configuration" in doc
        assert "getSecuritySettings, getPrivacySettings, getSettings" in doc
        assert "query-analytics percentage cards ONLY" in doc
        assert "getSecuritySettings / updateSecuritySettings" in doc
        assert "call them directly when listed" in doc
        assert "tool search is enabled" in doc

    def test_overview_dashboard_domains_bullet_names_the_raw_endpoint(self) -> None:
        """The domains bullet mirrors the security bullet: visual card only, raw data rerouted.

        The one failure in the 99/100 Lightning run: a prompt asking for aggregate
        analytics for metric "domains" picked ``overviewDashboard(section="domains")``.
        The bullet now names getAnalyticsDomains as the raw aggregate route, the same
        distinction the security bullet has always carried.
        """
        doc = " ".join((inspect.getdoc(dash_module.overviewDashboard) or "").split())
        assert "getAnalyticsDomains" in doc
        assert "NOT raw domain analytics" in doc


class TestQuerySeriesNumericHardening:
    """Upstream series counts must be numeric before chart rendering or bucketing."""

    def test_build_chart_data_keeps_only_finite_numbers(self):
        times = ["2024-01-01T00:00:00Z"] * 6
        values = [5, 7.5, "5", True, float("inf"), float("nan")]
        rows = charts_module.build_chart_data(times, [{"queries": values}])
        assert [row["series_0"] for row in rows] == [5, 7.5, 0, 0, 0, 0]

    def test_downsample_validates_counts_before_summing(self):
        times = ["2024-01-01T00:00:00Z"] * 3
        series_data = [{"queries": [2, "3", float("inf")]}]
        _, out_series = charts_module.downsample_chart_series(times, series_data, max_points=1)
        assert out_series[0]["queries"] == [2]

    def test_json_unsafe_integers_are_coalesced_to_zero(self):
        huge = 10**400
        times = ["2024-01-01T00:00:00Z"] * 2
        rows = charts_module.build_chart_data(times, [{"queries": [huge, 1]}])
        assert [row["series_0"] for row in rows] == [0, 1]
        _, out_series = charts_module.downsample_chart_series(times, [{"queries": [huge, 1]}], max_points=1)
        assert out_series[0]["queries"] == [1]

    def test_exact_json_integer_boundary_is_preserved(self):
        safe = 2**53 - 1
        unsafe = safe + 1
        times = ["2024-01-01T00:00:00Z"] * 2
        rows = charts_module.build_chart_data(times, [{"queries": [safe, unsafe]}])
        assert [row["series_0"] for row in rows] == [safe, 0]

    def test_downsample_keeps_valid_floats_when_an_unsafe_int_is_coalesced(self):
        times = ["2024-01-01T00:00:00Z"] * 2
        out_times, out_series = charts_module.downsample_chart_series(
            times, [{"queries": [10**400, 1.5]}], max_points=1
        )
        assert out_series[0]["queries"] == [1.5]
        assert charts_module.build_chart_data(out_times, out_series)[0]["series_0"] == 1.5

    def test_bucket_sum_guard_survives_a_direct_mixed_overflow(self):
        assert charts_module._sum_query_bucket([10**400, 1.5]) == 0

    def test_downsample_finite_float_bucket_that_overflows_falls_back_to_zero(self):
        times = ["2024-01-01T00:00:00Z"] * 2
        out_times, out_series = charts_module.downsample_chart_series(
            times, [{"queries": [1e308, 1e308]}], max_points=1
        )
        assert out_series[0]["queries"] == [0]
        assert charts_module.build_chart_data(out_times, out_series)[0]["series_0"] == 0

    def test_queries_card_renders_only_finite_numbers(self):
        times = ["2024-01-01T00:00:00Z"] * 3
        series_data = [{"name": "blocked", "queries": [5, "5", float("inf")]}]
        prepared = data_mod.prepare_queries_series({"meta": {"series": {"times": times}}, "data": series_data})
        assert prepared is not None
        chart = _find_component(ui._build_queries_series_card(*prepared), "AreaChart")
        assert chart is not None
        assert [row["series_0"] for row in chart.data] == [5, 0, 0]

    def test_prepare_queries_series_survives_invalid_counts_during_series_cap(self):
        times = ["2024-01-01T00:00:00Z"] * 2
        series_data = [{"name": f"s{i}", "queries": [i + 1, 1]} for i in range(charts_module.CHART_MAX_SERIES)] + [
            {"name": "bad", "queries": ["oops", None]}
        ]
        prepared = data_mod.prepare_queries_series({"meta": {"series": {"times": times}}, "data": series_data})
        assert prepared is not None
        chart = _find_component(ui._build_queries_series_card(*prepared), "AreaChart")
        assert chart is not None
        assert len(chart.data) == 2


class TestLabelShapingReuse:
    """The card and its summary share one shaped row per label (PERF-8)."""

    @staticmethod
    def _domain_rows(prefix: str, counts: range) -> list[dict[str, object]]:
        return [{"domain": f"{prefix}{i}.example", "queries": count} for i, count in enumerate(counts)]

    @staticmethod
    def _count_domain_labels(monkeypatch) -> list[str]:
        seen: list[str] = []
        original = data_mod.domain_label

        def counting(item, key_name: str = "domain") -> str:
            seen.append(str(item.get(key_name) or "-"))
            return original(item, key_name)

        monkeypatch.setattr(tool_mod, "domain_label", counting)
        return seen

    @pytest.mark.asyncio
    async def test_overview_sanitizes_each_domain_label_once(self, clean_env, monkeypatch):
        resolved = self._domain_rows("r", range(10, 3, -1))
        blocked = self._domain_rows("b", range(20, 13, -1))

        async def fake_fetch(pid, endpoint, params=None):
            if endpoint == "status":
                return ({"data": [{"status": "default", "queries": 100}]}, None)
            if endpoint == "status;series":
                return ({"meta": {"series": {"times": []}}, "data": []}, None)
            if endpoint == "domains":
                rows = resolved if (params or {}).get("status") == "default" else blocked
                return ({"data": rows}, None)
            return ({"data": []}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        seen = self._count_domain_labels(monkeypatch)

        res = _wire(await tool_mod.overviewDashboard(profile_id="abc123", section="overview"))

        assert isinstance(res, ToolResult)
        assert seen == [row["domain"] for row in resolved] + [row["domain"] for row in blocked]
        summary = res.content[0].text
        assert (
            "Top resolved: r0.example (10), r1.example (9), r2.example (8), r3.example (7), r4.example (6)" in summary
        )
        assert (
            "Top blocked: b0.example (20), b1.example (19), b2.example (18), b3.example (17), b4.example (16)"
            in summary
        )
        rendered = json.dumps(res.structured_content, default=str)
        for row in resolved + blocked:
            assert str(row["domain"]) in rendered

    @pytest.mark.asyncio
    async def test_domain_card_sanitizes_each_label_once(self, clean_env, monkeypatch):
        data = self._domain_rows("d", range(10, 3, -1))

        async def fake_fetch(pid, endpoint, params=None):
            return ({"data": data if endpoint == "domains" else []}, None)

        monkeypatch.setattr(data_mod, "_fetch_analytics_payload", fake_fetch)
        seen = self._count_domain_labels(monkeypatch)

        res = _wire(await tool_mod.overviewDashboard(profile_id="abc123", section="domains"))

        assert isinstance(res, ToolResult)
        assert seen == [row["domain"] for row in data]
        assert res.content[0].text == (
            "[Rendered Resolved Domains (7 domains, 49 queries): d0.example (10), d1.example (9), "
            "d2.example (8), d3.example (7), d4.example (6)]"
        )
        rendered = json.dumps(res.structured_content, default=str)
        for row in data:
            assert str(row["domain"]) in rendered
