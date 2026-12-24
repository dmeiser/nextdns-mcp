"""Prefab UI builders for curated dashboard views with client-side ``Rx`` switching.

Every label entering a chart or reactive ``state`` row passes through
:func:`sanitize_curated_label` (stripping CSS/template delimiters and capping at
80 chars) and every series color passes through :func:`hex_color_or_default`.

SPDX-License-Identifier: MIT
"""

from collections.abc import Callable
from typing import Any, NamedTuple, cast

from prefab_ui.actions import CallTool, SetState, ShowToast
from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Button,
    Card,
    CardContent,
    CardDescription,
    CardHeader,
    CardTitle,
    Column,
    DataTable,
    DataTableColumn,
    ExpandableRow,
    Heading,
    Input,
    Progress,
    Row,
    Select,
    SelectOption,
    Text,
)
from prefab_ui.components.charts import BarChart, ChartSeries, PieChart
from prefab_ui.components.control_flow import Elif, Else, If
from prefab_ui.rx import RESULT, Rx

from ...charts import BLOCKED_BAR_COLOR, DEFAULT_BAR_COLOR, cap_chart_categories
from ..themes import (
    DASHBOARD_THEME,
    build_chart_series,
    build_timeseries_area_chart,
    hex_color_or_default,
)
from .constants import (
    BLOCKED_DOMAINS_DESCRIPTION,
    BLOCKED_DOMAINS_TITLE,
    MAX_TABLE_ROWS,
    RESOLVED_DOMAINS_DESCRIPTION,
    RESOLVED_DOMAINS_TITLE,
    ROOT_DOMAINS_DESCRIPTION,
    ROOT_DOMAINS_TITLE,
    sanitize_curated_label,
)
from .data import (
    PreparedExtraSections,
    destination_label,
    destination_row,
    device_label,
    device_rows,
    domain_label,
    ip_label,
    ip_row,
    item_queries,
    reason_label,
    reason_rows,
    shape_items,
)

QUERIES_COLUMN = DataTableColumn(key="queries", header="Queries", sortable=True, format="number")
SHARE_COLUMN = DataTableColumn(key="share", header="Share", sortable=True, format="percent:1")

_TableRows = list[dict[str, Any] | ExpandableRow]

TABLE_PAGE_SIZE = 25


def _data_table(columns: list[DataTableColumn], rows: Any, *, search: bool = True) -> DataTable:
    """Build one bounded, searchable, paginated dashboard table."""
    if isinstance(rows, list):
        rendered: Any = rows[:MAX_TABLE_ROWS]
        paginated = len(rendered) > TABLE_PAGE_SIZE
    else:
        rendered = rows
        paginated = True
    return DataTable(
        columns=columns,
        rows=rendered,
        search=search,
        paginated=paginated,
        pageSize=TABLE_PAGE_SIZE,
    )


def _build_kpi_row(kpis: dict[str, Any]) -> Row:
    """Build the three top KPI metric cards using uniform ``p-6`` padding."""
    with Row(gap=6, css_class="w-full") as row:
        with Card(css_class="flex-1 text-center p-6"):
            Text(f"{kpis['total']:,}", css_class="text-3xl font-bold")
            Text("queries", css_class="text-sm text-muted-foreground mt-1")
        with Card(css_class="flex-1 text-center p-6"):
            Text(f"{kpis['blocked']:,}", css_class="text-3xl font-bold text-red-500")
            Text("blocked queries", css_class="text-sm text-muted-foreground mt-1")
        with Card(css_class="flex-1 text-center p-6"):
            Text(f"{kpis['rate']:.2f}%", css_class="text-3xl font-bold")
            Text("of queries blocked", css_class="text-sm text-muted-foreground mt-1")
    return row


def _build_queries_series_card(chart_data: list[dict[str, Any]], chart_series_data: list[dict[str, Any]]) -> Card:
    """Build the queries evolution chart card from prepared, downsampled series rows."""
    with Card(css_class="w-full") as card:
        with CardHeader():
            CardTitle("Queries")
            CardDescription("Evolution of queries over time.")
        with CardContent():
            build_timeseries_area_chart(chart_data, build_chart_series(chart_series_data))
    return card


