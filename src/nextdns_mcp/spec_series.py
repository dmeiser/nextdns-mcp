"""The analytics series point budget and the ``;series`` response ceiling.

This module holds the one responsibility of pricing a generated ``;series``
call before it goes out (the same 2000-point budget ``plotAnalytics``
enforces, with the endpoint's adaptive interval default estimated for calls
that state none) and of refusing an over-wide answer at every layer it can
come back through: the transport's streaming byte cap, measured on the wire,
and the serialized backstop for transports that were never asked to cap.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from typing import Any, NamedTuple

from fastmcp.utilities.openapi import HTTPRoute

from .charts import analytics_range_error, current_time, resolve_time_point, series_budget_error
from .config import get_rest_max_response_bytes
from .errors import ErrorCode, error_payload
from .state import current_server_config
from .transport import MAX_SERIES_RESPONSE_BYTES, RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE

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
    """Refuse a generated ``;series`` call whose range, interval or row count outpoint the budget.

    Two ceilings are enforced before the request is constructed, on every
    call that states a ``from``:

    * Per series: the same 2000-point budget ``plotAnalytics`` enforces
      (issue #267 applies to both doors). A call that names no interval is
      priced at the endpoint's adaptive default rather than passed through:
      probed live 2026-11, windows over 7 days answer at 86400 with **no
      self-cap** - a 4000-day range returns 4000 points - so the old
      "default is already bounded" pass-through was wrong. The estimate is
      10800s for windows up to 7 days (probed: 7d -> 10800) and 86400s above
      it (probed: 30d, 365d, 4000d all answer at 86400), which bounds every
      no-interval call the same way a stated interval is bounded.
    * Across the whole response: rows a ``;series`` endpoint returns are
      capped upstream (a default top-N this server does not publish), so the
      row count is not fully ours to price up front; the fetched payload
      gets a byte ceiling instead (:meth:`_series_response_ceiling_error`).

    A stated ``to`` of 0 is the epoch, not an omission: ``or`` would silently
    swap in ``now`` and re-price the window.
    """
    if ";series" not in route.path or query.get("from") is None:
        return None
    return _price_series_range(query["from"], query.get("to"), _interval_seconds(query.get("interval")))


def _price_series_range(from_time: Any, to_time_raw: Any, interval: int | None) -> dict[str, Any] | None:
    """Price one series call's range, estimating the interval default when unnamed."""
    to_time = "now" if to_time_raw is None else to_time_raw
    if interval is None:
        interval = _default_interval_estimate(from_time, to_time)
        if interval is None:
            return analytics_range_error(from_time, to_time)
    return series_budget_error(from_time, to_time, interval)


def _default_interval_estimate(from_time: Any, to_time_raw: Any) -> int | None:
    """Price the endpoint's adaptive interval default for a no-interval call.

    Probed live 2026-11: windows over 7 days answer at 86400s with no
    self-cap (a 4000-day range returns 4000 points), 7-day windows at
    10800s. Returns None when either endpoint does not resolve, so the
    caller delegates to ``analytics_range_error`` and fails closed locally.
    """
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
    """What one transport callable can be trusted with a response byte ceiling.

    ``accepts_cap`` is the call shape: whether the transport can be handed
    ``max_response_bytes`` at all. ``enforces_cap`` is who measured the body:
    only a transport that declares the capability (see
    ``transport.RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE``) streams under the ceiling,
    so a callable that names the keyword and ignores it keeps the serialized
    backstop in :func:`_series_response_ceiling_error`.

    Both answers belong to the callable and cannot change while it lives, so a
    tool reads them once instead of on every dispatch.
    """

    accepts_cap: bool
    enforces_cap: bool


def transport_capabilities(request: Callable[..., Any]) -> TransportCapabilities:
    """Read both capabilities out of one transport callable."""
    return TransportCapabilities(_transport_accepts_cap(request), _transport_enforces_cap(request))


def _transport_enforces_cap(request: Callable[..., Any]) -> bool:
    """Whether the transport declares that it holds the response under the ceiling itself."""
    return bool(getattr(request, RESPONSE_CAP_ENFORCEMENT_ATTRIBUTE, False))


def _rest_ceiling() -> int:
    """The serving server's configured REST ceiling, or the process-environment value."""
    config = current_server_config()
    return get_rest_max_response_bytes() if config is None else config.rest_max_response_bytes


def capped_transport_kwargs(route: HTTPRoute, capabilities: TransportCapabilities) -> dict[str, Any]:
    """The transport kwargs a call needs: the series cap for ``;series``, the REST cap otherwise.

    The ceiling is a guarantee about *this server's shipped transport*: a
    legacy injected transport without the ``max_response_bytes`` parameter is
    called with no cap kwargs at all, and an injected transport that accepts
    the parameter but ignores it gets no second look either - the serialized
    backstop prices ``;series`` answers only, because aggregate endpoints
    legitimately answer with larger documents. A caller injecting its own
    transport owns its memory bound; the shipped transport enforces both
    ceilings on the wire.
    """
    if not capabilities.accepts_cap:
        return {}
    if ";series" in route.path:
        return {"max_response_bytes": MAX_SERIES_RESPONSE_BYTES}
    return {"max_response_bytes": _rest_ceiling()}


def ceiling_measured_on_the_wire(capabilities: TransportCapabilities, transport_kwargs: dict[str, Any]) -> bool:
    """Whether the transport that answered already held the body under the ceiling.

    Two facts have to hold: the call was actually given the cap, and the
    transport answers for enforcing it. A signature is not the second fact -
    :func:`_transport_accepts_cap` decides only how the call is *shaped*, and an
    injected callable can name ``max_response_bytes`` and ignore it - so the
    serialized backstop in :func:`_series_response_ceiling_error` stays in
    charge of every transport that does not declare the capability, including
    this package's own when a test replaces it by attribute.
    """
    return bool(transport_kwargs) and capabilities.enforces_cap


def _transport_accepts_cap(request: Callable[..., Any]) -> bool:
    """Whether the resolved transport accepts a ``max_response_bytes`` keyword.

    ``transport`` exists so a caller can inject a per-tool request function,
    and a callable written before the cap existed has exactly the legacy
    ``(method, url, params, json_body)`` signature. Passing the cap kwarg to
    such a callable would raise ``TypeError`` before its first line runs, so
    the capability is probed from the signature instead: a legacy transport
    keeps the old call shape, and its oversized ``;series`` answers are still
    refused by the serialized backstop in :func:`series_refusal`. A callable
    whose signature cannot be introspected is treated as legacy for the same
    reason - the unpriced path still enforces the ceiling, the priced one
    must not guess.

    This is a pure read of one callable, not a memo: the answer is taken once
    per tool, where the transport is fixed, instead of being cached for the
    whole process against a key that keeps every transport callable alive.
    """
    return _probe_transport_cap(request)


def _probe_transport_cap(request: Callable[..., Any]) -> bool:
    """Read the capability out of the callable's signature."""
    try:
        parameters = inspect.signature(request).parameters
    except (TypeError, ValueError):
        return False
    named = parameters.get("max_response_bytes")
    if named is not None and named.kind in (named.KEYWORD_ONLY, named.POSITIONAL_OR_KEYWORD):
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def series_refusal(route: HTTPRoute, payload: Any, ceiling_measured_on_the_wire: bool = False) -> dict[str, Any] | None:
    """The typed ceiling refusal for a ``;series`` result, from either layer.

    The transport enforces the cap while streaming and answers with the typed
    ``response_too_large`` payload; that gets the series wording with no
    measured size claimed (nothing was measured - the refusal came from the
    wire). The serialized check is the backstop for a transport that was never
    asked to cap the body, and ``ceiling_measured_on_the_wire`` says whether
    this call's transport was (see
    :func:`ceiling_measured_on_the_wire`): a payload the shipped transport
    streamed in under the cap needs no second measurement, because the second
    measurement re-serializes the whole answer to price a bound the wire
    already enforced. The ceiling is a ``;series`` policy only: aggregate
    endpoints (a wide denylist, a big profile listing) legitimately answer
    with larger documents and are not refused.
    """
    if ";series" not in route.path or not isinstance(payload, dict):
        return None
    if payload.get("code") == ErrorCode.RESPONSE_TOO_LARGE:
        return _series_ceiling_payload(str(route.operation_id), None)
    if ceiling_measured_on_the_wire:
        return None
    return _series_response_ceiling_error(route, payload)


def _series_ceiling_payload(operation_id: str, response_bytes: int | None) -> dict[str, Any]:
    """The typed refusal for a ``;series`` answer over the byte ceiling.

    ``response_bytes`` is the measured size when something measured it (the
    serialized backstop); None when the transport refused mid-stream and the
    only known fact is that the cap was crossed.
    """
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
    """Typed refusal when a fetched ``;series`` payload is too big to hand back.

    The transport enforces ``MAX_SERIES_RESPONSE_BYTES`` while streaming;
    this is the backstop for a transport that answered without being asked to
    cap the body (a legacy injected double, a future custom transport): a
    payload whose JSON is over the ceiling is refused as a typed error rather
    than dumped into the caller's context. Only reached for ``;series``
    routes, and only when :func:`ceiling_measured_on_the_wire` says the
    answering transport did no measuring of its own.

    What it prices is the re-serialized payload, not the bytes that arrived:
    a compact or non-ASCII body can re-dump larger than the wire it came in
    on (``json.dumps`` escapes every non-ASCII character and spaces its
    separators), which is why this is a backstop and the streamed cap is the
    layer that bounds a normal call.
    """
    size = len(json.dumps(payload, default=str))
    if size <= MAX_SERIES_RESPONSE_BYTES:
        return None
    return _series_ceiling_payload(str(route.operation_id), size)
