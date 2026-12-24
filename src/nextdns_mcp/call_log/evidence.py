"""The identity facts a verifier matches on, lifted from the FULL result.

SPDX-License-Identifier: MIT

The lossy ``result`` column can cut anywhere, so the ``evidence`` column is
the fix: the id a write created, the (id, name) pairs a list answer carried,
and the component types of a Prefab UI document. Reads the full payload
*before* any bounding, bounded by construction.
"""

from collections.abc import Iterator
from typing import Any

from ..payload import is_prefab_payload

_HEADING_OR_PARAGRAPH_TYPES = frozenset({"H1", "H2", "H3", "H4", "P"})

EVIDENCE_MAX_ITEMS = 50
EVIDENCE_MAX_ID_CHARS = 120
COMPONENT_MAX_DEPTH = 64
ACTIONS_MAX_ITEMS = 20
ACTION_MAX_CHARS = 80


def _identity_entry(node: Any) -> tuple[str, dict[str, str]] | None:
    """(full id, bounded entry) when this object carries an id; None otherwise."""
    if not isinstance(node, dict):
        return None
    identifier = node.get("id")
    if not isinstance(identifier, str) or not identifier:
        return None
    entry = {"id": identifier[:EVIDENCE_MAX_ID_CHARS]}
    if isinstance(node.get("name"), str):
        entry["name"] = node["name"][:EVIDENCE_MAX_ID_CHARS]
    return identifier, entry


def _collect_identity(current: Any, out: list[dict[str, str]], seen: set[str]) -> None:
    """Append this node's (id, name) entry when it carries a new id."""
    entry = _identity_entry(current)
    if entry is not None and entry[0] not in seen:
        seen.add(entry[0])
        out.append(entry[1])


def _push_identity_children(current: Any, depth: int, stack: list[Any]) -> None:
    """Push one container's lazy (child, depth + 1) iterator; scalars push nothing.

    Lazy so the walk stops pulling siblings the moment the evidence bound is
    reached, instead of draining a container of thousands of id-less ones.
    """
    if isinstance(current, dict):
        stack.append((value, depth + 1) for value in current.values())
    elif isinstance(current, list):
        stack.append((value, depth + 1) for value in current)


def _walk_identities(node: Any, out: list[dict[str, str]], seen: set[str]) -> None:
    """Collect (id, name) objects from a payload, bounded, without replacement.

    Iterative (no RecursionError on a deeply nested payload) and bounded by
    ``COMPONENT_MAX_DEPTH``, so a hostile or degenerate tree cannot exhaust
    the stack the way the old mutual recursion could.
    """
    stack: list[Any] = [iter([(node, 0)])]
    while stack:
        if len(out) >= EVIDENCE_MAX_ITEMS:
            break
        try:
            current, depth = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if depth > COMPONENT_MAX_DEPTH:
            continue
        _collect_identity(current, out, seen)
        _push_identity_children(current, depth, stack)


def _is_action_key(key: Any) -> bool:
    """Whether a component field holds UI actions (`onClick`, `actions`) not data."""
    if not isinstance(key, str):
        return False
    return key == "actions" or (key.startswith("on") and len(key) > 2 and key[2].isupper())


def _action_name(descriptor: Any) -> str:
    """The action name one handler descriptor carries, '' when it carries none."""
    name = descriptor.get("action") if isinstance(descriptor, dict) else None
    return name[:ACTION_MAX_CHARS] if isinstance(name, str) else ""


def _push_action_callbacks(current: dict[Any, Any], depth: int, stack: list[Iterator[tuple[Any, int]]]) -> None:
    """Follow only an action descriptor's callback fields, never its data fields.

    One lazy entry per callback, pushed in insertion order so the LIFO walk
    still visits sibling callbacks right-to-left when the name cap fills.
    """
    for key, child in current.items():
        if _is_action_key(key):
            stack.append(iter([(child, depth + 1)]))


