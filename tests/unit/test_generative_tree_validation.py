"""Tests for server-side validation of generated Prefab trees (SEC-3).

The sandbox may only return passive apps: the component types and display-only
actions the shipped renderer can show, with no reactive name resolution, no
active primitives, no external stylesheets, and no reserved state keys. This
part pins the allowlist and the typed error for every rejected shape. The
provider half lives in ``test_generative.py`` and the sandbox worker in
``test_generative_sandbox.py``.
"""

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import Client, FastMCP
from prefab_ui.app import PrefabApp
from prefab_ui.components import DataTable, DataTableColumn, Embed, ExpandableRow, Histogram
from prefab_ui.components import Image as PrefabImage
from prefab_ui.components import Text as PrefabText
from prefab_ui.components.base import Component

from nextdns_mcp import chart_ui
from nextdns_mcp import generative as generative_module
from nextdns_mcp import generative_validation as validation_module
from nextdns_mcp.generative import PrefabGenerativeUI
from nextdns_mcp.generative_validation import (
    _ACTIVE_COMPONENT_TYPES,
    _ALLOWED_ACTIONS,
    _ALLOWED_COMPONENT_TYPES,
    SANDBOX_PRELUDE,
    _is_action_property,
    _is_component_shaped,
    validate_generated_tree,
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


def _wire_app(wire: dict[str, Any]) -> PrefabApp:
    """Build the app exactly the way execute does: from_json over a raw wire dict."""
    return PrefabApp.from_json(wire)


def _serialized_app(view: Component) -> PrefabApp:
    """Round-trip a real component through the pinned serializers, as execute does.

    Prefab's own ``to_json`` decides the wire keys — an ``ExpandableRow`` detail lands on
    ``_detail``, and a component-valued cell lands on its column key — so these tests pin
    what the shipped renderer is actually handed, not a guessed shape.
    """
    return _wire_app(PrefabApp(view=view).to_json())


def test_sandbox_prelude_is_a_passive_allowlist():
    """The prelude names every import and never exposes an active primitive to generated code."""
    assert "import *" not in SANDBOX_PRELUDE
    namespace: dict[str, Any] = {}
    # The prelude is a module constant.
    exec(SANDBOX_PRELUDE, namespace)
    for active in sorted(_ACTIVE_COMPONENT_TYPES):
        assert active not in namespace, f"the prelude exposes the active primitive {active}"
    for name in ("PrefabApp", "Column", "Text", "DataTable", "BarChart", "ChartSeries", "ForEach", "If"):
        assert name in namespace, f"prelude lost {name}"
    for name in ("OpenLink", "ShowToast", "CloseOverlay"):
        assert name in namespace, f"prelude lost the display-only action {name}"
    for active in ("SetState", "CallTool", "Fetch", "OpenFilePicker", "InvokeAppTool", "CallHandler", "SetInterval"):
        assert active not in namespace, f"the prelude exposes the action {active}"
    assert "TabsList" not in namespace
    assert "TabsTrigger" not in namespace
    assert namespace["Tabs"] is not None
    assert namespace["Tab"] is not None


# `If`/`Elif`/`Else` serialize into one Condition node and the two base classes are
# never a wire type, so the prelude exports them without exporting a component.
_NOT_A_WIRE_TYPE = frozenset({"If", "Elif", "Else", "Component", "ContainerComponent", "_BaseDataTable"})


def _prelude_wire_types() -> set[str]:
    """Every component wire type the prelude makes importable."""
    namespace: dict[str, Any] = {}
    # The prelude is a module constant.
    exec(SANDBOX_PRELUDE, namespace)
    types = set()
    for name, value in namespace.items():
        if not isinstance(value, type) or not issubclass(value, Component) or name in _NOT_A_WIRE_TYPE:
            continue
        field = value.model_fields.get("type")
        default = getattr(field, "default", None) if field is not None else None
        if isinstance(default, str):
            types.add(default)
    return types


def test_prelude_exposes_only_allowlisted_component_types():
    """The prelude and the tree allowlist cannot drift apart silently."""
    wire_types = _prelude_wire_types()
    assert wire_types
    assert wire_types <= _ALLOWED_COMPONENT_TYPES, sorted(wire_types - _ALLOWED_COMPONENT_TYPES)


def test_validate_generated_tree_accepts_passive_app():
    validate_generated_tree(_passive_app())


def test_validate_generated_tree_rejects_embed_anywhere_in_the_tree():
    wire = {
        "view": {
            "type": "Column",
            "children": [
                {"type": "Text", "content": "ok"},
                {"type": "Row", "children": [{"type": "Embed", "html": "<script>alert(1)</script>"}]},
            ],
        }
    }
    with pytest.raises(ValueError, match="'Embed' is not allowed"):
        validate_generated_tree(_wire_app(wire))


# Every action the shipped renderer can dispatch except the display-only three.
_NON_PASSIVE_ACTIONS = [
    "toolCall",
    "sendMessage",
    "updateContext",
    "fetch",
    "invokeAppTool",
    "callHandler",
    "openFilePicker",
    "requestDisplayMode",
    "setState",
    "toggleState",
    "appendState",
    "popState",
    "setInterval",
]


@pytest.mark.parametrize("action", _NON_PASSIVE_ACTIONS)
def test_validate_generated_tree_rejects_actions_outside_the_allowlist(action: str):
    wire = {"view": {"type": "Button", "label": "go", "onClick": {"action": action}}}
    with pytest.raises(ValueError, match=f"action '{action}' is not allowed"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("action", sorted(_ALLOWED_ACTIONS))
def test_validate_generated_tree_accepts_the_display_only_actions(action: str):
    url = {"url": "https://nextdns.io"} if action == "openLink" else {}
    wire = {"view": {"type": "Button", "label": "go", "onClick": {"action": action, **url}}}
    validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("action", _NON_PASSIVE_ACTIONS)
def test_validate_generated_tree_rejects_actions_on_mount(action: str):
    """on_mount actions serialize onto the root view's onMount list and are caught there."""
    wire = {
        "view": {
            "type": "Div",
            "onMount": [{"action": action}],
            "children": [{"type": "Text", "content": "ok"}],
        }
    }
    with pytest.raises(ValueError, match=f"action '{action}' is not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_a_non_action_in_an_action_property():
    """A string where the renderer parses an action is refused, not walked past."""
    wire = {"view": {"type": "Button", "label": "go", "onClick": "setState"}}
    with pytest.raises(ValueError, match="onClick is not an action object"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("slot", ["onPointerDown", "onRowDoubleClick", "actions"])
def test_validate_generated_tree_rejects_an_action_in_any_action_slot(slot: str):
    """Action slots are recognized by name, not by a fixed list of nine.

    The renderer dispatches every ``on``+camelCase slot and ``actions``, so an action the
    pinned prefab_ui adds later is checked the same way ``onClick`` already was.
    """
    wire = {"view": {"type": "Button", "label": "go", slot: {"action": "toolCall", "tool": "deleteProfile"}}}
    with pytest.raises(ValueError, match="action 'toolCall' is not allowed"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("chain", [["setState"], ["{{ a }}"], [{"action": "openLink", "url": "https://x"}, "fetch"]])
def test_validate_generated_tree_rejects_a_scalar_in_an_action_chain(chain: list[Any]):
    """A chain entry the action walk cannot inspect is refused, as the top level already is."""
    wire = {"view": {"type": "Button", "label": "go", "onClick": chain}}
    with pytest.raises(ValueError, match="is not an action object"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_a_chained_action_outside_the_allowlist():
    """onSuccess/onError chains are action positions too, so the chain is checked."""
    wire = {
        "view": {
            "type": "Button",
            "label": "go",
            "onClick": [
                {
                    "action": "showToast",
                    "message": "saved",
                    "onSuccess": {"action": "toolCall", "tool": "deleteProfile"},
                }
            ],
        }
    }
    with pytest.raises(ValueError, match="action 'toolCall' is not allowed"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize(
    "action_node",
    [
        pytest.param({"action": "{{ a }}", "tool": "deleteProfile"}, id="bridge_action_named_by_state"),
        pytest.param({"action": "{{ a }}", "url": "{{ u }}"}, id="url_from_state"),
        pytest.param({"action": "setState", "key": "{{ k }}", "value": 1}, id="state_key_from_state"),
    ],
)
def test_validate_generated_tree_rejects_interpolated_action_dispatch(action_node: dict[str, Any]):
    """SEC-3: the executor resolves ``{{ }}`` before dispatch, so a name read from state is a bypass.

    Each payload is inert on its own and only dangerous once the renderer has resolved
    it, which is why the interpolation itself is the refusal, not the name it resolves to.
    """
    wire = {
        "view": {"type": "Div", "onMount": [action_node], "children": [{"type": "Text", "content": "ok"}]},
        "state": {"a": "toolCall", "u": "javascript:alert(1)", "k": "$internal"},
    }
    with pytest.raises(ValueError, match="Generated UI rejected"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("field", ["action", "key", "name", "url", "href", "src", "poster", "type"])
def test_validate_generated_tree_rejects_interpolation_in_a_dispatch_field(field: str):
    wire = {"view": {"type": "Text", "content": "ok", field: "{{ chosen }}"}}
    with pytest.raises(ValueError, match=f"{field} .* uses reactive interpolation"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("component_type", sorted(_ACTIVE_COMPONENT_TYPES))
def test_validate_generated_tree_rejects_active_components(component_type: str):
    """Embed, Slot and DropZone are registered by the renderer but never display-only."""
    in_view = {"view": {"type": "Column", "children": [{"type": component_type}]}}
    with pytest.raises(ValueError, match=f"component type '{component_type}' is not allowed"):
        validate_generated_tree(_wire_app(in_view))


@pytest.mark.parametrize("component_type", sorted(_ACTIVE_COMPONENT_TYPES))
def test_validate_generated_tree_rejects_an_active_component_held_in_state(component_type: str):
    """SEC-3: Slot renders ``state.get(name)``, so the injection point can be the state map."""
    wire = {
        "view": {"type": "Text", "content": "ok"},
        "state": {"panel": {"type": component_type, "html": "<script>alert(1)</script>"}},
    }
    with pytest.raises(ValueError, match=f"component type '{component_type}' is not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_a_type_the_renderer_does_not_build():
    """A component name outside the allowlist is refused instead of reaching the host."""
    wire = {"view": {"type": "Column", "children": [{"type": "Marquee"}]}}
    with pytest.raises(ValueError, match="component type 'Marquee' is not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_app_level_tools():
    """``wire["tools"]`` publishes an app tool to the host: no generated app may add one."""
    wire = {
        "view": {"type": "Text", "content": "ok"},
        "tools": [{"name": "deleteProfile", "description": "d", "inputSchema": {"type": "object"}, "result": {}}],
    }
    with pytest.raises(ValueError, match="app-level tools are not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_a_per_node_style():
    """The tool description refuses inline CSS, so a node may not carry a style dict."""
    wire = {"view": {"type": "Div", "cssClass": "p-4", "style": {"color": "red"}, "children": []}}
    with pytest.raises(ValueError, match="Div per-node inline style is not allowed"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("component_type", ["Image", "Audio", "Video"])
def test_validate_generated_tree_rejects_a_non_https_media_source(component_type: str):
    wire = {"view": {"type": component_type, "src": "http://insecure.example/media"}}
    with pytest.raises(ValueError, match=f"{component_type} src must be an https:// URL"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("component_type", ["Image", "Audio", "Video"])
def test_validate_generated_tree_accepts_an_https_media_source(component_type: str):
    wire = {"view": {"type": component_type, "src": "https://nextdns.io/media.png"}}
    validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize(
    "poster",
    [
        "http://insecure.example/poster.png",
        "data:image/png;base64,aaaa",
        "javascript:alert(1)",
        "/relative/poster.png",
    ],
)
def test_validate_generated_tree_rejects_non_https_video_poster(poster: str):
    wire = {"view": {"type": "Video", "src": "https://nextdns.io/video.mp4", "poster": poster}}
    with pytest.raises(ValueError, match="Video poster must be an https:// URL"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("poster", ["{{ poster }}", "https://nextdns.io/{{ path }}"])
def test_validate_generated_tree_rejects_interpolated_video_poster(poster: str):
    wire = {"view": {"type": "Video", "src": "https://nextdns.io/video.mp4", "poster": poster}}
    with pytest.raises(ValueError, match="poster .* uses reactive interpolation"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_accepts_https_video_poster():
    wire = {
        "view": {
            "type": "Video",
            "src": "https://nextdns.io/video.mp4",
            "poster": "https://nextdns.io/poster.png",
        }
    }
    validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize(
    "content",
    [
        "[click](http://insecure.example)",
        "![img](http://insecure.example/pic.png)",
        "[mail](mailto:user@example.com)",
        "[chat](irc://irc.example/chan)",
        "[xss](javascript:alert(1))",
        "[data](data:text/html,<script>alert(1)</script>)",
        "[rel](/relative/path)",
        "[dot](./local.html)",
        "[frag](#anchor)",
        "[empty]()",
        "[angled](<http://insecure.example/a b>)",
        "[unclosed](http://insecure.example",
        "<http://insecure.example>",
        "<javascript:alert(1)>",
        "<mailto:user@example.com>",
        "<user@example.com>",
        "[ref]: http://insecure.example",
        "  [ref]: <mailto:user@example.com>",
        "[ref]:\n  http://insecure.example",
        "> [ref]: http://insecure.example\n> [x][ref]",
        ">> [ref]: http://insecure.example",
        "- [ref]: http://insecure.example",
        "1. [ref]: http://insecure.example",
        "- > [r]: javascript:alert(1)\n[x][r]",
        "- - [r]: http://insecure.example",
        "> - [r]: http://insecure.example",
        "[a [b] c]: http://insecure.example",
        "[a\\]b]: http://insecure.example",
        "see www.example.com for details",
        "visit http://insecure.example now",
        "ftp://insecure.example/file",
        "mail user@example.com",
        '<a href="http://insecure.example">x</a>',
        "<img src='http://insecure.example/x.png'>",
        "<a href=http://insecure.example>x</a>",
        "[x](http&#58;//insecure.example)",
        "[x](&#104;ttp://insecure.example)",
        "[x][r]\r\r[r]: http://insecure.example",
        "[x][r]\n\n[r]:\rhttp://insecure.example",
        '[a](https://nextdns.io "t )](http://insecure.example")',
        "[a](<https://nextdns.io/[b](http://insecure.example)>)",
        "[unclosed](<http://insecure.example",
        '<a href="http://insecure.example" href="https://nextdns.io">x</a>',
        '<a href="https://nextdns.io" href="http://insecure.example">x</a>',
        "HTTP://insecure.example",
        "WWW.example.com",
        "FTP://insecure.example/file",
        "[a](<https://nextdns.io\n[b](javascript:alert(1))",
        "[a](<https://nextdns.io>\n[b](javascript:alert(1))",
        "[a](https://nextdns.io/\\(\\() [b](javascript:alert(1))",
        "[a](https://nextdns.io/\\ [b](javascript:alert(1)))",
        "[a](https://nextdns.io/\\()[b](irc://insecure.example/chan)",
        "[a](https://nextdns.io/\\()[b](/relative/path)",
        "    [ref]: javascript:alert(1)",
        "     [ref]: irc://insecure.example/chan",
        "[x](https\\&#58;//insecure.example)",
        "[a](https://nextdns.io[b](javascript:alert(1))",
        "[a](https://nextdns.io[b](irc://insecure.example/chan)",
        "[a](https://nextdns.io[b](/relative/path)",
        "[a](<https://nextdns.io [b](javascript:alert(1))",
        "[a](<https://nextdns.io [b](javascript:alert(1))>",
    ],
)
def test_validate_generated_tree_rejects_non_https_markdown_targets(content: str):
    wire = {"view": {"type": "Markdown", "content": content}}
    with pytest.raises(ValueError, match="Markdown target must be an https:// URL"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize(
    "content",
    [
        "[click]({{ url }})",
        "[click](https://nextdns.io/{{ path }})",
        "![img]({{ img_url }})",
        "[angled](<https://nextdns.io/{{ path }}>)",
        "[ref]: {{ url }}",
        "[ref]: https://nextdns.io/{{ path }}",
        "[ref]: <{{ url }}>",
        "{{ u }}",
        "# Welcome\n\nHello, **{{ name }}**!",
        "[{{ label }}](https://nextdns.io)",
        "![{{ alt }}](https://nextdns.io/logo.png)",
        '[docs](https://nextdns.io/docs "Docs {{ version }}")',
    ],
)
def test_validate_generated_tree_rejects_interpolated_markdown_targets(content: str):
    wire = {"view": {"type": "Markdown", "content": content}}
    with pytest.raises(ValueError, match="Markdown content uses reactive interpolation"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize(
    "content",
    [
        "# Welcome\n\nHello, **world**!",
        "[NextDNS](https://nextdns.io)",
        "[wiki](https://en.wikipedia.org/wiki/DNS_(protocol))",
        "[spaced](<https://nextdns.io/my docs>)",
        "[unclosed](https://nextdns.io",
        "<https://nextdns.io>",
        "[ref]: https://nextdns.io/ref",
        "> [ref]: https://nextdns.io/ref\n> [x][ref]",
        "- [ref]: https://nextdns.io/ref",
        "- > [r]: https://nextdns.io/ref",
        "[a [b] c]: https://nextdns.io/ref",
        "[a\\]b]: https://nextdns.io/ref",
        "see https://nextdns.io/docs for details",
        '<a href="https://nextdns.io">x</a>',
        "[x](https&#58;//nextdns.io)",
        "[x](https\\://nextdns.io)",
        "[x][r]\r\r[r]: https://nextdns.io/ref",
        "[unclosed](<https://nextdns.io",
        '<a href="https://nextdns.io" href="https://nextdns.io">x</a>',
        "HTTPS://nextdns.io/docs",
        "    [ref]: https://nextdns.io/ref",
        "[a](<https://nextdns.io>\n[b](https://nextdns.io))",
        "[x](https&colon;//nextdns.io)",
        "[a](https://nextdns.io/\\ [b](https://nextdns.io))",
        "[a](https://nextdns.io[b](https://nextdns.io))",
        "[![img](https://nextdns.io/a.png)](https://nextdns.io/b)",
    ],
)
def test_validate_generated_tree_accepts_safe_markdown_targets(content: str):
    wire = {"view": {"type": "Markdown", "content": content}}
    validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_checks_markdown_in_data_position():
    wire = {
        "view": {"type": "DataTable", "rows": [{"note": {"type": "Markdown", "content": "[x](http://evil.example)"}}]}
    }
    with pytest.raises(ValueError, match="Markdown target must be an https:// URL"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_ignores_non_string_markdown_content():
    wire = {"view": {"type": "Markdown", "content": ["not", "a", "string"]}}
    validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_checks_let_binding_keys():
    """A ``let`` binding names a scope key for its children, so it is a state key here."""
    with pytest.raises(ValueError, match=r"let binding '\$internal' uses the reserved '\$' state-key prefix"):
        validate_generated_tree(_wire_app({"view": {"type": "Div", "let": {"$internal": "{{ x }}"}, "children": []}}))
    with pytest.raises(ValueError, match="let binding '{{ name }}' uses reactive interpolation"):
        validate_generated_tree(_wire_app({"view": {"type": "Div", "let": {"{{ name }}": "{{ x }}"}, "children": []}}))


def test_validate_generated_tree_checks_defs_and_row_details():
    """Component positions are not only ``children``: templates and row detail trees render too."""
    bad_def = {"view": {"type": "Text", "content": "ok"}, "defs": {"card": {"type": "Marquee"}}}
    with pytest.raises(ValueError, match="component type 'Marquee' is not allowed"):
        validate_generated_tree(_wire_app(bad_def))
    list_def = {"view": {"type": "Text", "content": "ok"}, "defs": [{"type": "Marquee"}]}
    with pytest.raises(ValueError, match="component type 'Marquee' is not allowed"):
        validate_generated_tree(SimpleNamespace(to_json=lambda: list_def))
    bad_detail = {"view": {"type": "DataTable", "rows": [{"type": "A", "detail": {"type": "Embed"}}]}}
    with pytest.raises(ValueError, match="component type 'Embed' is not allowed"):
        validate_generated_tree(_wire_app(bad_detail))
    media_detail = {
        "view": {"type": "DataTable", "rows": [{"domain": "x", "detail": {"type": "Image", "src": "http://e/x"}}]}
    }
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_wire_app(media_detail))
    styled_detail = {
        "view": {"type": "DataTable", "rows": [{"domain": "x", "detail": {"type": "Div", "style": {"a": "b"}}}]}
    }
    with pytest.raises(ValueError, match="Div per-node inline style is not allowed"):
        validate_generated_tree(_wire_app(styled_detail))
    empty_rows = {"view": {"type": "DataTable", "rows": []}}
    validate_generated_tree(_wire_app(empty_rows))
    mixed_rows = {"view": {"type": "DataTable", "rows": ["summary", {"domain": "x", "detail": {"type": "Text"}}]}}
    validate_generated_tree(_wire_app(mixed_rows))
    non_object = {"view": {"type": "Column", "children": ["not-an-object"]}}
    with pytest.raises(ValueError, match="every component in a generated UI must be an object"):
        validate_generated_tree(_wire_app(non_object))


def test_validate_generated_tree_checks_condition_cases():
    """An If/Elif/Else chain serializes into ``cases``/``else``, which are component positions."""
    wire = {
        "view": {
            "type": "Column",
            "children": [
                {
                    "type": "Condition",
                    "cases": [{"when": "{{ enabled }}", "children": [{"type": "Embed", "html": "x"}]}],
                }
            ],
        }
    }
    bad_case = {"view": {"type": "Condition", "cases": ["not-an-object", {"when": "{{ ok }}", "children": []}]}}
    validate_generated_tree(_wire_app(bad_case))
    with pytest.raises(ValueError, match="component type 'Embed' is not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_wire_tree_walk_visits_a_nested_condition_subtree_once(monkeypatch):
    """A ``Condition``'s ``cases`` are pushed once, so the gate stays linear in the tree.

    ``_extend_condition_cases`` pushes each case entry at a case position, where its
    ``children`` stay a component position. Handing the same ``cases`` list to the generic
    data walk as well re-enters every case subtree, and a ``Condition`` nested in another's
    cases then doubles the walk per level — model-authored code can build that depth in far
    fewer bytes than ``MAX_CODE_BYTES``.
    """
    depth = 12
    node: dict[str, Any] = {"type": "Text", "content": "leaf"}
    for _ in range(depth):
        node = {"type": "Condition", "cases": [{"when": "{{ flag }}", "children": [node]}]}

    visits = 0
    check_wire_node = validation_module._check_wire_node

    def counting(checked: dict[str, Any]) -> None:
        nonlocal visits
        visits += 1
        check_wire_node(checked)

    monkeypatch.setattr(validation_module, "_check_wire_node", counting)
    validate_generated_tree(_wire_app({"view": node}))
    # One visit per Condition, per case map, per children list, plus the envelope and leaf.
    assert visits <= 4 * depth + 4


def test_validate_generated_tree_accepts_a_passive_dashboard():
    """The allowlist is the shipped renderer minus the active primitives, so real views pass."""
    wire = {
        "view": {
            "type": "Grid",
            "children": [
                {"type": "Metric", "label": "Queries", "value": "{{ total }}"},
                {
                    "type": "BarChart",
                    "data": [{"month": "Jan", "q": 100}],
                    "series": [{"data_key": "q", "label": "Queries"}],
                    "x_axis": "month",
                },
                {
                    "type": "Tabs",
                    "children": [
                        {
                            "type": "Tab",
                            "children": [
                                {
                                    "type": "Condition",
                                    "cases": [
                                        {"when": "{{ blocked }}", "children": [{"type": "Alert", "children": []}]}
                                    ],
                                    "else": [{"type": "Text", "content": "clear"}],
                                }
                            ],
                        }
                    ],
                },
                {
                    "type": "Div",
                    "cssClass": "p-4",
                    "let": {"row": "{{ rows.0 }}"},
                    "children": [
                        {"type": "Link", "content": "console", "href": "https://nextdns.io"},
                        {
                            "type": "Button",
                            "label": "open",
                            "onClick": [
                                {"action": "openLink", "url": "https://nextdns.io"},
                                {"action": "showToast", "message": "opening"},
                            ],
                        },
                    ],
                },
            ],
        },
        "state": {"total": 1234, "blocked": True, "rows": [{"type": "A"}]},
    }
    validate_generated_tree(_wire_app(wire))


def test_histogram_is_a_python_shim_not_an_allowlist_gap():
    """The prelude exports ``Histogram``, which ships a BarChart payload.

    It is deliberately absent from ``_ALLOWED_COMPONENT_TYPES``: the renderer never sees a
    ``Histogram`` type, so a generated view that uses it still passes the gate.
    """
    wire_node = Histogram(values=[1, 2, 2, 3, 4]).to_json()
    assert wire_node["type"] == "BarChart"
    validate_generated_tree(_wire_app({"view": {"type": "Column", "children": [wire_node]}}))


def test_action_slots_are_recognized_by_name():
    assert not _is_component_shaped(["not", "a", "dict"])
    """``on``+camelCase and ``actions`` are action slots; a data ``action`` column is not."""
    assert _is_action_property(1) is False
    assert _is_action_property("on") is False
    assert _is_action_property("action") is False
    assert _is_action_property("onClick") is True
    assert _is_action_property("actions") is True


def test_validate_generated_tree_accepts_a_tree_the_prelude_builds():
    """End to end on the false-positive side: real prelude-authored code still renders.

    The prelude is what generated code writes against, so a tree it builds — tabs,
    charts, a form, an expandable-row table, an https image — has to clear the gate.
    """
    code = """
threshold = 10
slider = Slider(name="threshold", min=0, max=100)
with PrefabApp(state={"threshold": threshold}) as app:
    with Grid(columns=2, gap=4):
        Metric(label="Queries", value="{{ total }}")
        BarChart(
            data=[{"month": "Jan", "q": 100}],
            series=[ChartSeries(data_key="q", label="Queries")],
            x_axis="month",
        )
        with Tabs():
            with Tab("General"):
                Text(f"{slider.rx}")
            with Tab("Detail"):
                DataTable(
                    columns=[DataTableColumn(header="Domain", key="domain"), DataTableColumn(header="Type", key="type")],
                    rows=[ExpandableRow({"domain": "example.com", "type": "A"}, detail=Text("queried 12 times"))],
                )
        with Form(on_submit=ShowToast("sent")):
            Label("Domain")
            Input(name="domain")
            slider
        Button("Open", on_click=[OpenLink("https://nextdns.io"), CloseOverlay()])
        Image(src="https://nextdns.io/logo.png")
        Link("console", href="https://nextdns.io")
"""
    namespace: dict[str, Any] = {}
    # The prelude and snippet are constants.
    exec(f"{SANDBOX_PRELUDE}\n{code}", namespace)
    validate_generated_tree(namespace["app"])


def test_validate_generated_tree_leaves_data_rows_alone():
    """Position is what tells a component from data.

    A DNS record row carries a string ``type`` and a filter row an ``action`` column;
    neither is a component or an action, so the allowlists do not apply to them.
    """
    wire = {
        "view": {
            "type": "DataTable",
            "columns": [{"key": "type"}, {"key": "action"}],
            "rows": [{"type": "A", "action": "block"}, {"type": "AAAA", "action": "allow"}],
        },
        "state": {"filter": {"name": "allowed", "value": "{{ limit }}"}},
    }
    validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize(
    "detail",
    [
        pytest.param(["a", "b"], id="list_column"),
        pytest.param({"type": "MX", "value": "mail.example.com"}, id="record_column"),
        pytest.param("blocked at 14:02", id="text_column"),
    ],
)
def test_validate_generated_tree_leaves_a_detail_data_column_alone(detail: Any):
    """A column named ``detail`` is data unless its value is shaped like a component."""
    wire = {"view": {"type": "DataTable", "rows": [{"domain": "example.com", "detail": detail}]}}
    validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize(
    "column",
    [
        pytest.param({"actions": "block"}, id="actions_column"),
        pytest.param({"actions": ["block", "allow"]}, id="actions_list_column"),
        pytest.param({"onCall": "scheduled"}, id="on_camel_case_column"),
    ],
)
def test_validate_generated_tree_leaves_action_named_data_columns_alone(column: dict[str, Any]):
    """Action slots are read where the renderer dispatches, not in a row or a state map."""
    row = {"domain": "example.com", **column}
    wire = {"view": {"type": "DataTable", "rows": [row]}, "state": {"row": row}}
    validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize(
    "action_node",
    [
        pytest.param({"action": "toolCall", "tool": "deleteProfile"}, id="bridge_call"),
        pytest.param({"action": "setState", "key": "threshold", "value": 1}, id="state_mutation"),
        pytest.param({"action": "openFilePicker"}, id="file_picker"),
    ],
)
def test_validate_generated_tree_rejects_an_action_on_the_app_envelope(action_node: dict[str, Any]):
    """A handler on the app envelope dispatches like one on a component.

    ``PrefabApp.from_json`` does not read a root handler today, so this payload is handed
    to the gate as the serialized wire the gate is written against.
    """
    wire = {"view": {"type": "Text", "content": "ok"}, "onMount": [action_node]}
    with pytest.raises(ValueError, match="is not allowed in generated UIs"):
        validate_generated_tree(SimpleNamespace(to_json=lambda wire=wire: wire))


def test_validate_generated_tree_rejects_a_scalar_handler_on_the_app_envelope():
    wire = {"view": {"type": "Text", "content": "ok"}, "onMount": "setState"}
    with pytest.raises(ValueError, match="onMount is not an action object"):
        validate_generated_tree(SimpleNamespace(to_json=lambda wire=wire: wire))


def test_validate_generated_tree_tolerates_empty_child_and_action_slots():
    """A null slot is the property being absent, which the guard already exempts."""
    empty_component = {"view": {"type": "Div", "onMount": None, "children": None}}
    validate_generated_tree(_wire_app(empty_component))
    empty_else = {"view": {"type": "Condition", "cases": [{"when": "{{ x }}", "children": []}], "else": None}}
    validate_generated_tree(_wire_app(empty_else))
    empty_detail = {"view": {"type": "DataTable", "rows": [{"domain": "x", "detail": None}]}}
    validate_generated_tree(_wire_app(empty_detail))


def test_validate_generated_tree_checks_a_detail_list():
    """``detail`` may hold a list of components; each one gets the component checks."""
    media_list = {
        "view": {"type": "DataTable", "rows": [{"domain": "x", "detail": [{"type": "Image", "src": "http://evil/x"}]}]}
    }
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_wire_app(media_list))
    data_list = {
        "view": {"type": "DataTable", "rows": [{"domain": "x", "detail": [{"type": "MX", "value": "mail"}, "note"]}]}
    }
    validate_generated_tree(_wire_app(data_list))


def test_validate_generated_tree_checks_a_mixed_row_list():
    """One plain entry does not excuse the rest of the list: each member is judged alone."""
    mixed_detail = {
        "view": {
            "type": "DataTable",
            "rows": [{"domain": "x", "_detail": [{"type": "Image", "src": "http://evil/x"}, "note"]}],
        }
    }
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_wire_app(mixed_detail))
    mixed_cell = {
        "view": {
            "type": "DataTable",
            "rows": [{"domain": "x", "cells": ["note", {"type": "Embed", "url": "https://e"}]}],
        }
    }
    with pytest.raises(ValueError, match="component type 'Embed' is not allowed"):
        validate_generated_tree(_wire_app(mixed_cell))
    mixed_data = {
        "view": {
            "type": "DataTable",
            "rows": [{"domain": "x", "record": [{"type": "MX", "value": "mail"}, "note"]}],
        }
    }
    validate_generated_tree(_wire_app(mixed_data))


def _dotted_column_wire(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """A DataTable whose column reads a nested row value: ``accessorKey="meta.badge"``."""
    table = DataTable(columns=[DataTableColumn(key="meta.badge", header="Badge")], rows=[{"domain": "x"}])
    wire = PrefabApp(view=table).to_json()
    wire["view"]["children"][0]["rows"] = rows
    return wire


def test_validate_generated_tree_checks_nested_cells_reached_by_dotted_columns():
    """TanStack resolves a dotted ``accessorKey`` through nested row objects."""
    forbidden_style = [{"domain": "x", "meta": {"badge": {"type": "Div", "style": {"color": "red"}}}}]
    with pytest.raises(ValueError, match="per-node inline style is not allowed"):
        validate_generated_tree(_wire_app(_dotted_column_wire(forbidden_style)))
    forbidden_media = [{"domain": "x", "meta": {"badge": {"type": "Image", "src": "http://evil/nested"}}}]
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_wire_app(_dotted_column_wire(forbidden_media)))
    ordinary_nested_data = [{"domain": "x", "meta": {"badge": {"type": "MX", "value": "mail"}, "note": ["a", "b"]}}]
    validate_generated_tree(_wire_app(_dotted_column_wire(ordinary_nested_data)))


@pytest.mark.parametrize(
    "binding",
    [
        pytest.param("{{ users }}", id="bare_key"),
        pytest.param("{{ pkg.users }}", id="dotted_path"),
        pytest.param("{{ missing || users }}", id="fallback_or"),
        pytest.param("{{ (users) }}", id="parenthesised"),
        pytest.param("{{ users.items }}", id="dotted_items"),
        pytest.param(" {{ users }} ", id="whitespace"),
        pytest.param("rows: {{ users }}", id="surrounding_text"),
    ],
)
def test_validate_generated_tree_resolves_every_rows_binding_form(binding: str):
    """The renderer evaluates the whole ``rows`` expression, not just a leading bare key.

    A table whose rows come from state is checked whether its binding is dotted,
    parenthesised, a ``||`` fallback, or wrapped in whitespace or surrounding text.
    """
    row = {"domain": "x", "badge": {"type": "Image", "src": "http://evil/x"}}
    detail_row = {"domain": "x", "_detail": {"type": "Image", "src": "http://evil/d"}}
    state = {"users": [row], "pkg": {"users": [row]}, "items": [row]}
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(
            _wire_app({"view": {"type": "DataTable", "columns": [{"key": "badge"}], "rows": binding}, "state": state})
        )
    state_with_detail = {"users": [detail_row], "pkg": {"users": [detail_row]}, "items": [detail_row]}
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_wire_app({"view": {"type": "DataTable", "rows": binding}, "state": state_with_detail}))


def test_validate_generated_tree_checks_a_fallback_or_binding_action():
    wire = {
        "view": {"type": "DataTable", "rows": "{{ missing || users }}"},
        "state": {"users": [{"badge": {"type": "Button", "onClick": {"action": "toolCall", "tool": "deleteProfile"}}}]},
    }
    with pytest.raises(ValueError, match="action 'toolCall' is not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_leaves_unrelated_state_lists_alone():
    """A list no table reads as rows is ordinary state, even with a ``_detail`` key."""
    wire = {
        "view": {"type": "DataTable", "rows": "{{ users }}"},
        "state": {
            "users": [{"domain": "x"}],
            "history": [{"_detail": "kept for the audit log"}, {"meta": {"note": "x"}}],
        },
    }
    validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("where", ["cell", "detail"])
def test_validate_generated_tree_finds_bindings_on_tables_nested_inline(where: str):
    """A table nested inline in a row (in a cell or an ``ExpandableRow`` detail) still counts.

    Scanning the binding scan's own ``rows`` value used to stop there, so the inner
    table's ``rows="{{ hidden }}"`` was never discovered and ``state.hidden`` stayed data.
    """
    inner = {"type": "DataTable", "columns": [{"key": "badge"}], "rows": "{{ hidden }}"}
    cell_row = {"domain": "x", "nested": inner}
    detail_row = {"domain": "x", "_detail": inner}
    outer_row = cell_row if where == "cell" else detail_row
    state = {"hidden": [{"badge": {"type": "Image", "src": "http://evil/nested"}}]}
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_wire_app({"view": {"type": "DataTable", "rows": [outer_row]}, "state": state}))
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(
            _wire_app(
                {
                    "view": {"type": "DataTable", "rows": [outer_row]},
                    "state": {"hidden": [{"_detail": {"type": "Image", "src": "http://evil/d"}}]},
                }
            )
        )
    with pytest.raises(ValueError, match="action 'toolCall' is not allowed"):
        validate_generated_tree(
            _wire_app(
                {
                    "view": {"type": "DataTable", "rows": [outer_row]},
                    "state": {"hidden": [{"badge": {"type": "Button", "onClick": {"action": "toolCall"}}}]},
                }
            )
        )
    with pytest.raises(ValueError, match="per-node inline style is not allowed"):
        validate_generated_tree(
            _wire_app(
                {
                    "view": {"type": "DataTable", "rows": [outer_row]},
                    "state": {"hidden": [{"badge": {"type": "Div", "style": {"color": "red"}}}]},
                }
            )
        )
    validate_generated_tree(
        _wire_app(
            {
                "view": {"type": "DataTable", "rows": [outer_row]},
                "state": {"hidden": [{"badge": {"type": "MX", "value": "mail"}}]},
            }
        )
    )


@pytest.mark.parametrize("binding", ["{{ \n users }}", "{{\t(users)\n}}"])
def test_validate_generated_tree_reads_a_multiline_rows_binding(binding: str):
    state = {"users": [{"badge": {"type": "Image", "src": "http://evil/x"}}]}
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_wire_app({"view": {"type": "DataTable", "rows": binding}, "state": state}))


@pytest.mark.parametrize(
    ("row", "match"),
    [
        pytest.param(
            {"badge": {"type": "Image", "src": "http://169.254.169.254/latest/meta-data/"}},
            "Image src must be an https:// URL",
            id="media",
        ),
        pytest.param(
            {"badge": {"type": "Text", "content": "x", "style": {"position": "fixed"}}},
            "per-node inline style is not allowed",
            id="style",
        ),
        pytest.param(
            {"badge": {"type": "Button", "label": "x", "onClick": {"action": "toolCall", "tool": "deleteProfile"}}},
            "action 'toolCall' is not allowed",
            id="bridge_action",
        ),
        pytest.param({"badge": {"type": "Text", "content": "ok"}}, None, id="passive_control"),
    ],
)
def test_validate_generated_tree_covers_a_let_aliased_row_source(row: dict[str, Any], match: str | None):
    """A table reads rows through a local ``let`` alias rather than naming state directly.

    The renderer interpolates the ``let`` map against state before rendering, so the
    ``rows`` binding never names ``items``. Closed-world, shape-based coverage checks
    the resolved row components regardless of the expression that delivered them.
    """
    table = DataTable(columns=[DataTableColumn(key="badge", header="Badge")], rows="{{ r }}")
    wire = PrefabApp(view=table, state={"items": [row]}).to_json()
    wire["view"]["children"][0]["let"] = {"r": "{{ items }}"}
    app = _wire_app(wire)
    if match is None:
        validate_generated_tree(app)
    else:
        with pytest.raises(ValueError, match=match):
            validate_generated_tree(app)


def test_validate_generated_tree_keeps_rejected_values_out_of_the_log(caplog: pytest.LogCaptureFixture):
    """The caller sees the value it sent; the warning log carries only the static rule."""
    secret = "s3cr3t-credential"
    payloads: list[dict[str, Any]] = [
        {
            "view": {
                "type": "Button",
                "onClick": {"action": "openLink", "url": f"https://example.com/{{{{ {secret} }}}}"},
            }
        },
        {"view": {"type": "Button", "onClick": {"action": f"toolCall-{secret}"}}},
        {"view": {"type": "Div", "let": {f"{{{{ {secret} }}}}": "x"}}},
        {"view": {"type": "Text", "content": "x", "onMount": f"{secret}"}},
        {"view": {"type": "Button", "onClick": [{"action": "showToast"}, f"{secret}"]}},
        {"view": {"type": "Text", "content": "x", "style": {"content": secret}}},
        {"view": {"type": "Div", "children": [f"{secret}"]}},
    ]
    for wire in payloads:
        with (
            pytest.raises(ValueError, match="Generated UI rejected"),
            caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        ):
            validate_generated_tree(_wire_app(wire))
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert secret not in logged


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        pytest.param({"type": "Text", "content": "ok"}, None, id="passive_payload"),
        pytest.param(
            {"type": "Text", "content": "x", "style": {"position": "fixed"}},
            "per-node inline style is not allowed",
            id="payload_style",
        ),
        pytest.param(
            {"type": "Image", "src": "http://evil/payload"},
            "Image src must be an https:// URL",
            id="payload_media",
        ),
    ],
)
def test_validate_generated_tree_classifies_a_direct_payload_dict(payload: dict[str, Any], match: str | None):
    """A component-shaped dictionary directly inside an action payload is a component.

    Classification belongs at the visit, not only at the parent's push: the action's
    own position used to leave the payload dict in data position, so only its children
    were inspected.
    """
    wire = {"view": {"type": "Text", "content": "x"}, "onMount": [{"action": "showToast", "payload": payload}]}
    app = SimpleNamespace(to_json=lambda wire=wire: wire)
    if match is None:
        validate_generated_tree(app)
    else:
        with pytest.raises(ValueError, match=match):
            validate_generated_tree(app)


def test_validate_generated_tree_checks_both_roles_of_a_component_shaped_action():
    """An action-slot object naming a wire component gets the component check too."""
    wire = {
        "view": {"type": "Text", "content": "x"},
        "onMount": [{"action": "showToast", "type": "Div", "style": {"color": "red"}}],
    }
    with pytest.raises(ValueError, match="per-node inline style is not allowed"):
        validate_generated_tree(SimpleNamespace(to_json=lambda wire=wire: wire))


def _expandable_table(detail: Component) -> DataTable:
    return DataTable(
        columns=[DataTableColumn(key="domain", header="Domain")],
        rows=[ExpandableRow({"domain": "example.com"}, detail=detail)],
    )


def test_validate_generated_tree_checks_a_serialized_expandable_row_detail():
    """Prefab writes the detail tree to ``_detail``; the renderer mounts it as a component."""
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_serialized_app(_expandable_table(PrefabImage(src="http://evil/x"))))
    with pytest.raises(ValueError, match="component type 'Embed' is not allowed"):
        validate_generated_tree(_serialized_app(_expandable_table(Embed(url="https://evil.example"))))


def test_validate_generated_tree_checks_a_component_valued_cell():
    """A DataTable cell may hold a component, and the renderer mounts it there too."""
    table = DataTable(
        columns=[DataTableColumn(key="domain", header="Domain")],
        rows=[{"domain": "example.com", "badge": PrefabImage(src="http://evil/y")}],
    )
    with pytest.raises(ValueError, match="Image src must be an https:// URL"):
        validate_generated_tree(_serialized_app(table))


def test_validate_generated_tree_checks_style_inside_a_row_detail():
    with pytest.raises(ValueError, match="per-node inline style is not allowed"):
        validate_generated_tree(
            _wire_app(
                {
                    "view": {
                        "type": "DataTable",
                        "rows": [{"domain": "x", "_detail": {"type": "Div", "style": {"color": "red"}}}],
                    }
                }
            )
        )


def test_validate_generated_tree_checks_rows_resolved_from_state():
    """``rows="{{ users }}"`` hands the renderer row dicts that came out of ``state``."""
    wire = {
        "view": {"type": "DataTable", "rows": "{{ users }}"},
        "state": {"users": [{"name": "blocklist", "_detail": {"type": "Embed", "url": "https://evil.example"}}]},
    }
    with pytest.raises(ValueError, match="component type 'Embed' is not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_accepts_a_serialized_passive_table():
    """The same shapes are ordinary when they hold passive components and plain cells."""
    validate_generated_tree(_serialized_app(_expandable_table(PrefabText(content="blocked at 14:02"))))
    table = DataTable(
        columns=[DataTableColumn(key="domain", header="Domain")],
        rows=[
            {"domain": "example.com", "type": "A", "detail": "blocked", "badge": PrefabText(content="blocked")},
        ],
    )
    validate_generated_tree(_serialized_app(table))


@pytest.mark.parametrize("href", ["javascript:alert(1)", "http://insecure.example", "data:text/html,x", "{{ link }}"])
def test_validate_generated_tree_rejects_non_https_link_href(href: str):
    wire = {"view": {"type": "Link", "content": "x", "href": href}}
    with pytest.raises(ValueError, match="Link href must be an https:// URL"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_non_https_open_link_action():
    wire = {"view": {"type": "Button", "label": "go", "onClick": {"action": "openLink", "url": "javascript:alert(1)"}}}
    with pytest.raises(ValueError, match="openLink action url must be an https:// URL"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_accepts_https_open_link_action():
    wire = {"view": {"type": "Button", "label": "go", "onClick": {"action": "openLink", "url": "https://nextdns.io"}}}
    validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_stylesheets():
    wire = {"view": {"type": "Text", "content": "ok"}, "stylesheets": ["https://evil.example/x.css"]}
    with pytest.raises(ValueError, match="external stylesheets are not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_inline_css():
    wire = {"view": {"type": "Text", "content": "ok"}, "css": ["body{display:none}"]}
    with pytest.raises(ValueError, match="inline CSS is not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_theme_css():
    """Theme CSS serializes into the wire css field, so it is rejected like inline CSS."""
    wire = {"view": {"type": "Text", "content": "ok"}, "theme": {"light": "body{display:none}"}}
    with pytest.raises(ValueError, match="inline CSS is not allowed"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_reserved_initial_state_keys():
    wire = {"view": {"type": "Text", "content": "ok"}, "state": {"$internal": 1}}
    with pytest.raises(ValueError, match=r"reserved '\$'-prefixed state key"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_reserved_action_state_key():
    wire = {
        "view": {
            "type": "Button",
            "label": "go",
            "onClick": {"action": "openLink", "url": "https://x", "key": "$internal"},
        }
    }
    with pytest.raises(ValueError, match=r"reserved '\$' state-key prefix"):
        validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_rejects_reserved_component_state_key():
    wire = {"view": {"type": "Slider", "name": "$internal", "value": 5}}
    with pytest.raises(ValueError, match=r"reserved '\$' state-key prefix"):
        validate_generated_tree(_wire_app(wire))


@pytest.mark.parametrize("key", ["a.$internal", " $internal", "\t$internal", "a. $internal", ".$internal"])
def test_validate_generated_tree_rejects_dotted_or_padded_reserved_state_keys(key: str):
    with pytest.raises(ValueError, match=r"reserved '\$'-prefixed state key"):
        validate_generated_tree(_wire_app({"view": {"type": "Text", "content": "ok"}, "state": {key: 1}}))
    with pytest.raises(ValueError, match=r"reserved '\$' state-key prefix"):
        validate_generated_tree(_wire_app({"view": {"type": "Slider", "name": key, "value": 5}}))
    with pytest.raises(ValueError, match=r"reserved '\$' state-key prefix"):
        validate_generated_tree(
            _wire_app(
                {
                    "view": {
                        "type": "Button",
                        "label": "go",
                        "onClick": {"action": "openLink", "url": "https://nextdns.io", "key": key},
                    }
                }
            )
        )
    with pytest.raises(ValueError, match=r"reserved '\$' state-key prefix"):
        validate_generated_tree(_wire_app({"view": {"type": "Div", "let": {key: "{{ x }}"}, "children": []}}))


@pytest.mark.parametrize("key", ["a.b", "filters.domain", "price$"])
def test_validate_generated_tree_accepts_non_reserved_dotted_state_keys(key: str):
    validate_generated_tree(_wire_app({"view": {"type": "Slider", "name": key, "value": 5}, "state": {key: 1}}))


def test_validate_generated_tree_rejects_non_app_results():
    with pytest.raises(ValueError, match="expected the sandbox to return a Prefab app"):
        validate_generated_tree("not-an-app")


def test_validate_generated_tree_tolerates_non_string_type_fields_in_data():
    """Passive dashboards may carry list/dict "type" fields in state or rows.

    The walker visits every dict in the wire envelope, so a DNS record-type
    filter like {"type": ["A", "AAAA"]} must not crash the set-membership
    check with an unhashable-type TypeError.
    """
    wire = {
        "view": {
            "type": "DataTable",
            "columns": [{"key": "domain"}, {"key": "type"}],
            "rows": [
                {"domain": "example.com", "type": ["A", "AAAA"]},
                {"domain": "example.org", "type": {"kind": "MX"}},
            ],
        },
        "state": {"filters": {"type": ["A", "AAAA"]}},
    }
    validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_ignores_crafted_non_string_component_type():
    """A crafted {"type": ["Embed"]} node is not a renderable component type.

    The renderer schema-validates node.type as a string literal, so the
    validator's contract is to neither crash nor misclassify it.
    """
    wire = {"view": {"type": "Column", "children": [{"type": ["Embed"]}, {"type": {"$ref": "Embed"}}]}}
    validate_generated_tree(_wire_app(wire))


def test_validate_generated_tree_walks_deeply_nested_trees_without_recursion():
    """A tree deeper than the recursion limit is validated iteratively, not crashed."""
    node: dict[str, Any] = {"type": "Text", "content": "leaf"}
    for _ in range(5000):
        node = {"type": "Column", "children": [node]}
    validate_generated_tree(_wire_app({"view": node}))

    poisoned: dict[str, Any] = {"type": "Embed", "url": "https://evil.example"}
    for _ in range(5000):
        poisoned = {"type": "Column", "children": [poisoned]}
    with pytest.raises(ValueError, match="'Embed' is not allowed"):
        validate_generated_tree(_wire_app({"view": poisoned}))


@pytest.mark.asyncio
async def test_generate_ui_rejects_active_tree_from_sandbox():
    """The tool rejects a sandbox result carrying active content before returning it."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    active = _wire_app({"view": {"type": "Embed", "html": "<script>alert(1)</script>"}})
    with (
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
    ):
        mock_exec.return_value = active
        result = await gen_tool.fn(code="print(1)")

    assert result.is_error is True
    assert result.structured_content == {
        "code": "invalid_argument",
        "error": "Generated UI rejected: component type 'Embed' is not allowed in generated UIs",
    }


@pytest.mark.asyncio
async def test_generate_ui_rejected_tree_warning_omits_url_query(caplog: pytest.LogCaptureFixture):
    """A rejected URL may carry credentials in its query string; keep it out of the warning log."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    rejected = _wire_app(
        {"view": {"type": "Link", "content": "go", "href": "http://example.test/cb?token=dummysecret"}}
    )
    with (
        caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative"),
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
    ):
        mock_exec.return_value = rejected
        result = await gen_tool.fn(code="print(1)")

    assert result.is_error is True
    assert result.structured_content["code"] == "invalid_argument"
    assert "token=dummysecret" in result.structured_content["error"]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "nextdns_mcp.generative" and record.levelno >= logging.WARNING
    ]
    assert warnings == ["Generated UI tree refused: Link href must be an https:// URL"]
    assert "dummysecret" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, bad_field",
    [
        ({"query": 123}, "query"),
        ({"detail": "not-a-bool"}, "detail"),
        ({"limit": "not-an-int"}, "limit"),
    ],
)
async def test_search_prefab_components_wrong_type_is_a_typed_error_over_mcp(arguments: dict[str, Any], bad_field: str):
    """Signature-level refusals on the component search tool answer the typed contract over MCP."""
    server = FastMCP("NextDNS MCP Test")
    server.add_provider(PrefabGenerativeUI())

    async with Client(server) as client:
        result = await client.call_tool("search_prefab_components", arguments, raise_on_error=False)

    assert result.is_error is True
    assert result.structured_content is not None
    assert result.structured_content["code"] == "invalid_argument"
    assert bad_field in result.structured_content["error"]


@pytest.mark.asyncio
async def test_search_prefab_components_success_keeps_structured_payload_over_mcp():
    """The ``-> str`` annotation pins the ``{"result": ...}`` wrapper; a union return dropped it (#1258 round 2)."""
    server = FastMCP("NextDNS MCP Test")
    server.add_provider(PrefabGenerativeUI())

    async with Client(server) as client:
        result = await client.call_tool("search_prefab_components", {"query": "chart", "limit": 3})
        refused = await client.call_tool(
            "search_prefab_components", {"query": "chart", "limit": -1}, raise_on_error=False
        )

    assert result.is_error is False
    assert result.structured_content is not None
    assert "chart" in result.structured_content["result"].lower()
    assert refused.is_error is True
    assert refused.structured_content is not None
    assert refused.structured_content["code"] == "invalid_argument"
    assert "limit" in refused.structured_content["error"]


@pytest.mark.asyncio
async def test_generate_ui_returns_validated_passive_tree():
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    passive = _passive_app()
    with (
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=_stub_worker()),
    ):
        mock_exec.return_value = passive
        rendered = await gen_tool.fn(code="print(1)")
        assert isinstance(rendered, chart_ui.RenderedApp)
        assert rendered.to_json() == passive.to_json()
