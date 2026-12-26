"""Analytics series point budget and ``;series`` response byte ceiling.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from typing import Any, NamedTuple

from fastmcp.utilities.openapi import HTTPRoute

from ..charts import analytics_range_error, current_time, resolve_time_point, series_budget_error
from ..config import current_server_config, get_rest_max_response_bytes
from ..errors import ErrorCode, error_payload
from ..transport import MAX_SERIES_RESPONSE_BYTES, RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE

_UNINTERVALLED_FINEST_DEFAULT = 10800
_UNINTERVALLED_FINEST_WINDOW = 7 * 86400
_UNINTERVALLED_COARSEST_DEFAULT = 86400


def _interval_seconds(value: Any) -> int | None:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def series_budget_for_generated_call(route: HTTPRoute, query: dict[str, Any]) -> dict[str, Any] | None:
    """Prices a generated ``;series`` call against the point budget *before* the
    request goes out, so an over-budget range is refused locally instead of
    burning an upstream call that would only be refused anyway."""
    if ";series" not in route.path or query.get("from") is None:
        return None
    return _price_series_range(query["from"], query.get("to"), _interval_seconds(query.get("interval")))


def _price_series_range(from_time: Any, to_time_raw: Any, interval: int | None) -> dict[str, Any] | None:
    to_time = "now" if to_time_raw is None else to_time_raw
    if interval is None:
        interval = _default_interval_estimate(from_time, to_time)
        if interval is None:
            return analytics_range_error(from_time, to_time)
    return series_budget_error(from_time, to_time, interval)


def _default_interval_estimate(from_time: Any, to_time_raw: Any) -> int | None:
    reference = current_time()
    to_time = "now" if to_time_raw is None else to_time_raw
    start = resolve_time_point(from_time, reference)
    end = resolve_time_point(to_time, reference)
    if start is None or end is None:
        return None
    return (
        _UNINTERVALLED_FINEST_DEFAULT
        if end - start <= _UNINTERVALLED_FINEST_WINDOW
        else _UNINTERVALLED_COARSEST_DEFAULT
    )


class TransportCapabilities(NamedTuple):
    """Capabilities probed once from a transport callable's signature and marker attribute."""

    accepts_cap: bool
    enforces_cap: bool
    accepts_content: bool = False


def transport_capabilities(request: Callable[..., Any]) -> TransportCapabilities:
    """Probes the injected transport's signature instead of assuming support: a
    transport that cannot enforce a cap must never be handed cap kwargs."""
    accepts_cap, accepts_content = _probe_transport_signature(request)
    enforces_cap = bool(getattr(request, RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE, False))
    return TransportCapabilities(accepts_cap, enforces_cap, accepts_content)


def _rest_ceiling() -> int:
    config = current_server_config()
    return get_rest_max_response_bytes() if config is None else config.rest_max_response_bytes


def capped_transport_kwargs(route: HTTPRoute, capabilities: TransportCapabilities) -> dict[str, Any]:
    """The series ceiling is fixed while the REST ceiling is operator-configured;
    a transport that cannot accept a cap gets empty kwargs rather than an
    argument it would reject."""
    if not capabilities.accepts_cap:
        return {}
    if ";series" in route.path:
        return {"max_response_bytes": MAX_SERIES_RESPONSE_BYTES}
    return {"max_response_bytes": _rest_ceiling()}


def ceiling_measured_on_the_wire(capabilities: TransportCapabilities, transport_kwargs: dict[str, Any]) -> bool:
    """Return True when the answering transport already enforced the byte ceiling."""
    return bool(transport_kwargs) and capabilities.enforces_cap


def _has_keyword(parameters: Any, name: str) -> bool:
    named = parameters.get(name)
    if named is not None and named.kind in (named.KEYWORD_ONLY, named.POSITIONAL_OR_KEYWORD):
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def _probe_transport_signature(request: Callable[..., Any]) -> tuple[bool, bool]:
    try:
        parameters = inspect.signature(request).parameters
    except (TypeError, ValueError):
        return False, False
    return _has_keyword(parameters, "max_response_bytes"), _has_keyword(parameters, "content")


def series_refusal(route: HTTPRoute, payload: Any, ceiling_measured_on_the_wire: bool = False) -> dict[str, Any] | None:
    """None means the result is within budget. When the ceiling was already
    measured on the wire, the transport enforced it and re-checking here would
    only double-refuse an answer the caller never saw."""
    if ";series" not in route.path or not isinstance(payload, dict):
        return None
    if payload.get("code") == ErrorCode.RESPONSE_TOO_LARGE:
        return _series_ceiling_payload(str(route.operation_id), None)
    if ceiling_measured_on_the_wire:
        return None
    return _series_response_ceiling_error(route, payload)


def _series_ceiling_payload(operation_id: str, response_bytes: int | None) -> dict[str, Any]:
    answered = (
        f"{response_bytes} bytes" if response_bytes is not None else f"more than {MAX_SERIES_RESPONSE_BYTES} bytes"
    )
    extra: dict[str, Any] = {"max_response_bytes": MAX_SERIES_RESPONSE_BYTES}
    if response_bytes is not None:
        extra["response_bytes"] = response_bytes
    return error_payload(
        ErrorCode.RESPONSE_TOO_LARGE,
        f"{operation_id} answered {answered}, more than the "
        f"{MAX_SERIES_RESPONSE_BYTES}-byte series response ceiling; the range/interval produced "
        "more data than this server returns in one tool result",
        hint="use a larger interval or a shorter range, or read an aggregate endpoint instead of ;series",
        **extra,
    )


def _series_response_ceiling_error(route: HTTPRoute, payload: Any) -> dict[str, Any] | None:
    size = len(json.dumps(payload, default=str))
    if size <= MAX_SERIES_RESPONSE_BYTES:
        return None
    return _series_ceiling_payload(str(route.operation_id), size)