def _push_action_items(items: list[Any], depth: int, stack: list[Iterator[tuple[Any, int]]]) -> None:
    """Push one lazy (item, depth + 1) iterator over the whole list.

    Lazy so the walk neither copies O(N^2) tail slices nor drops a distinct
    action behind 20 repeats of an earlier one: items are pulled in DFS order
    until the distinct-name bound is reached.
    """
    stack.append((item, depth + 1) for item in items)


def _descriptor_names(descriptor: dict[Any, Any]) -> list[str]:
    """The one name a descriptor carries, as a list for the caller to extend."""
    name = _action_name(descriptor)
    return [name] if name else []


def _visit_action_node(current: Any, depth: int, names: set[str], stack: list[Iterator[tuple[Any, int]]]) -> None:
    """Visit one handler value: lists fan out, descriptors name and follow callbacks."""
    if depth > COMPONENT_MAX_DEPTH:
        return
    if isinstance(current, list):
        _push_action_items(current, depth, stack)
    elif isinstance(current, dict):
        names.update(_descriptor_names(current))
        _push_action_callbacks(current, depth, stack)


def _action_names(value: Any) -> set[str]:
    """Names one handler declares, including nested Prefab callbacks.

    Prefab serializes ``on_complete=ShowToast(...)`` as an ``onComplete`` field
    inside the ``setInterval`` descriptor; stopping at the outer descriptor
    would hide the completion action from the audit row. The walk visits only
    action keys, stops at the depth cap and at the *distinct-name* output cap,
    so repeated handlers cannot hide a later different action.
    """
    names: set[str] = set()
    stack: list[Iterator[tuple[Any, int]]] = [iter([(value, 0)])]
    while stack and len(names) < ACTIONS_MAX_ITEMS:
        try:
            current, depth = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        _visit_action_node(current, depth, names, stack)
    return names


def _collect_actions(node: dict[Any, Any], actions: set[str]) -> None:
    """Add the action names declared on one component's handler keys."""
    for key, value in node.items():
        if _is_action_key(key):
            actions.update(_action_names(value))


