"""Canonical Prefab component, action, and Theme registry for generative UI (ADR 0002).

Pure declarative tables keep imports free of ``prefab_ui``; property allowlists
and the precomputed ``Theme`` CSS frozenset load ``prefab_ui`` lazily once.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

# Pure-data declarations driving SANDBOX_PRELUDE, wire type sets, AST checks,
# and lazy model_fields allowlists from a single source of truth.
ALLOWED_COMPONENT_IMPORTS: tuple[str, ...] = (
    "Accordion",
    "AccordionItem",
    "Alert",
    "AlertDescription",
    "AlertTitle",
    "Badge",
    "BlockQuote",
    "Button",
    "ButtonGroup",
    "Calendar",
    "Card",
    "CardContent",
    "CardDescription",
    "CardFooter",
    "CardHeader",
    "CardTitle",
    "Carousel",
    "Checkbox",
    "ChoiceCard",
    "Code",
    "Column",
    "Combobox",
    "ComboboxGroup",
    "ComboboxLabel",
    "ComboboxOption",
    "ComboboxSeparator",
    "Container",
    "Dashboard",
    "DashboardItem",
    "DataTable",
    "DatePicker",
    "Dialog",
    "Div",
    "Dot",
    "DropdownMenu",
    "DropdownMenuItem",
    "Field",
    "FieldContent",
    "FieldDescription",
    "FieldError",
    "FieldTitle",
    "Form",
    "Grid",
    "GridItem",
    "H1",
    "H2",
    "H3",
    "H4",
    "Heading",
    "Histogram",
    "HoverCard",
    "Icon",
    "Input",
    "Kbd",
    "Label",
    "Large",
    "Lead",
    "Link",
    "Loader",
    "Markdown",
    "Metric",
    "Muted",
    "P",
    "Page",
    "Pages",
    "Popover",
    "Progress",
    "Radio",
    "RadioGroup",
    "Ring",
    "Row",
    "Select",
    "SelectGroup",
    "SelectLabel",
    "SelectOption",
    "SelectSeparator",
    "Separator",
    "Slider",
    "Small",
    "Span",
    "Switch",
    "Tab",
    "Table",
    "TableBody",
    "TableCaption",
    "TableCell",
    "TableFooter",
    "TableHead",
    "TableHeader",
    "TableRow",
    "Tabs",
    "Text",
    "Textarea",
    "Tooltip",
    "Tree",
)

ALLOWED_CHART_IMPORTS: tuple[str, ...] = (
    "AreaChart",
    "BarChart",
    "ChartSeries",
    "ChartValueFormat",
    "LineChart",
    "PieChart",
    "RadarChart",
    "RadialChart",
    "ScatterChart",
    "Sparkline",
    "SparklineCurve",
    "SparklineMode",
    "SparklineVariant",
    "WaterfallChart",
)

ALLOWED_CHART_COMPONENT_TYPES: frozenset[str] = frozenset(
    {
        "AreaChart",
        "BarChart",
        "LineChart",
        "PieChart",
        "RadarChart",
        "RadialChart",
        "ScatterChart",
        "Sparkline",
        "WaterfallChart",
    }
)

ALLOWED_CONTROL_FLOW_IMPORTS: tuple[str, ...] = ("Elif", "Else", "ForEach", "If")

ALLOWED_ACTION_IMPORTS: tuple[str, ...] = (
    "AppendState",
    "CloseOverlay",
    "Focus",
    "OpenLink",
    "PopState",
    "SetState",
    "ShowToast",
    "ToggleState",
)

EXTRA_COMPONENT_IMPORTS: tuple[str, ...] = (
    "ERROR",
    "EVENT",
    "INDEX",
    "ITEM",
    "RESULT",
    "STATE",
    "Component",
    "ContainerComponent",
    "DataTableColumn",
    "ExpandableRow",
    "Rx",
    "RxStr",
    "StatefulMixin",
    "TreeNode",
    "defer",
    "insert",
)

# Histogram is a Python helper that emits a standard BarChart wire node.
_NON_WIRE_COMPONENT_IMPORTS = frozenset({"Histogram"})

DISALLOWED_RENDERER_COMPONENT_TYPES: frozenset[str] = frozenset(
    {"Audio", "DropZone", "Embed", "Image", "Mermaid", "Slot", "Svg", "Video"}
)

ALLOWED_COMPONENT_TYPES: frozenset[str] = (
    frozenset(ALLOWED_COMPONENT_IMPORTS) - _NON_WIRE_COMPONENT_IMPORTS
    | ALLOWED_CHART_COMPONENT_TYPES
    | frozenset({"Condition", "ForEach"})
)

ALL_RENDERER_COMPONENT_TYPES: frozenset[str] = ALLOWED_COMPONENT_TYPES | DISALLOWED_RENDERER_COMPONENT_TYPES

ALLOWED_WIRE_ACTIONS: frozenset[str] = frozenset(
    {"appendState", "closeOverlay", "focus", "openLink", "popState", "setState", "showToast", "toggleState"}
)

LOCAL_STATE_ACTIONS: frozenset[str] = frozenset({"appendState", "popState", "setState", "toggleState"})

BANNED_WIRE_ACTIONS: frozenset[str] = frozenset(
    {
        "callHandler",
        "downloadFile",
        "fetch",
        "invokeAppTool",
        "openFilePicker",
        "readResource",
        "requestDisplayMode",
        "sendMessage",
        "setInterval",
        "toolCall",
        "updateContext",
    }
)

DISALLOWED_ACTION_IMPORTS: frozenset[str] = frozenset(
    {
        "CallHandler",
        "CallTool",
        "DownloadFile",
        "Fetch",
        "InvokeAppTool",
        "OpenFilePicker",
        "ReadResource",
        "RequestDisplayMode",
        "SendMessage",
        "SetInterval",
        "UpdateContext",
    }
)

DISALLOWED_IMPORT_NAMES: frozenset[str] = DISALLOWED_RENDERER_COMPONENT_TYPES | DISALLOWED_ACTION_IMPORTS

BANNED_WIRE_PROPS: frozenset[str] = frozenset(
    {"dangerouslySetInnerHTML", "formAction", "handleStyle", "handle_style", "is", "srcDoc", "style"}
)

CHART_COMPONENT_NAMES: tuple[str, ...] = (
    "AreaChart",
    "BarChart",
    "DonutChart",
    "LineChart",
    "PieChart",
    "RadarChart",
    "RadialChart",
    "ScatterChart",
    "WaterfallChart",
)

TAB_COMPONENT_NAMES: frozenset[str] = frozenset({"Tab", "TabsTrigger"})

STRUCTURAL_WIRE_KEYS: frozenset[str] = frozenset({"type", "children", "key", "let"})


def _build_sandbox_prelude() -> str:
    """Generate ``SANDBOX_PRELUDE`` directly from the canonical registry tuples."""
    actions = ", ".join(ALLOWED_ACTION_IMPORTS)
    components = ", ".join(sorted((*EXTRA_COMPONENT_IMPORTS, *ALLOWED_COMPONENT_IMPORTS)))
    charts = ", ".join(ALLOWED_CHART_IMPORTS)
    control_flow = ", ".join(ALLOWED_CONTROL_FLOW_IMPORTS)
    return (
        f"from prefab_ui.actions import {actions}\n"
        "from prefab_ui.app import PrefabApp\n"
        f"from prefab_ui.components import {components}\n"
        f"from prefab_ui.components.charts import {charts}\n"
        f"from prefab_ui.components.control_flow import {control_flow}\n"
        "from prefab_ui.themes import Theme\n"
        "\n"
        "def DonutChart(*args, **kwargs):\n"
        '    kwargs.setdefault("inner_radius", 50)\n'
        "    return PieChart(*args, **kwargs)\n"
    )


SANDBOX_PRELUDE = _build_sandbox_prelude()


def _model_wire_fields(cls: Any) -> frozenset[str]:
    """Return allowed wire keys (serialization alias, alias, and field name) for a Pydantic model."""
    keys: set[str] = set()
    for field_name, info in cls.model_fields.items():
        keys.add(field_name)
        if info.alias:
            keys.add(info.alias)
        if info.serialization_alias:
            keys.add(info.serialization_alias)
    return frozenset(keys - BANNED_WIRE_PROPS)


def _model_python_kwargs(cls: Any) -> frozenset[str]:
    """Return allowed Python keyword names (field name and aliases) for a Pydantic model."""
    keys: set[str] = set()
    for field_name, info in cls.model_fields.items():
        keys.add(field_name)
        if info.alias:
            keys.add(info.alias)
    return frozenset(keys - BANNED_WIRE_PROPS)


@lru_cache(maxsize=1)
def _load_component_classes() -> dict[str, Any]:
    """Import allowed Prefab component classes lazily once."""
    import prefab_ui.components as comp
    import prefab_ui.components.charts as charts
    import prefab_ui.components.control_flow as cf

    classes: dict[str, Any] = {}
    for name in ALLOWED_COMPONENT_IMPORTS:
        classes[name] = getattr(comp, name)
    for name in ALLOWED_CHART_COMPONENT_TYPES:
        classes[name] = getattr(charts, name)
    for name in ALLOWED_CONTROL_FLOW_IMPORTS:
        classes[name] = getattr(cf, name)
    return classes


@lru_cache(maxsize=1)
def allowed_wire_props() -> dict[str, frozenset[str]]:
    """Map every allowed wire component ``type`` to its closed property allowlist."""
    classes = _load_component_classes()
    mapping: dict[str, frozenset[str]] = {}
    for name, cls in classes.items():
        if name in {"If", "Elif", "Else", "Histogram"}:
            continue
        mapping[name] = _model_wire_fields(cls) | STRUCTURAL_WIRE_KEYS
    if_props = _model_wire_fields(classes["If"])
    mapping["Condition"] = (if_props - {"condition"}) | STRUCTURAL_WIRE_KEYS | frozenset({"cases", "else"})
    return mapping


@lru_cache(maxsize=1)
def allowed_action_wire_props() -> dict[str, frozenset[str]]:
    """Map every allowed wire action name to its closed property allowlist."""
    import prefab_ui.actions as acts

    mapping: dict[str, frozenset[str]] = {}
    for name in ALLOWED_ACTION_IMPORTS:
        cls = getattr(acts, name)
        wire_name = cls.model_fields["action"].default
        mapping[wire_name] = _model_wire_fields(cls)
    return mapping


@lru_cache(maxsize=1)
def datatable_column_wire_props() -> frozenset[str]:
    """Allowed wire keys on ``DataTableColumn`` dicts."""
    from prefab_ui.components import DataTableColumn

    return _model_wire_fields(DataTableColumn)


@lru_cache(maxsize=1)
def chart_series_wire_props() -> frozenset[str]:
    """Allowed wire keys on ``ChartSeries`` dicts."""
    from prefab_ui.components.charts import ChartSeries

    return _model_wire_fields(ChartSeries)


@lru_cache(maxsize=1)
def allowed_python_kwargs() -> dict[str, frozenset[str]]:
    """Map every allowed Python component, helper, and action call name to accepted kwargs."""
    import prefab_ui.actions as acts
    from prefab_ui.app import PrefabApp
    from prefab_ui.components import DataTableColumn, TreeNode
    from prefab_ui.components.charts import ChartSeries

    mapping: dict[str, frozenset[str]] = {}
    for name, cls in _load_component_classes().items():
        # Component.__init__ accepts parent= for explicit tree attachment outside model_fields.
        mapping[name] = _model_python_kwargs(cls) | frozenset({"parent"})
    mapping["DonutChart"] = mapping["PieChart"]
    for name in ALLOWED_ACTION_IMPORTS:
        mapping[name] = _model_python_kwargs(getattr(acts, name))
    mapping["DataTableColumn"] = _model_python_kwargs(DataTableColumn)
    mapping["TreeNode"] = _model_python_kwargs(TreeNode)
    mapping["ChartSeries"] = _model_python_kwargs(ChartSeries)
    mapping["ExpandableRow"] = frozenset({"detail"})
    mapping["PrefabApp"] = _model_python_kwargs(PrefabApp) - frozenset({"app_tools", "stylesheets", "key_bindings"})
    return mapping


@lru_cache(maxsize=1)
def allowed_theme_css() -> frozenset[tuple[str, ...]]:
    """Precomputed set of exact ``Theme`` CSS payloads allowed on ``wire['css']``."""
    from prefab_ui.app import PrefabApp
    from prefab_ui.themes import Theme

    from ...constants import DASHBOARD_THEME_CSS

    payloads = {tuple(PrefabApp(theme=Theme(accent=hue)).to_json()["css"]) for hue in range(361)}
    payloads.add(tuple(PrefabApp(theme=Theme(accent=220, css=DASHBOARD_THEME_CSS)).to_json()["css"]))
    return frozenset(payloads)
