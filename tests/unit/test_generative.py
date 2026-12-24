"""Tests for PrefabGenerativeUI provider, chart placement, and sizing rules.

Covers UI-data parsing, chart placement validation, the sandbox prelude,
renderer resources, the provider's published tools and lifespan, and the
generate_ui size limits and typed errors. The FastMCP-free guards, prelude, and
documentation constants these assertions reach live in
``nextdns_mcp.generative_validation``; generated-tree validation lives in
``test_generative_tree_validation.py`` and the owned Deno sandbox in
``test_generative_sandbox.py``.
"""

import ast
import asyncio
import inspect
import json
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client, FastMCP
from prefab_ui.app import PrefabApp

from nextdns_mcp import chart_placement as chart_placement_module
from nextdns_mcp import generative as generative_module
from nextdns_mcp import generative_sandbox as sandbox_module
from nextdns_mcp import generative_validation as validation_module
from nextdns_mcp import resources as lifespan_module
from nextdns_mcp.apps.renderer import (
    build_renderer_resource,
    bundled_renderer_csp,
    bundled_renderer_html,
    canonical_renderer_uri,
)
from nextdns_mcp.catalog import generative_ui_content_tool_names, generative_ui_data_tool_names
from nextdns_mcp.chart_placement import validate_chart_placement
from nextdns_mcp.constants import MAX_RESULT_BYTES
from nextdns_mcp.generative import WORKER_POOL_SIZE, PrefabGenerativeUI
from nextdns_mcp.generative_sandbox import DenoPyodideSandbox
from nextdns_mcp.generative_validation import (
    MAX_CODE_BYTES,
    MAX_DATA_BYTES,
    MAX_JSON_DEPTH,
    SANDBOX_PRELUDE,
    _parse_ui_data,
)
from tests.unit._generative_support import (
    passive_app as _passive_app,
)
from tests.unit._generative_support import (
    stub_worker as _stub_worker,
)
from tests.unit._generative_support import (
    tool_map as _tool_map,
)