def _bar_chart(chart_data: Any, label: str, color: str = DEFAULT_BAR_COLOR) -> BarChart:
    """Build a horizontal bar chart with hex-only color and rounded pill bars."""
    safe_color = hex_color_or_default(color)
    safe_label = sanitize_curated_label(label)
    safe_data: Any = (
        cap_chart_categories(
            [
                {**row, "label": sanitize_curated_label(row.get("label") or row.get("domain") or "-")}
                for row in chart_data
            ]
        )
        if isinstance(chart_data, list)
        else chart_data
    )
    return BarChart(
        data=safe_data,
        series=[ChartSeries(dataKey="queries", label=safe_label, color=safe_color)],
        xAxis="label",
        horizontal=True,
        barRadius=6,
        showLegend=True,
        showTooltip=True,
        showGrid=True,
    )


def _pie_chart(chart_data: Any) -> PieChart:
    """Build a donut pie chart with sanitized slice labels and clamped non-negative counts."""
    if isinstance(chart_data, list):
        clamped: Any = cap_chart_categories(
            [
                {
                    **row,
                    "label": sanitize_curated_label(row.get("label") or row.get("domain") or "-"),
                    "queries": max(item_queries(row), 0),
                }
                for row in chart_data
            ]
        )
    else:
        clamped = chart_data
    return PieChart(
        data=clamped,
        dataKey="queries",
        nameKey="label",
        innerRadius=60,
        paddingAngle=3,
        showLegend=True,
        showTooltip=True,
        aggregateBelow=0.03,
    )


def _domain_table(items: list[tuple[str, int]]) -> DataTable:
    rows: _TableRows = [
        {"domain": sanitize_curated_label(label), "queries": queries} for label, queries in items[:MAX_TABLE_ROWS]
    ]
    return _data_table(
        [
            DataTableColumn(key="domain", header="Domain", sortable=True),
            QUERIES_COLUMN,
        ],
        rows,
    )


def _render_chart_view(chart_data: list[dict[str, Any]], title: str, color: str, view_type: str) -> None:
    if view_type == "pie":
        _pie_chart(chart_data)
    else:
        _bar_chart(chart_data, title, color)


def _items_chart_data(items: list[tuple[str, int]]) -> list[dict[str, Any]]:
    return [{"label": sanitize_curated_label(label), "queries": queries} for label, queries in items]


def _render_items_content(
    title: str,
    empty_message: str,
    items: list[tuple[str, int]],
    view_type: str,
    color: str,
    build_table: Callable[[list[tuple[str, int]]], DataTable],
    auto_as_chart: bool = False,
) -> None:
    if not items:
        Text(empty_message, css_class="text-sm text-muted-foreground py-4")
    elif view_type == "table" or (view_type == "auto" and not auto_as_chart):
        build_table(items)
    else:
        _render_chart_view(_items_chart_data(items), title, color, view_type)


def _render_domain_content(title: str, items: list[tuple[str, int]], view_type: str, color: str) -> None:
    _render_items_content(
        title,
        f"No {title.lower()} available for this period.",
        items,
        view_type,
        color,
        _domain_table,
    )


def _build_analytics_card(title: str, description: str, render_content: Callable[[], None]) -> Card:
    """Build a structured analytics card shell without extra ``Card(css_class='p-6')`` padding."""
    with Card(css_class="flex-1 min-w-[300px]") as card:
        with CardHeader():
            CardTitle(title)
            CardDescription(description)
        with CardContent():
            render_content()
    return card


def build_domains_card(
    title: str,
    description: str,
    items: list[tuple[str, int]],
    view_type: str = "table",
    color: str = DEFAULT_BAR_COLOR,
) -> Card:
    """Build a domain card from already-shaped summary labels."""
    return _build_analytics_card(
        title,
        description,
        lambda: _render_domain_content(title, items, view_type, color),
    )


def _reasons_table(items: list[tuple[str, int]]) -> DataTable:
    total = sum(queries for _, queries in items)
    raw_rows = reason_rows(items[:MAX_TABLE_ROWS], total)
    rows: _TableRows = cast(
        _TableRows, [{**row, "name": sanitize_curated_label(row.get("name") or "")} for row in raw_rows]
    )
    return _data_table(
        [
            DataTableColumn(key="name", header="Reason / Filter", sortable=True),
            QUERIES_COLUMN,
            SHARE_COLUMN,
        ],
        rows,
    )


