"""One recursive bounder for JSON documents, with the caps supplied by the caller.

SPDX-License-Identifier: MIT

Two paths trim a JSON document down to a size a reader can carry: ``errors``
bounds an upstream document before inlining it into the tool result a model
reads, and ``call_log`` projects a tool result before serializing its row.
Both walk the same shape — cap a string, rebuild a dict from its values,
rebuild a list from its items, pass a scalar through — and differ only in the
numbers and the marks they leave behind. Kept apart, the two descents drifted
into two conventions for the same job (issue #614), so this module owns the
walk and each caller passes in the :class:`BoundSpec` it needs.
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from typing import Any


@dataclass(frozen=True)
class BoundSpec:
    """The caps and marks one caller applies while walking a JSON document.

    ``max_string_chars`` cuts every string, and ``string_marker`` is appended to
    a string that was cut. ``max_number_chars`` (when set) caps the decimal
    text of an ``int``/``float`` scalar the same way; a number wider than the
    cap is replaced by its truncated decimal text plus ``string_marker``.
    ``max_items`` keeps that many leading list items and
    appends ``{omitted_key: dropped_count}``; setting ``max_items`` without
    ``omitted_key`` raises ``ValueError``, because a drop the reader cannot see
    is the failure the marker exists to prevent. ``max_keys`` keeps that many
    leading dict keys; a dict that loses keys to the cap is flagged as a cut,
    the same visible-drop rule the list marker follows. ``max_depth`` projects
    anything deeper than that level to ``None`` instead of recursing into it.
    ``max_nodes`` caps the total number of nodes one walk visits (root, values,
    and dict keys); once it is spent, remaining nodes project to ``None`` (or
    the omission marker on a list) without recursing further. A limit a caller
    does not want stays ``None``.

    ``bound_keys`` applies ``max_string_chars`` to mapping *keys* as well as
    values, which a caller that inlines a document it did not write needs: the
    document names its own fields, so a key is as much a size cost as a value
    (issue #600). Cutting is not injective, so a key the cap made equal to one
    already in the result is named ``<cut key> [duplicate N]`` rather than
    overwriting it and losing a field the document carried.
    """

    max_string_chars: int
    max_number_chars: int | None = None
    string_marker: str = ""
    max_items: int | None = None
    omitted_key: str | None = None
    max_keys: int | None = None
    max_depth: int | None = None
    bound_keys: bool = False
    max_nodes: int | None = None

    def __post_init__(self) -> None:
        if self.max_items is not None and self.omitted_key is None:
            raise ValueError("omitted_key is required when max_items is set")


class _Budget:
    """Mutable node counter shared by every recursive call of one walk."""

    def __init__(self, remaining: int | None) -> None:
        self.remaining = remaining

    @property
    def exhausted(self) -> bool:
        return self.remaining is not None and self.remaining <= 0

    def spend(self) -> None:
        if self.remaining is not None:
            self.remaining -= 1


def _bound_number(value: int | float, spec: BoundSpec) -> tuple[Any, bool]:
    """Cap a JSON number wider than ``spec.max_number_chars`` to a marked string."""
    if spec.max_number_chars is None:
        return value, False
    text = str(value)
    if len(text) <= spec.max_number_chars:
        return value, False
    return text[: spec.max_number_chars] + spec.string_marker, True


def bound_json(value: Any, spec: BoundSpec, depth: int = 0) -> tuple[Any, bool]:
    """Bound one JSON value: ``(bounded_value, content_was_dropped)``.

    The flag is the caller's truncation signal: True when a string was cut, a
    list dropped items, a dict dropped keys, or a subtree was projected away
    at the depth or node cap — every cut a caller flags. A depth or node cut
    flags too: the ``None`` left behind is indistinguishable from a null the
    document carried, so the caller that inlines a document it did not write
    must be told (issue #753). Non-finite floats are normalized to their
    string form during the same walk so the result is strict-JSON safe.
    Containers are rebuilt rather than edited, so the document the caller
    still holds is untouched by the walk.

    Args:
        value: Any JSON-decoded value.
        spec: The caps and marks to apply at every depth.
        depth: The level of ``value`` in the document; the entry point is 0.
    """
    return _bound(value, spec, depth, _Budget(spec.max_nodes))


def _bound(value: Any, spec: BoundSpec, depth: int, budget: _Budget) -> tuple[Any, bool]:
    if budget.exhausted:
        return None, True
    if _over_depth(spec, depth):
        budget.spend()
        return None, True
    budget.spend()
    if isinstance(value, dict):
        return _bound_dict(value, spec, depth, budget)
    if isinstance(value, list):
        return _bound_list(value, spec, depth, budget)
    return _bound_scalar(value, spec)


def _over_depth(spec: BoundSpec, depth: int) -> bool:
    """True past the caller's depth cap: the walk stops there rather than recursing."""
    return spec.max_depth is not None and depth > spec.max_depth


def _json_safe_scalar(value: Any) -> Any:
    """A non-finite float becomes its JSON-safe string form."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def _bound_scalar(value: Any, spec: BoundSpec) -> tuple[Any, bool]:
    if isinstance(value, str):
        return _bound_string(value, spec)
    safe = _json_safe_scalar(value)
    if isinstance(safe, str):
        # A normalized non-finite float is a string in the output, so the same
        # cap that holds for a string the document carried holds for it too.
        return _bound_string(safe, spec)
    if isinstance(safe, (int, float)) and not isinstance(safe, bool):
        return _bound_number(safe, spec)
    return safe, False


def _bound_string(value: str, spec: BoundSpec) -> tuple[str, bool]:
    """Cut one string at the cap, marking the cut when the caller has a marker."""
    if len(value) <= spec.max_string_chars:
        return value, False
    return value[: spec.max_string_chars] + spec.string_marker, True


def _bound_dict(value: dict[Any, Any], spec: BoundSpec, depth: int, budget: _Budget) -> tuple[dict[Any, Any], bool]:
    """Rebuild a dict with every key and value bounded; ``max_keys`` keeps the leading keys.

    ``islice`` consumes the items view lazily, so a huge mapping yields only the
    kept items to the walk instead of a materialized list of all of them.
    Keys the cap or node budget dropped flag the cut, so a caller can tell a
    shortened dict from a complete one.
    """
    items = _iter_items(value, spec.max_keys)
    bounded: dict[Any, Any] = {}
    collisions: dict[str, int] = {}
    truncated = False
    for key, item in items:
        if budget.exhausted:
            break
        budget.spend()
        truncated = _bound_item(bounded, key, item, spec, depth, budget, collisions) or truncated
    if len(bounded) < len(value):
        truncated = True
    return bounded, truncated


def _iter_items(value: dict[Any, Any], max_keys: int | None) -> Iterable[tuple[Any, Any]]:
    """The leading ``max_keys`` items of ``value``, consumed lazily from its items view."""
    return value.items() if max_keys is None else islice(value.items(), max_keys)


def _bound_item(
    bounded: dict[Any, Any],
    key: Any,
    item: Any,
    spec: BoundSpec,
    depth: int,
    budget: _Budget,
    collisions: dict[str, int],
) -> bool:
    bounded_key, key_cut = bound_key(bounded, key, spec, collisions)
    bounded[bounded_key], value_cut = _bound(item, spec, depth + 1, budget)
    return key_cut or value_cut


def bound_key(bounded: dict[Any, Any], key: Any, spec: BoundSpec, collisions: dict[str, int]) -> tuple[Any, bool]:
    """Bound one key of the mapping under construction (``bounded``).

    A caller that walks a mapping itself — because it exempts some of its own
    keys from the value cap — still gets the key rule from here, so the cap and
    the collision naming cannot drift between the two paths. A key is capped by
    ``max_string_chars`` only when the spec sets ``bound_keys``; a non-string
    key cannot come from ``json``, but it must not fail the walk either, so it
    passes through untouched apart from non-finite float normalization.

    ``collisions`` is the per-mapping counter :func:`_distinct_key` amortizes
    its suffix search over; the caller creates one fresh dict per mapping it
    walks, alongside ``bounded``.
    """
    key = _json_safe_scalar(key)
    if not isinstance(key, str):
        return key, False
    if not spec.bound_keys:
        # Normalizing a float key can make it equal a key the document already
        # carries, and renaming it is the only way to keep both fields.
        if key in bounded:
            key = _distinct_key(bounded, key, collisions)
        return key, False
    cut_key, truncated = _bound_string(key, spec)
    if cut_key in bounded:
        cut_key = _distinct_key(bounded, cut_key, collisions)
    return cut_key, truncated


def _distinct_key(bounded: dict[Any, Any], key: str, collisions: dict[str, int]) -> str:
    """Name a cut key that now equals a key the result already holds.

    ``collisions`` remembers the next suffix to try for each base key and never
    moves it backwards, so a candidate is formed at most once per walk: the
    search restarts from the last candidate rather than from ``[duplicate 2]``
    on every collision, and the suffix work across one mapping grows at most
    linearly with its keys instead of quadratically (issue #753). Candidates a
    document already carries under a literal ``[duplicate N]`` name are still
    skipped, just never re-probed.
    """
    numbered = collisions.get(key, 2)
    while f"{key} [duplicate {numbered}]" in bounded:
        numbered += 1
    collisions[key] = numbered + 1
    return f"{key} [duplicate {numbered}]"


def _bound_list(value: list[Any], spec: BoundSpec, depth: int, budget: _Budget) -> tuple[list[Any], bool]:
    """Rebuild a list with every item bounded; ``max_items`` keeps the leading ones.

    A list that fits the cap is returned with nothing added: the omission
    marker tells a reader that content is missing, so marking a complete list
    would make every small answer look truncated.
    """
    kept_items, dropped, kept_count = _prepare_list(value, spec.max_items)
    bounded: list[Any] = []
    truncated = False
    for item in kept_items:
        if budget.exhausted:
            break
        truncated = _append_item(bounded, item, spec, depth, budget) or truncated
    remaining = kept_count - len(bounded)
    omitted = _append_omission(bounded, dropped + remaining, spec)
    return bounded, truncated or omitted


def _prepare_list(value: list[Any], max_items: int | None) -> tuple[Iterable[Any], int, int]:
    """The items to walk, how many the cap dropped, and how many it could keep."""
    if max_items is None or max_items >= len(value):
        return value, 0, len(value)
    return islice(value, max_items), len(value) - max_items, max_items


def _append_item(bounded: list[Any], item: Any, spec: BoundSpec, depth: int, budget: _Budget) -> bool:
    bounded_item, cut = _bound(item, spec, depth + 1, budget)
    bounded.append(bounded_item)
    return cut


def _append_omission(bounded: list[Any], dropped: int, spec: BoundSpec) -> bool:
    """Append the omission marker for ``dropped`` items; True when items were dropped."""
    if dropped and spec.omitted_key is not None:
        bounded.append({spec.omitted_key: dropped})
    return dropped > 0