def test_pure_validation_module_loads_no_provider_stack():
    """The split is a real dependency boundary, not just a file move (WORK-485).

    The guards, constants, prelude and tool documentation used to sit in the provider
    module, so testing one rule pulled in FastMCP and a provider instance. Probed in a
    fresh interpreter because this test module has already imported the provider, and
    probed at import time rather than over the import statements, because what a test
    pays is the transitive graph: an eager import of the sandbox used to bring the
    Prefab runtime in behind the guards.
    """
    code = (
        "import sys\n"
        "import nextdns_mcp.generative_validation as validation\n"
        "assert validation.validate_generated_tree and validation.MAX_DATA_BYTES\n"
        "loaded = {name.split('.')[0] for name in sys.modules}\n"
        "assert not loaded & {'fastmcp', 'prefab_ui'}, sorted(loaded & {'fastmcp', 'prefab_ui'})\n"
        "print('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_parse_ui_data():
    assert _parse_ui_data(None) is None
    assert _parse_ui_data("") is None
    assert _parse_ui_data("   ") is None
    assert _parse_ui_data('{"key": "value"}') == {"key": "value"}
    assert _parse_ui_data({"key": "value"}) == {"key": "value"}


def test_parse_ui_data_rejects_malformed_and_non_dict():
    with pytest.raises(ValueError, match="Invalid JSON in data parameter"):
        _parse_ui_data('{"a": ')
    for payload in ("[1,2]", "42", "true", '"hi"', "null"):
        if payload == "null":
            assert _parse_ui_data(payload) is None
            continue
        with pytest.raises(ValueError, match="must be a JSON object"):
            _parse_ui_data(payload)
    for bad in (123, ["a"], True):
        with pytest.raises(ValueError):
            _parse_ui_data(bad)


def _nested_containers(levels: int) -> dict[str, Any]:
    """A document with exactly ``levels`` container levels: the root dict plus nested lists."""
    value: Any = 1
    for _ in range(levels - 1):
        value = [value]
    return {"a": value}


def test_parse_ui_data_rejects_non_finite_numbers_in_json_text():
    """NaN and Infinity decode in Python but fail JSON.parse in the worker (issue #764)."""
    for payload in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'):
        with pytest.raises(ValueError, match="not a valid JSON number"):
            _parse_ui_data(payload)


def test_parse_ui_data_rejects_non_finite_numbers_in_a_dict():
    """A dict the host passed never went through a parser, so its floats are walked too."""
    for payload in (
        {"a": float("nan")},
        {"a": float("inf")},
        {"a": float("-inf")},
        {"a": [{"b": [float("nan")]}]},
    ):
        with pytest.raises(ValueError, match="NaN or Infinity"):
            _parse_ui_data(payload)


def test_parse_ui_data_accepts_finite_numbers():
    assert _parse_ui_data('{"a": -1.5e308, "b": 0}') == {"a": -1.5e308, "b": 0}
    assert _parse_ui_data({"a": 1.5e-308}) == {"a": 1.5e-308}


def test_parse_ui_data_rejects_nesting_past_the_cap():
    with pytest.raises(ValueError, match="maximum nesting depth"):
        _parse_ui_data(_nested_containers(MAX_JSON_DEPTH))
    with pytest.raises(ValueError, match="maximum nesting depth"):
        _parse_ui_data('{"a": ' + "[" * (MAX_JSON_DEPTH + 5) + "]" * (MAX_JSON_DEPTH + 5) + "}")


def test_parse_ui_data_accepts_nesting_at_the_cap():
    assert _parse_ui_data(_nested_containers(MAX_JSON_DEPTH - 1)) == _nested_containers(MAX_JSON_DEPTH - 1)


def test_parse_ui_data_rejects_cycles_in_a_dict():
    """A branching cycle is refused on the first descent, not queued generation by generation."""
    root: dict[str, Any] = {}
    for key in "abcdefghij":
        branch: dict[str, Any] = {}
        for sub in "abcdefghij":
            branch[sub] = root
        root[key] = branch

    start = time.perf_counter()
    with pytest.raises(ValueError, match="circular reference"):
        _parse_ui_data(root)
    assert time.perf_counter() - start < 1

    self_cycle: dict[str, Any] = {}
    self_cycle["self"] = self_cycle
    with pytest.raises(ValueError, match="circular reference"):
        _parse_ui_data(self_cycle)

    holder: list[Any] = []
    holder.append((holder,))
    with pytest.raises(ValueError, match="circular reference"):
        _parse_ui_data({"a": holder})


def test_parse_ui_data_accepts_shared_subobjects():
    """An object reachable through two sibling branches is not a cycle."""
    shared = {"x": [1, 2]}
    assert _parse_ui_data({"a": shared, "b": [shared]}) == {"a": {"x": [1, 2]}, "b": [{"x": [1, 2]}]}


def test_parse_ui_data_handles_tuples():
    """json.dumps encodes a tuple as an array, so tuple chains get the same depth bound."""
    assert _parse_ui_data({"a": (1, "two")}) == {"a": (1, "two")}
    value: Any = 1
    for _ in range(MAX_JSON_DEPTH + 1):
        value = (value,)
    with pytest.raises(ValueError, match="maximum nesting depth"):
        _parse_ui_data({"a": value})


def test_decode_ui_json_reports_a_decoder_stack_blowout_as_a_validation_error():
    """A decoder stack blowout is reported as a validation error, not leaked as RecursionError.

    The exact depth at which a C scanner runs out of stack depends on the
    interpreter's stack size, so force the exception rather than tying the test
    to a document length that only fails on some runners.
    """
    with (
        patch("nextdns_mcp.generative_validation.json.loads", side_effect=RecursionError("maximum recursion depth")),
        pytest.raises(ValueError, match="maximum nesting depth") as raised,
    ):
        validation_module._decode_ui_json('{"a": 1}')
    assert isinstance(raised.value.__cause__, RecursionError)


def test_validate_chart_placement_rejects_charts_in_tabs():
    bad_codes = [
        "with Tabs():\n    with Tab('Charts'):\n        AreaChart(data=[], series=[])",
        "with Tab('Charts'):\n    LineChart(data=[], series=[])",
        "with Tab('Charts'):\n    BarChart(data=[], series=[])",
        "with Tab('Charts'):\n    PieChart(data=[], dataKey='q')",
        "with Tab('Charts'):\n    DonutChart(data=[])",
    ]
    for code in bad_codes:
        with pytest.raises(ValueError, match="Recharts chart components"):
            validate_chart_placement(code)


def test_validate_chart_placement_accepts_valid_code():
    good_codes = [
        "AreaChart(data=[], series=[])\nwith Tabs():\n    with Tab('Data'):\n        DataTable()",
        "with Column():\n    PieChart(data=[])",
    ]
    for code in good_codes:
        validate_chart_placement(code)


def test_chart_after_tab_block_is_accepted():
    """A dedented chart after a Tab block is not nested (false-rejection regression)."""
    code = "with Tab('Data'):\n    DataTable(columns=[], rows=[])\nAreaChart(data=[], series=[])\n"
    validate_chart_placement(code)


def test_chart_in_card_after_tab_block_is_accepted():
    """A chart in a Card following a Tab block is not nested (false-rejection regression)."""
    code = "with Tab('Data'):\n    DataTable(columns=[], rows=[])\nwith Card():\n    AreaChart(data=[], series=[])\n"
    validate_chart_placement(code)


def test_chart_before_tab_block_is_accepted():
    """A chart placed before any Tab block is not nested."""
    code = "AreaChart(data=[], series=[])\nwith Tab('Data'):\n    DataTable(columns=[], rows=[])\n"
    validate_chart_placement(code)


def test_multiple_tab_blocks_without_charts_are_accepted():
    """Several chart-free Tab blocks must not trip the validator."""
    code = "".join(f"with Tab('T{i}'):\n    DataTable(columns=[], rows=[])\n" for i in range(5))
    validate_chart_placement(code)


def test_with_tabstrigger_chart_is_rejected():
    """A hallucinated TabsTrigger keeps its charts nested even though the prelude no longer aliases it."""
    code = "with TabsTrigger('Charts'):\n    AreaChart(data=[], series=[])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_placement_error_names_every_rejected_tab_form():
    """The diagnostic names the tab form it rejected, not only ``Tab`` (WORK-386)."""
    code = "with TabsTrigger('Charts'):\n    DonutChart(data=[])\n"
    with pytest.raises(ValueError) as excinfo:
        validate_chart_placement(code)
    message = str(excinfo.value)
    assert "DonutChart" in message
    assert "TabsTrigger" in message
    assert all(name in message for name in chart_placement_module.CHART_COMPONENT_NAMES)


def test_tab_functional_children_chart_is_rejected():
    """Functional Tab(children=[...]) nesting bypasses `with` matching."""
    code = "Tab(children=[AreaChart(data=[], series=[])])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_tabstrigger_functional_children_chart_is_rejected():
    """Functional TabsTrigger(children=[...]) nesting is nested too."""
    code = "TabsTrigger(value='a', children=[LineChart(data=[], series=[])])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_repeated_tab_blocks_scale_subquadratically(monkeypatch):
    """Many chart-free Tab blocks must validate in linear time (DoS regression).

    Wall-clock ratios move with machine load, so the walk's node examinations
    are counted instead and the scaling claim becomes an exact integer check.
    """

    def count_examinations(blocks: int) -> int:
        examinations = {"n": 0}
        original = chart_placement_module._node_visits

        def counting(node, in_tab, ctx):
            examinations["n"] += 1
            return original(node, in_tab, ctx)

        monkeypatch.setattr(chart_placement_module, "_node_visits", counting)
        code = "".join(f"with Tab('T{i}'):\n    pass\n" for i in range(blocks))
        validate_chart_placement(code)
        return examinations["n"]

    # The walk visits the Module root plus six nodes per Tab block (the
    # `with`, its Tab call, the call's func and its context, the tab
    # argument, and the `pass` body). A
    # re-scanning walk would visit far more; the exact values below pin
    # that linearity.
    assert count_examinations(400) == 1 + 6 * 400
    assert count_examinations(1600) == 1 + 6 * 1600


def test_with_alias_context_is_not_a_tab():
    """`with foo:` has a Name (not Call) context expr — charts inside are accepted."""
    code = "with foo:\n    AreaChart(data=[], series=[])\n"
    validate_chart_placement(code)


def test_attribute_tab_call_is_not_a_tab():
    """`mod.Tab(...)` is an attribute call, not the bare Tab alias — accepted."""
    code = "with mod.Tab('Charts'):\n    AreaChart(data=[], series=[])\n"
    validate_chart_placement(code)


def test_tab_positional_chart_arg_is_rejected():
    """A chart passed positionally to Tab(...) is still nested."""
    code = "Tab(AreaChart(data=[], series=[]))\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_bare_tab_call_without_chart_is_accepted():
    """A chart-free Tab(...) call leaves a later top-level chart alone."""
    code = "Tab('Data')\nAreaChart(data=[], series=[])\n"
    validate_chart_placement(code)


def test_all_chart_types_in_tab_are_rejected():
    """Every Recharts chart type exported by prefab_ui is rejected inside a Tab."""
    for chart in (
        "AreaChart",
        "LineChart",
        "BarChart",
        "PieChart",
        "DonutChart",
        "RadarChart",
        "RadialChart",
        "ScatterChart",
        "WaterfallChart",
    ):
        code = f"with Tab('Charts'):\n    {chart}(data=[], series=[])\n"
        with pytest.raises(ValueError, match="Recharts chart components"):
            validate_chart_placement(code)


def test_chart_parent_tab_call_is_rejected():
    """A chart attaching to a Tab via parent= is nested even outside a with block."""
    code = "AreaChart(data=[], series=[], parent=Tab('Charts'))\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_in_func_of_tab_attached_call_is_rejected():
    """A chart in the callee of a parent=<tab> call is still visited and rejected."""
    code = "factory(AreaChart(data=[], parent=Tab('Charts')))(parent=Tab('Other'))\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_parent_tab_binding_is_rejected():
    """parent= referencing a name bound to a Tab call earlier is nested."""
    code = "t = Tab('Charts')\nAreaChart(data=[], series=[], parent=t)\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_walrus_tab_with_scope_is_rejected():
    """`with (t := Tab(...)):` still opens tab scope for its body."""
    code = "with (t := Tab('Charts')):\n    AreaChart(data=[], series=[])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_walrus_tab_binding_parent_is_rejected():
    """A walrus-bound Tab referenced by a later parent= is nested."""
    code = "with (t := Tab('Charts')):\n    DataTable(columns=[], rows=[])\nAreaChart(data=[], series=[], parent=t)\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_with_as_tab_binding_parent_is_rejected():
    """`with Tab(...) as t` binds t, so a later parent=t is nested."""
    code = "with Tab('Charts') as t:\n    DataTable(columns=[], rows=[])\nAreaChart(data=[], series=[], parent=t)\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_annotated_tab_binding_parent_is_rejected():
    """An annotated assignment to a Tab call binds the name for parent=."""
    code = "t: Component = Tab('Charts')\nAreaChart(data=[], series=[], parent=t)\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_walrus_chart_call_without_tab_is_accepted():
    """A walrus-bound chart outside any tab stays accepted."""
    code = "(c := AreaChart(data=[], series=[]))\n"
    validate_chart_placement(code)


def test_chart_parent_non_tab_binding_is_accepted():
    """parent= referencing a non-Tab container stays accepted."""
    code = "c = Card()\nAreaChart(data=[], series=[], parent=c)\n"
    validate_chart_placement(code)


def test_chart_parent_before_tab_binding_is_accepted():
    """parent= naming a Tab bound only later stays accepted (source-order binding)."""
    code = "AreaChart(data=[], series=[], parent=t)\nt = Tab('Charts')\n"
    validate_chart_placement(code)


def test_chart_in_card_attached_to_tab_is_rejected():
    """A container with parent=tab carries its children into the 0px tab panel."""
    code = "t = Tab('Charts')\nCard(parent=t, children=[LineChart(data=[], series=[])])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_in_with_card_attached_to_tab_is_rejected():
    """A `with Card(parent=tab)` body is inside the tab panel."""
    code = "t = Tab('Charts')\nwith Card(parent=t):\n    LineChart(data=[], series=[])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_in_card_attached_to_inline_tab_is_rejected():
    """A container's parent= need not go through a name."""
    code = "Card(parent=Tab('Charts'), children=[AreaChart(data=[], series=[])])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_in_tab_attached_container_after_children_keyword_is_rejected():
    """parent= is inspected regardless of its position among the keywords."""
    code = "t = Tab('Charts')\nCard(children=[AreaChart(data=[], series=[])], parent=t)\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_parent_rebound_to_container_is_accepted():
    """An earlier Tab binding does not survive a rebinding to a non-Tab."""
    code = "t = Tab('Charts')\nt = Column()\nAreaChart(data=[], series=[], parent=t)\n"
    validate_chart_placement(code)


def test_chart_parent_parameter_shadows_tab_binding_is_accepted():
    """A same-named parameter in another function is not the earlier Tab binding."""
    code = (
        "def build():\n"
        "    t = Tab('Charts')\n"
        "    return t\n"
        "def panel(t):\n"
        "    return AreaChart(data=[], series=[], parent=t)\n"
    )
    validate_chart_placement(code)


def test_chart_parent_outer_tab_binding_in_function_is_rejected():
    """A function body that closes over a Tab name still nests the chart."""
    code = "t = Tab('Charts')\ndef panel():\n    return AreaChart(data=[], series=[], parent=t)\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_parent_never_bound_name_is_accepted():
    """A parent= name with no binding anywhere resolves to no Tab."""
    code = "AreaChart(data=[], series=[], parent=unknown)\n"
    validate_chart_placement(code)


def test_method_parent_skips_class_scope_and_sees_enclosing_tab():
    """Methods do not close over class-body names; the enclosing module Tab applies."""
    code = (
        "t = Tab('Charts')\n"
        "class Panel:\n"
        "    t = Column()\n"
        "    def build(self):\n"
        "        return AreaChart(data=[], series=[], parent=t)\n"
    )
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_parent_attribute_is_accepted():
    """Only bare names get binding lookups; an attribute is not a known Tab binding."""
    code = "AreaChart(data=[], series=[], parent=container.tab)\n"
    validate_chart_placement(code)


def test_chart_parent_loop_target_is_accepted():
    """A loop target rebinds the name to an unknown value, not the earlier Tab."""
    code = "t = Tab('Charts')\nfor t in rows:\n    AreaChart(data=[], series=[], parent=t)\n"
    validate_chart_placement(code)


def test_module_chart_parent_is_not_overridden_by_local_in_uncalled_function():
    """A local Tab in an uncalled function does not change a module-level Column."""
    code = "t = Column()\ndef unused():\n    t = Tab('Charts')\n    return t\nAreaChart(data=[], series=[], parent=t)\n"
    validate_chart_placement(code)


def test_module_tab_parent_is_not_shadowed_by_parameter_in_uncalled_function():
    """A parameter in an uncalled function does not hide a module-level Tab."""
    code = "t = Tab('Charts')\ndef unused(t):\n    return t\nAreaChart(data=[], series=[], parent=t)\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_nested_function_closes_over_tab_binding():
    """A real closure still resolves the enclosing scope's Tab binding."""
    code = (
        "def outer():\n"
        "    t = Tab('Charts')\n"
        "    def inner():\n"
        "        return AreaChart(data=[], series=[], parent=t)\n"
        "    return inner\n"
    )
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_chart_parent_comprehension_target_is_accepted():
    """A comprehension target rebinds the name to an unknown value."""
    code = "t = Tab('Charts')\n[(AreaChart(data=[], series=[], parent=t)) for t in rows]\n"
    validate_chart_placement(code)


def test_nested_tabs_with_chart_is_rejected():
    """A chart in a Tab inside a Tab is still nested."""
    code = "with Tab('a'):\n    with Tab('b'):\n        AreaChart(data=[], series=[])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_syntax_error_is_ignored():
    """Unparseable input cannot nest anything, so it is accepted."""
    validate_chart_placement("with Tab('x':\n")


@pytest.mark.parametrize(
    "code",
    [
        "not " * 5969 + "1",
        "lambda: " * 2985 + "1",
        "~" * 5969 + "1",
        "2**" * 3001 + "2",
    ],
)
def test_validate_chart_placement_rejects_parser_stack_overflow(code: str):
    """Deeply nested code under MAX_CODE_BYTES raises ValueError instead of MemoryError."""
    with pytest.raises(ValueError, match="code exceeds maximum syntax nesting depth") as raised:
        validate_chart_placement(code)
    assert isinstance(raised.value.__cause__, MemoryError)


def test_validate_chart_placement_rejects_ast_recursion_error():
    """RecursionError from ast.parse is converted to ValueError."""
    with (
        patch("nextdns_mcp.chart_placement.ast.parse", side_effect=RecursionError("maximum recursion depth")),
        pytest.raises(ValueError, match="code exceeds maximum syntax nesting depth") as raised,
    ):
        validate_chart_placement("print(1)")
    assert isinstance(raised.value.__cause__, RecursionError)


def test_validate_chart_placement_reraises_unrelated_memory_error():
    """Non-parser MemoryError values must not be misreported as nesting depth."""
    with (
        patch("nextdns_mcp.chart_placement.ast.parse", side_effect=MemoryError("out of memory")),
        pytest.raises(MemoryError, match="out of memory"),
    ):
        validate_chart_placement("print(1)")


def test_star_kwargs_are_walked_without_a_chart():
    """`Tab(**config)` is a keyword with arg=None — the **-unpacked Name must be visited."""
    validate_chart_placement("Tab(**config)\n")
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement("Tab(children=[AreaChart(data=[], series=[])], **config)\n")


def test_with_context_expr_chart_is_rejected():
    """`with Tab(children=[...])` nests the chart in the context expression, which was never walked."""
    code = "with Tab(children=[AreaChart(data=[], series=[])]):\n    pass\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_nested_with_context_expr_chart_is_rejected():
    """A Card(...) context expression inside a Tab block carries the chart through."""
    code = "with Tab('Charts'):\n    with Card(children=[AreaChart(data=[], series=[])]):\n        pass\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_async_with_context_expr_chart_is_rejected():
    """`async with` shares the same traversal as `with`."""
    code = "async def render():\n    async with Tab(children=[LineChart(data=[], series=[])]):\n        pass\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_multi_item_with_body_opens_tab_scope():
    """Tab need not be the first item of a multi-item `with` for the body to be in scope."""
    code = "with Card(), Tab('Charts'):\n    AreaChart(data=[], series=[])\n"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(code)


def test_multi_item_with_scales_linearly_in_items():
    """One `with` with many items visits its body once, not once per item (quadratic regression)."""

    def with_code(items: int) -> str:
        head = ", ".join(f"Tab('T{i}')" for i in range(items))
        body = "".join(f"    v{i} = " + " + ".join(str(j) for j in range(60)) + "\n" for i in range(120))
        return f"with {head}:\n{body}"

    start = time.perf_counter()
    validate_chart_placement(with_code(50))
    small_elapsed = time.perf_counter() - start
    start = time.perf_counter()
    validate_chart_placement(with_code(800))
    large_elapsed = time.perf_counter() - start
    assert large_elapsed < 10
    assert large_elapsed / max(small_elapsed, 1e-6) < 10


def test_deeply_nested_expression_does_not_recurse():
    """500 chained '+' ops nest hundreds of nodes deep — the walker must not use Python recursion."""
    expr = " + ".join(str(i) for i in range(500))
    validate_chart_placement(f"with Tab('Charts'):\n    value = {expr}\n")


def test_deeply_nested_chart_under_tab_is_still_rejected():
    """Depth must not hide a chart: list literals nested 150 deep keep tripping the rule."""
    deep = "[AreaChart(data=[], series=[])]"
    for _ in range(150):
        deep = f"[{deep}]"
    with pytest.raises(ValueError, match="Recharts chart components"):
        validate_chart_placement(f"Tab(children={deep})\n")


def _prelude_namespace() -> dict[str, Any]:
    """A namespace holding exactly what the sandbox prelude defines."""
    namespace: dict[str, Any] = {}
    exec(SANDBOX_PRELUDE, namespace)
    return namespace


def test_prelude_defines_no_shadcn_tab_aliases():
    """The TabsList/TabsTrigger/TabsContent shims built empty Tabs and rendered every panel at once."""
    namespace = _prelude_namespace()
    for alias in ("TabsList", "TabsTrigger", "TabsContent"):
        assert alias not in namespace
    assert namespace["Tabs"].__name__ == "Tabs"
    assert namespace["Tab"].__name__ == "Tab"


def test_prelude_native_tabs_nest_one_panel_per_tab():
    """The documented Tabs/Tab form keeps each panel inside its own Tab node."""
    namespace = _prelude_namespace()
    exec(
        "with PrefabApp() as app:\n"
        "    with Tabs():\n"
        "        with Tab('General', value='general'):\n"
        "            Text('general panel')\n"
        "        with Tab('Advanced', value='advanced'):\n"
        "            Text('advanced panel')\n",
        namespace,
    )
    tabs = namespace["app"].view.children[0]
    assert tabs.type == "Tabs"
    assert [panel.type for panel in tabs.children] == ["Tab", "Tab"]
    assert [[child.content for child in panel.children] for panel in tabs.children] == [
        ["general panel"],
        ["advanced panel"],
    ]


def test_prelude_data_table_keeps_rows_through_an_explicit_import():
    """An explicit DataTable import replaces the positional shim, so the docs name keyword arguments."""
    namespace = _prelude_namespace()
    exec(
        "from prefab_ui.components import DataTable\n"
        "table = DataTable(columns=[{'key': 'zone', 'header': 'Zone'}], rows=[{'zone': 'a'}])\n",
        namespace,
    )
    assert namespace["table"].rows == [{"zone": "a"}]


def test_generate_doc_names_the_native_tab_and_data_table_forms():
    """The tool instructions carry the tab form and the keyword DataTable call the sandbox accepts."""
    doc = generative_module.GENERATE_DOC
    assert "CRITICAL CHART SIZING RULE" in doc
    assert "`Tabs` container" in doc
    assert all(alias in doc for alias in ("TabsList", "TabsTrigger", "TabsContent"))
    assert "DataTable(columns=[...], rows=[...])" in doc
    assert "from prefab_ui.components import DataTable" in doc
    assert "does not accept positional arguments" in doc
    assert "positional arguments are not supported" not in doc


def test_prelude_data_table_accepts_positional_arguments():
    """The sandbox compatibility alias accepts positional (columns, rows) without an import."""
    namespace = _prelude_namespace()
    exec(
        "table = DataTable([{'key': 'zone', 'header': 'Zone'}], [{'zone': 'a'}])\n",
        namespace,
    )
    assert namespace["table"].rows == [{"zone": "a"}]
    assert [c.key for c in namespace["table"].columns] == ["zone"]


def test_chart_names_come_from_one_shared_constant():
    """Validation and model guidance read one ``CHART_COMPONENT_NAMES`` (issue #803 / DRY-4).

    The chart names were re-typed in the validator, in ``GENERATE_DOC``, and in the
    component-search note, so a chart type added to one list could be missing from
    the instructions a model writes its code from.
    """
    names = chart_placement_module.CHART_COMPONENT_NAMES
    joined = ", ".join(names)

    assert frozenset(names) == chart_placement_module._CHART_NAMES

    with pytest.raises(ValueError, match=joined):
        validate_chart_placement("with Tab('Charts'):\n    PieChart(data=[])")

    assert f"charts ({joined})" in generative_module.GENERATE_DOC
    assert f"charts ({joined})" in generative_module.CHART_PLACEMENT_NOTE


def test_build_renderer_resource():
    resource = build_renderer_resource()
    assert resource.meta is not None
    assert resource.meta["ui"]["csp"] == {
        "resourceDomains": [],
        "connectDomains": [],
        "frameDomains": [],
        "baseUriDomains": [],
    }
    assert resource.name == "NextDNS Prefab Renderer"
    assert resource.mime_type == "text/html;profile=mcp-app"
    assert resource.meta is not None
    assert resource.meta["ui"]["csp"]["resourceDomains"] == []


def test_bundled_renderer_matches_upstream_generative_renderer():
    """One shared cache serves both surfaces only while upstream's two getters agree (ADR 0008).

    The only sanctioned delta is the defense-in-depth CSP meta this server
    injects into ``<head>`` (issue #1258): hosts that ignore ResourceCSP
    metadata still enforce the empty-CSP policy from the document itself.
    """
    from prefab_ui.renderer import get_generative_renderer_html

    bundled_renderer_html.cache_clear()
    upstream_html = get_generative_renderer_html(mode="bundled")
    served_html = bundled_renderer_html()
    meta = '<meta http-equiv="Content-Security-Policy"'
    assert meta in served_html
    # Removing the injected tag (and its leading whitespace) restores upstream bytes.
    tag = served_html[served_html.index(meta) : served_html.index(">", served_html.index(meta)) + 1]
    assert served_html.replace(f"\n    {tag}", "", 1) == upstream_html


def test_renderer_csp_admits_no_external_origins():
    """The bundled renderer needs no CDN: generated Python runs in the server sandbox."""
    csp = bundled_renderer_csp()
    assert csp.resource_domains == []
    assert csp.connect_domains == []
    assert csp.frame_domains == []
    assert csp.base_uri_domains == []


def _touched_names(module: Any) -> set[str]:
    """Names a module's code (not prose) references: imports, aliases, attribute accesses."""
    tree = ast.parse(inspect.getsource(module))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
            for alias in node.names:
                names.add(alias.asname or alias.name)
    return names


def _class_bases(module: Any) -> dict[str, list[str]]:
    """Every class a module defines, mapped to the names of its base classes."""
    tree = ast.parse(inspect.getsource(module))
    return {
        node.name: [ast.unparse(base) for base in node.bases]
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }


def test_generative_code_touches_no_upstream_private():
    """WORK-283: composition, not inheritance — the reported coupling is gone.

    No module may subclass or reach into FastMCP's ``GenerativeUI`` or
    prefab-ui's ``PyodideSandbox``: their process, teardown, setup,
    registration and sandbox state are upstream privates whose rename would
    drop a guard at request time. Traced over the syntax tree of BOTH modules
    (the maintainer's rebase condition, widened to the split's validation module) so
    docstrings and comments describing
    what used to happen cannot satisfy the assertion.
    """
    reached = _touched_names(generative_module) | _touched_names(sandbox_module) | _touched_names(validation_module)
    forbidden = {
        "PyodideSandbox",
        "Sandbox",
        "GenerativeUI",
        "_build_csp",
        "_gen",
        "_ensure_setup",
        "_setup_done",
        "_get_sandbox",
        "_sandbox",
        "_local",
        "_add_component",
        "_stop",
        "_stop_process",
        "close_all_generative_ui",
    }
    assert not (reached & forbidden), f"upstream private surface still touched: {sorted(reached & forbidden)}"
    classes = _class_bases(generative_module) | _class_bases(sandbox_module)
    assert classes["PrefabGenerativeUI"] == ["Provider"]
    assert classes["DenoPyodideSandbox"] == []


def test_new_worker_is_fresh_per_render_and_registered_for_teardown():
    """Each render gets its own worker, and the provider keeps it until that render ends.

    The shared lazily-created worker was the bug (#746): two renders held the
    same object, so the first render's cleanup stopped the second one's worker.
    """
    gen_ui = PrefabGenerativeUI()
    first = gen_ui._new_worker()
    second = gen_ui._new_worker()

    assert isinstance(first, sandbox_module.DenoPyodideSandbox)
    assert first is not second
    assert gen_ui._active_workers == {first, second}


@pytest.mark.asyncio
async def test_prefab_generative_ui_publishes_its_tools():
    gen_ui = PrefabGenerativeUI()

    tools = await _tool_map(gen_ui)
    assert "generate_prefab_ui" in tools
    assert "search_prefab_components" in tools

    gen_tool = tools["generate_prefab_ui"]
    assert gen_tool.annotations.read_only_hint is False
    assert gen_tool.annotations.destructive_hint is False

    comp_tool = tools["search_prefab_components"]
    assert comp_tool.annotations.read_only_hint is True
    assert comp_tool.annotations.destructive_hint is False

    worker = _stub_worker()
    fake_app = _passive_app()
    with (
        patch("prefab_ui.generative.execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=worker),
    ):
        mock_exec.return_value = fake_app
        res = await gen_tool.fn(code="print('hi')", data='{"a": 1}')
        assert res.to_json() == fake_app.to_json()
        assert mock_exec.call_count == 1
        call_code = mock_exec.call_args[0][0]
        assert SANDBOX_PRELUDE in call_code
        assert "print('hi')" in call_code
        assert mock_exec.call_args[1]["data"] == {"a": 1}
        worker.start.assert_awaited_once()
        worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_default_tool_names_derive_from_the_catalog():
    gen_ui = PrefabGenerativeUI()

    tools = await _tool_map(gen_ui)
    assert set(tools) == set(generative_ui_content_tool_names()) | set(generative_ui_data_tool_names())


@pytest.mark.asyncio
async def test_a_catalog_rename_reaches_the_default_registered_names(monkeypatch):
    """The defaults are read from the catalog, not copied from it."""
    monkeypatch.setattr(generative_module, "generative_ui_content_tool_names", lambda: ("renamed_view",), raising=False)
    monkeypatch.setattr(generative_module, "generative_ui_data_tool_names", lambda: ("renamed_search",), raising=False)

    tools = await _tool_map(PrefabGenerativeUI())
    assert set(tools) == {"renamed_view", "renamed_search"}


@pytest.mark.asyncio
async def test_explicit_tool_names_override_the_catalog_defaults():
    gen_ui = PrefabGenerativeUI(tool_name="custom_generate", components_tool_name="custom_search")

    tools = await _tool_map(gen_ui)
    assert "custom_generate" in tools
    assert "custom_search" in tools


@pytest.mark.asyncio
async def test_the_components_tool_schema_exposes_only_the_callers_parameters():
    """Upstream's ``components`` argument is test DI and never reaches the schema (issue #787)."""
    gen_ui = PrefabGenerativeUI()

    tools = await _tool_map(gen_ui)
    properties = tools["search_prefab_components"].parameters["properties"]
    assert set(properties) == {"query", "detail", "limit"}


@pytest.mark.parametrize("bad_limit", [-1, 0, 51, 1000])
def test_the_components_tool_rejects_out_of_range_limit(bad_limit):
    """Negative/huge limits must not reach upstream's unchecked ``matches[:limit]`` slice (#1258)."""
    from nextdns_mcp.generative import _build_components_tool

    tool = _build_components_tool("search_prefab_components")
    with patch.object(generative_module.prefab_generative, "search_components") as upstream:
        result = tool.fn("chart", limit=bad_limit)
    upstream.assert_not_called()
    assert result.is_error is True
    assert result.structured_content["code"] == "invalid_argument"
    assert "limit" in result.structured_content["error"]


@pytest.mark.asyncio
async def test_the_components_tool_forwards_to_upstream():
    gen_ui = PrefabGenerativeUI()

    tools = await _tool_map(gen_ui)
    with patch.object(generative_module.prefab_generative, "search_components") as upstream:
        upstream.return_value = "found"
        result = tools["search_prefab_components"].fn("chart", detail=True, limit=3)
    assert result == "found"
    upstream.assert_called_once_with("chart", detail=True, limit=3)


@pytest.mark.asyncio
async def test_the_generate_tool_doc_describes_this_servers_parameters():
    """The published description is server-owned: it names the real lookup tool and
    documents only the parameters this tool takes (issue #787)."""
    gen_ui = PrefabGenerativeUI()

    tools = await _tool_map(gen_ui)
    description = tools["generate_prefab_ui"].description or ""
    assert "search_prefab_components" in description
    # Upstream's execute() doc documents a caller-supplied sandbox and a tool
    # called ``components``; neither exists on this server's surface.
    assert "sandbox:" not in description
    assert "`components` tool" not in description
    properties = tools["generate_prefab_ui"].parameters["properties"]
    assert set(properties) == {"code", "data"}


@pytest.mark.asyncio
async def test_the_generate_doc_matches_what_the_server_actually_does():
    """Two claims the description has to keep honest (maintainer review, WORK-353).

    The renderer CSP disables browser-side execution and the tool awaits and
    validates the completed tree, so nothing streams; and the pinned Prefab
    runner uses ``data`` for Python globals while ``PrefabApp(state=...)`` is
    what sets client-side state an ``.rx`` binding reads.
    """
    gen_ui = PrefabGenerativeUI()

    description = (await _tool_map(gen_ui))["generate_prefab_ui"].description or ""
    assert "does not stream partial output" in description
    assert "streams as the code builds" not in description
    assert "completed result" in description
    assert "PrefabApp(state=" in description
    assert "pass initial state in `data`" not in description


@pytest.mark.asyncio
async def test_prefab_generative_ui_tool_lookup():
    """Compatibility: registered tools are retrievable via the provider lookup."""
    gen_ui = PrefabGenerativeUI()

    gen_tool = await gen_ui.get_tool("generate_prefab_ui")
    assert gen_tool is not None
    assert gen_tool.name == "generate_prefab_ui"
    assert gen_tool.annotations.read_only_hint is False
    assert gen_tool.annotations.destructive_hint is False

    comp_tool = await gen_ui.get_tool("search_prefab_components")
    assert comp_tool is not None
    assert comp_tool.name == "search_prefab_components"

    assert await gen_ui.get_tool("does-not-exist") is None


@pytest.mark.asyncio
async def test_prefab_generative_ui_registers_renderer_resource():
    """Compatibility: the renderer resource is listed on the provider."""
    gen_ui = PrefabGenerativeUI()

    resources = await gen_ui.list_resources()
    uris = [str(r.uri) for r in resources]
    # Not upstream's ``ui://prefab/generative.html``: that second URI over the
    # same bundled document is the transfer this card removes.
    assert uris == [canonical_renderer_uri()]


@pytest.mark.asyncio
async def test_lifespan_teardown_stops_only_the_provider_it_was_entered_on():
    """One server's shutdown stops only its own workers (issue #542).

    The process-global registry this replaces emptied `_ACTIVE_GENERATIVE_UI`,
    so server B starting and finishing while server A was live killed A's
    worker mid-read.
    """
    host_a = PrefabGenerativeUI()
    host_b = PrefabGenerativeUI()
    worker_a = _stub_worker("worker-a")
    worker_b = _stub_worker("worker-b")
    warm_a = [_stub_worker("warm-a-1"), _stub_worker("warm-a-2")]
    warm_b = [_stub_worker("warm-b-1"), _stub_worker("warm-b-2")]
    host_a._active_workers = {worker_a}
    host_b._active_workers = {worker_b}

    def take_warm(host: PrefabGenerativeUI, workers: Any) -> MagicMock:
        worker = next(workers)
        host._active_workers.add(worker)
        return worker

    warm_a_iter, warm_b_iter = iter(warm_a), iter(warm_b)
    with (
        patch.object(host_a, "_new_worker", side_effect=lambda: take_warm(host_a, warm_a_iter)),
        patch.object(host_b, "_new_worker", side_effect=lambda: take_warm(host_b, warm_b_iter)),
    ):
        async with host_a.lifespan():
            async with host_b.lifespan():
                pass
            worker_b.stop.assert_called_once()
            worker_a.stop.assert_not_called()
            assert host_b._active_workers == set()
            assert host_a._active_workers == {worker_a, *warm_a}

    worker_a.stop.assert_called_once()
    for worker in warm_a:
        worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_prefab_generative_ui_without_components_tool():
    gen_ui = PrefabGenerativeUI(include_components_tool=False)
    tools = await _tool_map(gen_ui)
    assert "generate_prefab_ui" in tools
    assert "search_prefab_components" not in tools


@pytest.mark.asyncio
async def test_lifespan_publishes_tools_while_it_runs():
    gen_ui = PrefabGenerativeUI()

    async with gen_ui.lifespan():
        tools = {tool.name for tool in await gen_ui.list_tools()}

    assert "generate_prefab_ui" in tools


@pytest.mark.asyncio
async def test_lifespan_stops_its_own_worker_on_exit():
    gen_ui = PrefabGenerativeUI()
    worker = _stub_worker()
    gen_ui._active_workers = {worker}

    async with gen_ui.lifespan():
        pass

    worker.stop.assert_called_once()
    assert gen_ui._active_workers == set()


@pytest.mark.asyncio
async def test_lifespan_stops_every_worker_in_flight():
    """Shutdown reaps all of this provider's renders, not only the last one (#746).

    With one shared worker, teardown could only reap that one; per-render
    workers are only reclaimed if the provider tracks the whole set.
    """
    gen_ui = PrefabGenerativeUI()
    workers = [_stub_worker(f"worker-{index}") for index in range(3)]
    gen_ui._active_workers = set(workers)

    async with gen_ui.lifespan():
        pass

    for worker in workers:
        worker.stop.assert_called_once()
    assert gen_ui._active_workers == set()


@pytest.mark.asyncio
async def test_lifespan_is_a_noop_when_no_worker_was_started():
    gen_ui = PrefabGenerativeUI()

    async with gen_ui.lifespan():
        pass

    assert gen_ui._active_workers == set()


@pytest.mark.asyncio
async def test_lifespan_stops_the_worker_off_the_event_loop():
    """`worker.stop()` waits up to 5s on the subprocess, so it is not run on the loop."""
    stopped_on: list[threading.Thread] = []

    def blocking_stop() -> None:
        stopped_on.append(threading.current_thread())

    gen_ui = PrefabGenerativeUI()
    worker = _stub_worker()
    worker.stop.side_effect = blocking_stop
    gen_ui._active_workers = {worker}

    async with gen_ui.lifespan():
        pass

    assert len(stopped_on) == 1
    assert stopped_on[0] is not threading.current_thread()


@pytest.mark.asyncio
async def test_lifespan_teardown_survives_a_failing_stop(caplog):
    """An unreapable subprocess is logged, and never aborts the rest of shutdown."""

    def exploding_stop() -> None:
        raise RuntimeError("terminate failed")

    gen_ui = PrefabGenerativeUI()
    worker = _stub_worker()
    worker.stop.side_effect = exploding_stop
    gen_ui._active_workers = {worker}

    async with gen_ui.lifespan():
        pass

    assert gen_ui._active_workers == set()
    assert "Failed to stop the Generative UI sandbox" in caplog.text


async def _wait_for_pool(gen_ui: PrefabGenerativeUI, size: int) -> None:
    """Yield until the idle pool holds ``size`` pre-started workers."""
    for _ in range(100):
        if len(gen_ui._ready_workers) >= size:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"Pool did not reach {size} ready workers")


@pytest.mark.asyncio
async def test_pooled_prestarted_worker_is_used_once_without_request_cold_start():
    """A pre-started pooled worker serves a render with no request-path cold start, then is discarded."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    created: list[MagicMock] = []

    def make_worker() -> MagicMock:
        worker = _stub_worker(f"worker-{len(created)}")
        gen_ui._active_workers.add(worker)
        created.append(worker)
        return worker

    with (
        patch.object(gen_ui, "_new_worker", side_effect=make_worker),
        patch("prefab_ui.generative.execute", new_callable=AsyncMock) as mock_exec,
        patch.object(
            generative_module, "_start_within_budget", wraps=generative_module._start_within_budget
        ) as start_spy,
    ):
        mock_exec.return_value = _passive_app()
        async with gen_ui.lifespan():
            await _wait_for_pool(gen_ui, WORKER_POOL_SIZE)
            first_pooled, second_pooled = list(gen_ui._ready_workers)
            assert len(created) == WORKER_POOL_SIZE
            assert start_spy.await_count == WORKER_POOL_SIZE

            start_spy.reset_mock()
            rendered = await gen_tool.fn(code="print('hi')")
            assert isinstance(rendered, PrefabApp)
            assert rendered.to_json() == mock_exec.return_value.to_json()
            # The render routes through _start_within_budget, which is idempotent
            # for a live pooled worker (no Deno spawn) — proven at the sandbox
            # layer by test_start_on_a_live_worker_spawns_nothing. The render is
            # served by the pooled worker, not a freshly cold-started one.
            assert mock_exec.call_args.kwargs["sandbox"] is first_pooled
            first_pooled.start.assert_awaited()
            first_pooled.stop.assert_called_once()
            second_pooled.stop.assert_not_called()
            assert first_pooled not in gen_ui._ready_workers
            assert first_pooled not in gen_ui._active_workers

            # The checkout schedules a background replacement, bounded by the pool size.
            await _wait_for_pool(gen_ui, WORKER_POOL_SIZE)
            assert second_pooled in gen_ui._ready_workers
            assert len(gen_ui._ready_workers) == WORKER_POOL_SIZE
            assert len(gen_ui._active_workers) == WORKER_POOL_SIZE

    for worker in created:
        worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_empty_pool_falls_back_to_request_cold_start():
    """While background warm-up is still booting, a render cold-starts its own worker on the request path."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    created: list[MagicMock] = []
    boot_gate = asyncio.Event()
    boot_started = 0

    def make_worker() -> MagicMock:
        worker = _stub_worker(f"worker-{len(created)}")
        gen_ui._active_workers.add(worker)
        created.append(worker)
        return worker

    async def gated_start(worker: Any) -> None:
        nonlocal boot_started
        boot_started += 1
        await boot_gate.wait()
        await worker.start()

    with (
        patch.object(gen_ui, "_new_worker", side_effect=make_worker),
        patch.object(generative_module, "_start_within_budget", side_effect=gated_start),
        patch("prefab_ui.generative.execute", new_callable=AsyncMock) as mock_exec,
    ):
        mock_exec.return_value = _passive_app()
        async with gen_ui.lifespan():
            await asyncio.sleep(0)
            assert boot_started == WORKER_POOL_SIZE
            assert len(gen_ui._ready_workers) == 0

            render = asyncio.create_task(gen_tool.fn(code="print('hi')"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert boot_started == WORKER_POOL_SIZE + 1
            assert mock_exec.await_count == 0

            boot_gate.set()
            rendered = await render
            assert isinstance(rendered, PrefabApp)
            assert rendered.to_json() == mock_exec.return_value.to_json()
            fallback_worker = created[WORKER_POOL_SIZE]
            assert mock_exec.call_args.kwargs["sandbox"] is fallback_worker
            fallback_worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_pool_never_exceeds_its_bound():
    """Repeated checkouts while warm-up is blocked never queue more than WORKER_POOL_SIZE warm-ups."""
    gen_ui = PrefabGenerativeUI()
    boot_gate = asyncio.Event()
    created: list[MagicMock] = []

    def make_worker() -> MagicMock:
        worker = _stub_worker(f"worker-{len(created)}")
        gen_ui._active_workers.add(worker)
        created.append(worker)
        return worker

    async def gated_start(worker: Any) -> None:
        await boot_gate.wait()
        await worker.start()

    with (
        patch.object(gen_ui, "_new_worker", side_effect=make_worker),
        patch.object(generative_module, "_start_within_budget", side_effect=gated_start),
    ):
        async with gen_ui.lifespan():
            await asyncio.sleep(0)
            assert len(created) == WORKER_POOL_SIZE
            for _ in range(WORKER_POOL_SIZE + 3):
                _, prestarted = gen_ui._checkout_worker()
                assert not prestarted
                assert len(gen_ui._ready_workers) + len(gen_ui._warm_tasks) <= WORKER_POOL_SIZE
            assert len(gen_ui._warm_tasks) == WORKER_POOL_SIZE

    for worker in created:
        worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_lifespan_exit_cancels_inflight_warmup_and_reaps_idle_workers_off_loop():
    """Shutdown cancels a pending warm-up, reaps its partial worker, and stops idle pooled workers off-loop."""
    gen_ui = PrefabGenerativeUI()
    stopped_on: list[threading.Thread] = []
    boot_gate = asyncio.Event()
    warm_started = asyncio.Event()
    warm_calls = 0
    created: list[MagicMock] = []

    def make_worker() -> MagicMock:
        worker = _stub_worker(f"worker-{len(created)}")
        worker.stop.side_effect = lambda: stopped_on.append(threading.current_thread())
        gen_ui._active_workers.add(worker)
        created.append(worker)
        return worker

    async def gated_start(worker: Any) -> None:
        nonlocal warm_calls
        warm_calls += 1
        if warm_calls <= WORKER_POOL_SIZE:
            await worker.start()
            return
        warm_started.set()
        await boot_gate.wait()

    with (
        patch.object(gen_ui, "_new_worker", side_effect=make_worker),
        patch.object(generative_module, "_start_within_budget", side_effect=gated_start),
    ):
        async with gen_ui.lifespan():
            await _wait_for_pool(gen_ui, WORKER_POOL_SIZE)
            gen_ui._checkout_worker()
            await asyncio.wait_for(warm_started.wait(), timeout=5)
            inflight_task = next(iter(gen_ui._warm_tasks))
            assert not inflight_task.done()

    assert inflight_task.cancelled()
    assert len(gen_ui._ready_workers) == 0
    assert gen_ui._warm_tasks == set()
    assert gen_ui._active_workers == set()
    for worker in created:
        worker.stop.assert_called_once()
    assert len(stopped_on) == len(created)
    assert all(thread is not threading.current_thread() for thread in stopped_on)


@pytest.fixture(autouse=True)
def _isolated_sandbox_cache_dir(monkeypatch, tmp_path):
    """Pin the sandbox cache to ``tmp_path`` so a stubbed start never seals the real one."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(sandbox_module, "_sandbox_deno_dir_path", None)
    yield tmp_path
    sandbox_module._drop_sandbox_deno_dir()


@pytest.mark.asyncio
async def test_discard_worker_owns_the_worker_until_a_cancelled_reap_finishes():
    """A cancel landing mid-reap waits for the reap instead of orphaning it (issue #996).

    The worker used to be dropped from ``_active_workers`` before the reap's
    await, so a cancellation there left the subprocess outside the teardown
    sweep that would have waited for it.
    """
    gen_ui = PrefabGenerativeUI()
    worker = _stub_worker("mid-reap")
    gen_ui._active_workers.add(worker)
    reap_entered = threading.Event()
    release_reap = threading.Event()

    def blocking_stop() -> None:
        reap_entered.set()
        assert release_reap.wait(5)

    worker.stop.side_effect = blocking_stop
    discard = asyncio.create_task(gen_ui._discard_worker(worker))
    while not await asyncio.to_thread(reap_entered.wait, 0.05):
        pass
    assert worker in gen_ui._active_workers

    discard.cancel()
    await asyncio.sleep(0.05)
    assert not discard.done(), "the cancelled discard abandoned a reap still running"
    release_reap.set()
    with pytest.raises(asyncio.CancelledError):
        await discard
    assert worker not in gen_ui._active_workers


@pytest.mark.asyncio
async def test_discard_worker_logs_a_stop_failure_reached_through_a_cancellation(caplog):
    """A reap that fails during a cancelled discard is logged, not surfaced (issue #996)."""
    import logging

    gen_ui = PrefabGenerativeUI()
    worker = _stub_worker("mid-reap-fail")
    gen_ui._active_workers.add(worker)
    reap_entered = threading.Event()
    release_reap = threading.Event()

    def failing_stop() -> None:
        reap_entered.set()
        assert release_reap.wait(5)
        raise RuntimeError("stop blew up")

    worker.stop.side_effect = failing_stop
    with caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"):
        discard = asyncio.create_task(gen_ui._discard_worker(worker))
        while not await asyncio.to_thread(reap_entered.wait, 0.05):
            pass
        discard.cancel()
        await asyncio.sleep(0.05)
        assert not discard.done()
        release_reap.set()
        with pytest.raises(asyncio.CancelledError):
            await discard
    assert "Failed to stop the Generative UI sandbox subprocess" in caplog.text
    assert "stop blew up" in caplog.text
    assert worker not in gen_ui._active_workers


@pytest.mark.asyncio
async def test_stop_workers_propagates_a_cancellation():
    """Teardown finishes its sweep, then re-raises the cancellation that reached it (#996).

    A cancellation delivered while a reap is running cannot end the teardown
    over a subprocess still being stopped: the sweep runs to completion and the
    cancellation is raised afterwards.
    """
    gen_ui = PrefabGenerativeUI()
    created: list[MagicMock] = []

    def new_worker() -> MagicMock:
        worker = _stub_worker(f"slow-stop-{len(created)}")
        worker.stop.side_effect = lambda: time.sleep(0.2)
        created.append(worker)
        gen_ui._active_workers.add(worker)
        return worker

    with patch.object(gen_ui, "_new_worker", side_effect=new_worker):
        lifespan = gen_ui.lifespan()
        await lifespan.__aenter__()
        exit_task = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.sleep(0.05)
        assert exit_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(exit_task, timeout=5)

    assert len(created) == WORKER_POOL_SIZE
    for worker in created:
        worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_teardown_sweep_waits_for_a_render_reap_already_in_flight(monkeypatch):
    """Teardown cannot return over a render's in-flight reap on the same worker (#996).

    A render's finally-block is inside ``_discard_worker`` reaping the
    worker when lifespan exit runs ``_stop_workers``. The sweep's second
    ``stop()`` call finds the process slot already taken by the first; it
    must wait for that reap rather than return over a still-live Deno
    subprocess (and its pending scratch removal) — the own-the-reap
    guarantee holds across the overlap, not only within one caller.
    """
    gen_ui = PrefabGenerativeUI()
    worker = DenoPyodideSandbox()
    worker._worker = MagicMock(name="in-flight-slot")
    gen_ui._active_workers.add(worker)

    reap_entered = threading.Event()
    release_reap = threading.Event()

    def gated_reap(process: Any) -> None:
        reap_entered.set()
        assert release_reap.wait(5)

    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    discard = asyncio.create_task(gen_ui._discard_worker(worker))
    assert await asyncio.to_thread(reap_entered.wait, 5)

    exit_task = asyncio.create_task(gen_ui._stop_workers())
    await asyncio.sleep(0.05)
    assert not exit_task.done(), "teardown returned over a subprocess still being reaped"

    release_reap.set()
    await asyncio.wait_for(exit_task, timeout=5)
    await asyncio.wait_for(discard, timeout=5)
    assert worker._worker is None


@pytest.mark.asyncio
async def test_stop_workers_logs_a_warmup_cleanup_failure_at_teardown(caplog):
    """A warm-up whose reap fails leaves a trace at teardown (issue #996).

    The teardown join gathers cancelled warm-ups and swallows their
    cancellations, but a reap failure surfacing from one of them must not be
    lost with them: the pooled path would otherwise be the only teardown reap
    with no trace.
    """
    import logging

    gen_ui = PrefabGenerativeUI()
    worker = _stub_worker("unclean-warm")
    worker.start.side_effect = RuntimeError("boot failed")
    worker.stop.side_effect = OSError("reap failed")

    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(gen_ui, "_new_worker", return_value=worker),
    ):
        async with gen_ui.lifespan():
            await asyncio.gather(*gen_ui._warm_tasks, return_exceptions=True)

    assert "Failed to stop a Generative UI sandbox warm-up worker" in caplog.text
    assert "reap failed" in caplog.text


@pytest.mark.asyncio
async def test_lifespan_exit_waits_for_a_gated_warmup_spawn_and_its_reap(monkeypatch):
    """Teardown cannot return while a warm-up's Deno spawn, and that spawn's reap, are in flight.

    Cancelling a warm-up surfaced immediately while ``Popen`` still ran on an
    executor thread and its reclaim was left to a detached done-callback, so the
    lifespan finished over a child that was still starting (issue #996). The
    spawn below is gated: shutdown must stay inside the warm-up task until the
    gate releases and the process it produced is reaped.
    """
    gen_ui = PrefabGenerativeUI()
    spawns: list[asyncio.Future[MagicMock]] = []
    reaped: list[object] = []

    def gated_spawn(_cache: Any, _scratch: Any, *, cache_writable: bool = False) -> asyncio.Future[MagicMock]:
        pending: asyncio.Future[MagicMock] = asyncio.get_running_loop().create_future()
        spawns.append(pending)
        return pending

    monkeypatch.setattr(sandbox_module, "_spawn_deno", gated_spawn)
    monkeypatch.setattr(sandbox_module, "_reap_process", lambda process: reaped.append(process))
    cache = sandbox_module._sandbox_deno_dir()
    (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).touch()

    lifespan = gen_ui.lifespan()
    await lifespan.__aenter__()
    for _ in range(50):
        if spawns:
            break
        await asyncio.sleep(0.01)
    assert spawns, "the warm-up never reached the gated spawn"

    exit_task = asyncio.create_task(lifespan.__aexit__(None, None, None))
    await asyncio.sleep(0.05)
    assert not exit_task.done(), "lifespan returned while the gated spawn was still starting"
    assert reaped == []

    for pending in spawns:
        pending.set_result(MagicMock(name="spawned-proc"))
    await asyncio.wait_for(exit_task, timeout=5)
    assert len(reaped) == len(spawns)
    assert gen_ui._active_workers == set()
    assert gen_ui._warm_tasks == set()


@pytest.mark.asyncio
async def test_dead_pooled_worker_boots_on_the_startup_budget_not_the_execution_budget(caplog):
    """A pooled worker that died idle is re-started before the execution clock runs.

    Queue membership alone skipped the cold-start step, so the replacement's
    boot was charged to ``EXECUTION_TIMEOUT``: a boot longer than the execution
    deadline failed a valid render even though it fits ``SANDBOX_START_TIMEOUT``
    (issue #996). The boot below is gated past a shrunken execution deadline and
    the render still succeeds.
    """
    import logging

    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    created: list[MagicMock] = []

    def make_worker() -> MagicMock:
        worker = _stub_worker(f"worker-{len(created)}")
        created.append(worker)
        return worker

    boot_gate = asyncio.Event()

    async def slow_start() -> None:
        await boot_gate.wait()

    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(gen_ui, "_new_worker", side_effect=make_worker),
        patch.object(generative_module, "EXECUTION_TIMEOUT", 0.05),
        patch("prefab_ui.generative.execute", new_callable=AsyncMock) as mock_exec,
    ):
        mock_exec.return_value = _passive_app()
        async with gen_ui.lifespan():
            await _wait_for_pool(gen_ui, WORKER_POOL_SIZE)
            dead = created[0]
            dead.has_live_worker = MagicMock(return_value=False)
            dead.start = AsyncMock(side_effect=slow_start)

            render = asyncio.create_task(gen_tool.fn(code="print('hi')"))
            await asyncio.sleep(0.2)
            assert not render.done(), "the render finished while the replacement was still booting"
            assert mock_exec.await_count == 0, "execution started on a worker whose boot had not finished"
            assert dead.start.await_count == 1

            boot_gate.set()
            rendered = await asyncio.wait_for(render, timeout=5)
            assert isinstance(rendered, PrefabApp)
            assert rendered.to_json() == mock_exec.return_value.to_json()
            assert mock_exec.call_args.kwargs["sandbox"] is dead
            assert "died while idle" in caplog.text

    dead.stop.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("no deno"), TimeoutError("boot timed out"), OSError("spawn failed")])
async def test_warmup_failure_is_discarded_and_render_cold_starts(error: Exception, caplog):
    """A failed background warm-up reaps its worker and leaves the pool empty for request-path fallback."""
    import logging

    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    bad_workers = [_stub_worker("bad-1"), _stub_worker("bad-2")]
    for bad in bad_workers:
        bad.start.side_effect = error
    good_worker = _stub_worker("good")

    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(gen_ui, "_new_worker", side_effect=[*bad_workers, good_worker]),
        patch("prefab_ui.generative.execute", new_callable=AsyncMock) as mock_exec,
    ):
        mock_exec.return_value = _passive_app()
        async with gen_ui.lifespan():
            await asyncio.gather(*gen_ui._warm_tasks)
            for bad in bad_workers:
                bad.stop.assert_called_once()
            assert len(gen_ui._ready_workers) == 0
            assert len(gen_ui._active_workers) == 0

            rendered = await gen_tool.fn(code="print('hi')")
            assert isinstance(rendered, PrefabApp)
            assert rendered.to_json() == mock_exec.return_value.to_json()
            assert mock_exec.call_args.kwargs["sandbox"] is good_worker
            good_worker.start.assert_awaited_once()
            good_worker.stop.assert_called_once()

    assert "Generative UI sandbox warm-up failed" in caplog.text


