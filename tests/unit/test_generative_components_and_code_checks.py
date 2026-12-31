"""Pin the component registry and AST checks as offline invariants: the
vendored renderer's registered types, the sandbox prelude's exports, and the
banned-prop usability hints must stay in sync without a running server."""

from __future__ import annotations

import pathlib
import re
from typing import Any

import prefab_ui
import pytest

from nextdns_mcp.apps.generative import (
    ALL_RENDERER_COMPONENT_TYPES,
    ALLOWED_COMPONENT_TYPES,
    ALLOWED_WIRE_ACTIONS,
    BANNED_WIRE_ACTIONS,
    BANNED_WIRE_PROPS,
    CHART_COMPONENT_NAMES,
    DISALLOWED_RENDERER_COMPONENT_TYPES,
    SANDBOX_PRELUDE,
    TAB_COMPONENT_NAMES,
)
from nextdns_mcp.apps.generative.code_checks import validate_code
from nextdns_mcp.apps.generative.components import (
    allowed_action_wire_props,
    allowed_python_kwargs,
    allowed_theme_css,
    allowed_wire_props,
    chart_series_wire_props,
    datatable_column_wire_props,
)


def _renderer_registered_types() -> set[str]:
    html_path = pathlib.Path(prefab_ui.__file__).resolve().parent / "renderer" / "app.html"
    html = html_path.read_text(encoding="utf-8")
    match = next(re.finditer(r"\{[^{}]*Accordion:[^{}]*Embed:[^{}]*\}", html))
    return set(re.findall(r"([A-Za-z0-9_]+)\s*:", match.group(0)))


def test_closed_renderer_type_parity() -> None:
    registered = _renderer_registered_types()
    assert registered == ALL_RENDERER_COMPONENT_TYPES
    assert ALLOWED_COMPONENT_TYPES.isdisjoint(DISALLOWED_RENDERER_COMPONENT_TYPES)
    assert registered == ALLOWED_COMPONENT_TYPES | DISALLOWED_RENDERER_COMPONENT_TYPES
    assert {"Embed", "Slot", "DropZone", "Svg", "Mermaid", "Audio", "Video", "Image"} == (
        DISALLOWED_RENDERER_COMPONENT_TYPES
    )


def test_sandbox_prelude_exports_registry_without_datatable_shim() -> None:
    assert "import *" not in SANDBOX_PRELUDE
    assert "class DataTable" not in SANDBOX_PRELUDE
    ns: dict[str, Any] = {}
    exec(SANDBOX_PRELUDE, ns)
    for name in ("Theme", "Rx", "RxStr", "STATE", "EVENT", "SetState", "ToggleState", "AppendState", "PopState"):
        assert name in ns
    for name in (
        "OpenLink",
        "ShowToast",
        "CloseOverlay",
        "Focus",
        "DonutChart",
        "DataTable",
        "SelectOption",
        "DropdownMenu",
        "DropdownMenuItem",
        "Tree",
        "TreeNode",
    ):
        assert name in ns
    for banned in DISALLOWED_RENDERER_COMPONENT_TYPES | {
        "CallTool",
        "DownloadFile",
        "Fetch",
        "ReadResource",
        "SendMessage",
    }:
        assert banned not in ns
    # Keyword DataTable works natively; positional arguments fail upstream without shim.
    dt = ns["DataTable"](columns=[ns["DataTableColumn"](key="a", header="A")], rows=[{"a": 1}], search=True)
    assert dt.to_json()["type"] == "DataTable"
    with pytest.raises(TypeError):
        ns["DataTable"]([ns["DataTableColumn"](key="a", header="A")], [{"a": 1}])
    donut = ns["DonutChart"](data=[{"name": "x", "value": 1}], data_key="value", name_key="name")
    assert donut.to_json()["type"] == "PieChart"
    assert donut.to_json()["innerRadius"] == 50


