"""Model-facing documentation, compatibility footer, and 10 canonical recipes (ADR 0002).

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from typing import Any

from .components import CHART_COMPONENT_NAMES

_CHART_NAMES = ", ".join(CHART_COMPONENT_NAMES)

COMPATIBILITY_FOOTER = (
    "\n\n## NextDNS Generative UI compatibility notes\n"
    "- `CallTool`/`toolCall`, `fetch`, `sendMessage`, `updateContext`, `Embed`, `Slot`, `DropZone`, "
    "`Svg`, `Mermaid`, `Audio`, `Video`, and `Image` are disallowed here. Fetch data with plain JSON "
    "tools first and pass it via `data`; use `SetState`/`ToggleState`/`AppendState`/`PopState` for local state.\n"
    "- Ignore `result_key` in upstream snippets: it is a silent no-op in `prefab-ui` 0.21.1.\n"
    "- `DataTable` takes keyword `columns=[...], rows=[...]` and `search=True` (not `searchable`).\n"
    "- `Select` uses `SelectOption` children (not `options=`). `Link` takes literal `https://` `href`.\n"
    "- Charts must stay outside `Tab`/`TabsTrigger`, use `#RRGGBB` or `var(--chart-1..5)` colors, and "
    "keep reactive text in `Text`/`Metric` (not `Markdown`)."
)

GENERATE_DOC = (
    "Execute Prefab Python code in a disposable Pyodide sandbox and return a validated UI.\n\n"
    "Contract:\n"
    "- Returns a completed UI tree (no streaming). Use `PrefabApp` outermost; `data` injects read-only "
    "Python globals before execution, and `PrefabApp(state=...)` initializes client state.\n"
    "- Local client-side state only (`SetState`, `ToggleState`, `AppendState`, `PopState`, `.rx`). "
    "No MCP `CallTool`, `fetch`, `Embed`, `Slot`, `DropZone`, `Svg`, `Mermaid`, or media components. "
    "Fetch data with plain JSON tools first and pass it via `data`.\n"
    "- `Markdown` is literal text with `https://` links only; put reactive expressions in `Text`/`Metric` `.rx`.\n\n"
    "Recipe 1 (data, theme, searchable table):\n"
    "```python\n"
    'with PrefabApp(state={"rows": rows}, theme=Theme(accent=220)) as app:\n'
    '    DataTable(columns=[DataTableColumn(key="domain", header="Domain")], rows=rows, search=True, paginated=True)\n'
    "```\n\n"
    "Recipe 2 (slider, .rx, reset):\n"
    "```python\n"
    'with PrefabApp(state={"threshold": 50}) as app:\n'
    '    s = Slider(name="threshold", value=50, min=0, max=100)\n'
    '    Text(f"{s.rx}%")\n'
    '    Button("Reset", on_click=SetState("threshold", 50))\n'
    "```\n\n"
    "Layout rules:\n"
    "- Use `Grid(columns=2, gap=4)` for equal cards; keep `Card` either `Card(css_class='p-6')` OR "
    "`CardHeader`/`CardContent`/`CardFooter` (never mix).\n"
    "- Use `Select(name=...)` with `SelectOption` children; pass `DataTable(columns=..., rows=...)` by keyword "
    "with `search=True`.\n"
    "- `ExpandableRow(row_dict, detail=Component(...))` adds a drill-in detail pane to `DataTable` rows; "
    "`AppendState`/`PopState` grow and shrink state lists for log-style views.\n"
    f"- Place charts ({_CHART_NAMES}) outside `Tab`/`TabsTrigger` with `ChartSeries(data_key=..., label=...)` "
    "and `#RRGGBB` hex colors only.\n"
    "- `PieChart`/`RadialChart` require literal `data` lists: every slice label must be delimiter-free "
    "(no `{{ }}`, `;`, `:`, backslashes, or quotes); use `DataTable` for reactive row sets.\n"
)

CANONICAL_RECIPES: tuple[tuple[str, str, dict[str, Any]], ...] = (
    (
        "kpi_area_datatable",
        (
            'with PrefabApp(state={"rows": rows, "total": total}, theme=Theme(accent=220)) as app:\n'
            "    with Column(gap=4):\n"
            "        with Grid(columns=2, gap=4):\n"
            '            with Card(css_class="p-6"):\n'
            '                Metric(label="Total Queries", value=str(total))\n'
            '            with Card(css_class="p-6"):\n'
            '                Metric(label="Unique Domains", value=str(len(rows)))\n'
            "        AreaChart(\n"
            "            data=series,\n"
            '            series=[ChartSeries(data_key="queries", label="Queries", color="#3b82f6")],\n'
            '            x_axis="time",\n'
            "        )\n"
            "        DataTable(\n"
            "            columns=[\n"
            '                DataTableColumn(key="domain", header="Domain", sortable=True),\n'
            '                DataTableColumn(key="count", header="Count", sortable=True),\n'
            "            ],\n"
            "            rows=rows,\n"
            "            search=True,\n"
            "            paginated=True,\n"
            "        )\n"
        ),
        {
            "rows": [{"domain": "example.com", "count": 42}, {"domain": "nextdns.io", "count": 17}],
            "total": 59,
            "series": [{"time": "10:00", "queries": 30}, {"time": "11:00", "queries": 29}],
        },
    ),
    (
        "slider_rx_reset",
        (
            'with PrefabApp(state={"threshold": 50}) as app:\n'
            "    with Column(gap=4):\n"
            '        slider = Slider(name="threshold", value=50, min=0, max=100)\n'
            '        Text(f"Threshold: {slider.rx}%")\n'
            '        Button(label="Reset", on_click=SetState("threshold", 50))\n'
        ),
        {},
    ),
    (
        "select_condition_switcher",
        (
            'with PrefabApp(state={"viewMode": "table"}) as app:\n'
            "    with Column(gap=4):\n"
            '        with Select(name="viewMode", placeholder="View"):\n'
            '            SelectOption("Table", value="table")\n'
            '            SelectOption("Bar", value="bar")\n'
            '        with If(Rx("viewMode") == "table"):\n'
            '            DataTable(columns=[DataTableColumn(key="domain", header="Domain")], rows=rows, search=True)\n'
            "        with Else():\n"
            "            BarChart(\n"
            "                data=rows,\n"
            '                series=[ChartSeries(data_key="count", label="Count", color="#10b981")],\n'
            '                x_axis="domain",\n'
            "            )\n"
        ),
        {"rows": [{"domain": "example.com", "count": 12}]},
    ),
    (
        "toggle_state_badge",
        (
            'with PrefabApp(state={"enabled": True}) as app:\n'
            '    with Row(gap=4, align="center"):\n'
            '        Button(label="Toggle", on_click=ToggleState("enabled"))\n'
            '        with If(Rx("enabled") == True):\n'
            '            Badge(label="Enabled", variant="default")\n'
            "        with Else():\n"
            '            Badge(label="Paused", variant="secondary")\n'
        ),
        {},
    ),
    (
        "dns_txt_origin_table",
        (
            "with PrefabApp() as app:\n"
            "    DataTable(\n"
            "        columns=[\n"
            '            DataTableColumn(key="type", header="Type"),\n'
            '            DataTableColumn(key="name", header="Name"),\n'
            '            DataTableColumn(key="value", header="Value"),\n'
            "        ],\n"
            "        rows=records,\n"
            "        search=True,\n"
            "    )\n"
        ),
        {
            "records": [
                {"type": "TXT", "name": "$ORIGIN", "value": "v=spf1 -all"},
                {"type": "MX", "name": "@", "value": "mail.example.com"},
            ]
        },
    ),
    (
        "datatable_component_cells_expandable",
        (
            "with PrefabApp() as app:\n"
            "    DataTable(\n"
            "        columns=[\n"
            '            DataTableColumn(key="domain", header="Domain"),\n'
            '            DataTableColumn(key="status", header="Status"),\n'
            "        ],\n"
            "        rows=[\n"
            "            ExpandableRow(\n"
            '                {"domain": "ads.example.com", "status": Badge(label="Blocked", variant="destructive")},\n'
            '                detail=Card(children=[Text("Blocked by NextDNS Privacy filter")]),\n'
            "            ),\n"
            "        ],\n"
            "    )\n"
        ),
        {},
    ),
    (
        "tabs_with_charts_outside",
        (
            "with PrefabApp() as app:\n"
            "    with Column(gap=4):\n"
            "        with Tabs():\n"
            '            with Tab("Summary"):\n'
            '                Text("Overview panel")\n'
            '            with Tab("Notes"):\n'
            '                Markdown("See [NextDNS](https://nextdns.io) documentation.")\n'
            "        BarChart(\n"
            "            data=points,\n"
            '            series=[ChartSeries(data_key="hits", label="Hits", color="#f59e0b")],\n'
            '            x_axis="bucket",\n'
            "        )\n"
        ),
        {"points": [{"bucket": "00h", "hits": 5}, {"bucket": "01h", "hits": 9}]},
    ),
    (
        "pie_chart_hex_labels",
        (
            "with PrefabApp() as app:\n"
            "    PieChart(\n"
            "        data=slices,\n"
            '        data_key="value",\n'
            '        name_key="label",\n'
            "        show_legend=True,\n"
            "    )\n"
        ),
        {
            # prefab-ui 0.21.1 PieChart ignores row "color" keys; hex colors belong on
            # ChartSeries for non-slice charts only.
            "slices": [
                {"label": "Allowed", "value": 80},
                {"label": "Blocked", "value": 20},
            ]
        },
    ),
    (
        "foreach_expandable_list",
        (
            'with PrefabApp(state={"items": items}) as app:\n'
            "    with Column(gap=2):\n"
            '        with ForEach("items"):\n'
            '            with Card(css_class="p-4"):\n'
            '                Text("Item")\n'
        ),
        {"items": [{"name": "alpha"}, {"name": "beta"}]},
    ),
    (
        "open_link_show_toast",
        (
            "with PrefabApp() as app:\n"
            "    with Row(gap=2):\n"
            '        Button(label="Open Docs", on_click=OpenLink(url="https://nextdns.io"))\n'
            '        Button(label="Notify", on_click=ShowToast(message="Saved", variant="success"))\n'
        ),
        {},
    ),
)