@pytest.mark.asyncio
async def test_fill_pool_logs_and_prunes_a_failed_warmup_cleanup(caplog):
    """A warm-up whose cleanup raises is logged and pruned instead of leaking 'exception never retrieved'."""
    import logging

    gen_ui = PrefabGenerativeUI()
    bad_worker = _stub_worker("bad-cleanup")
    bad_worker.start.side_effect = RuntimeError("boot failed")
    bad_worker.stop.side_effect = OSError("reap failed")
    good_workers = [_stub_worker("good-1"), _stub_worker("good-2")]

    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(gen_ui, "_new_worker", side_effect=[bad_worker, *good_workers]),
    ):
        async with gen_ui.lifespan():
            bad_task, good_task = tuple(gen_ui._warm_tasks)
            results = await asyncio.gather(bad_task, good_task, return_exceptions=True)
            assert any(isinstance(result, OSError) for result in results)
            assert gen_ui._pending_warm_tasks() == set()
            assert "Generative UI sandbox warm-up task failed" in caplog.text

            gen_ui._fill_pool()
            assert bad_task not in gen_ui._warm_tasks
            assert len(gen_ui._ready_workers) + len(gen_ui._warm_tasks) <= WORKER_POOL_SIZE


@pytest.mark.asyncio
async def test_warmup_finishing_after_pool_closes_is_discarded():
    """A warm-up that completes once the pool is closed discards its worker instead of pooling it."""
    gen_ui = PrefabGenerativeUI()
    workers = [_stub_worker("late-1"), _stub_worker("late-2")]

    async def close_pool_during_boot(started: Any) -> None:
        gen_ui._pool_open = False
        await started.start()

    with (
        patch.object(gen_ui, "_new_worker", side_effect=workers),
        patch.object(generative_module, "_start_within_budget", side_effect=close_pool_during_boot),
    ):
        async with gen_ui.lifespan():
            await asyncio.gather(*gen_ui._warm_tasks)
            assert len(gen_ui._ready_workers) == 0
            for worker in workers:
                worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_components_only_provider_does_not_prewarm_workers():
    """A provider without generate_prefab_ui (read-only mode) never spawns pool workers."""
    gen_ui = PrefabGenerativeUI(include_generate_tool=False)
    with patch.object(gen_ui, "_new_worker") as new_worker:
        async with gen_ui.lifespan():
            pass
    new_worker.assert_not_called()
    assert len(gen_ui._ready_workers) == 0