def test_lazy_registry_helpers_and_action_sets() -> None:
    wire_props = allowed_wire_props()
    assert set(wire_props) == ALLOWED_COMPONENT_TYPES
    assert "cases" in wire_props["Condition"]
    assert "else" in wire_props["Condition"]
    assert "style" not in wire_props["Div"]
    assert "handleStyle" not in wire_props["Slider"]
    assert BANNED_WIRE_PROPS.isdisjoint(wire_props["Card"])

    act_props = allowed_action_wire_props()
    assert set(act_props) == ALLOWED_WIRE_ACTIONS
    assert ALLOWED_WIRE_ACTIONS.isdisjoint(BANNED_WIRE_ACTIONS)
    assert "key" in act_props["setState"]
    assert "url" in act_props["openLink"]
    assert "targetId" in act_props["focus"]

    assert {"key", "header", "cellClass", "cell_class"} <= datatable_column_wire_props()
    assert {"dataKey", "data_key", "label", "color"} <= chart_series_wire_props()
    py_kwargs = allowed_python_kwargs()
    assert "search" in py_kwargs["DataTable"]
    assert "searchable" not in py_kwargs["DataTable"]
    assert py_kwargs["ExpandableRow"] == frozenset({"detail"})
    assert "parent_id" in py_kwargs["TreeNode"]
    assert "app_tools" not in py_kwargs["PrefabApp"]
    assert len(allowed_theme_css()) == 362
    assert "DonutChart" in CHART_COMPONENT_NAMES
    assert {"Tab", "TabsTrigger"} == TAB_COMPONENT_NAMES


@pytest.mark.parametrize(
    "code",
    [
        "with Tabs():\n    with Tab('A'):\n        BarChart(data=[], series=[])\n",
        "with TabsTrigger('A'):\n    DonutChart(data=[])\n",
        "Tab('A', children=[AreaChart(data=[], series=[])])\n",
        "t = Tab('A')\nwith t:\n    LineChart(data=[], series=[])\n",
        "t = Tab('A')\nBarChart(data=[], series=[], parent=t)\n",
        "with (t := Tab('A')):\n    PieChart(data=[])\n",
        "t, other = Tab('A'), Card()\nBarChart(data=[], series=[], parent=t)\n",
        "t = Tab('A')\nc = Card(parent=t)\nBarChart(data=[], series=[], parent=c)\n",
        "t = Tab('A')\nc = Card(parent=t)\nwith c:\n    RadarChart(data=[])\n",
        "t = Tab('A')\nx: object = t\nwith x:\n    BarChart(data=[])\n",
    ],
)
def test_chart_in_tab_rejected_across_all_syntactic_forms(code: str) -> None:
    with pytest.raises(ValueError, match="cannot be placed inside"):
        validate_code(code)


def test_reassigned_tab_name_and_non_tab_tuple_do_not_false_positive() -> None:
    validate_code(
        "t = Tab('A')\n"
        "t = Card()\n"
        "BarChart(data=[], series=[], parent=t)\n"
        "a, b = Card(), Column()\n"
        "a, *rest = [Card(), Column()]\n"
        "with Tabs():\n"
        "    with Tab('A') as panel:\n"
        "        Text('ok')\n"
        "with Card():\n"
        "    BarChart(data=[], series=[], x_axis='d')\n"
        "async def f():\n"
        "    async with Card():\n"
        "        Text('ok')\n"
        "x = (n := Card())\n"
        "y: object = Card()\n"
        "z: object\n"
        "from prefab_ui.components import Card\n"
        "from other import CallTool\n"
        "Button(label='go', **{'variant': 'default'})\n"
        "unknown_helper(foo=123)\n"
        "obj.method(x=1)\n"
        "with (c := Card()):\n"
        "    pass\n"
        "def g():\n"
        "    return Card()\n"
        "if False:\n"
        "    t = Tab('A')\n"
        "BarChart(data=[], series=[], parent=None)\n"
        "BarChart(data=[], series=[], parent=Card())\n"
        "Card(parent=123)\n"
        "a, b = Card(), Column()\n"
        "a, b, c = [Card(), Column(), Card()]\n"
        "with Card() as w:\n"
        "    Text('ok')\n"
    )
    with pytest.raises(ValueError, match="cannot be placed inside"):
        validate_code("with Tab('A') as p:\n    BarChart(data=[], series=[])\n")
    with pytest.raises(ValueError, match="cannot be placed inside"):
        validate_code("a, (b, c) = (Card(), (Tab('A'), Card()))\nBarChart(data=[], series=[], parent=b)\n")
    with pytest.raises(ValueError, match="cannot be placed inside"):
        validate_code("a, *rest = [Tab('A')]\nBarChart(data=[], series=[], parent=a)\n")
    with pytest.raises(ValueError, match="cannot be placed inside"):
        validate_code("x = Tab('A')\ny: object = x\nBarChart(data=[], series=[], parent=y)\n")
    with pytest.raises(ValueError, match="cannot be placed inside"):
        validate_code("a, *rest = Tab('A')\nBarChart(data=[], series=[], parent=a)\n")
    validate_code("obj.attr = Tab('A')\n")


