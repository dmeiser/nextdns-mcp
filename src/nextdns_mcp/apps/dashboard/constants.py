"""Dashboard section vocabulary and metadata kept free of ``prefab_ui``.

SPDX-License-Identifier: MIT
"""

import re
from typing import Any, Literal, get_args

from ...charts import cap_chart_categories
from ...errors import cap_with_marker
from ...utils import sanitize_label

DashboardSection = Literal[
    "overview",
    "all",
    "kpi",
    "domains",
    "blocked_domains",
    "reasons",
    "devices",
    "ips",
    "root_domains",
    "countries",
    "gafam",
    "security",
]

DASHBOARD_SECTIONS = get_args(DashboardSection)

MAX_TABLE_ROWS = 100

DashboardViewType = Literal["auto", "bar", "table", "pie"]
DomainViewType = Literal["table", "bar", "pie"]

RESOLVED_DOMAINS_TITLE = "Resolved Domains"
RESOLVED_DOMAINS_DESCRIPTION = "Domains that resolved without being blocked."
BLOCKED_DOMAINS_TITLE = "Blocked Domains"
BLOCKED_DOMAINS_DESCRIPTION = "Domains blocked by security, privacy, or parental controls."
ROOT_DOMAINS_TITLE = "Root Domains"
ROOT_DOMAINS_DESCRIPTION = "Aggregate queries for root domains and subdomains."

DASHBOARD_SECTION_ENDPOINTS: dict[str, str] = {
    "domains": "domains",
    "blocked_domains": "domains",
    "reasons": "reasons",
    "devices": "devices",
    "ips": "ips",
    "root_domains": "domains",
    "countries": "destinations",
}

_CSS_TEMPLATE_DELIMITERS_RE = re.compile(r"[{};:\\\"']")
_CURATED_LABEL_MAX_LEN = 80


def sanitize_curated_label(value: Any) -> str:
    """Labels come from remote API data and land in rendered UI text and CSS, so
    control/bidi characters and CSS/template delimiters are stripped and the length
    capped here rather than trusted at each call site."""
    text = _CSS_TEMPLATE_DELIMITERS_RE.sub("", sanitize_label(value))
    capped, _ = cap_with_marker(text, _CURATED_LABEL_MAX_LEN, "")
    return capped


def _non_negative_queries(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(int(value or 0), 0)
    except (ValueError, TypeError, OverflowError):
        return 0


def capped_chart_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rendered chart is byte-bounded, so rows are sanitized, clamped to
    non-negative counts, and capped with the remainder rolled into ``Other``: the
    chart stays small while its totals still account for every row fetched."""
    prepared = [
        {
            "label": sanitize_curated_label(row.get("label") or row.get("domain") or "-"),
            "queries": _non_negative_queries(row.get("queries")),
        }
        for row in rows
    ]
    return cap_chart_categories(prepared)
