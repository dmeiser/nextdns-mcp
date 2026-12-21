"""Widget implementations, section dispatch, and the published dashboard tool.

This is the layer the MCP surface belongs to: one thin published wrapper
(``overviewDashboard``) over a private ``_impl``, one ``_CardSpec`` recipe per
single-card section over a shared fetch-word-render flow, the few sections whose
payload shape differs (kpi, gafam, security), and the table that maps a ``section``
argument to a handler. Each implementation reads through ``data``, renders through
``components`` and words its result through ``formatters`` - it holds no transport
call; the one Prefab it builds is the ``Column`` that wraps a card into the served
``ToolResult`` (WORK-339).

SPDX-License-Identifier: MIT
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any, NamedTuple, Protocol, get_args

from fastmcp.tools.base import ToolResult
from prefab_ui.components import Card, Column

from ...chart_ui import bounded_app_result
from ...charts import BLOCKED_BAR_COLOR, analytics_range_error
from ...coercion import OptionalProfileId
from ...errors import ErrorCode, error_payload
from ...relaxation import append_content_note
from ...utils import limit_range_error, normalize_time_value, resolve_default_profile
from .components import (
    append_extra_cards,
    assemble_overview_layout,
    build_destinations_card,
    build_devices_card,
    build_domains_card,
    build_gafam_card,
    build_ips_card,
    build_kpi_app,
    build_page_app,
    build_reasons_card,
    build_security_card,
)
from .constants import (
    BLOCKED_DOMAINS_DESCRIPTION,
    BLOCKED_DOMAINS_TITLE,
    DASHBOARD_SECTIONS,
    RESOLVED_DOMAINS_DESCRIPTION,
    RESOLVED_DOMAINS_TITLE,
    ROOT_DOMAINS_DESCRIPTION,
    ROOT_DOMAINS_TITLE,
    DashboardSection,
    DashboardViewType,
    DomainViewType,
)
from .data import (
    build_analytics_params,
    calc_rate,
    calculate_status_kpis,
    destination_label,
    device_label,
    domain_label,
    fetch_card_data,
    fetch_overview_payloads,
    fetch_security_payloads,
    gafam_rows,
    payload_data,
    prepare_extra_sections,
    prepare_queries_series,
    reason_label,
    shape_items,
)
from .formatters import (
    format_items_summary,
    gafam_summary_items,
    ip_summary_items,
    overview_top_summary,
)


def _wrap_card_result(card: Card, summary_text: str) -> ToolResult | dict[str, Any]:
    """Wrap a single visual card into the ToolResult the MCP surface answers with."""
    view = Column(gap=4, css_class="p-6", children=[card])
    return bounded_app_result(build_page_app(view), summary_text, "dashboard card")


@dataclass(frozen=True)
class _CardSpec:
    """What a single-card section adds to the shared fetch-word-render flow.

    The endpoint, the summary wording, and the card builder are all a section
    differs in: ``_card_analytics_impl`` holds the fetch, the fail-closed guards,
    and the result wrapping once for all of them.
    """

    endpoint: str
    summary_title: str
    summary_noun: str
    items: Callable[[list[dict[str, Any]]], list[tuple[str, int]]]
    build_card: Callable[[list[dict[str, Any]], list[tuple[str, int]], str], Card]
    fetch_extra: Mapping[str, Any] = field(default_factory=dict)


async def _unwrap_card_data(
    fetch: Awaitable[tuple[list[dict[str, Any]] | None, dict[str, Any] | None]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Await one card fetch and split it into ``(rows, None)`` or ``([], error)``."""
    data, err = await fetch
    if err:
        return [], err
    if data is None:
        return [], error_payload(ErrorCode.INTERNAL_ERROR, "Card data fetch returned no data or error")
    return data, None