def build_reasons_card(items: list[tuple[str, int]], view_type: str = "auto") -> Card:
    """Build the reasons card from already-shaped summary labels."""
    return _build_analytics_card(
        "Reasons for Blocking",
        "Security, Privacy and/or Parental Control settings that blocked the most queries.",
        lambda: _render_items_content(
            "Blocked Queries",
            "No queries were blocked during this period.",
            items,
            view_type,
            BLOCKED_BAR_COLOR,
            _reasons_table,
            auto_as_chart=True,
        ),
    )


def _devices_table(data: list[dict[str, Any]], items: list[tuple[str, int]]) -> DataTable:
    total = sum(queries for _, queries in items)
    raw_rows = device_rows(data[:MAX_TABLE_ROWS], items[:MAX_TABLE_ROWS], total)
    rows: _TableRows = cast(
        _TableRows,
        [
            {
                **row,
                "device": sanitize_curated_label(row.get("device") or ""),
                "model": sanitize_curated_label(row.get("model") or "-"),
            }
            for row in raw_rows
        ],
    )
    return _data_table(
        [
            DataTableColumn(key="device", header="Device", sortable=True),
            DataTableColumn(key="model", header="Model", sortable=True),
            QUERIES_COLUMN,
            SHARE_COLUMN,
        ],
        rows,
    )


def _render_device_content(data: list[dict[str, Any]], items: list[tuple[str, int]], view_type: str) -> None:
    _render_items_content(
        "Queries",
        "No device queries recorded for this period.",
        items,
        view_type,
        DEFAULT_BAR_COLOR,
        lambda shaped: _devices_table(data, shaped),
    )


def build_devices_card(data: list[dict[str, Any]], items: list[tuple[str, int]], view_type: str = "auto") -> Card:
    """Build the devices card from fetched rows and summary labels."""
    return _build_analytics_card(
        "Devices",
        "Devices making the queries.",
        lambda: _render_device_content(data, items, view_type),
    )


def _ips_table(data: list[dict[str, Any]], items: list[tuple[str, int]]) -> DataTable:
    rows: _TableRows = [
        ip_row(item, sanitize_curated_label(label))
        for item, (label, _) in zip(data[:MAX_TABLE_ROWS], items[:MAX_TABLE_ROWS], strict=True)
    ]
    return _data_table(
        [
            DataTableColumn(key="ip", header="IP Address", sortable=True),
            DataTableColumn(key="isp", header="ISP", sortable=True),
            DataTableColumn(key="location", header="Location", sortable=True),
            QUERIES_COLUMN,
        ],
        rows,
    )


def _render_ip_content(data: list[dict[str, Any]], items: list[tuple[str, int]]) -> None:
    if not items:
        Text("No IP queries recorded for this period.", css_class="text-sm text-muted-foreground py-4")
    else:
        _ips_table(data, items)


def build_ips_card(data: list[dict[str, Any]], items: list[tuple[str, int]]) -> Card:
    """Build the IP card; this fixed-format card is always a table."""
    return _build_analytics_card(
        "IPs",
        "IP addresses making the queries.",
        lambda: _render_ip_content(data, items),
    )


def _gafam_table(table_rows: list[dict[str, Any]]) -> DataTable:
    rows: _TableRows = [{**row, "company": sanitize_curated_label(row.get("company") or "")} for row in table_rows]
    return _data_table(
        [
            DataTableColumn(key="company", header="Company", sortable=True),
            QUERIES_COLUMN,
            SHARE_COLUMN,
        ],
        rows,
    )


def _render_gafam_content(chart_data: list[dict[str, Any]], table_rows: list[dict[str, Any]], view_type: str) -> None:
    if not chart_data:
        Text("No GAFAM traffic recorded for this period.", css_class="text-sm text-muted-foreground py-4")
    elif view_type == "bar":
        _bar_chart(chart_data, "Queries", DEFAULT_BAR_COLOR)
    elif view_type == "table":
        _gafam_table(table_rows)
    elif view_type == "pie":
        _pie_chart(chart_data)
    else:
        with Column(gap=4):
            _pie_chart(chart_data)
            _gafam_table(table_rows)


def build_gafam_card(
    chart_data: list[dict[str, Any]],
    table_rows: list[dict[str, Any]],
    view_type: str = "auto",
) -> Card:
    """Build the GAFAM dominance donut chart and table card."""
    return _build_analytics_card(
        "GAFAM Dominance",
        "Traffic share of dominant internet companies (Google, Apple, Facebook, Amazon, Microsoft).",
        lambda: _render_gafam_content(chart_data, table_rows, view_type),
    )


