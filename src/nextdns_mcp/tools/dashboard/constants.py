"""The dashboard's published vocabulary and domain-card metadata, apart from the render path.

``DashboardSection`` is the ``section`` argument's contract and
``DASHBOARD_SECTIONS`` its materialized values - the one list the E2E sweep and
the actor harness read so they cannot drift from the published tool (#470).
``DashboardViewType`` and ``DomainViewType`` are the shared format aliases for
the widget and page arguments, and the domain-card titles and descriptions are
the single copy shared by the standalone widgets and the overview layout.
They live in a module of their own so a consumer of the metadata alone imports
no Prefab UI component tree: ``tool`` pulls that tree in to render, and reading
a section name must not (issue #780).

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

DashboardViewType = Literal["auto", "bar", "table", "pie"]
DomainViewType = Literal["table", "bar", "pie"]

RESOLVED_DOMAINS_TITLE = "Resolved Domains"
RESOLVED_DOMAINS_DESCRIPTION = "Domains that resolved without being blocked."
BLOCKED_DOMAINS_TITLE = "Blocked Domains"
BLOCKED_DOMAINS_DESCRIPTION = "Domains blocked by security, privacy, or parental controls."
ROOT_DOMAINS_TITLE = "Root Domains"
ROOT_DOMAINS_DESCRIPTION = "Aggregate queries for root domains and subdomains."
