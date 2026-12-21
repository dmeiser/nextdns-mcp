"""The dashboard's published vocabulary and domain-card metadata, apart from the render path.

``DashboardSection`` is the ``section`` argument's contract and
``DASHBOARD_SECTIONS`` its materialized values - the one list the E2E sweep and
the actor harness read so they cannot drift from the published tool (#470).
``DashboardViewType`` and ``DomainViewType`` are the shared format aliases for
the widget and page arguments, and the domain-card titles and descriptions are
the single copy shared by the standalone widgets and the overview layout.
``DASHBOARD_SECTION_ENDPOINTS`` names the single analytics endpoint a
card-recipe section fetches. They live in a module of their own so a consumer
of the metadata alone imports no Prefab UI component tree: ``tool`` pulls that
tree in to render, and reading the section metadata must not (issue #780).

SPDX-License-Identifier: MIT
"""

from typing import Literal, get_args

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

# ``DataTable.rows`` cap (issue #1042): no table card renders more than this
# many rows, so a table-only fetch never needs more than this many upstream
# rows. Lives here, not in ``components``, so the UI-free ``data`` layer can
# cap its upstream ``limit`` without importing Prefab UI (ADR 0005).
MAX_TABLE_ROWS = 100

DashboardViewType = Literal["auto", "bar", "table", "pie"]
DomainViewType = Literal["table", "bar", "pie"]

RESOLVED_DOMAINS_TITLE = "Resolved Domains"
RESOLVED_DOMAINS_DESCRIPTION = "Domains that resolved without being blocked."
BLOCKED_DOMAINS_TITLE = "Blocked Domains"
BLOCKED_DOMAINS_DESCRIPTION = "Domains blocked by security, privacy, or parental controls."
ROOT_DOMAINS_TITLE = "Root Domains"
ROOT_DOMAINS_DESCRIPTION = "Aggregate queries for root domains and subdomains."

# The single analytics endpoint a card-recipe section fetches to draw its card
# (parity-tested against ``tool._WIDGET_DISPATCH``). Composite sections
# (overview, all, kpi, gafam, security) fan out across several endpoints and
# have no single-endpoint answer.
DASHBOARD_SECTION_ENDPOINTS: dict[str, str] = {
    "domains": "domains",
    "blocked_domains": "domains",
    "reasons": "reasons",
    "devices": "devices",
    "ips": "ips",
    "root_domains": "domains",
    "countries": "destinations",
}