def test_unknown_kwarg_and_snake_case_checks() -> None:
    with pytest.raises(ValueError, match=r"did you mean 'search'"):
        validate_code("DataTable(columns=[], rows=[], searchable=True)\n")

    validate_code("BarChart(data=[], series=[ChartSeries(data_key='q', label='Q')], x_axis='day')\n")
    with pytest.raises(ValueError, match=r"BarChart got unknown keyword 'unknown_prop'"):
        validate_code("BarChart(data=[], series=[], unknown_prop=1)\n")

    with pytest.raises(ValueError, match="not allowed in generated UIs"):
        validate_code("Card(dangerouslySetInnerHTML={'__html': 'x'})\n")
    with pytest.raises(ValueError, match="not allowed in generated UIs"):
        validate_code("Div(style={'color': 'red'})\n")

    with pytest.raises(ValueError, match="silent no-op"):
        validate_code("Button(label='x', result_key='r')\n")
    with pytest.raises(ValueError, match="silent no-op"):
        validate_code("CallTool('listProfiles', result_key='r')\n")


@pytest.mark.parametrize(
    "code",
    [
        "from prefab_ui.actions import CallTool\n",
        "from prefab_ui.actions import DownloadFile\n",
        "from prefab_ui.actions import Fetch\n",
        "from prefab_ui.actions import ReadResource\n",
        "from prefab_ui.components import Embed\n",
        "from prefab_ui.components import Svg\n",
        "from prefab_ui.components import Mermaid\n",
        "from prefab_ui.components import Audio\n",
        "from prefab_ui.components import Video\n",
        "from prefab_ui.components import Image\n",
        "import prefab_ui.actions.CallTool\n",
        "CallTool('listProfiles')\n",
        "DownloadFile(filename='out.txt', data='YQ==')\n",
        "ReadResource('ui://x')\n",
        "Embed(html='<script>alert(1)</script>')\n",
    ],
)
def test_disallowed_imports_and_calls_rejected(code: str) -> None:
    with pytest.raises(ValueError, match="not allowed in generated UIs"):
        validate_code(code)


def test_unrelated_imports_and_syntax_errors_pass_precheck() -> None:
    validate_code("import math\nfrom collections import Counter\nimport prefab_ui.components.Card\n")
    validate_code("def broken(:\n")


def test_syntax_nesting_overflow_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    import ast

    def boom(_code: str) -> ast.AST:
        raise RecursionError("too deep")

    monkeypatch.setattr(ast, "parse", boom)
    with pytest.raises(ValueError, match="nesting depth"):
        validate_code("x = 1")

    def oom(_code: str) -> ast.AST:
        raise MemoryError("out of memory")

    monkeypatch.setattr(ast, "parse", oom)
    with pytest.raises(MemoryError):
        validate_code("x = 1")

    def parser_stack(_code: str) -> ast.AST:
        raise MemoryError("Parser stack overflowed")

    monkeypatch.setattr(ast, "parse", parser_stack)
    with pytest.raises(ValueError, match="nesting depth"):
        validate_code("x = 1")