def test_lifespan_has_no_generative_dependency():
    """Core `lifespan.py` must not reach back into the optional `generative` module."""
    source = inspect.getsource(lifespan_module)
    assert "close_all_generative_ui" not in source
    assert "from .generative" not in source
    assert not hasattr(generative_module, "close_all_generative_ui")


@pytest.mark.asyncio
async def test_a_real_server_shutdown_stops_the_providers_worker():
    """FastMCP enters provider lifespans, so server teardown reaches this teardown.

    Without the override nothing in the shipped server stops the subprocess
    (the ~4 GB leak of issue #408).
    """
    server = FastMCP("NextDNS MCP Test")
    gen_ui = PrefabGenerativeUI()
    server.add_provider(gen_ui)
    worker = _stub_worker()
    gen_ui._active_workers = {worker}

    async with server._lifespan_manager():
        pass

    worker.stop.assert_called_once()
    assert gen_ui._active_workers == set()


def _assert_typed_generation_error(result: Any, code: str, message_part: str) -> None:
    """The generate_prefab_ui failure contract: a flagged result with a typed payload."""
    assert result.is_error is True
    assert result.structured_content["code"] == code
    assert message_part in result.structured_content["error"]


@pytest.mark.asyncio
async def test_generate_ui_code_size_limit():
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    oversize = "a" * (MAX_CODE_BYTES + 1)
    result = await gen_tool.fn(code=oversize)
    _assert_typed_generation_error(result, "invalid_argument", "code exceeds maximum size")


