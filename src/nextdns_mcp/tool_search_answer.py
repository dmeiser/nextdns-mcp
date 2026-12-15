"""Search-answer construction: compaction, truncation and the byte budget.

Split out of ``tool_search`` so the serving side (the transform and its
fallback) and the answer side (what a search answer carries) stay separately
readable. Everything here is a pure function of the tools it is handed: the
per-tool compaction, the per-result description cut, and the skip-and-continue
byte scan that bounds the answer. The transform owns the memoization (the
cached compaction); this module owns the bytes.

SPDX-License-Identifier: MIT
"""

import contextvars
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from fastmcp.tools.base import Tool

from .utils import _truncate_at_boundary

SEARCH_DESCRIPTION_CHARS = 1400
SEARCH_ANSWER_MAX_BYTES = 8000
SEARCH_FALLBACK_MAX_BYTES = 131_072

# Per-task context prevents concurrent searches from selecting each other's answer budget.
fallback_answer: contextvars.ContextVar[bool] = contextvars.ContextVar("nextdns_fallback_answer", default=False)

exact_named_answer: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "nextdns_exact_named_answer", default=frozenset()
)


# Publishing happens only inside a scope, so a search that never renders
# (a direct ``_search`` call) cannot leave its budget or its exact names
# published for the next answer in the task.
_answer_scope_open: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "nextdns_fallback_answer_scope", default=False
)


def begin_fallback_answer(fell_back: bool) -> None:
    """Publish the mode of the search now being answered, inside a scope only.

    Outside ``fallback_answer_scope()`` the task's mode is left exactly as it
    was: a standalone ``_search()`` neither publishes the fallback budget nor
    stamps the flag ``False`` for a mode the caller published.
    """
    if _answer_scope_open.get():
        fallback_answer.set(fell_back)


@asynccontextmanager
async def fallback_answer_scope() -> AsyncIterator[None]:
    """Restore the answer state this task published when the entry point exits.

    Scoping the whole call (rather than resetting inside the serializer)
    restores both the mode and the exact names even when rendering raises or a
    caller-supplied serializer never reaches ``_serialize_results``.

    The outer values live in this frame, never in a ``ContextVar``: a
    ``contextvars.Token`` belongs to the Context that created it, and a server
    runs the tool body in a child task, so a token an earlier search left in the
    parent context raises ``ValueError`` when that child resets it.
    """
    outer = fallback_answer.get()
    outer_exact = exact_named_answer.get()
    scope_token = _answer_scope_open.set(True)
    try:
        yield
    finally:
        _answer_scope_open.reset(scope_token)
        fallback_answer.set(outer)
        exact_named_answer.set(outer_exact)


def begin_exact_named_answer(names: frozenset[str]) -> None:
    """Publish the exact full-name matches of the search now being answered.

    Scoped like the mode, because only the answer of this search reads them: a
    standalone ``_search()`` leaves the exact-name context as it found it.
    """
    if _answer_scope_open.get():
        exact_named_answer.set(frozenset(names))


def end_exact_named_answer() -> None:
    """Clear the exact-name context for the task answering the search.

    A plain set rather than a token reset: the answer is rendered in whatever
    task the server ran the search in, which need not be the Context that
    published the names.
    """
    exact_named_answer.set(frozenset())


def _truncate_description(dumped: dict[str, Any]) -> None:
    """Cut one dumped tool definition's description to the per-result budget.

    The cut lands on a line boundary at or after the halfway point of the
    budget; a description with no qualifying line boundary that late (a hard-
    wrapped docstring can wrap mid-sentence) is cut at the budget itself, so
    the cut CAN be mid-sentence. The input schema, which decides whether a
    call is valid, is never touched.
    """
    description = str(dumped.get("description") or "")
    if len(description) <= SEARCH_DESCRIPTION_CHARS:
        return
    dumped["description"] = _truncate_at_boundary(description, SEARCH_DESCRIPTION_CHARS) + "\n[description truncated]"