async def _card_analytics_impl(
    spec: _CardSpec,
    profile_id: str,
    from_time: str | int = "-30d",
    to_time: str | int = "now",
    limit: int = 10,
    view_type: DashboardViewType = "auto",
) -> dict[str, Any] | ToolResult:
    """Fetch, word, and render the single card described by ``spec``."""
    data, err = await _unwrap_card_data(
        fetch_card_data(
            profile_id, spec.endpoint, from_time=from_time, to_time=to_time, limit=limit, **spec.fetch_extra
        )
    )
    if err is not None:
        return err
    items = spec.items(data)
    summary = format_items_summary(spec.summary_title, spec.summary_noun, items, sum(q for _, q in items))
    return _wrap_card_result(spec.build_card(data, items, view_type), summary)


_RESOLVED_DOMAINS_SPEC = _CardSpec(
    endpoint="domains",
    summary_title=RESOLVED_DOMAINS_TITLE,
    summary_noun="domains",
    items=lambda data: shape_items(data, domain_label),
    build_card=lambda _data, items, view_type: build_domains_card(
        RESOLVED_DOMAINS_TITLE,
        RESOLVED_DOMAINS_DESCRIPTION,
        items,
        view_type=view_type,
    ),
    fetch_extra={"status": "default"},
)

_BLOCKED_DOMAINS_SPEC = _CardSpec(
    endpoint="domains",
    summary_title=BLOCKED_DOMAINS_TITLE,
    summary_noun="domains",
    items=lambda data: shape_items(data, domain_label),
    build_card=lambda _data, items, view_type: build_domains_card(
        BLOCKED_DOMAINS_TITLE,
        BLOCKED_DOMAINS_DESCRIPTION,
        items,
        view_type=view_type,
        color=BLOCKED_BAR_COLOR,
    ),
    fetch_extra={"status": "blocked"},
)

_ROOT_DOMAINS_SPEC = _CardSpec(
    endpoint="domains",
    summary_title=ROOT_DOMAINS_TITLE,
    summary_noun="domains",
    items=lambda data: shape_items(data, domain_label),
    build_card=lambda _data, items, view_type: build_domains_card(
        ROOT_DOMAINS_TITLE,
        ROOT_DOMAINS_DESCRIPTION,
        items,
        view_type=view_type,
    ),
    fetch_extra={"root": "true"},
)

_REASONS_SPEC = _CardSpec(
    endpoint="reasons",
    summary_title="Reasons for Blocking",
    summary_noun="blocklists",
    items=lambda data: shape_items(data, reason_label),
    build_card=lambda _data, items, view_type: build_reasons_card(items, view_type=view_type),
)

_DEVICES_SPEC = _CardSpec(
    endpoint="devices",
    summary_title="Device Analytics",
    summary_noun="devices",
    items=lambda data: shape_items(data, device_label),
    build_card=lambda data, items, view_type: build_devices_card(data, items, view_type=view_type),
)

_IPS_SPEC = _CardSpec(
    endpoint="ips",
    summary_title="IP Analytics",
    summary_noun="IP addresses",
    items=ip_summary_items,
    build_card=lambda data, items, _view_type: build_ips_card(data, items),
)

_COUNTRIES_SPEC = _CardSpec(
    endpoint="destinations",
    summary_title="Traffic Destinations",
    summary_noun="countries",
    items=lambda data: shape_items(data, destination_label),
    build_card=lambda data, items, view_type: build_destinations_card(data, items, view_type=view_type),
    fetch_extra={"type": "countries"},
)


async def _gafam_analytics_impl(
    profile_id: str,
    from_time: str | int = "-30d",
    to_time: str | int = "now",
    limit: int = 10,
    view_type: DashboardViewType = "auto",
) -> dict[str, Any] | ToolResult:
    """Render the GAFAM dominance donut chart and table."""
    data, err = await _unwrap_card_data(
        fetch_card_data(profile_id, "destinations", from_time=from_time, to_time=to_time, limit=limit, type="gafam")
    )
    if err is not None:
        return err
    chart_data, table_rows = gafam_rows(data)
    items = gafam_summary_items(chart_data)
    summary = format_items_summary("GAFAM Dominance", None, items, sum(q for _, q in items))
    return _wrap_card_result(build_gafam_card(chart_data, table_rows, view_type=view_type), summary)