def _build_security_section(title: str, val: int, total: int, pct: float) -> Column:
    with Column(gap=2) as col:
        Text(f"{title}: {pct:.2f}%", css_class="font-semibold")
        Progress(value=max(0.0, min(100.0, pct)))
        Text(f"{val:,} / {total:,} queries", css_class="text-sm text-muted-foreground")
    return col


def _render_security_content(encryption_rate: tuple[int, int, float], dnssec_rate: tuple[int, int, float]) -> None:
    enc_val, enc_total, enc_pct = encryption_rate
    dnssec_val, dnssec_total, dnssec_pct = dnssec_rate

    with Column(gap=4):
        _build_security_section("Encrypted DNS", enc_val, enc_total, enc_pct)
        _build_security_section("DNSSEC Validation", dnssec_val, dnssec_total, dnssec_pct)


def build_security_card(encryption_rate: tuple[int, int, float], dnssec_rate: tuple[int, int, float]) -> Card:
    """Build the security card from encrypted DNS and DNSSEC rate tuples."""
    return _build_analytics_card(
        "Security & Privacy",
        "Encryption and DNSSEC validation rates.",
        lambda: _render_security_content(encryption_rate, dnssec_rate),
    )


def _destinations_table(data: list[dict[str, Any]], items: list[tuple[str, int]]) -> DataTable:
    rows: _TableRows = [
        destination_row(item, sanitize_curated_label(label))
        for item, (label, _) in zip(data[:MAX_TABLE_ROWS], items[:MAX_TABLE_ROWS], strict=True)
    ]
    return _data_table(
        [
            DataTableColumn(key="country", header="Country", sortable=True),
            DataTableColumn(key="code", header="Code", sortable=True),
            QUERIES_COLUMN,
            DataTableColumn(key="sample_domains", header="Sample Domains"),
        ],
        rows,
    )


def _render_destination_content(data: list[dict[str, Any]], items: list[tuple[str, int]], view_type: str) -> None:
    _render_items_content(
        "Queries",
        "No country traffic recorded for this period.",
        items,
        view_type,
        DEFAULT_BAR_COLOR,
        lambda shaped: _destinations_table(data, shaped),
    )


def build_destinations_card(data: list[dict[str, Any]], items: list[tuple[str, int]], view_type: str = "auto") -> Card:
    """Build the destination card from fetched rows and summary labels."""
    return _build_analytics_card(
        "Traffic Destination",
        "Top destination countries based on DNS queries.",
        lambda: _render_destination_content(data, items, view_type),
    )


def _build_interactive_explorer_card() -> Card:
    """Build the client-side ``Rx`` explorer card with read-only app callbacks."""
    with Card(css_class="w-full") as card:
        with CardHeader():
            CardTitle("Interactive Explorer")
            CardDescription("Switch view client-side or refresh via read-only callbacks.")
        with CardContent():
            with Row(gap=2, align="center"):
                with Select(name="viewMode", placeholder="View"):
                    SelectOption("Table", value="table")
                    SelectOption("Bar", value="bar")
                    SelectOption("Pie", value="pie")
                Button(
                    "Refresh",
                    on_click=CallTool(
                        "refreshDashboardSection",
                        arguments={
                            "section": "{{ activeSection }}",
                            "from_time": "{{ fromWindow }}",
                            "to_time": "{{ toWindow }}",
                            "limit": "{{ limit }}",
                            "profile_id": "{{ profileId }}",
                        },
                        on_success=[
                            SetState("rows", RESULT.rows),
                            SetState("chartRows", RESULT.chartRows),
                            SetState("summary", RESULT.summary),
                        ],
                        on_error=ShowToast("{{ $error }}", variant="error"),
                    ),
                )
            with Row(gap=2, align="center"):
                Input(name="selectedDomain", placeholder="Domain to look up...")
                Button(
                    "Lookup Domain",
                    on_click=CallTool(
                        "domainLookup",
                        arguments={
                            "domain": "{{ selectedDomain }}",
                            "profile_id": "{{ profileId }}",
                        },
                        on_success=[SetState("records", RESULT.records), SetState("summary", RESULT.summary)],
                        on_error=ShowToast("{{ $error }}", variant="error"),
                    ),
                )
            Text(str(Rx("summary")), css_class="text-sm text-muted-foreground")
            with If(Rx("viewMode") == "table"):
                _data_table(
                    [
                        DataTableColumn(key="domain", header="Domain", sortable=True),
                        QUERIES_COLUMN,
                    ],
                    Rx("rows"),
                )
            with Elif(Rx("viewMode") == "bar"):
                _bar_chart(Rx("chartRows"), "Queries", DEFAULT_BAR_COLOR)
            with Else():
                _pie_chart(Rx("chartRows"))
            with If(Rx("records")):
                _data_table(
                    [
                        DataTableColumn(key="name", header="Name", sortable=True),
                        DataTableColumn(key="type", header="Type"),
                        DataTableColumn(key="TTL", header="TTL"),
                        DataTableColumn(key="data", header="Data"),
                    ],
                    Rx("records"),
                )
    return card