@pytest.mark.asyncio
async def test_generate_ui_oversized_code_skips_ast_parsing():
    """Oversized code is rejected by the byte guard before ast.parse runs."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    oversize = "a" * (MAX_CODE_BYTES + 1)
    # The byte limit lives in the pure guard, which returns before the placement check, so
    # the seam that proves the skip is the placement call itself, not a json module alias.
    with patch("nextdns_mcp.generative_validation.validate_chart_placement") as mock_validate:
        result = await gen_tool.fn(code=oversize)
    _assert_typed_generation_error(result, "invalid_argument", "code exceeds maximum size")
    mock_validate.assert_not_called()


@pytest.mark.asyncio
async def test_generate_ui_rejects_invalid_data_type_before_serialization():
    """Non-str/non-dict data raises ValueError from validation, not TypeError from json.dumps."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    for bad in (123, ["a"], True):
        with patch("nextdns_mcp.generative_validation.json") as mock_json:
            result = await gen_tool.fn(code="print(1)", data=bad)
        _assert_typed_generation_error(
            result, "invalid_argument", "data parameter must be a dict or JSON object string"
        )
        mock_json.dumps.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_data",
    [
        {"a": {1}},
        {"a": b"x"},
        {"a": object()},
        {(1, 2): 1},
        {object(): 1},
    ],
)
async def test_generate_ui_rejects_non_json_serializable_dict_data(bad_data: dict[Any, Any]):
    """Non-JSON-serializable dict values or keys return typed invalid_argument, not TypeError."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    result = await gen_tool.fn(code="print(1)", data=bad_data)
    _assert_typed_generation_error(result, "invalid_argument", "data parameter contains a non-JSON-serializable value")


@pytest.mark.asyncio
async def test_generate_ui_rejects_parser_stack_overflow_as_typed_error():
    """Parser stack overflow in validate_chart_placement surfaces as typed invalid_argument."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    result = await gen_tool.fn(code="~" * 5969 + "1")
    _assert_typed_generation_error(result, "invalid_argument", "code exceeds maximum syntax nesting depth")