async def _security_analytics_impl(
    profile_id: str,
    from_time: str | int = "-30d",
    to_time: str | int = "now",
    limit: int = 10,
    view_type: DashboardViewType = "auto",
) -> dict[str, Any] | ToolResult:
    """Render the security analytics cards (Encrypted DNS and DNSSEC rates)."""
    params = build_analytics_params(from_time=from_time, to_time=to_time)
    (encryption_payload, enc_err), (dnssec_payload, sec_err) = await fetch_security_payloads(profile_id, params)
    first_err = enc_err or sec_err
    if first_err:
        return first_err

    encryption_rate = calc_rate(payload_data(encryption_payload), "encrypted")
    dnssec_rate = calc_rate(payload_data(dnssec_payload), "validated")
    enc_val, enc_total, enc_pct = encryption_rate
    dnssec_val, dnssec_total, dnssec_pct = dnssec_rate

    summary = (
        f"[Rendered Security Analytics: Encrypted DNS {enc_pct:.2f}% ({enc_val:,}/{enc_total:,}), "
        f"DNSSEC {dnssec_pct:.2f}% ({dnssec_val:,}/{dnssec_total:,})]"
    )
    return _wrap_card_result(build_security_card(encryption_rate, dnssec_rate), summary)


async def _kpi_analytics_impl(
    profile_id: str,
    from_time: str | int = "-30d",
    to_time: str | int = "now",
    limit: int = 10,
    view_type: DashboardViewType = "auto",
) -> dict[str, Any] | ToolResult:
    """Render top KPI metric cards."""
    data, err = await _unwrap_card_data(fetch_card_data(profile_id, "status", from_time=from_time, to_time=to_time))
    if err is not None:
        return err
    kpis = calculate_status_kpis(data)
    summary = (
        f"[Rendered NextDNS KPI Metrics: {kpis['total']:,} queries, {kpis['blocked']:,} blocked ({kpis['rate']:.2f}%)]"
    )
    return bounded_app_result(build_kpi_app(kpis), summary, "KPI cards")


class _WidgetHandler(Protocol):
    def __call__(
        self,
        profile_id: str,
        from_time: str | int = "-30d",
        to_time: str | int = "now",
        limit: int = 10,
        view_type: DashboardViewType = "auto",
    ) -> Awaitable[dict[str, Any] | ToolResult]: ...


_WIDGET_DISPATCH: dict[str, _WidgetHandler] = {
    "kpi": _kpi_analytics_impl,
    "domains": partial(_card_analytics_impl, _RESOLVED_DOMAINS_SPEC),
    "blocked_domains": partial(_card_analytics_impl, _BLOCKED_DOMAINS_SPEC),
    "reasons": partial(_card_analytics_impl, _REASONS_SPEC),
    "devices": partial(_card_analytics_impl, _DEVICES_SPEC),
    "ips": partial(_card_analytics_impl, _IPS_SPEC),
    "root_domains": partial(_card_analytics_impl, _ROOT_DOMAINS_SPEC),
    "countries": partial(_card_analytics_impl, _COUNTRIES_SPEC),
    "gafam": _gafam_analytics_impl,
    "security": _security_analytics_impl,
}

_PAGE_SECTIONS: tuple[str, ...] = ("overview", "all")


def _check_section_parity(sections: set[str], page: set[str], widgets: set[str]) -> None:
    """Refuse to import when a section name has no handler.

    A section added to ``DashboardSection`` without an entry in ``_PAGE_SECTIONS``
    or ``_WIDGET_DISPATCH`` passes argument validation and falls through to the
    overview page, which renders the wrong dashboard without saying so.
    """
    drifted = sections ^ (page | widgets)
    if not drifted:
        return
    raise RuntimeError(f"DashboardSection and the section handlers drifted: {sorted(drifted)}")