def assemble_overview_layout(
    kpis: dict[str, Any],
    series_chart: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None,
    resolved_items: list[tuple[str, int]],
    blocked_items: list[tuple[str, int]],
    domain_view: str = "table",
) -> Column:
    """Build the main overview layout with KPI strip, time series, explorer, and domain cards."""
    with Column(gap=6, css_class="p-6") as view:
        Heading("NextDNS Overview Dashboard", level=1)
        _build_kpi_row(kpis)
        if series_chart is not None:
            _build_queries_series_card(*series_chart)
        _build_interactive_explorer_card()
        with Row(gap=4):
            build_domains_card(
                RESOLVED_DOMAINS_TITLE,
                RESOLVED_DOMAINS_DESCRIPTION,
                resolved_items,
                view_type=domain_view,
                color=DEFAULT_BAR_COLOR,
            )
            build_domains_card(
                BLOCKED_DOMAINS_TITLE,
                BLOCKED_DOMAINS_DESCRIPTION,
                blocked_items,
                view_type=domain_view,
                color=BLOCKED_BAR_COLOR,
            )
    return view


class _ExtraItems(NamedTuple):
    reasons: list[tuple[str, int]]
    devices: list[tuple[str, int]]
    ips: list[tuple[str, int]]
    root_domains: list[tuple[str, int]]
    countries: list[tuple[str, int]]


def _extra_items(sections: PreparedExtraSections) -> _ExtraItems:
    return _ExtraItems(
        reasons=shape_items(sections.reasons, reason_label),
        devices=shape_items(sections.devices, device_label),
        ips=shape_items(sections.ips, ip_label),
        root_domains=shape_items(sections.root_domains, domain_label),
        countries=shape_items(sections.countries, destination_label),
    )


def append_extra_cards(
    view: Column,
    sections: PreparedExtraSections,
    domain_view: str = "table",
    view_type: str = "auto",
) -> None:
    """Append the reasons, devices, IPs, root-domain, GAFAM, countries, and security cards."""
    items = _extra_items(sections)
    with view:
        with Row(gap=4):
            build_reasons_card(items.reasons, view_type=view_type)
            build_devices_card(sections.devices, items.devices, view_type=view_type)
        with Row(gap=4):
            build_domains_card(ROOT_DOMAINS_TITLE, ROOT_DOMAINS_DESCRIPTION, items.root_domains, view_type=domain_view)
            build_ips_card(sections.ips, items.ips)
        with Row(gap=4):
            build_gafam_card(sections.gafam_chart, sections.gafam_table, view_type=view_type)
            build_destinations_card(sections.countries, items.countries, view_type=view_type)
        with Row(gap=4):
            build_security_card(sections.encryption_rate, sections.dnssec_rate)


def build_page_app(view: Column, state: dict[str, Any] | None = None) -> PrefabApp:
    """Wrap an assembled dashboard view in the served ``PrefabApp``."""
    if state is None:
        return PrefabApp(view=view, theme=DASHBOARD_THEME)
    return PrefabApp(view=view, theme=DASHBOARD_THEME, state=state)


def build_kpi_app(kpis: dict[str, Any]) -> PrefabApp:
    """Build the standalone KPI page using uniform ``p-6`` KPI cards."""
    with Column(gap=4, css_class="p-6") as view:
        _build_kpi_row(kpis)
    return build_page_app(view)
