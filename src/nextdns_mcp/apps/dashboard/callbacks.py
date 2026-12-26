"""Read-only ``visibility=["app"]`` callbacks for the curated analytics ``FastMCPApp``.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, get_args

from fastmcp.tools.base import ToolResult
from pydantic import AliasChoices, Field

from ...charts import analytics_range_error
from ...errors import ErrorCode, error_payload
from ...transport import is_error_payload
from ...utils import normalize_time_value, resolve_default_profile, sanitize_label
from .constants import (
    DASHBOARD_SECTION_ENDPOINTS,
    MAX_TABLE_ROWS,
    DashboardSection,
    capped_chart_rows,
    sanitize_curated_label,
)
from .data import (
    calc_rate,
    calculate_status_kpis,
    destination_label,
    device_label,
    domain_label,
    fetch_card_data,
    fetch_overview_payloads,
    fetch_security_payloads,
    gafam_rows,
    ip_label,
    item_queries,
    payload_data,
    reason_label,
    shape_items,
)

OptionalProfileId = Annotated[str | None, Field(description="NextDNS profile ID (optional default fallback).")]

_SECTION_EXTRA_PARAMS: dict[str, dict[str, str]] = {
    "domains": {"status": "default"},
    "blocked_domains": {"status": "blocked"},
    "root_domains": {"root": "true"},
    "countries": {"type": "countries"},
}

_SECTION_LABEL_FNS: dict[str, Callable[[dict[str, Any]], str]] = {
    "domains": domain_label,
    "blocked_domains": domain_label,
    "root_domains": domain_label,
    "reasons": reason_label,
    "devices": device_label,
    "ips": ip_label,
    "countries": destination_label,
}


def _error_result(payload: dict[str, Any]) -> ToolResult:
    return ToolResult(structured_content=payload, is_error=True)


def _rows_from_items(items: list[tuple[str, int]]) -> list[dict[str, Any]]:
    return [{"label": label, "domain": label, "queries": queries} for label, queries in items[:MAX_TABLE_ROWS]]


def _finalize_refresh(result: dict[str, Any] | ToolResult) -> dict[str, Any] | ToolResult:
    if isinstance(result, ToolResult):
        return result
    rows = [
        {
            **row,
            "label": sanitize_curated_label(row.get("label")),
            "domain": sanitize_curated_label(row.get("domain") or row.get("label")),
            "queries": max(item_queries(row), 0),
        }
        for row in result["rows"]
    ]
    return {**result, "rows": rows, "chartRows": capped_chart_rows(rows)}


async def _refresh_overview(
    section: str, profile_id: str, from_time: str | int, to_time: str | int, limit: int
) -> dict[str, Any] | ToolResult:
    payloads = await fetch_overview_payloads(profile_id, from_time, to_time, limit=limit, include_extra=False)
    if payloads.error is not None:
        return _error_result(payloads.error)
    kpis = calculate_status_kpis(payload_data(payloads.status))
    items = shape_items(payloads.resolved_domains, domain_label)
    return {
        "rows": _rows_from_items(items),
        "summary": f"{section}: {kpis['total']:,} queries, {kpis['blocked']:,} blocked ({kpis['rate']:.2f}%)",
    }


async def _refresh_kpi(
    profile_id: str, from_time: str | int, to_time: str | int, limit: int
) -> dict[str, Any] | ToolResult:
    data, err = await fetch_card_data(profile_id, "status", from_time=from_time, to_time=to_time, limit=limit)
    if err is not None:
        return _error_result(err)
    kpis = calculate_status_kpis(data or [])
    rows = [
        {"label": "Total Queries", "domain": "Total Queries", "queries": kpis["total"]},
        {"label": "Blocked Queries", "domain": "Blocked Queries", "queries": kpis["blocked"]},
    ]
    return {
        "rows": rows,
        "summary": f"kpi: {kpis['total']:,} queries, {kpis['blocked']:,} blocked ({kpis['rate']:.2f}%)",
    }


async def _refresh_security(profile_id: str, from_time: str | int, to_time: str | int) -> dict[str, Any] | ToolResult:
    params = {"from": from_time, "to": to_time}
    (enc_payload, enc_err), (sec_payload, sec_err) = await fetch_security_payloads(profile_id, params)
    first_err = enc_err or sec_err
    if first_err is not None:
        return _error_result(first_err)
    enc_val, enc_total, enc_pct = calc_rate(payload_data(enc_payload), "encrypted")
    sec_val, sec_total, sec_pct = calc_rate(payload_data(sec_payload), "validated")
    return {
        "rows": [
            {"label": "Encrypted DNS", "domain": "Encrypted DNS", "queries": enc_val},
            {"label": "DNSSEC Validated", "domain": "DNSSEC Validated", "queries": sec_val},
        ],
        "summary": (
            f"security: Encrypted DNS {enc_pct:.2f}% ({enc_val:,}/{enc_total:,}), "
            f"DNSSEC {sec_pct:.2f}% ({sec_val:,}/{sec_total:,})"
        ),
    }


async def _refresh_gafam(
    profile_id: str, from_time: str | int, to_time: str | int, limit: int
) -> dict[str, Any] | ToolResult:
    data, err = await fetch_card_data(
        profile_id, "destinations", from_time=from_time, to_time=to_time, limit=limit, type="gafam"
    )
    if err is not None:
        return _error_result(err)
    chart_data, _ = gafam_rows(data or [])
    items = [(row["label"], int(row["queries"])) for row in chart_data]
    return {
        "rows": _rows_from_items(items),
        "summary": f"gafam: {sum(q for _, q in items):,} queries across {len(items)} companies",
    }


async def _refresh_card(
    section: str, profile_id: str, from_time: str | int, to_time: str | int, limit: int
) -> dict[str, Any] | ToolResult:
    endpoint = DASHBOARD_SECTION_ENDPOINTS[section]
    extra = _SECTION_EXTRA_PARAMS.get(section, {})
    data, err = await fetch_card_data(profile_id, endpoint, from_time=from_time, to_time=to_time, limit=limit, **extra)
    if err is not None:
        return _error_result(err)
    items = shape_items(data or [], _SECTION_LABEL_FNS[section])
    return {
        "rows": _rows_from_items(items),
        "summary": f"{section}: {sum(q for _, q in items):,} queries across {len(items)} items",
    }


async def refreshDashboardSection(
    section: DashboardSection = "overview",
    from_time: Annotated[str | int, Field(validation_alias=AliasChoices("from_time", "from"))] = "-30d",
    to_time: Annotated[str | int, Field(validation_alias=AliasChoices("to_time", "to"))] = "now",
    profile_id: OptionalProfileId = None,
    limit: Annotated[int, Field(ge=1, le=500)] = 25,
) -> dict[str, Any] | ToolResult:
    """Refresh one dashboard section via read-only NextDNS analytics requests."""
    if section not in get_args(DashboardSection):
        return _error_result(
            error_payload(
                ErrorCode.INVALID_ARGUMENT,
                f"Invalid 'section': {section!r}; allowed values: {sorted(get_args(DashboardSection))}",
                section=section,
            )
        )
    resolved, profile_err = resolve_default_profile(profile_id)
    if profile_err is not None or resolved is None:
        return _error_result(profile_err or error_payload(ErrorCode.INTERNAL_ERROR, "Profile resolution failed"))
    norm_from = normalize_time_value(from_time)
    norm_to = normalize_time_value(to_time)
    range_err = analytics_range_error(norm_from, norm_to)
    if range_err is not None:
        return _error_result(range_err)

    if section in ("overview", "all"):
        result = await _refresh_overview(section, resolved, norm_from, norm_to, limit)
    elif section == "kpi":
        result = await _refresh_kpi(resolved, norm_from, norm_to, limit)
    elif section == "security":
        result = await _refresh_security(resolved, norm_from, norm_to)
    elif section == "gafam":
        result = await _refresh_gafam(resolved, norm_from, norm_to, limit)
    else:
        result = await _refresh_card(section, resolved, norm_from, norm_to, limit)
    return _finalize_refresh(result)


def make_domain_lookup(
    doh_lookup: Callable[..., Awaitable[dict[str, Any]]],
) -> Callable[..., Awaitable[dict[str, Any] | ToolResult]]:
    """Build the ``domainLookup`` app callback around an injected DoH lookup.

    The apps layer never imports the tools layer, so the composition layer
    (``server``) passes ``tools.doh.dohLookup`` in at build time instead of
    this module importing it.
    """

    async def domainLookup(
        domain: str,
        profile_id: OptionalProfileId = None,
    ) -> dict[str, Any] | ToolResult:
        """Read-only DoH drill-down returning ``{"records": [...], "summary": "..."}``."""
        payload = await doh_lookup(domain=domain, profile_id=profile_id, record_type="A")
        if is_error_payload(payload):
            return _error_result(payload)
        data = payload.get("data") if isinstance(payload, dict) else {}
        answers = data.get("Answer") if isinstance(data, dict) else None
        records: list[dict[str, Any]] = []
        if isinstance(answers, list):
            records.extend(
                {
                    "name": sanitize_label(entry.get("name") or domain),
                    "type": entry.get("type"),
                    "TTL": entry.get("TTL"),
                    "data": sanitize_label(entry.get("data") or ""),
                }
                for entry in answers[:50]
                if isinstance(entry, dict)
            )
        safe_domain = sanitize_label(domain)
        return {
            "records": records,
            "summary": f"DoH {safe_domain}: {len(records)} record(s)",
        }

    return domainLookup