_check_section_parity(set(DASHBOARD_SECTIONS), set(_PAGE_SECTIONS), set(_WIDGET_DISPATCH))


def _resolve_domain_view(
    domain_view: DomainViewType,
    view_type: DashboardViewType,
) -> DomainViewType:
    """Resolve active domain view format.

    Only the domain cards read this: an explicit ``view_type`` overrides the
    ``domain_view`` default, and ``"auto"`` defers to ``domain_view``.
    """
    if view_type in ("table", "bar", "pie"):
        return view_type
    return domain_view


async def _render_overview_page(
    pid: str,
    from_time: str | int,
    to_time: str | int,
    limit: int,
    section: str,
    domain_view: DomainViewType = "table",
    view_type: DashboardViewType = "auto",
) -> dict[str, Any] | ToolResult:
    """Fetch payloads, assemble layout, and return ToolResult for overview or all.

    ``domain_view`` formats the domain cards; the non-domain cards appended by
    ``section="all"`` take ``view_type``, so its documented ``"auto"`` default is
    not coerced to that domain format (#547).
    """
    include_extra = section == "all"
    eff_domain_view = _resolve_domain_view(domain_view, view_type)
    payloads = await fetch_overview_payloads(
        pid, from_time, to_time, limit, include_extra=include_extra, domain_view=eff_domain_view, view_type=view_type
    )
    if payloads.error:
        return payloads.error

    kpis = calculate_status_kpis(payload_data(payloads.status))
    series_chart = prepare_queries_series(payloads.series)
    resolved_items = shape_items(payloads.resolved_domains, domain_label)
    blocked_items = shape_items(payloads.blocked_domains, domain_label)
    view = assemble_overview_layout(kpis, series_chart, resolved_items, blocked_items, domain_view=eff_domain_view)
    if include_extra and payloads.extra is not None:
        append_extra_cards(
            view, prepare_extra_sections(payloads.extra), domain_view=eff_domain_view, view_type=view_type
        )

    top_summary = overview_top_summary(resolved_items, blocked_items)
    summary = (
        f"[Rendered NextDNS Dashboard: {kpis['total']:,} queries, {kpis['blocked']:,} blocked ({kpis['rate']:.2f}%). "
        f"{top_summary}]"
    )
    return bounded_app_result(build_page_app(view), summary, "dashboard page")


def _validate_dashboard_arg(name: str, value: Any, allowed_literal: Any) -> dict[str, Any] | None:
    """Return an INVALID_ARGUMENT payload when ``value`` is outside ``allowed_literal``."""
    allowed = set(get_args(allowed_literal))
    if value in allowed:
        return None
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        f"Invalid '{name}': {value!r}; allowed values: {sorted(allowed)}",
        **{name: value},
    )


def _validate_overview_dashboard_args(section: Any, view_type: Any, domain_view: Any) -> dict[str, Any] | None:
    """Validate overview dashboard arguments; return an error payload or None."""
    for name, value, allowed in (
        ("section", section, DashboardSection),
        ("view_type", view_type, DashboardViewType),
        ("domain_view", domain_view, DomainViewType),
    ):
        err = _validate_dashboard_arg(name, value, allowed)
        if err is not None:
            return err
    return None


class _OverviewWindow(NamedTuple):
    """The resolved profile and normalized window every section handler consumes.

    The explicit ``error`` field is always ``None`` here; it exists so the
    caller inspects one named field on the error variant instead of
    discriminating positional tuple members.
    """

    profile_id: str
    from_time: str | int
    to_time: str | int
    error: None = None