@pytest.mark.asyncio
async def test_generate_ui_oversized_dict_data():
    """An oversized dict is rejected after type validation, with a single measurement serialization."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    oversized_dict = {"payload": "b" * (MAX_DATA_BYTES + 1)}
    with patch("nextdns_mcp.generative_validation.json") as mock_json:
        mock_json.dumps.side_effect = json.dumps
        result = await gen_tool.fn(code="print(1)", data=oversized_dict)
    _assert_typed_generation_error(result, "invalid_argument", "data exceeds maximum size")
    assert mock_json.dumps.call_count == 1


@pytest.mark.asyncio
async def test_generate_ui_serializes_valid_dict_data_once():
    """Valid dict data is measured with a single json.dumps before sandbox execution."""
    import json as real_json

    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]

    with (
        patch("prefab_ui.generative.execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
        patch("nextdns_mcp.generative_validation.json") as mock_json,
    ):
        mock_json.dumps.side_effect = real_json.dumps
        fake_app = _passive_app()
        dumps_before_execute: list[int] = []

        async def _record_dumps(*args, **kwargs):
            dumps_before_execute.append(mock_json.dumps.call_count)
            return fake_app

        mock_exec.side_effect = _record_dumps
        res = await gen_tool.fn(code="print('hi')", data={"a": 1})
        assert res.to_json() == fake_app.to_json()
        assert dumps_before_execute == [1]
        assert mock_exec.call_args[1]["data"] == {"a": 1}


@pytest.mark.asyncio
async def test_generate_ui_data_size_limit():
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    oversize_data = "b" * (MAX_DATA_BYTES + 1)
    result = await gen_tool.fn(code="print(1)", data=oversize_data)
    _assert_typed_generation_error(result, "invalid_argument", "data exceeds maximum size")


@pytest.mark.asyncio
async def test_generate_ui_data_size_limit_is_charged_on_the_wire_form():
    """JSON text is charged what the worker is handed, not what the argument cost.

    The text is parsed and re-serialized for the request frame, and that
    serialization escapes non-ASCII to ``\\uXXXX``: 60,000 accented characters arrive
    as ~120 KB of UTF-8 and leave as ~360 KB of frame. Charging the input text let
    that payload through the 128 KiB cap; the worker received a document three times
    the cap, and the same document handed over as a dict was refused.
    """
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    text = '{"k": "' + "é" * 60_000 + '"}'
    assert len(text.encode("utf-8")) < MAX_DATA_BYTES
    assert len(json.dumps(json.loads(text), allow_nan=False).encode("utf-8")) > MAX_DATA_BYTES
    result = await gen_tool.fn(code="print(1)", data=text)
    _assert_typed_generation_error(result, "invalid_argument", "data exceeds maximum size")


@pytest.mark.asyncio
async def test_generate_ui_charges_the_two_data_forms_the_same_bytes():
    """One document costs one answer, whether the host sent it as text or as a dict."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    document = {"k": "é" * 60_000}
    from_text = await gen_tool.fn(code="print(1)", data='{"k": "' + "é" * 60_000 + '"}')
    from_dict = await gen_tool.fn(code="print(1)", data=document)
    assert from_text.structured_content == from_dict.structured_content
    _assert_typed_generation_error(from_text, "invalid_argument", "data exceeds maximum size")


