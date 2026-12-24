"""Offline unit tests for wire-tree validation, JSON data sanitization, and 10 canonical recipes."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest
from prefab_ui.app import PrefabApp
from prefab_ui.components import Rx
from prefab_ui.components.charts import PieChart, RadialChart
from prefab_ui.themes import Theme

from nextdns_mcp.apps.generative import CANONICAL_RECIPES, COMPATIBILITY_FOOTER, GENERATE_DOC, SANDBOX_PRELUDE
from nextdns_mcp.apps.generative.validator import (
    MAX_CODE_BYTES,
    MAX_DATA_BYTES,
    MAX_JSON_DEPTH,
    check_json_limits,
    validate_generated_tree,
    validated_payload,
    wire_size_bytes,
)


def _wire(view: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"$prefab": {"version": "0.3"}}
    if view is not None:
        out["view"] = view
    out.update(extra)
    return out


@pytest.mark.parametrize(("name", "code", "data"), CANONICAL_RECIPES, ids=[r[0] for r in CANONICAL_RECIPES])
def test_all_ten_canonical_recipes_pass_offline(name: str, code: str, data: dict[str, Any]) -> None:
    vp = validated_payload(code, data)
    ns = dict(vp.data or {})
    exec(f"{SANDBOX_PRELUDE}\n{code}", ns)
    wire = ns["app"].to_json()
    validate_generated_tree(wire)
    assert wire["$prefab"] == {"version": "0.3"}
    assert wire_size_bytes(wire) > 0


def test_guide_and_compatibility_footer_contracts() -> None:
    # ADR 0002 §3 mandates GENERATE_DOC stay inside the 200-250 word budget.
    words = len(GENERATE_DOC.split())
    assert 200 <= words <= 250
    assert "DataTable(columns=" in GENERATE_DOC
    assert "search=True" in GENERATE_DOC
    assert "SetState" in GENERATE_DOC
    assert "AppendState" in GENERATE_DOC
    assert "PopState" in GENERATE_DOC
    assert "ExpandableRow" in GENERATE_DOC
    assert "Markdown" in GENERATE_DOC
    assert "PieChart" in GENERATE_DOC and "RadialChart" in GENERATE_DOC
    assert ".rx" in GENERATE_DOC and "delimiter-free" in GENERATE_DOC
    for token in ("result_key", "CallTool", "fetch", "search=True", "searchable", "SelectOption", "Link", "href"):
        assert token in COMPATIBILITY_FOOTER


def test_pie_recipe_drops_renderer_ignored_row_colors() -> None:
    """prefab-ui 0.21.1 PieChart ignores row ``color`` keys; the recipe must not imply they work."""
    pie_recipe = next(recipe for recipe in CANONICAL_RECIPES if recipe[0] == "pie_chart_hex_labels")
    slices: list[dict[str, Any]] = pie_recipe[2]["slices"]
    assert slices and all("color" not in row for row in slices)


def test_slice_charts_require_literal_data() -> None:
    """Reactive slice-chart data resolves client-side after validation, so state-carried
    slice labels would bypass the delimiter-free gate and inject CSS (G1 regression).
    PieChart/RadialChart therefore require literal ``data`` lists."""
    # Faithful bypass reproduction: state carries the CSS-injection label and the
    # chart references it reactively, which serializes to "{{ slices }}".
    app = PrefabApp(state={"slices": [{"name": "x; } body { display: none !important; } /*", "value": 1}]})
    with app:
        PieChart(data=Rx("slices"), dataKey="value", nameKey="name")
    wire = app.to_json()
    assert wire["view"]["children"][0]["data"] == "{{ slices }}"
    with pytest.raises(ValueError, match="Generated UI rejected"):
        validate_generated_tree(wire)
    # RadialChart is held to the same literal-data rule.
    radial = PrefabApp(state={"slices": [{"name": "ok", "value": 1}]})
    with radial:
        RadialChart(data=Rx("slices"), dataKey="value", nameKey="name")
    with pytest.raises(ValueError, match="literal list"):
        validate_generated_tree(radial.to_json())
    # Literal slice data with delimiter-free labels passes, empty lists included.
    literal = PrefabApp()
    with literal:
        PieChart(
            data=[{"name": "Allowed", "value": 80}, {"name": "Blocked", "value": 20}],
            dataKey="value",
            nameKey="name",
        )
    validate_generated_tree(literal.to_json())
    validate_generated_tree(_wire({"type": "PieChart", "data": [], "dataKey": "v"}))
    # Missing, reactive, or plain-string data on a slice chart is refused.
    for bad in [
        _wire({"type": "PieChart", "dataKey": "v"}),
        _wire({"type": "PieChart", "data": "{{ slices }}", "dataKey": "v"}),
        _wire({"type": "RadialChart", "data": "rows", "dataKey": "v"}),
    ]:
        with pytest.raises(ValueError, match="Generated UI rejected"):
            validate_generated_tree(bad)


def test_envelope_theme_css_and_state_rules() -> None:
    validate_generated_tree(_wire({"type": "Text", "content": "ok"}, mode="dark", state={"count": 1}))
    validate_generated_tree(PrefabApp(theme=Theme(accent=220)).to_json())
    validate_generated_tree(_wire({"type": "Text", "content": "ok"}, css=[]))

    for bad in [
        "not-a-dict",
        {"view": {"type": "Text", "content": "ok"}},
        _wire({"type": "Text", "content": "ok"}, tools=[{"name": "x"}]),
        _wire({"type": "Text", "content": "ok"}, stylesheets=["https://evil.test/a.css"]),
        _wire({"type": "Text", "content": "ok"}, defs={}),
        _wire({"type": "Text", "content": "ok"}, mode="rainbow"),
        _wire({"type": "Text", "content": "ok"}, css="body{color:red}"),
        _wire({"type": "Text", "content": "ok"}, css=["body{color:red}"]),
        _wire({"type": "Text", "content": "ok"}, state=[]),
        _wire({"type": "Text", "content": "ok"}, state={"$admin": True}),
    ]:
        with pytest.raises(ValueError, match="Generated UI rejected"):
            validate_generated_tree(bad)


def test_adversarial_component_and_prop_rejections() -> None:
    # dangerouslySetInnerHTML globally banned even in deep data positions.
    for bad in [
        _wire({"type": "Card", "dangerouslySetInnerHTML": {"__html": "<img src=x onerror=alert(1)>"}}),
        _wire({"type": "Text", "content": "ok"}, state={"x": {"dangerouslySetInnerHTML": {"__html": "1"}}}),
        _wire({"type": "Card", "is": "script"}),
        _wire({"type": "Card", "srcDoc": "<script>alert(1)</script>"}),
        _wire({"type": "Card", "formAction": "https://evil.test"}),
        _wire({"type": "Div", "style": {"color": "red"}}),
        _wire({"type": "Card", "unknownDomProp": "x"}),
        _wire({"type": "Card", "cssClass": "bg-red; background:url(x)"}),
        _wire({"type": "Svg", "content": "<svg><style>body{display:none}</style></svg>"}),
        _wire({"type": "Mermaid", "chart": "graph TD; A-->B"}),
        _wire({"type": "Audio", "src": "https://evil.test/a.mp3"}),
        _wire({"type": "Video", "src": "https://evil.test/a.mp4"}),
        _wire({"type": "Image", "src": "https://evil.test/a.png"}),
        _wire({"type": "Embed", "html": "<script>alert(1)</script>"}),
        _wire({"type": "Slot", "name": "x"}),
        _wire({"type": "DropZone"}),
        _wire({"type": "Text", "content": "ok", "children": ["not-an-object"]}),
        _wire({"type": "Slider", "name": "$secret", "value": 1}),
        _wire({"type": "Card", "let": {"$bad": 1}}),
    ]:
        with pytest.raises(ValueError, match="Generated UI rejected"):
            validate_generated_tree(bad)


def test_data_position_promotion_and_dns_txt_positive_control() -> None:
    # Positive control: DNS TXT row with $ORIGIN is NOT a renderer component.
    validate_generated_tree(
        _wire(
            {
                "type": "DataTable",
                "columns": [{"key": "type", "header": "Type"}, {"key": "name", "header": "Name"}],
                "rows": [{"type": "TXT", "name": "$ORIGIN"}],
            }
        )
    )
    # Disallowed/malicious component dicts inside rows, _detail, state, and SetState literal are rejected.
    for bad in [
        _wire({"type": "DataTable", "columns": [], "rows": [{"x": {"type": "Embed", "html": "<script>1</script>"}}]}),
        _wire({"type": "DataTable", "columns": [], "rows": [{"_detail": {"type": "Svg", "content": "<svg/>"}}]}),
        _wire(
            {"type": "DataTable", "columns": [], "rows": [{"type": "Text", "content": "{{ x }}"}]},
            state={"items": [{"col": {"type": "Card", "dangerouslySetInnerHTML": {"__html": "x"}}}]},
        ),
        _wire(
            {
                "type": "Button",
                "label": "go",
                "onClick": {"action": "setState", "key": "x", "value": {"type": "Embed", "html": "1"}},
            }
        ),
    ]:
        with pytest.raises(ValueError, match="Generated UI rejected"):
            validate_generated_tree(bad)


def test_actions_urls_markdown_charts_datatables_and_conditions() -> None:
    # Valid actions & components.
    validate_generated_tree(
        _wire(
            {
                "type": "Column",
                "children": [
                    {
                        "type": "Button",
                        "label": "Go",
                        "onClick": [
                            {"action": "setState", "key": "count", "value": 2},
                            {"action": "toggleState", "key": "open"},
                            {"action": "appendState", "key": "items", "value": "x"},
                            {"action": "popState", "key": "items"},
                            {"action": "openLink", "url": "https://nextdns.io"},
                            {"action": "showToast", "message": "Hi"},
                            {"action": "closeOverlay"},
                        ],
                        "onMount": None,
                    },
                    {"type": "Link", "content": "Docs", "href": "https://nextdns.io"},
                    {"type": "Markdown", "content": "See [Docs](https://nextdns.io) and <https://example.com>"},
                    {"type": "Markdown", "content": 123},
                    {"type": "Condition", "cases": [{"when": "a", "children": [{"type": "Text", "content": "ok"}]}]},
                ],
            }
        )
    )
    # Valid chart with var(--chart-1).
    validate_generated_tree(
        _wire(
            {
                "type": "BarChart",
                "data": [{"day": "Mon", "q": 1}],
                "series": [{"dataKey": "q", "label": "Q", "color": "var(--chart-1)"}],
                "xAxis": "day",
            }
        )
    )
    # Invalid actions, links, markdown, charts, datatable columns, and conditions.
    for bad in [
        _wire({"type": "Button", "label": "x", "onClick": {"action": "toolCall", "tool": "listProfiles"}}),
        _wire({"type": "Button", "label": "x", "onClick": {"action": "fetch", "url": "https://evil.test"}}),
        _wire({"type": "Button", "label": "x", "onClick": {"action": "sendMessage", "content": "hi"}}),
        _wire({"type": "Button", "label": "x", "onClick": {"action": "setState", "key": "$secret", "value": 1}}),
        _wire({"type": "Button", "label": "x", "onClick": {"action": "setState", "key": "1bad", "value": 1}}),
        _wire({"type": "Button", "label": "x", "onClick": {"action": "setState", "key": "k", "extra": 1}}),
        _wire({"type": "Button", "label": "x", "onClick": {"action": "openLink", "url": "javascript:alert(1)"}}),
        _wire({"type": "Button", "label": "x", "onClick": {"action": "openLink", "url": "https://{{ host }}"}}),
        _wire({"type": "Button", "label": "x", "onClick": "not-an-action"}),
        _wire({"type": "Button", "label": "x", "onClick": ["not-an-action"]}),
        _wire(
            {"type": "Button", "label": "x", "actions": {"action": "showToast", "message": "ok", "onSuccess": "bad"}}
        ),
        _wire({"type": "Link", "content": "x", "href": "http://evil.test"}),
        _wire({"type": "Markdown", "content": "Hello {{ name }}"}),
        _wire({"type": "Markdown", "content": "[bad](http://evil.test)"}),
        _wire({"type": "Markdown", "content": "[bad](<http://evil.test>)"}),
        _wire({"type": "Markdown", "content": "[bad](<http://evil.test)"}),
        _wire({"type": "Markdown", "content": "[bad](http://a.test\\ b)"}),
        _wire({"type": "Markdown", "content": "[bad]((https://ok.test))"}),
        _wire({"type": "Markdown", "content": "[ref]: <http://evil.test>"}),
        _wire({"type": "Markdown", "content": "[ref]: http://evil.test"}),
        _wire({"type": "Markdown", "content": "<http://evil.test>"}),
        _wire({"type": "Markdown", "content": "see http://evil.test"}),
        _wire({"type": "Markdown", "content": '<a href="http://evil.test">x</a>'}),
        _wire({"type": "Markdown", "content": "[bad](java&#x73;cript:alert(1))"}),
        _wire({"type": "Markdown", "content": "[bad](https://a.test) [two](http://b.test)"}),
        _wire({"type": "BarChart", "data": [], "series": [{"dataKey": "q", "color": "red; background:url(x)"}]}),
        _wire({"type": "BarChart", "data": [], "series": [{"dataKey": "bad;key", "color": "#10b981"}]}),
        _wire({"type": "BarChart", "data": [], "series": ["bad"]}),
        _wire({"type": "BarChart", "data": [], "series": [], "xAxis": "a;b"}),
        _wire({"type": "WaterfallChart", "data": [], "increaseColor": "red"}),
        _wire({"type": "PieChart", "data": [{"name": "x};}body{color:red}", "value": 1}], "dataKey": "value"}),
        # Slice charts refuse reactive/non-literal data (G1): labels must be statically checkable.
        _wire({"type": "PieChart", "data": "not-a-list", "dataKey": "v"}),
        _wire({"type": "RadialChart", "data": "{{ rows }}", "dataKey": "v"}),
        _wire({"type": "PieChart", "dataKey": "v"}),
        _wire({"type": "DataTable", "columns": [{"key": "a", "bad": 1}], "rows": []}),
        _wire({"type": "DataTable", "columns": [{"key": "a", "format": "{{ x }}"}], "rows": []}),
        _wire({"type": "DataTable", "columns": [{"key": "a", "cellClass": "bad;class"}], "rows": []}),
        _wire({"type": "Condition", "cases": [{"when": "a", "extra": 1, "children": []}]}),
    ]:
        with pytest.raises(ValueError, match="Generated UI rejected"):
            validate_generated_tree(bad)
    # Non-list series/columns and Markdown with escaped punctuation inside URL pass.
    validate_generated_tree(_wire({"type": "BarChart", "data": [], "series": "ignored"}))
    validate_generated_tree(_wire({"type": "DataTable", "columns": "ignored", "rows": []}))
    validate_generated_tree(_wire({"type": "Markdown", "content": "[ok](https://example.com/a\\(b\\))"}))
    validate_generated_tree(_wire({"type": "Markdown", "content": "[ok](https://example.com/a)"}))
    validate_generated_tree(_wire({"type": "Markdown", "content": "[ok](https://example.com/a\\))"}))
    validate_generated_tree(_wire({"type": "PieChart", "data": [{"name": 123, "value": 1}], "dataKey": "v"}))
    validate_generated_tree(_wire({"type": "PieChart", "data": [{"name": "Allowed", "value": 1}], "dataKey": "v"}))
    validate_generated_tree(_wire({"type": "Slider", "name": None, "value": 1}))
    validate_generated_tree(_wire({"type": "Card", "let": "not-a-dict"}))
    validate_generated_tree(_wire({"type": "Card", "let": {"x": 1}}))
    validate_generated_tree(_wire({"type": "Link", "content": "x", "href": None}))
    validate_generated_tree(_wire({"type": "Condition", "cases": "not-a-list"}))
    validate_generated_tree(_wire({"type": "Button", "label": "x", "onClick": None}))
    validate_generated_tree(_wire({"type": "DataTable", "columns": [{"key": "a", "header": "A"}], "rows": []}))
    validate_generated_tree(_wire({"type": "Card", "children": [None]}))
    validate_generated_tree(_wire({"type": "Card", "cssClass": None}))
    validate_generated_tree(_wire({"type": "BarChart", "data": [], "series": [{"dataKey": "a", "color": "#112233"}]}))
    validate_generated_tree(_wire({"type": "BarChart", "data": [], "series": [{"label": "NoKey"}]}))
    validate_generated_tree(_wire({"type": "WaterfallChart", "data": [], "increaseColor": "#112233"}))
    validate_generated_tree(_wire({"type": "BarChart", "data": [], "xAxis": "day"}))
    with pytest.raises(ValueError, match="Generated UI rejected"):
        validate_generated_tree(_wire({"type": "Link", "content": "x", "href": "https://a.test/{{ x }}"}))
    with pytest.raises(ValueError, match="Generated UI rejected"):
        validate_generated_tree(
            _wire(
                {
                    "type": "Button",
                    "label": "x",
                    "onClick": {"action": "setState", "key": "a", "value": 1, "onSuccess": "bad"},
                }
            )
        )
    with pytest.raises(ValueError, match="Generated UI rejected"):
        validate_generated_tree(_wire({"type": "Markdown", "content": "[a](https://ok.test)"}) | {"css": [123]})
    with pytest.raises(ValueError, match="Generated UI rejected"):
        validate_generated_tree(_wire({"type": "Card", "children": "bad"}))


def test_validated_payload_and_json_limits() -> None:
    # None and blank JSON strings.
    assert validated_payload("x = 1", None).data is None
    assert validated_payload("x = 1", "   ").data is None
    assert validated_payload("x = 1", "null").data is None

    # Sanitization strips control/bidi chars, splits braces, preserves tuples, skips non-str keys.
    raw_mixed: dict[Any, Any] = {"k{{}}": ("a\x00\u202e{{b}}", 42, {"n": 1}), 7: "ok"}
    vp = validated_payload("x = 1", raw_mixed)
    assert vp.data is not None
    assert "k{ {} }" in vp.data
    assert vp.data["k{ {} }"] == ("a{ {b} }", 42, {"n": 1})
    data_any: dict[Any, Any] = vp.data
    assert data_any[7] == "ok"
    assert vp.json_text is not None
    assert json.loads(vp.json_text)["7"] == "ok"

    # String data parsed & sanitized.
    vp2 = validated_payload("x = 1", '{"label": "hi{{x}}"}')
    assert vp2.data == {"label": "hi{ {x} }"}

    # Tuple key collision keeps last write cleanly without crashing tuple restore.
    vp3 = validated_payload("x = 1", {"{{": (1, 2), "{ {": "override"})
    assert vp3.data == {"{ {": "override"}

    # Byte caps.
    with pytest.raises(ValueError, match="code exceeds maximum size"):
        validated_payload("x" * (MAX_CODE_BYTES + 1), None)
    with pytest.raises(ValueError, match="data exceeds maximum size"):
        validated_payload("x = 1", "a" * (MAX_DATA_BYTES + 1))
    with pytest.raises(ValueError, match="data exceeds maximum size"):
        validated_payload("x = 1", {"big": "a" * MAX_DATA_BYTES})

    # Invalid JSON / non-object / NaN / non-serializable / cycles / depth.
    with pytest.raises(ValueError, match="Invalid JSON"):
        validated_payload("x = 1", "{bad")
    with pytest.raises(ValueError, match="not a valid JSON number"):
        validated_payload("x = 1", '{"a": NaN}')
    with pytest.raises(ValueError, match="must be a JSON object"):
        validated_payload("x = 1", "[1, 2]")
    with pytest.raises(ValueError, match="dict or JSON object string"):
        validated_payload("x = 1", 123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-JSON-serializable"):
        validated_payload("x = 1", {"bad": object()})
    with pytest.raises(ValueError, match="NaN or Infinity"):
        validated_payload("x = 1", {"x": math.inf})
    with pytest.raises(ValueError, match="NaN or Infinity"):
        check_json_limits({"x": math.nan})

    cyc: dict[str, Any] = {}
    cyc["self"] = cyc
    with pytest.raises(ValueError, match="circular reference"):
        validated_payload("x = 1", cyc)
    with pytest.raises(ValueError, match="circular reference"):
        check_json_limits(cyc)

    deep: Any = 1
    for _ in range(MAX_JSON_DEPTH + 2):
        deep = [deep]
    with pytest.raises(ValueError, match="maximum nesting depth"):
        validated_payload("x = 1", {"d": deep})
    with pytest.raises(ValueError, match="maximum nesting depth"):
        check_json_limits(deep)
    with pytest.raises(ValueError, match="data parameter must be a JSON object"):
        validated_payload("x = 1", "[" * (MAX_JSON_DEPTH * 20) + "]" * (MAX_JSON_DEPTH * 20))


def test_markdown_and_data_edge_branches() -> None:
    # Deep recursion string caught by json.loads RecursionError (if reachable) + valid shared sub-object.
    shared = {"ok": 1}
    check_json_limits({"a": shared, "b": shared, "empty": []})
    # Dict with nested empty list.
    assert validated_payload("x = 1", {"a": []}).data == {"a": []}
    # Inline destination ending immediately at space without backslash.
    with pytest.raises(ValueError, match="Markdown target"):
        validate_generated_tree(_wire({"type": "Markdown", "content": "[a](http://x.test title)"}))
    # Backslash before whitespace stops destination cleanly.
    with pytest.raises(ValueError, match="Markdown target"):
        validate_generated_tree(_wire({"type": "Markdown", "content": "[a](http://x.test\\ )"}))
    # Unclosed inline dest and valid autolink/ref-def/HTML https:// targets.
    validate_generated_tree(_wire({"type": "Markdown", "content": "[a](https://ok.test"}))
    validate_generated_tree(
        _wire(
            {
                "type": "Markdown",
                "content": (
                    '[ref]: https://ok.test\n<https://ok.test>\nhttps://ok.test\n<a href="https://ok.test">link</a>'
                ),
            }
        )
    )
    # Unclosed angle bracket.
    with pytest.raises(ValueError, match="Markdown target"):
        validate_generated_tree(_wire({"type": "Markdown", "content": "[a](<http://x.test)"}))
    # Check _parse_data_input RecursionError branch directly.
    import json as real_json
    from unittest.mock import patch

    with (
        patch.object(real_json, "loads", side_effect=RecursionError("deep")),
        pytest.raises(ValueError, match="maximum nesting depth"),
    ):
        validated_payload("x = 1", '{"a": 1}')