class _OverviewWindowError(NamedTuple):
    """The typed payload that stopped overview preflight."""

    error: dict[str, Any]
    profile_id: None = None
    from_time: None = None
    to_time: None = None


def _overview_preflight(
    profile_id: OptionalProfileId,
    from_time: str | int,
    to_time: str | int,
) -> _OverviewWindow | _OverviewWindowError:
    """Resolve the profile and read the window once, in one order, for every section.

    Returns a named ``_OverviewWindow`` with the window already normalized, or
    an ``_OverviewWindowError`` carrying the typed payload that stopped the
    call. Sections used to disagree here: the single widgets bounded the range
    before they touched the profile, and ``overview``/``all`` the other way
    round, so the same bad call answered a different error depending on the
    section named.
    """
    resolved = resolve_default_profile(profile_id)
    if resolved[1] is not None:
        return _OverviewWindowError(error=resolved[1])
    norm_from = normalize_time_value(from_time)
    norm_to = normalize_time_value(to_time)
    range_err = analytics_range_error(norm_from, norm_to)
    if range_err is not None:
        return _OverviewWindowError(error=range_err)
    return _OverviewWindow(profile_id=resolved[0], from_time=norm_from, to_time=norm_to)


def _fixed_layout_ignored_note(section: str, limit: int, view_type: str) -> str | None:
    """Name arguments a fixed-layout section does not apply, or ``None``.

    ``section="ips"`` always renders a table and still forwards ``limit``;
    ``section="kpi"`` and ``section="security"`` are fixed metric cards that
    apply neither ``view_type`` nor ``limit``. An argument counts as passed
    when it differs from its default (``view_type != "auto"``, ``limit != 10``);
    the note goes in ``content`` only, leaving the ``$prefab`` structured
    content untouched (ADR 0010 §7: report the drop, never drop silently).
    """
    ignored = _fixed_layout_ignored(section, limit, view_type) if section in _FIXED_LAYOUT_FORMATS else []
    if not ignored:
        return None
    return (
        f'Note: the server ignored argument(s) {", ".join(ignored)} for section "{section}"; '
        f"this section {_FIXED_LAYOUT_FORMATS[section]}, so the argument(s) did not change the output."
    )


_FIXED_LAYOUT_FORMATS: dict[str, str] = {
    "ips": "always renders a table",
    "kpi": "has a fixed layout",
    "security": "has a fixed layout",
}


def _fixed_layout_ignored(section: str, limit: int, view_type: str) -> list[str]:
    """Arguments a fixed-layout section does not apply, given non-default values count as passed."""
    view_type_ignored = view_type not in ("auto", "table") if section == "ips" else view_type != "auto"
    candidates = (
        ("view_type", view_type_ignored),
        ("limit", section in ("kpi", "security") and limit != 10),
    )
    return [name for name, applies in candidates if applies]


def _append_fixed_layout_note(result: dict[str, Any] | ToolResult, section: str, limit: int, view_type: str) -> None:
    """Append the fixed-layout ignored-argument note to a rendered result, if any applies."""
    if not isinstance(result, ToolResult):
        return
    note = _fixed_layout_ignored_note(section, limit, view_type)
    if note is not None:
        append_content_note(result, note)


async def _overview_dashboard_impl(
    profile_id: OptionalProfileId = None,
    from_time: str | int = "-30d",
    to_time: str | int = "now",
    limit: int = 10,
    section: DashboardSection = "overview",
    view_type: DashboardViewType = "auto",
    domain_view: DomainViewType = "table",
) -> dict[str, Any] | ToolResult:
    """Render one dashboard section. See ``overviewDashboard`` for the published documentation."""
    arg_err = _validate_overview_dashboard_args(section, view_type, domain_view)
    if arg_err is not None:
        return arg_err
    limit_err = limit_range_error(limit)
    if limit_err is not None:
        return limit_err

    window = _overview_preflight(profile_id, from_time, to_time)
    if isinstance(window, _OverviewWindowError):
        return window.error

    handler = _WIDGET_DISPATCH.get(section)
    if handler is not None:
        result = await handler(window.profile_id, window.from_time, window.to_time, limit, view_type)
        _append_fixed_layout_note(result, section, limit, view_type)
        return result

    return await _render_overview_page(
        window.profile_id, window.from_time, window.to_time, limit, section, domain_view, view_type
    )


