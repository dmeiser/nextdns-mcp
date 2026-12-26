"""Single-pass AST pre-sandbox checks for generated Prefab code (ADR 0002).

Checks chart placement inside Tab/TabsTrigger across variable references,
walrus expressions, tuple unpacking, and transitive ``parent=`` bindings;
rejects disallowed Prefab imports/calls with policy hints; and catches unknown
component keyword arguments with ``difflib`` suggestions before execution.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import ast
import difflib
from collections.abc import Iterator

from .components import (
    BANNED_WIRE_PROPS,
    CHART_COMPONENT_NAMES,
    DISALLOWED_ACTION_IMPORTS,
    DISALLOWED_IMPORT_NAMES,
    TAB_COMPONENT_NAMES,
    allowed_python_kwargs,
)

_CHART_NAMES = frozenset(CHART_COMPONENT_NAMES)
_TAB_NAMES = TAB_COMPONENT_NAMES

_DISALLOWED_HINT_ACTION = (
    "server tool callbacks and external fetches are disabled in generated UIs; "
    "fetch data first with plain JSON tools and pass it via `data`, "
    "and use `SetState`/`ToggleState` for local state"
)
_DISALLOWED_HINT_COMPONENT = (
    "this component is disallowed in generated UIs; use allowed passive components "
    "such as `Card`, `Text`, `Metric`, `DataTable`, or `Link` (https:// only)"
)


def _unwrap_named(node: ast.AST) -> ast.AST:
    while isinstance(node, ast.NamedExpr):
        node = node.value
    return node


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id
    return None


def _is_syntax_nesting_overflow(exc: RecursionError | MemoryError) -> bool:
    return isinstance(exc, RecursionError) or "Parser stack overflowed" in str(exc)


def _target_names(target: ast.AST) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _target_names(elt)
    elif isinstance(target, ast.Starred):
        yield from _target_names(target.value)


def _is_tab_expr(node: ast.AST, tab_names: set[str]) -> bool:
    unwrapped = _unwrap_named(node)
    if isinstance(unwrapped, ast.Name):
        return unwrapped.id in tab_names
    name = _call_name(unwrapped)
    if name in _TAB_NAMES:
        return True
    if isinstance(unwrapped, ast.Call):
        return any(kw.arg == "parent" and _is_tab_expr(kw.value, tab_names) for kw in unwrapped.keywords)
    return False


def _record_target_taint(target: ast.AST, value: ast.AST, tab_names: set[str]) -> None:
    if isinstance(value, (ast.Tuple, ast.List)) and isinstance(target, (ast.Tuple, ast.List)):
        for tgt_elt, val_elt in zip(target.elts, value.elts, strict=False):
            _record_target_taint(tgt_elt, val_elt, tab_names)
        return
    if _is_tab_expr(value, tab_names):
        tab_names.update(_target_names(target))
    else:
        for name in _target_names(target):
            tab_names.discard(name)


def _disallowed_reason(name: str) -> str:
    hint = _DISALLOWED_HINT_ACTION if name in DISALLOWED_ACTION_IMPORTS else _DISALLOWED_HINT_COMPONENT
    return f"'{name}' is not allowed in generated UIs: {hint}"


def _check_import(node: ast.Import | ast.ImportFrom) -> None:
    if isinstance(node, ast.ImportFrom):
        mod = node.module or ""
        if mod == "prefab_ui" or mod.startswith("prefab_ui."):
            for alias in node.names:
                if alias.name in DISALLOWED_IMPORT_NAMES:
                    raise ValueError(_disallowed_reason(alias.name))
        return
    for alias in node.names:
        tail = alias.name.rsplit(".", 1)[-1]
        if alias.name.startswith("prefab_ui.") and tail in DISALLOWED_IMPORT_NAMES:
            raise ValueError(_disallowed_reason(tail))


def _check_call_policy(node: ast.Call, callee: str, kwargs_map: dict[str, frozenset[str]]) -> None:
    has_result_key = any(kw.arg == "result_key" for kw in node.keywords)
    if callee in DISALLOWED_IMPORT_NAMES:
        if has_result_key:
            raise ValueError(
                f"{_disallowed_reason(callee)} (note: `result_key` is a silent no-op in prefab-ui 0.21.1; "
                "use `on_success=SetState(...)` on curated apps)"
            )
        raise ValueError(_disallowed_reason(callee))
    allowed = kwargs_map.get(callee)
    if allowed is None:
        return
    for kw in node.keywords:
        if kw.arg is None or kw.arg in allowed:
            continue
        if kw.arg == "result_key":
            raise ValueError(
                f"{callee} got unknown keyword 'result_key'; `result_key` is a silent no-op in "
                "prefab-ui 0.21.1 — use `on_success=SetState(...)`"
            )
        if kw.arg in BANNED_WIRE_PROPS:
            raise ValueError(f"{callee} property '{kw.arg}' is not allowed in generated UIs")
        matches = difflib.get_close_matches(kw.arg, sorted(allowed), n=1, cutoff=0.5)
        suggestion = f"; did you mean '{matches[0]}'?" if matches else ""
        raise ValueError(f"{callee} got unknown keyword '{kw.arg}'{suggestion}")


def _tab_placement_error() -> ValueError:
    tab_names = " or ".join(sorted(_TAB_NAMES))
    return ValueError(
        f"Recharts chart components ({', '.join(CHART_COMPONENT_NAMES)}) cannot be placed "
        f"inside {tab_names} components because tab panels initialize with 0px width, causing charts to "
        "render completely invisible. Place the chart outside of Tabs in a Column, Row, Card, or Grid."
    )


def _handle_with(
    current: ast.With | ast.AsyncWith,
    inside_tab: bool,
    tab_names: set[str],
    stack: list[tuple[ast.AST, bool]],
) -> None:
    body_tab = inside_tab
    for item in current.items:
        stack.append((item.context_expr, inside_tab))
        if item.optional_vars is not None:
            _record_target_taint(item.optional_vars, item.context_expr, tab_names)
        if _is_tab_expr(item.context_expr, tab_names):
            body_tab = True
    stack.extend((stmt, body_tab) for stmt in reversed(current.body))


def _handle_call(
    current: ast.Call,
    inside_tab: bool,
    tab_names: set[str],
    kwargs_map: dict[str, frozenset[str]],
    stack: list[tuple[ast.AST, bool]],
) -> None:
    callee = _call_name(current)
    if callee is not None:
        _check_call_policy(current, callee, kwargs_map)
        has_tab_parent = any(kw.arg == "parent" and _is_tab_expr(kw.value, tab_names) for kw in current.keywords)
        if callee in _CHART_NAMES and (inside_tab or has_tab_parent):
            raise _tab_placement_error()
    child_tab = inside_tab or _is_tab_expr(current, tab_names)
    stack.append((current.func, inside_tab))
    stack.extend((arg, child_tab) for arg in reversed(current.args))
    stack.extend((kw.value, child_tab) for kw in reversed(current.keywords))


def _walk_statement_or_expr(
    node: ast.AST, in_tab: bool, tab_names: set[str], kwargs_map: dict[str, frozenset[str]]
) -> None:
    stack: list[tuple[ast.AST, bool]] = [(node, in_tab)]
    while stack:
        current, inside_tab = stack.pop()
        if isinstance(current, (ast.Import, ast.ImportFrom)):
            _check_import(current)
        elif isinstance(current, ast.Assign):
            stack.append((current.value, inside_tab))
            for tgt in current.targets:
                _record_target_taint(tgt, current.value, tab_names)
        elif isinstance(current, (ast.AnnAssign, ast.NamedExpr)) and current.value is not None:
            stack.append((current.value, inside_tab))
            _record_target_taint(current.target, current.value, tab_names)
        elif isinstance(current, (ast.With, ast.AsyncWith)):
            _handle_with(current, inside_tab, tab_names, stack)
        elif isinstance(current, ast.Call):
            _handle_call(current, inside_tab, tab_names, kwargs_map, stack)
        else:
            stack.extend((child, inside_tab) for child in reversed(list(ast.iter_child_nodes(current))))


def validate_code(code: str) -> None:
    """Run all single-pass pre-sandbox AST checks on generated Prefab code."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return
    except (RecursionError, MemoryError) as exc:
        if _is_syntax_nesting_overflow(exc):
            raise ValueError("code exceeds maximum syntax nesting depth") from exc
        raise
    _walk_statement_or_expr(tree, False, set(), allowed_python_kwargs())
