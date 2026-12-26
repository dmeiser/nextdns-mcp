"""Widget implementations, section dispatch, and the ``overviewDashboard`` entry tool.

SPDX-License-Identifier: MIT
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Annotated, Any, NamedTuple, Protocol, get_args

from fastmcp.tools.base import ToolResult
from pydantic import AliasChoices, Field

from ...charts import BLOCKED_BAR_COLOR, analytics_range_error
from ...errors import ErrorCode, error_payload
from ...utils import limit_range_error, normalize_time_value, resolve_default_profile
from ..tool_base import RenderedView
from .constants import (
    BLOCKED_DOMAINS_DESCRIPTION,
    BLOCKED_DOMAINS_TITLE,
    DASHBOARD_SECTIONS,
    MAX_TABLE_ROWS,
    RESOLVED_DOMAINS_DESCRIPTION,
    RESOLVED_DOMAINS_TITLE,
    ROOT_DOMAINS_DESCRIPTION,
    ROOT_DOMAINS_TITLE,
    DashboardSection,
    DashboardViewType,
    DomainViewType,
    capped_chart_rows,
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
    MAX_SUMMARY_BYTES,
    cap_summary_markdown,
    format_items_summary,
    gafam_summary_items,
    ip_summary_items,
    overview_top_summary,
)


def _error_result(payload: dict[str, Any]) -> ToolResult:
    return ToolResult(structured_content=payload, is_error=True)


def _wrap_card_result(card: Any, summary_text: str) -> RenderedView | ToolResult:
    from prefab_ui.components import Column

    from ..themes import bounded_app_view
    from .components import build_page_app

    view = Column(gap=4, css_class="p-6", children=[card])
    return bounded_app_view(build_page_app(view), cap_summary_markdown(summary_text), "dashboard card")


@dataclass(frozen=True)
class _CardSpec:
    endpoint: str
    summary_title: str
    summary_noun: str
    items: Callable[[list[dict[str, Any]]], list[tuple[str, int]]]
    build_card: Callable[[Any, list[dict[str, Any]], list[tuple[str, int]], str], Any]
    fetch_extra: Mapping[str, Any] = field(default_factory=dict)


async def _unwrap_card_data(
    fetch: Awaitable[tuple[list[dict[str, Any]] | None, dict[str, Any] | None]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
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
) -> RenderedView | ToolResult:
    data, err = await _unwrap_card_data(
        fetch_card_data(
            profile_id, spec.endpoint, from_time=from_time, to_time=to_time, limit=limit, **spec.fetch_extra
        )
    )
    if err is not None:
        return _error_result(err)
    from . import components

    items = spec.items(data)
    summary = format_items_summary(spec.summary_title, spec.summary_noun, items, sum(q for _, q in items))
    return _wrap_card_result(spec.build_card(components, data, items, view_type), summary)


_RESOLVED_DOMAINS_SPEC = _CardSpec(
    endpoint="domains",
    summary_title=RESOLVED_DOMAINS_TITLE,
    summary_noun="domains",
    items=lambda data: shape_items(data, domain_label),
    build_card=lambda c, _data, items, view_type: c.build_domains_card(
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
    build_card=lambda c, _data, items, view_type: c.build_domains_card(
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
    build_card=lambda c, _data, items, view_type: c.build_domains_card(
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
    build_card=lambda c, _data, items, view_type: c.build_reasons_card(items, view_type=view_type),
)

_DEVICES_SPEC = _CardSpec(
    endpoint="devices",
    summary_title="Device Analytics",
    summary_noun="devices",
    items=lambda data: shape_items(data, device_label),
    build_card=lambda c, data, items, view_type: c.build_devices_card(data, items, view_type=view_type),
)

_IPS_SPEC = _CardSpec(
    endpoint="ips",
    summary_title="IP Analytics",
    summary_noun="IP addresses",
    items=ip_summary_items,
    build_card=lambda c, data, items, _view_type: c.build_ips_card(data, items),
)

_COUNTRIES_SPEC = _CardSpec(
    endpoint="destinations",
    summary_title="Traffic Destinations",
    summary_noun="countries",
    items=lambda data: shape_items(data, destination_label),
    build_card=lambda c, data, items, view_type: c.build_destinations_card(data, items, view_type=view_type),
    fetch_extra={"type": "countries"},
)


async def _gafam_analytics_impl(
    profile_id: str,
    from_time: str | int = "-30d",
    to_time: str | int = "now",
    limit: int = 10,
    view_type: DashboardViewType = "auto",
) -> RenderedView | ToolResult:
    data, err = await _unwrap_card_data(
        fetch_card_data(profile_id, "destinations", from_time=from_time, to_time=to_time, limit=limit, type="gafam")
    )
    if err is not None:
        return _error_result(err)
    from .components import build_gafam_card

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
) -> RenderedView | ToolResult:
    params = build_analytics_params(from_time=from_time, to_time=to_time)
    (encryption_payload, enc_err), (dnssec_payload, sec_err) = await fetch_security_payloads(profile_id, params)
    first_err = enc_err or sec_err
    if first_err:
        return _error_result(first_err)
    from .components import build_security_card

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
) -> RenderedView | ToolResult:
    data, err = await _unwrap_card_data(fetch_card_data(profile_id, "status", from_time=from_time, to_time=to_time))
    if err is not None:
        return _error_result(err)
    from ..themes import bounded_app_view
    from .components import build_kpi_app

    kpis = calculate_status_kpis(data)
    summary = (
        f"[Rendered NextDNS KPI Metrics: {kpis['total']:,} queries, {kpis['blocked']:,} blocked ({kpis['rate']:.2f}%)]"
    )
    return bounded_app_view(build_kpi_app(kpis), cap_summary_markdown(summary), "KPI cards")


class _WidgetHandler(Protocol):
    def __call__(
        self,
        profile_id: str,
        from_time: str | int = "-30d",
        to_time: str | int = "now",
        limit: int = 10,
        view_type: DashboardViewType = "auto",
    ) -> Awaitable[RenderedView | ToolResult]: ...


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
    drifted = sections ^ (page | widgets)
    if not drifted:
        return
    raise RuntimeError(f"DashboardSection and the section handlers drifted: {sorted(drifted)}")


# Run at import, not per request: a section vocabulary that drifted from either
# table must fail on server start, not on the first call that renders it.
_check_section_parity(set(DASHBOARD_SECTIONS), set(_PAGE_SECTIONS), set(_WIDGET_DISPATCH))


def _resolve_domain_view(domain_view: DomainViewType, view_type: DashboardViewType) -> DomainViewType:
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
) -> RenderedView | ToolResult:
    include_extra = section == "all"
    eff_domain_view = _resolve_domain_view(domain_view, view_type)
    payloads = await fetch_overview_payloads(
        pid, from_time, to_time, limit, include_extra=include_extra, domain_view=eff_domain_view, view_type=view_type
    )
    if payloads.error:
        return _error_result(payloads.error)

    from ..themes import bounded_app_view, sanitize_curated_label
    from .components import append_extra_cards, assemble_overview_layout, build_page_app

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
    summary = cap_summary_markdown(
        f"[Rendered NextDNS Dashboard: {kpis['total']:,} queries, {kpis['blocked']:,} blocked ({kpis['rate']:.2f}%). "
        f"{top_summary}]"
    )
    seeded_rows = [
        {"label": sanitize_curated_label(label), "domain": sanitize_curated_label(label), "queries": queries}
        for label, queries in resolved_items[:MAX_TABLE_ROWS]
    ]
    state: dict[str, Any] = {
        "viewMode": eff_domain_view,
        "rows": seeded_rows,
        "chartRows": capped_chart_rows(seeded_rows),
        "records": [],
        "summary": summary,
        "activeSection": section,
        "fromWindow": str(from_time),
        "toWindow": str(to_time),
        "limit": min(limit, MAX_TABLE_ROWS),
        "profileId": pid,
        "selectedDomain": seeded_rows[0]["domain"] if seeded_rows else "",
    }
    return bounded_app_view(build_page_app(view, state=state), summary, "dashboard page")


def _validate_dashboard_arg(name: str, value: Any, allowed_literal: Any) -> dict[str, Any] | None:
    allowed = set(get_args(allowed_literal))
    if value in allowed:
        return None
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        f"Invalid '{name}': {value!r}; allowed values: {sorted(allowed)}",
        **{name: value},
    )


def _validate_overview_dashboard_args(section: Any, view_type: Any, domain_view: Any) -> dict[str, Any] | None:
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
    profile_id: str
    from_time: str | int
    to_time: str | int


class _OverviewWindowError(NamedTuple):
    error: dict[str, Any]


def _overview_preflight(
    profile_id: str | None,
    from_time: str | int,
    to_time: str | int,
) -> _OverviewWindow | _OverviewWindowError:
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
    view_type_ignored = view_type not in ("auto", "table") if section == "ips" else view_type != "auto"
    candidates = (
        ("view_type", view_type_ignored),
        ("limit", section in ("kpi", "security") and limit != 10),
    )
    return [name for name, applies in candidates if applies]


def _with_fixed_layout_note(
    result: RenderedView | ToolResult, section: str, limit: int, view_type: str
) -> RenderedView | ToolResult:
    if not isinstance(result, RenderedView):
        return result
    note = _fixed_layout_ignored_note(section, limit, view_type)
    if note is None:
        return result
    suffix = f"\n{note}"
    remaining = max(MAX_SUMMARY_BYTES - len(suffix.encode("utf-8")), 0)
    summary_markdown = f"{cap_summary_markdown(result.summary_markdown, remaining)}{suffix}"
    return RenderedView(
        summary_markdown=summary_markdown,
        app=result.app,
    )


async def overviewDashboard(
    profile_id: str | None = None,
    from_time: Annotated[str | int, Field(validation_alias=AliasChoices("from_time", "from"))] = "-30d",
    to_time: Annotated[str | int, Field(validation_alias=AliasChoices("to_time", "to"))] = "now",
    limit: Annotated[int, Field(ge=1, le=500)] = 10,
    section: DashboardSection = "overview",
    view_type: DashboardViewType = "auto",
    domain_view: DomainViewType = "table",
) -> RenderedView | ToolResult:
    """Render an interactive visual Prefab UI dashboard or widget (UI ONLY — never use for
    raw aggregate/time-series analytics queries or profile configuration settings).

    This tool is for visual dashboards and interactive UI widgets ONLY — cards, charts,
    progress indicators, and sortable tables. It is NOT for raw analytics JSON: raw
    aggregate or time-series analytics come from the getAnalytics* endpoints (call them
    directly when listed, or find them via search_tools and invoke via call_tool when
    tool search is enabled). It is also NOT for reading or updating profile
    configuration settings (security, privacy, parental, etc.) — those come from
    getSecuritySettings, getPrivacySettings, getSettings, etc. (call them directly
    when listed, or find/invoke them via search_tools/call_tool when tool search is
    enabled).

    Use this tool whenever the user asks for a dashboard, visual overview, or interactive widget
    (e.g., 'show dashboard', 'visualize top domains', 'display device widget', 'show security cards').

    Sections available via the `section` parameter:
    - "overview" (default): Full overview layout mirroring the NextDNS web UI
      (KPI cards, queries evolution chart, interactive explorer, resolved & blocked domains).
    - "all": Complete dashboard with overview cards plus reasons, devices, root
      domains, IPs, GAFAM, countries, and security cards.
    - "kpi": Top KPI summary cards (Total Queries, Blocked Queries in red, Queries Blocked rate).
    - "domains": Visual top resolved domains card ONLY — NOT raw domain analytics (to query
      aggregate domain analytics, call getAnalyticsDomains directly when listed, or
      find/invoke it via search_tools/call_tool when tool search is enabled).
    - "blocked_domains": Top blocked domains card with format selection.
    - "reasons": Block reasons breakdown (security/privacy filters and blocklists).
    - "devices": Active client devices and models breakdown.
    - "ips": Client IP addresses and ISP/geo details.
    - "root_domains": Top aggregate root domains.
    - "countries": Traffic breakdown by country destination or origin.
    - "gafam": Traffic dominance share of Google, Apple, Facebook, Amazon, and Microsoft.
    - "security": Encrypted DNS (DoH/DoT) and DNSSEC query-analytics percentage cards ONLY —
      NOT profile security configuration settings (to read or change security settings such
      as threatIntelligenceFeeds or cryptojacking, call getSecuritySettings /
      updateSecuritySettings directly when listed, or via search_tools/call_tool when
      tool search is enabled).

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
    arg_err = _validate_overview_dashboard_args(section, view_type, domain_view)
    if arg_err is not None:
        return _error_result(arg_err)
    limit_err = limit_range_error(limit)
    if limit_err is not None:
        return _error_result(limit_err)

    window = _overview_preflight(profile_id, from_time, to_time)
    if isinstance(window, _OverviewWindowError):
        return _error_result(window.error)

    handler = _WIDGET_DISPATCH.get(section)
    if handler is not None:
        result = await handler(window.profile_id, window.from_time, window.to_time, limit, view_type)
        return _with_fixed_layout_note(result, section, limit, view_type)

    return await _render_overview_page(
        window.profile_id, window.from_time, window.to_time, limit, section, domain_view, view_type
    )