@pytest.mark.asyncio
async def test_generate_ui_oversized_json_text_never_reaches_the_parser():
    """The pre-check on the text as it arrived still refuses before parsing it."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    oversize_text = '{"k": "' + "y" * (MAX_DATA_BYTES + 1) + '"}'
    with patch("nextdns_mcp.generative_validation.json") as mock_json:
        mock_json.loads.side_effect = json.loads
        mock_json.dumps.side_effect = json.dumps
        result = await gen_tool.fn(code="print(1)", data=oversize_text)
    _assert_typed_generation_error(result, "invalid_argument", "data exceeds maximum size")
    mock_json.loads.assert_not_called()


@pytest.mark.asyncio
async def test_generate_ui_rejects_non_finite_data_before_the_sandbox():
    """A NaN in either data form is a typed validation error, and no worker starts (issue #764)."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    for payload, message_part in (
        ('{"v": NaN}', "not a valid JSON number"),
        ({"v": float("nan")}, "NaN or Infinity"),
    ):
        with patch.object(gen_ui, "_new_worker") as mock_worker:
            result = await gen_tool.fn(code="print('hi')", data=payload)
        _assert_typed_generation_error(result, "invalid_argument", message_part)
        mock_worker.assert_not_called()


@pytest.mark.asyncio
async def test_generate_ui_rejects_deeply_nested_data_before_the_sandbox():
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    deep = "[" * (MAX_JSON_DEPTH + 1) + "]" * (MAX_JSON_DEPTH + 1)
    with patch.object(gen_ui, "_new_worker") as mock_worker:
        result = await gen_tool.fn(code="print('hi')", data=f'{{"v": {deep}}}')
    _assert_typed_generation_error(result, "invalid_argument", "maximum nesting depth")
    mock_worker.assert_not_called()


@pytest.mark.asyncio
async def test_generate_ui_rejects_deep_tuples_in_dict_data_before_the_sandbox():
    """The tuple path QA probed is refused by the tool, not by the worker's RecursionError."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    value: Any = 1
    for _ in range(MAX_JSON_DEPTH + 1):
        value = (value,)
    with patch.object(gen_ui, "_new_worker") as mock_worker:
        result = await gen_tool.fn(code="print('hi')", data={"v": value})
    _assert_typed_generation_error(result, "invalid_argument", "maximum nesting depth")
    mock_worker.assert_not_called()


@pytest.mark.asyncio
async def test_generate_ui_result_size_limit():
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]

    class OversizedApp:
        def to_json(self):
            return {"payload": "x" * (MAX_RESULT_BYTES + 1)}

    with (
        patch("prefab_ui.generative.execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
    ):
        mock_exec.return_value = OversizedApp()
        result = await gen_tool.fn(code="print(1)")
    _assert_typed_generation_error(result, "response_too_large", "result exceeds maximum size")


@pytest.mark.asyncio
async def test_generate_ui_invalid_json_data_is_a_typed_error():
    """The typed JSON error contract (issue #778): validation failures carry error+code."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    result = await gen_tool.fn(code="print(1)", data="{")
    _assert_typed_generation_error(result, "invalid_argument", "Invalid JSON in data parameter")


@pytest.mark.asyncio
async def test_generate_ui_timeout_is_a_typed_error():
    """A sandbox timeout answers the typed contract instead of raising out of the tool."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
        patch.object(generative_module, "_start_within_budget", new=AsyncMock()),
        patch.object(
            generative_module,
            "_execute_within_budget",
            new=AsyncMock(side_effect=TimeoutError("generate_prefab_ui execution exceeded 10.0s")),
        ),
    ):
        result = await gen_tool.fn(code="print(1)")
    _assert_typed_generation_error(result, "timeout", "exceeded")


@pytest.mark.asyncio
async def test_generate_ui_mid_read_oversize_is_a_typed_error():
    """The bounded-read guard's refusal maps to response_too_large, not internal_error."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
        patch.object(generative_module, "_start_within_budget", new=AsyncMock()),
        patch.object(
            generative_module,
            "_execute_within_budget",
            new=AsyncMock(side_effect=sandbox_module.ResultTooLarge("result exceeds maximum size of 65536 bytes")),
        ),
    ):
        result = await gen_tool.fn(code="print(1)")
    _assert_typed_generation_error(result, "response_too_large", "result exceeds maximum size")