def _walk_component_types(node: Any, types: set[str], actions: set[str]) -> None:
    """Walk the view tree iteratively, bounded by depth, for types and actions.

    Only ``view`` / ``children`` are followed, never data rows or datasets.
    """
    stack: list[tuple[Any, int]] = [(node, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > COMPONENT_MAX_DEPTH:
            continue
        _walk_component_node(current, depth, types, actions, stack)


def _walk_component_node(
    current: Any, depth: int, types: set[str], actions: set[str], stack: list[tuple[Any, int]]
) -> None:
    """One node of the component walk: lists fan out, dicts name and push children."""
    if isinstance(current, list):
        stack.extend((item, depth + 1) for item in current)
        return
    if not isinstance(current, dict):
        return
    if isinstance(current.get("type"), str):
        types.add(current["type"])
    _collect_actions(current, actions)
    _push_component_children(current, depth, stack)


def _push_case_children(cases: Any, depth: int, stack: list[tuple[Any, int]]) -> None:
    """Push rendered bodies from a ``Condition`` node's ``cases`` list."""
    if not isinstance(cases, list):
        return
    for case in cases:
        body = case.get("children") if isinstance(case, dict) else None
        if isinstance(body, (dict, list)):
            stack.append((body, depth + 1))


def _is_component_cell(value: Any) -> bool:
    """Whether a ``DataTable`` cell value is shaped like a Prefab wire component."""
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    if not isinstance(kind, str) or not kind:
        return False
    return kind in _HEADING_OR_PARAGRAPH_TYPES or (len(kind) > 1 and kind[0].isupper() and kind[1].islower())


def _push_cell_items(items: list[Any], depth: int, stack: list[tuple[Any, int]]) -> None:
    """Push components from each entry of a list-valued cell (``_detail``/``detail``/``cells``)."""
    for item in items:
        _push_cell_value(item, depth, stack)


def _push_cell_dict_values(values: Any, depth: int, stack: list[tuple[Any, int]]) -> None:
    """Push components nested under wrapper keys of a cell (dotted-column objects)."""
    for child in values:
        _push_cell_value(child, depth, stack)


def _push_cell_value(value: Any, depth: int, stack: list[tuple[Any, int]]) -> None:
    """Descend lists and wrapper dicts within a row value to component-shaped dicts."""
    if depth > COMPONENT_MAX_DEPTH:
        return
    if isinstance(value, list):
        _push_cell_items(value, depth + 1, stack)
    elif _is_component_cell(value):
        stack.append((value, depth))
    elif isinstance(value, dict):
        _push_cell_dict_values(value.values(), depth + 1, stack)


def _push_row_components(row: Any, depth: int, stack: list[tuple[Any, int]]) -> None:
    """Push component-shaped values (including ``_detail``) from one ``DataTable`` row."""
    if not isinstance(row, dict):
        return
    for val in row.values():
        _push_cell_value(val, depth + 1, stack)


def _push_table_cell_components(rows: Any, depth: int, stack: list[tuple[Any, int]]) -> None:
    """Push component-shaped values (including ``_detail``) from ``DataTable`` rows."""
    if isinstance(rows, list):
        for row in rows:
            _push_row_components(row, depth, stack)


def _push_component_children(current: dict[Any, Any], depth: int, stack: list[tuple[Any, int]]) -> None:
    """UI child containers only: ``view``, ``children``, ``else``, ``cases``, DataTable cells."""
    for key in ("view", "children", "else"):
        child = current.get(key)
        if isinstance(child, (dict, list)):
            stack.append((child, depth + 1))
    _push_case_children(current.get("cases"), depth, stack)
    if current.get("type") == "DataTable":
        _push_table_cell_components(current.get("rows"), depth, stack)


def _collect_key_binding_actions(structured: dict[str, Any], actions: set[str]) -> None:
    """Collect action names declared in top-level ``keyBindings``."""
    bindings = structured.get("keyBindings")
    if isinstance(bindings, dict):
        for binding in bindings.values():
            actions.update(_action_names(binding))


def _walk_defs(structured: dict[str, Any], types: set[str], actions: set[str]) -> None:
    """Walk component templates in top-level ``defs`` (dict- or list-shaped)."""
    defs = structured.get("defs")
    if isinstance(defs, dict):
        templates: Any = defs.values()
    elif isinstance(defs, list):
        templates = defs
    else:
        return
    for template in templates:
        _walk_component_types(template, types, actions)


def _created_id_of(data: Any) -> str:
    """The id a create answer carries, bounded; empty when it does not."""
    if isinstance(data, dict) and isinstance(data.get("id"), str):
        return str(data["id"])[:EVIDENCE_MAX_ID_CHARS]
    return ""


def _prefab_evidence(structured: dict[str, Any]) -> dict[str, Any]:
    """Component and UI-action facts lifted out of a Prefab UI document."""
    if not is_prefab_payload(structured):
        return {}
    types: set[str] = set()
    actions: set[str] = set()
    _collect_actions(structured, actions)
    _collect_key_binding_actions(structured, actions)
    _walk_component_types(structured.get("view"), types, actions)
    _walk_defs(structured, types, actions)
    evidence: dict[str, Any] = {}
    if types:
        evidence["components"] = sorted(types)
    if actions:
        evidence["actions"] = sorted(actions)[:ACTIONS_MAX_ITEMS]
    return evidence


def result_evidence(result: Any, write: bool) -> dict[str, Any]:
    """Identity facts lifted out of the FULL result, before any bounding.

    Bounded by construction, so a cut ``result`` column cannot hide them.
    """
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict):
        return {}
    evidence = _prefab_evidence(structured)
    data = structured.get("data")
    if write:
        created = _created_id_of(data)
        if created:
            evidence["created_id"] = created
    ids: list[dict[str, str]] = []
    _walk_identities(data, ids, set())
    if ids:
        evidence["ids"] = ids
    return evidence
