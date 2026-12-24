"""Closed wire-tree and JSON-input validation for generative UI (ADR 0002).

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, NoReturn

from ...constants import json_wire_bytes, sanitize_template_text
from .code_checks import validate_code
from .components import (
    ALL_RENDERER_COMPONENT_TYPES,
    ALLOWED_COMPONENT_TYPES,
    ALLOWED_WIRE_ACTIONS,
    BANNED_WIRE_PROPS,
    LOCAL_STATE_ACTIONS,
    allowed_action_wire_props,
    allowed_theme_css,
    allowed_wire_props,
    chart_series_wire_props,
    datatable_column_wire_props,
)

# Preserves the established logger name used by security audit/log assertions.
logger = logging.getLogger("nextdns_mcp.generative")

MAX_CODE_BYTES = 32 * 1024
MAX_DATA_BYTES = 128 * 1024
MAX_JSON_DEPTH = 100

_ENVELOPE_KEYS = frozenset({"$prefab", "view", "state", "css", "mode"})
_ALLOWED_MODES = frozenset({"light", "dark"})
_PREFAB_PROTOCOL = {"version": "0.3"}
_COMPONENT_CHILD_KEYS = ("children", "else")
_CONDITION_CASE_KEYS = frozenset({"when", "children"})
_CLASS_PROP_KEYS = frozenset(
    {
        "cssClass",
        "css_class",
        "cellClass",
        "cell_class",
        "headerClass",
        "header_class",
        "indicatorClass",
        "indicator_class",
        "handleClass",
        "handle_class",
    }
)
_CHART_COLOR_KEYS = frozenset(
    {"color", "increaseColor", "increase_color", "decreaseColor", "decrease_color", "totalColor", "total_color"}
)
_CHART_ID_KEYS = frozenset(
    {
        "dataKey",
        "data_key",
        "xAxis",
        "x_axis",
        "yAxis",
        "y_axis",
        "zAxis",
        "z_axis",
        "nameKey",
        "name_key",
        "axisKey",
        "axis_key",
        "totalKey",
        "total_key",
    }
)
_SLICE_CHART_TYPES = frozenset({"PieChart", "RadialChart"})
_CHART_TYPES = frozenset(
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
_INTERPOLATION_MARKERS = ("{{", "}}")
_CLASS_TOKEN_RE = re.compile(r"^[A-Za-z0-9_:\-\[\]/%.\s]{0,500}$")
_STATE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_CHART_COLOR_RE = re.compile(r"^(?:#[0-9a-fA-F]{6}|var\(--chart-[1-5]\))$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_SLICE_LABEL_RE = re.compile(r"^[^{};:\\\"'\n\r]{1,80}$")

_MARKDOWN_REF_DEF_RE = re.compile(
    r"^[ \t]*(?:(?:>[ \t]*)|(?:[-*+]|\d+[.)])[ \t]+)*"
    r"\[(?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])+\]:"
    r"[ \t]*(?:\r?\n[ \t]*)?(<[^>]*>|\S+)",
    re.MULTILINE,
)
_MARKDOWN_AUTOLINK_RE = re.compile(r"<([A-Za-z][A-Za-z0-9+.\-]{1,31}:[^<>\s]*|[^<>\s@]+@[^<>\s@]+)>")
_MARKDOWN_BARE_AUTOLINK_RE = re.compile(
    r"(?<![\w@./-])((?:https?|ftp)://[^\s<>)\]]+|www\.[^\s<>)\]]+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
_MARKDOWN_HTML_ATTR_RE = re.compile(r"\b(?:href|src)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", re.IGNORECASE)
_MARKDOWN_DECODE_RE = re.compile(
    r"\\([!\"#$%&'()*+,./:;<=>?@\[\]\\^`{|}~-])|&(#x[0-9a-fA-F]+|#\d+|[A-Za-z][A-Za-z0-9]+);"
)
_POS_COMPONENT, _POS_ACTION, _POS_CASE, _POS_DATA = "component", "action", "case", "data"


@dataclass(frozen=True)
class ValidatedPayload:
    """Validated ``data`` mapping paired with its single serialized JSON text."""

    data: dict[str, Any] | None
    json_text: str | None


def _reject_tree(rule: str, reason: str | None = None) -> NoReturn:
    logger.warning("Generated UI tree refused: %s", rule)
    raise ValueError(f"Generated UI rejected: {reason if reason is not None else rule}")


def byte_limit_message(measured_bytes: int, limit: int, source: str) -> str | None:
    """Return the refusal message when ``measured_bytes`` exceeds ``limit``."""
    return f"{source} exceeds maximum size of {limit} bytes" if measured_bytes > limit else None


def _require_byte_limit(text: str, limit: int, source: str) -> None:
    size = len(text.encode("utf-8"))
    msg = byte_limit_message(size, limit, source)
    if msg is not None:
        logger.warning(
            "generate_prefab_ui refused the %s argument: %d bytes exceeds the %d byte cap", source, size, limit
        )
        raise ValueError(msg)


def _reject_json_constant(name: str) -> float:
    raise ValueError(f"Invalid JSON in data parameter: {name} is not a valid JSON number")


def _has_interpolation(value: str) -> bool:
    return any(marker in value for marker in _INTERPOLATION_MARKERS)


def _is_reserved_state_key(value: Any) -> bool:
    return isinstance(value, str) and any(part.strip().startswith("$") for part in value.split("."))


def _is_action_property(key: Any) -> bool:
    return isinstance(key, str) and (key == "actions" or (len(key) > 2 and key.startswith("on") and key[2].isupper()))


def _require_https_literal(value: Any, context: str) -> None:
    if not isinstance(value, str) or _has_interpolation(value) or not value.strip().lower().startswith("https://"):
        _reject_tree(f"{context} must be a literal https:// URL")


def _check_class_tokens(value: Any, prop: str) -> None:
    if value is not None and (not isinstance(value, str) or _CLASS_TOKEN_RE.fullmatch(value) is None):
        _reject_tree(f"{prop} contains disallowed class tokens")


def _check_state_key(value: Any, context: str, *, require_static_id: bool) -> None:
    if not isinstance(value, str) or _has_interpolation(value) or _is_reserved_state_key(value):
        _reject_tree(f"{context} uses an invalid or reserved '$'-prefixed state key")
    if require_static_id and _STATE_KEY_RE.fullmatch(value) is None:
        _reject_tree(f"{context} must be a static identifier")


def check_json_limits(value: Any) -> None:
    """Iteratively check depth, cycles, and finite floats in a JSON-shaped object."""
    active: set[int] = set()
    stack: list[tuple[Any, int, bool]] = [(value, 1, False)]
    while stack:
        node, level, leaving = stack.pop()
        if leaving:
            active.discard(id(node))
            continue
        if isinstance(node, float) and not math.isfinite(node):
            raise ValueError("data contains a number JSON.parse cannot read: NaN or Infinity")
        raw = node.values() if isinstance(node, dict) else node if isinstance(node, (list, tuple)) else ()
        children = tuple(raw)
        if not children:
            continue
        if level >= MAX_JSON_DEPTH:
            raise ValueError(f"data exceeds maximum nesting depth of {MAX_JSON_DEPTH}")
        if id(node) in active:
            raise ValueError("data contains a circular reference")
        active.add(id(node))
        stack.append((node, level, True))
        stack.extend((child, level + 1, False) for child in reversed(children))


def _sanitize_value(
    dst: Any, key: Any, item: Any, level: int, stack: list[tuple[Any, Any, int, bool]], tuples: list[Any]
) -> None:
    if isinstance(item, float) and not math.isfinite(item):
        raise ValueError("data contains a number JSON.parse cannot read: NaN or Infinity")
    if isinstance(item, str):
        dst[key] = sanitize_template_text(item)
    elif isinstance(item, dict):
        child_dict: dict[str, Any] = {}
        dst[key] = child_dict
        stack.append((item, child_dict, level + 1, False))
    elif isinstance(item, (list, tuple)):
        child_list: list[Any] = [None] * len(item)
        dst[key] = child_list
        if isinstance(item, tuple):
            tuples.append((dst, key, child_list))
        stack.append((item, child_list, level + 1, False))
    else:
        dst[key] = item


def _limit_and_sanitize_data(value: dict[str, Any]) -> dict[str, Any]:
    """Single iterative pass checking depth/cycles/NaN and sanitizing string keys/values."""
    root: dict[str, Any] = {}
    active: set[int] = set()
    tuples: list[tuple[Any, Any, list[Any]]] = []
    stack: list[tuple[Any, Any, int, bool]] = [(value, root, 1, False)]
    while stack:
        src, dst, level, leaving = stack.pop()
        if leaving:
            active.discard(id(src))
            continue
        if id(src) in active:
            raise ValueError("data contains a circular reference")
        items = list(src.items()) if isinstance(src, dict) else list(enumerate(src))
        if items and level >= MAX_JSON_DEPTH:
            raise ValueError(f"data exceeds maximum nesting depth of {MAX_JSON_DEPTH}")
        active.add(id(src))
        stack.append((src, dst, level, True))
        for raw_key, item in items:
            key = sanitize_template_text(raw_key) if isinstance(raw_key, str) else raw_key
            _sanitize_value(dst, key, item, level, stack, tuples)
    for parent, key, items_list in reversed(tuples):
        if parent[key] is items_list:
            parent[key] = tuple(items_list)
    return root


def _parse_data_input(data: str | dict[str, Any] | None) -> dict[str, Any] | None:
    if data is None:
        return None
    if isinstance(data, str):
        _require_byte_limit(data, MAX_DATA_BYTES, "data")
        if not data.strip():
            return None
        try:
            parsed = json.loads(data, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in data parameter: {exc}") from exc
        except RecursionError as exc:
            raise ValueError(f"data exceeds maximum nesting depth of {MAX_JSON_DEPTH}") from exc
        if parsed is None:
            return None
        if not isinstance(parsed, dict):
            raise ValueError(f"data parameter must be a JSON object, got {type(parsed).__name__}")
        return _limit_and_sanitize_data(parsed)
    if not isinstance(data, dict):
        raise ValueError(f"data parameter must be a dict or JSON object string, got {type(data).__name__}")
    return _limit_and_sanitize_data(data)


def validated_payload(code: str, data: str | dict[str, Any] | None) -> ValidatedPayload:
    """Validate code size, AST policy checks, and data JSON/sanitization/byte caps."""
    _require_byte_limit(code, MAX_CODE_BYTES, "code")
    validate_code(code)
    parsed = _parse_data_input(data)
    if parsed is None:
        return ValidatedPayload(None, None)
    try:
        data_json = json.dumps(parsed, allow_nan=False)
    except TypeError as exc:
        raise ValueError(f"data parameter contains a non-JSON-serializable value: {exc}") from exc
    _require_byte_limit(data_json, MAX_DATA_BYTES, "data")
    return ValidatedPayload(parsed, data_json)


def wire_size_bytes(wire: dict[str, Any]) -> int:
    """Return exact compact UTF-8 byte length of a serialized wire dict."""
    return json_wire_bytes(wire)


def _decode_markdown_dest(value: str) -> str:
    return _MARKDOWN_DECODE_RE.sub(lambda m: m.group(1) if m.group(1) is not None else html.unescape(m.group(0)), value)


def _scan_inline_dest(segment: str) -> str:
    rest = segment.lstrip()
    if rest.startswith("<"):
        end = rest.find(">", 1)
        return rest[1:end] if end != -1 else rest[1:]
    depth, escaped = 0, False
    for idx, ch in enumerate(rest):
        if escaped:
            escaped = False
            if ch.isspace():
                return rest[:idx]
            continue
        if ch == "\\":
            escaped = True
            continue
        depth += 1 if ch == "(" else -1 if ch == ")" else 0
        if depth < 0 or ch.isspace():
            return rest[:idx]
    return rest


def _iter_markdown_destinations(content: str) -> Iterable[str]:
    pos = content.find("](")
    while pos != -1:
        nxt = content.find("](", pos + 2)
        yield _scan_inline_dest(content[pos + 2 :] if nxt == -1 else content[pos + 2 : nxt])
        pos = nxt
    for match in _MARKDOWN_REF_DEF_RE.finditer(content):
        raw = match.group(1)
        yield raw[1:-1] if raw.startswith("<") and raw.endswith(">") else raw
    for regex in (_MARKDOWN_AUTOLINK_RE, _MARKDOWN_BARE_AUTOLINK_RE):
        for match in regex.finditer(content):
            yield match.group(1)
    for match in _MARKDOWN_HTML_ATTR_RE.finditer(content):
        yield next(g for g in match.groups() if g is not None)


def _check_markdown(node: dict[str, Any]) -> None:
    content = node.get("content")
    if not isinstance(content, str):
        return
    if _has_interpolation(content):
        _reject_tree(
            "Markdown content uses reactive interpolation",
            "Markdown content cannot use '{{ }}'; use Text or Metric with .rx for reactive text",
        )
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    for target in _iter_markdown_destinations(normalized):
        _require_https_literal(_decode_markdown_dest(target), "Markdown target")


def _check_chart_series(series: Any, node_type: str) -> None:
    if not isinstance(series, list):
        return
    allowed_series = chart_series_wire_props()
    for item in series:
        if not isinstance(item, dict) or not set(item).issubset(allowed_series):
            _reject_tree(f"{node_type}.series contains an invalid item schema")
        dk = item.get("dataKey") if "dataKey" in item else item.get("data_key")
        if dk is not None and (not isinstance(dk, str) or _SAFE_ID_RE.fullmatch(dk) is None):
            _reject_tree(f"{node_type}.series.dataKey must be a safe identifier")
        color = item.get("color")
        if color is not None and (not isinstance(color, str) or _CHART_COLOR_RE.fullmatch(color) is None):
            _reject_tree(f"{node_type}.series.color must be #RRGGBB or var(--chart-1..5)")


def _check_slice_chart_data(node: dict[str, Any], node_type: str) -> None:
    """Slice charts must carry literal rows so every slice label is statically checkable.

    Reactive ``data`` (``Rx``/``{{ }}`` references) resolves client-side after
    validation, which would let state-carried slice labels bypass the
    delimiter-free ``_SLICE_LABEL_RE`` gate and inject CSS into the rendered
    chart; requiring a literal list closes that path.
    """
    data = node.get("data")
    if not isinstance(data, list):
        _reject_tree(
            f"{node_type} slice chart data is not a literal list",
            f"{node_type}.data must be a literal list of row dicts so slice labels can be "
            "statically checked against CSS delimiters; reactive '{{ }}' data is not allowed "
            f"on {node_type}",
        )
    name_key = node.get("nameKey") or node.get("name_key") or "name"
    for row in data:
        if (
            isinstance(row, dict)
            and isinstance(row.get(name_key), str)
            and not _SLICE_LABEL_RE.fullmatch(row[name_key])
        ):
            _reject_tree(f"{node_type} slice label contains disallowed characters")


def _check_chart_node(node: dict[str, Any], node_type: str) -> None:
    for key in _CHART_COLOR_KEYS:
        val = node.get(key)
        if val is not None and (not isinstance(val, str) or _CHART_COLOR_RE.fullmatch(val) is None):
            _reject_tree(f"{node_type}.{key} must be #RRGGBB or var(--chart-1..5)")
    for key in _CHART_ID_KEYS:
        val = node.get(key)
        if val is not None and (not isinstance(val, str) or _SAFE_ID_RE.fullmatch(val) is None):
            _reject_tree(f"{node_type}.{key} must be a safe identifier")
    _check_chart_series(node.get("series"), node_type)
    if node_type in _SLICE_CHART_TYPES:
        _check_slice_chart_data(node, node_type)


def _check_datatable_columns(node: dict[str, Any]) -> None:
    cols = node.get("columns")
    if not isinstance(cols, list):
        return
    allowed_col = datatable_column_wire_props()
    for col in cols:
        if not isinstance(col, dict) or not set(col).issubset(allowed_col):
            _reject_tree("DataTable column contains disallowed or unknown properties")
        fmt = col.get("format")
        if isinstance(fmt, str) and _has_interpolation(fmt):
            _reject_tree("DataTable column format uses reactive interpolation")
        for key in ("headerClass", "header_class", "cellClass", "cell_class"):
            _check_class_tokens(col.get(key), f"DataTable column.{key}")


def _check_component_specifics(node: dict[str, Any], node_type: str) -> None:
    if node_type == "Link" and node.get("href") is not None:
        _require_https_literal(node["href"], "Link.href")
    elif node_type == "Markdown":
        _check_markdown(node)
    elif node_type == "DataTable":
        _check_datatable_columns(node)
    elif node_type in _CHART_TYPES:
        _check_chart_node(node, node_type)


def _check_component(node: dict[str, Any]) -> None:
    node_type = node.get("type")
    if not isinstance(node_type, str) or node_type not in ALLOWED_COMPONENT_TYPES:
        _reject_tree("component type is not allowed in generated UIs", f"component type {node_type!r} is disallowed")
    allowed_props = allowed_wire_props()[node_type]
    for key in node:
        if key in BANNED_WIRE_PROPS or key not in allowed_props:
            _reject_tree("component property is not allowed", f"{node_type}.{key!r} is not allowed in generated UIs")
        if key in _CLASS_PROP_KEYS:
            _check_class_tokens(node[key], f"{node_type}.{key}")
    if "name" in node and node["name"] is not None:
        _check_state_key(node["name"], f"{node_type}.name", require_static_id=False)
    if isinstance(node.get("let"), dict):
        for binding in node["let"]:
            _check_state_key(binding, "let binding", require_static_id=False)
    _check_component_specifics(node, node_type)


def _check_action(node: dict[str, Any]) -> None:
    action = node.get("action")
    if not isinstance(action, str) or action not in ALLOWED_WIRE_ACTIONS:
        _reject_tree("action is not allowed in generated UIs", f"action {action!r} is not allowed in generated UIs")
    if not set(node).issubset(allowed_action_wire_props()[action]):
        _reject_tree("action property is not allowed", f"unexpected properties on action {action!r}")
    if action in LOCAL_STATE_ACTIONS:
        _check_state_key(node.get("key"), f"{action}.key", require_static_id=True)
    elif action == "openLink":
        _require_https_literal(node.get("url"), "openLink.url")


def _check_envelope(wire: dict[str, Any]) -> None:
    extra = set(wire) - _ENVELOPE_KEYS
    if extra:
        _reject_tree("envelope contains disallowed top-level keys", f"disallowed top-level keys: {sorted(extra)}")
    if wire.get("$prefab") != _PREFAB_PROTOCOL:
        _reject_tree("invalid $prefab protocol version")
    mode = wire.get("mode")
    if mode is not None and mode not in _ALLOWED_MODES:
        _reject_tree("invalid theme mode")
    css = wire.get("css")
    if css and (
        not isinstance(css, list) or not all(isinstance(p, str) for p in css) or tuple(css) not in allowed_theme_css()
    ):
        _reject_tree("inline CSS is not allowed in generated UIs")
    state = wire.get("state")
    if state is not None:
        if not isinstance(state, dict):
            _reject_tree("initial state must be an object")
        for key in state:
            _check_state_key(key, "initial state key", require_static_id=False)


def _push_dict_children(stack: list[tuple[Any, str]], node: dict[str, Any], position: str) -> None:
    for key, value in node.items():
        if position == _POS_COMPONENT:
            if key == "cases" and isinstance(value, list):
                stack.extend((case, _POS_CASE) for case in value)
            elif _is_action_property(key):
                if value is not None and not isinstance(value, (dict, list, tuple)):
                    _reject_tree("action property must be an action object")
                stack.append((value, _POS_ACTION))
            else:
                stack.append((value, _POS_COMPONENT if key in _COMPONENT_CHILD_KEYS else _POS_DATA))
        elif position == _POS_ACTION:
            stack.append((value, _POS_ACTION if _is_action_property(key) else _POS_DATA))
        elif position == _POS_CASE:
            stack.append((value, _POS_COMPONENT if key == "children" else _POS_DATA))
        else:
            stack.append((value, _POS_DATA))


def _visit_dict_node(stack: list[tuple[Any, str]], node: dict[str, Any], position: str) -> None:
    if "dangerouslySetInnerHTML" in node:
        _reject_tree("dangerouslySetInnerHTML is forbidden in generated UIs")
    node_type = node.get("type")
    is_comp_shaped = isinstance(node_type, str) and node_type in ALL_RENDERER_COMPONENT_TYPES
    if position in (_POS_DATA, _POS_CASE) and is_comp_shaped:
        position = _POS_COMPONENT
    if position == _POS_CASE and not set(node).issubset(_CONDITION_CASE_KEYS):
        _reject_tree("Condition case contains unexpected keys")
    if position == _POS_COMPONENT or (position == _POS_ACTION and is_comp_shaped):
        _check_component(node)
    if position == _POS_ACTION:
        _check_action(node)
    _push_dict_children(stack, node, position)


def validate_generated_tree(wire: Any) -> None:
    """Validate a serialized Prefab wire dict against the closed component/action policy."""
    if not isinstance(wire, dict):
        _reject_tree("non-app result", "generate_prefab_ui expected the sandbox to return a Prefab wire dict")
    _check_envelope(wire)
    stack: list[tuple[Any, str]] = []
    if "view" in wire:
        stack.append((wire["view"], _POS_COMPONENT))
    if "state" in wire:
        stack.append((wire["state"], _POS_DATA))
    while stack:
        node, position = stack.pop()
        if isinstance(node, dict):
            _visit_dict_node(stack, node, position)
        elif isinstance(node, (list, tuple)):
            stack.extend((child, position) for child in node)
        elif node is not None and position == _POS_COMPONENT:
            _reject_tree("every component in a generated UI must be an object")
        elif node is not None and position == _POS_ACTION:
            _reject_tree("action chain entry must be an action object")