@pytest.mark.asyncio
async def test_generate_ui_runtime_failure_is_a_typed_error(caplog):
    """A dead sandbox worker answers the typed contract instead of raising out of the tool.

    The failure is also logged: returning a payload instead of raising means
    FastMCP's own error logging no longer sees it.
    """
    import logging

    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
        patch.object(generative_module, "_start_within_budget", new=AsyncMock()),
        patch.object(
            generative_module,
            "_execute_within_budget",
            new=AsyncMock(side_effect=RuntimeError("Sandbox process died unexpectedly")),
        ),
    ):
        result = await gen_tool.fn(code="print(1)")
    _assert_typed_generation_error(result, "internal_error", "Sandbox process died unexpectedly")
    assert any(r.name == "nextdns_mcp.generative" and "execution failed" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_generate_ui_spawn_oserror_is_sanitized_typed_error(caplog):
    """An OSError from the worker spawn logs full detail and returns a static internal_error."""
    import logging

    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
        patch.object(generative_module, "_start_within_budget", new=AsyncMock()),
        patch.object(
            generative_module,
            "_execute_within_budget",
            new=AsyncMock(side_effect=PermissionError(13, "Permission denied", "/usr/local/bin/deno")),
        ),
    ):
        result = await gen_tool.fn(code="print(1)")
    _assert_typed_generation_error(result, "internal_error", "Generative UI sandbox failed")
    err = result.structured_content["error"]
    assert "/usr/local/bin/deno" not in err
    assert "Permission denied" not in err
    assert any(
        r.name == "nextdns_mcp.generative" and r.exc_info is not None and "/usr/local/bin/deno" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_generate_ui_startup_failure_is_sanitized_and_logged(caplog):
    """_startup_error with Deno stderr and host paths is logged server-side, not returned to clients."""
    import logging

    from nextdns_mcp.generative_sandbox import _startup_error

    stderr_line = "error: Permission denied reading /srv/venv/prefab_ui and /tmp/nextdns-mcp-sandbox-abc123"
    startup_exc = _startup_error([stderr_line])
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
        patch.object(generative_module, "_start_within_budget", new=AsyncMock(side_effect=startup_exc)),
    ):
        result = await gen_tool.fn(code="print(1)")
    _assert_typed_generation_error(result, "internal_error", "Generative UI sandbox failed")
    err = result.structured_content["error"]
    assert "/srv/venv/prefab_ui" not in err
    assert "/tmp/nextdns-mcp-sandbox-abc123" not in err
    assert "Permission denied" not in err
    assert any(
        r.name == "nextdns_mcp.generative" and r.exc_info is not None and stderr_line in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_generate_ui_worker_gone_through_execute_is_sanitized_and_logged(caplog):
    """A _WorkerGone raised by sandbox.run and wrapped by execute() returns a static internal_error."""
    import logging

    from nextdns_mcp.generative_sandbox import SandboxFailure

    worker = _stub_worker()
    worker.run = AsyncMock(side_effect=SandboxFailure("Sandbox process died unexpectedly"))
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(gen_ui, "_new_worker", return_value=worker),
        patch.object(generative_module, "_start_within_budget", new=AsyncMock()),
    ):
        result = await gen_tool.fn(code="print(1)")
    _assert_typed_generation_error(result, "internal_error", "Generative UI sandbox failed")
    assert "Sandbox process died unexpectedly" not in result.structured_content["error"]
    assert any(
        r.name == "nextdns_mcp.generative"
        and r.exc_info is not None
        and "Sandbox process died unexpectedly" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "Deno is required for the Prefab sandbox. Install it from https://deno.land",
        "Generative UI sandbox requires a POSIX host to enforce the file-size write ceiling (RLIMIT_FSIZE)",
    ],
)
async def test_generate_ui_static_config_hints_stay_client_visible(message: str):
    """Missing-Deno and non-POSIX configuration hints remain visible to callers."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
        patch.object(generative_module, "_start_within_budget", new=AsyncMock(side_effect=RuntimeError(message))),
    ):
        result = await gen_tool.fn(code="print(1)")
    _assert_typed_generation_error(result, "internal_error", message)


@pytest.mark.asyncio
async def test_generate_ui_user_code_error_through_execute_remains_visible():
    """A plain RuntimeError from user code inside Pyodide is distinguished from SandboxFailure."""
    worker = _stub_worker()
    worker.run = AsyncMock(side_effect=RuntimeError("NameError: name 'missing' is not defined"))
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    with (
        patch.object(gen_ui, "_new_worker", return_value=worker),
        patch.object(generative_module, "_start_within_budget", new=AsyncMock()),
    ):
        result = await gen_tool.fn(code="print(missing)")
    _assert_typed_generation_error(result, "internal_error", "NameError: name 'missing' is not defined")


@pytest.mark.asyncio
async def test_generate_ui_accepts_utf8_result_under_cap():
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]

    class UnicodeApp:
        def to_json(self):
            return {"text": "é" * 50_000}

    app = UnicodeApp()
    with (
        patch("prefab_ui.generative.execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
    ):
        mock_exec.return_value = app
        assert await gen_tool.fn(code="print(1)") is app


@pytest.mark.parametrize(
    "code",
    ["AreaChart(data=[], series=[])\n", "with Tab('D'):\n    pass\n", "x = 1\n"],
)
def test_node_visits_are_iterators_not_per_node_lists(code: str) -> None:
    """Child visits reach the walk's stack as iterators.

    The walk extends its stack from these visits and discards them, so a list
    per visited node is allocated and thrown away for nothing. `iter(x) is x`
    fails for a list, which is the shape this replaces.
    """
    tree = ast.parse(code)
    ctx = chart_placement_module._build_context(tree)
    for node in ast.walk(tree):
        visits = chart_placement_module._node_visits(node, False, ctx)
        assert iter(visits) is visits, f"{type(node).__name__} child visits are materialized"


@pytest.mark.asyncio
async def test_renderer_html_is_read_lazily_and_once_per_process(monkeypatch) -> None:
    """Building providers reads nothing; the first read across both UI surfaces reads once.

    ``cache_clear`` makes the count independent of test order.
    """
    from nextdns_mcp.server import build_mcp_server

    bundled_renderer_html.cache_clear()
    from pathlib import Path

    import nextdns_mcp.apps.renderer as renderer_mod

    renderer_mod.bundled_renderer_html.cache_clear()
    renderer_mod.canonical_renderer_uri.cache_clear()
    reads = {"n": 0}
    original = Path.read_text

    def counting_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "app.html" and self.parent.name == "renderer":
            reads["n"] += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read)

    first = PrefabGenerativeUI()
    second = PrefabGenerativeUI()
    server = build_mcp_server()
    expected_uri = canonical_renderer_uri()

    # URI hash reads once during server/provider initialization; subsequent resource reads hit cache.
    assert reads["n"] == 1
    assert first._resources[0] is not second._resources[0]

    first_read = await first._resources[0].read()
    second_read = await second._resources[0].read()
    assert isinstance(first_read, str)
    assert isinstance(second_read, str)
    first_html = first_read
    second_html = second_read
    async with Client(server) as client:
        composite_html = (await client.read_resource(expected_uri))[0].text

    assert reads["n"] == 1
    assert first_html == second_html == composite_html == bundled_renderer_html()


@pytest.mark.asyncio
async def test_run_in_sandbox_skips_redundant_stop_after_run_closes_worker():
    """``DenoPyodideSandbox.run`` already stops its worker; the render's finally must not offload it again."""
    gen_ui = PrefabGenerativeUI()
    worker = _stub_worker()
    fake_app = _passive_app()

    async def _run_and_close(code, *, data=None, sandbox=None):
        await asyncio.to_thread(sandbox.stop)
        return fake_app

    with (
        patch.object(generative_module.prefab_generative, "execute", side_effect=_run_and_close),
        patch.object(gen_ui, "_new_worker", return_value=worker),
    ):
        result = await gen_ui._run_in_sandbox("print(1)", None)

    assert isinstance(result, PrefabApp)
    assert result.view == fake_app.view
    worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_stop_workers_reaps_in_flight_workers_concurrently():
    """Shutdown reaps live workers together instead of waiting up to 5s per worker in series."""
    gen_ui = PrefabGenerativeUI()
    entered = threading.Barrier(3, timeout=10)

    def _blocking_stop() -> None:
        entered.wait()

    workers = []
    for index in range(3):
        worker = _stub_worker(f"worker-{index}")
        worker.stop.side_effect = _blocking_stop
        workers.append(worker)
    gen_ui._active_workers = set(workers)

    async with asyncio.timeout(2), gen_ui.lifespan():
        pass

    for worker in workers:
        worker.stop.assert_called_once()
    assert gen_ui._active_workers == set()


@pytest.mark.asyncio
async def test_stop_workers_skips_already_closed_workers():
    gen_ui = PrefabGenerativeUI()
    closed_worker = _stub_worker("closed-worker")
    closed_worker.closed = True
    closed_worker.reap_finished = True
    open_worker = _stub_worker("open-worker")
    gen_ui._active_workers = {closed_worker, open_worker}

    async with gen_ui.lifespan():
        pass

    closed_worker.stop.assert_not_called()
    open_worker.stop.assert_called_once()


@pytest.mark.asyncio
async def test_stop_workers_waits_a_worker_closed_mid_reap():
    """A worker a render closed but has not finished reaping is still stopped (#996)."""
    gen_ui = PrefabGenerativeUI()
    mid_reap = _stub_worker("mid-reap")
    mid_reap.closed = True
    mid_reap.reap_finished = False
    gen_ui._active_workers = {mid_reap}

    async with gen_ui.lifespan():
        pass

    mid_reap.stop.assert_called_once()


@pytest.mark.asyncio
async def test_stop_workers_survives_a_cancelled_stop_task():
    """A stop task cancelled under loop shutdown cannot abandon the remaining reaps (#996).

    ``Task.exception()`` raises for a cancelled task, so reading it unguarded
    aborts the sweep part-way and leaves the reaps already started unawaited.
    """
    gen_ui = PrefabGenerativeUI()
    cancelled_worker = _stub_worker("cancelled-worker")
    live_worker = _stub_worker("live-worker")
    real_stop_task = generative_module._worker_stop_task

    def _cancel_one(worker: DenoPyodideSandbox) -> asyncio.Task[None] | None:
        task = real_stop_task(worker)
        if task is not None and worker is cancelled_worker:
            task.cancel()
        return task

    with patch.object(generative_module, "_worker_stop_task", side_effect=_cancel_one):
        cancelled = await gen_ui._stop_active_workers({cancelled_worker, live_worker})

    assert cancelled
    live_worker.stop.assert_called_once()
