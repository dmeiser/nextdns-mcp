"""Bounded Markdown digest formatters for dashboard views (<= 2 KiB).

SPDX-License-Identifier: MIT
"""

from typing import Any

from .data import ip_label, shape_items

MAX_SUMMARY_BYTES = 2048


def cap_summary_markdown(text: str, max_bytes: int = MAX_SUMMARY_BYTES) -> str:
    """Cap a summary string so its UTF-8 encoding never exceeds ``max_bytes``."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    ellipsis = "..."
    budget = max_bytes - len(ellipsis)
    clipped = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return f"{clipped}{ellipsis}"


def _escape_summary_delimiters(name: str) -> str:
    # Escape backslash first so upstream "\[" does not merge into our own escape.
    return name.replace("\\", r"\\").replace("[", r"\[").replace("]", r"\]")


def _format_top_items(items: list[tuple[str, int]], limit: int = 5) -> str:
    formatted = [f"{_escape_summary_delimiters(name)} ({q:,})" for name, q in items[:limit]]
    return ", ".join(formatted)


def format_items_summary(title: str, noun: str | None, items: list[tuple[str, int]], total: int) -> str:
    """Format a compact factual digest for a list-based visual card."""
    top_str = _format_top_items(items)
    count_phrase = f"{len(items)} {noun}, " if noun is not None else ""
    base = f"[Rendered {title} ({count_phrase}{total:,} queries)"
    return cap_summary_markdown(f"{base}: {top_str}]" if top_str else f"{base}]")


def gafam_summary_items(chart_data: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """Format ``(label, queries)`` pairs for the GAFAM dominance summary."""
    return [(row["label"], row["queries"]) for row in chart_data]


def ip_summary_items(data: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """Format ``(ip, queries)`` pairs for IP analytics summary."""
    return shape_items(data, ip_label)


def overview_top_summary(resolved_items: list[tuple[str, int]], blocked_items: list[tuple[str, int]]) -> str:
    """Summarize leading resolved and blocked domains from already-shaped rows."""
    top_res = _format_top_items(resolved_items)
    top_blk = _format_top_items(blocked_items)
    return cap_summary_markdown(f"Top resolved: {top_res or 'none'}; Top blocked: {top_blk or 'none'}")