async def overviewDashboard(
    profile_id: OptionalProfileId = None,
    from_time: str | int = "-30d",
    to_time: str | int = "now",
    limit: int = 10,
    section: DashboardSection = "overview",
    view_type: DashboardViewType = "auto",
    domain_view: DomainViewType = "table",
) -> dict[str, Any] | ToolResult:
    """Render interactive visual Prefab UI analytics dashboards and specialized widgets.

    Displays visual cards, charts, progress indicators, and sortable tables for NextDNS analytics.
    Use this tool whenever the user asks for a dashboard, visual overview, or interactive widget
    (e.g., 'show dashboard', 'visualize top domains', 'display device widget', 'show security cards').
    For raw JSON query data without UI rendering, use the respective getAnalytics* API tools instead.

    Sections available via the `section` parameter:
    - "overview" (default): Full overview layout mirroring the NextDNS web UI (KPI cards, queries evolution chart, resolved & blocked domains).
    - "all": Complete dashboard with overview cards plus reasons, devices, root domains, IPs, GAFAM, countries, and security cards.
    - "kpi": Top KPI summary cards (Total Queries, Blocked Queries in red, Queries Blocked rate).
    - "domains": Top resolved domains card with format selection.
    - "blocked_domains": Top blocked domains card with format selection.
    - "reasons": Block reasons breakdown (security/privacy filters and blocklists).
    - "devices": Active client devices and models breakdown.
    - "ips": Client IP addresses and ISP/geo details.
    - "root_domains": Top aggregate root domains.
    - "countries": Traffic breakdown by country destination or origin.
    - "gafam": Traffic dominance share of Google, Apple, Facebook, Amazon, and Microsoft.
    - "security": Encrypted DNS (DoH/DoT) and DNSSEC validation percentage cards.

    Fixed-layout sections: `section="ips"` always renders a table and ignores
    `view_type` (it still forwards `limit`); `section="kpi"` and
    `section="security"` ignore both `view_type` and `limit`. When a non-default
    `view_type` or `limit` is passed to a section that does not apply it, the
    result carries a note naming the ignored argument(s).

    Args:
        profile_id: Profile ID (falls back to NEXTDNS_DEFAULT_PROFILE when omitted).
        from_time: Start of time window (e.g. "-30d", "-7d", "-1d", Unix timestamp). Default "-30d".
        to_time: End of time window (default "now").
        Default window: from_time="-30d" to to_time="now" (30 days).
        limit: Maximum number of rows to display in lists and tables (default 10).
        section: Dashboard section or widget to render (default "overview").
        view_type: Visualization format: "auto" (default: table or card default), "bar", "table", or "pie".
        domain_view: Visualization format for domain cards in overview mode: "table" (default), "bar", or "pie".

    What is fetched is bounded by ``limit``; what is rendered is bounded too. A
    table shows at most its 100 busiest rows, paginated 25 to a page, and a bar or
    pie chart draws its 24 busiest entries with the rest rolled up into one
    "Other" entry (25 entries in all), so the chart's totals still account for
    every row it was sent. A time-series chart draws at most 25 series including
    that rollup. A rendered page still over the 262144-byte result ceiling is
    refused with a ``response_too_large`` payload naming its size rather than
    delivered trimmed.
    """
    return await _overview_dashboard_impl(
        profile_id=profile_id,
        from_time=from_time,
        to_time=to_time,
        limit=limit,
        section=section,
        view_type=view_type,
        domain_view=domain_view,
    )