def compact_entry(tool: Tool) -> tuple[dict[str, Any], int]:
    """FastMCP's dump of one tool, description cut, with its whole-answer byte cost.

    The cost is measured on UTF-8 BYTES, not characters: the budget bounds the
    answer's CONTENT size, and a non-ASCII description costs more bytes than
    the ``len(json.dumps(...))`` character count reported. (The content budget
    is not the wire size: FastMCP serializes the answer as both text and
    structured content, so roughly 2x the content crosses the wire.)
    """
    dumped = tool.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True)
    _truncate_description(dumped)
    return dumped, len(json.dumps(dumped, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def budget_results(
    entries: Sequence[tuple[dict[str, Any], int]],
    budget: int | None = None,
    exact_names: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Assemble a search answer under ``budget`` bytes of answer content.

    The accounting is skip-and-continue, not break: a result that does not fit
    is skipped and the scan goes on, so one oversized early result cannot
    suppress every smaller one after it (breaking at the first overflow was
    what it did, and the smaller later candidates were the ones the caller
    still needed). The FIRST result is always kept, even when it alone
    overflows the budget - an empty answer is worse than a big one. Ranked
    answers rely on that skip; the full-catalog fallback uses a budget that
    holds every entry (SEARCH_FALLBACK_MAX_BYTES), so nothing is skipped there.
    Framing is counted too: every result after the first rides in the JSON
    array behind a comma, so it carries that ``len(",")`` byte of overhead.
    ``budget`` defaults to the ranked-answer ceiling, resolved as a module
    global at call time so tests can monkeypatch it. When ``exact_names`` is
    non-empty, those entries are kept first (bounded by
    ``SEARCH_FALLBACK_MAX_BYTES``) and non-exact entries fill only the capacity
    left under ``budget``.
    """
    if budget is None:
        budget = SEARCH_ANSWER_MAX_BYTES
    if not exact_names:
        return _fit_under_budget(entries, budget)
    return _fit_with_exact_names(entries, budget, SEARCH_FALLBACK_MAX_BYTES, exact_names)


def _fit_pairs(entries: Sequence[tuple[dict[str, Any], int]], budget: int) -> list[tuple[dict[str, Any], int]]:
    """Skip-and-continue over ``(entry, cost)`` pairs under ``budget`` bytes."""
    results: list[tuple[dict[str, Any], int]] = []
    spent = 0
    for dumped, cost in entries:
        framing = len(",") if results else 0
        if spent + framing + cost > budget:
            continue
        spent += framing + cost
        results.append((dumped, cost))
    return results


def _partition_entries(
    entries: Sequence[tuple[dict[str, Any], int]], exact_names: frozenset[str]
) -> tuple[list[tuple[dict[str, Any], int]], list[tuple[dict[str, Any], int]]]:
    """Split compacted entries into the exact-named ones and the rest, order kept."""
    named: list[tuple[dict[str, Any], int]] = []
    others: list[tuple[dict[str, Any], int]] = []
    for entry in entries:
        (named if entry[0].get("name") in exact_names else others).append(entry)
    return named, others


def _fit_with_exact_names(
    entries: Sequence[tuple[dict[str, Any], int]],
    budget: int,
    ceiling: int,
    exact_names: frozenset[str],
) -> list[dict[str, Any]]:
    """Keep every exact-named entry under ``ceiling``, then fill the remaining ``budget``."""
    named, others = _partition_entries(entries, exact_names)
    kept_named = _fit_pairs(named, ceiling)
    spent = sum(cost for _, cost in kept_named) + max(0, len(kept_named) - 1)
    boundary = 1 if kept_named else 0
    tail = _fit_pairs(others, budget - spent - boundary) if spent + boundary < budget else []
    return [dumped for dumped, _ in _fit_pairs([*kept_named, *tail], ceiling)]


def _fit_under_budget(entries: Sequence[tuple[dict[str, Any], int]], budget: int) -> list[dict[str, Any]]:
    """The skip-and-continue scan itself (see budget_results for the contract)."""
    results: list[dict[str, Any]] = []
    spent = 0
    for dumped, cost in entries:
        framing = len(",") if results else 0
        if results and spent + framing + cost > budget:
            continue
        spent += framing + cost
        results.append(dumped)
    return results
