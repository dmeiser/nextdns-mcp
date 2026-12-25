"""Shared validation and normalization helpers for NextDNS MCP Server.

SPDX-License-Identifier: MIT

This module validates and normalizes values - profile ids, time ranges,
``partials`` spellings, query-param shapes - and renders structured validator
violations as bounded, wrapper-free text. It imports no network layer: the
request path lives in ``transport``, the access control in ``client``, and the
names those layers share (the profile-id shape, the hint its failures repeat)
live in ``constants`` so no module here has to import a transport to describe
an id. The private-file open lives in dependency-free ``private_fs`` so the
call log does not inherit this module's server state.
"""

import asyncio
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .config import BOOL_FALSE_TOKENS, BOOL_TRUE_TOKENS, current_server_config, get_default_profile
from .constants import PROFILE_ID_HINT, SAFE_PROFILE_ID_PATTERN, sanitize_template_text
from .errors import ErrorCode, cap_with_marker, error_payload


async def await_uninterruptibly(task: asyncio.Future[Any]) -> bool:
    """Wait for ``task`` to finish even if the caller is cancelled repeatedly.

    Returns ``True`` when a cancellation reached the caller while waiting, so
    the caller can finish its teardown and re-raise cancellation afterwards.
    Task failures are retrieved (and never raised here) so ``task.exception()``
    can never warn after teardown.
    """
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                break
            cancelled = True
        except Exception:
            break
    if not task.cancelled():
        task.exception()
    return cancelled


def _record_absorbed_cancellation(absorbed_sink: list[bool] | None) -> None:
    """Keep the flag even when the awaited worker's own failure is re-raised."""
    if absorbed_sink is not None:
        absorbed_sink.append(True)


async def settle_task(task: "asyncio.Future[Any]", absorbed_sink: list[bool] | None = None) -> tuple[Any, bool]:
    """Wait out cancellation and return ``(result, absorbed_cancellation)``.

    A thread started by ``asyncio.to_thread`` cannot be cancelled: when the
    awaiting task is cancelled, the worker keeps running and its result still
    exists. Each absorbed cancellation is cleared before waiting again; the
    boolean lets the caller re-raise only after its own cleanup is complete.
    """
    absorbed = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            absorbed = True
            _record_absorbed_cancellation(absorbed_sink)
            current = asyncio.current_task()
            if current is None:
                raise RuntimeError("settle_task lost the calling task while waiting out a worker") from exc
            current.uncancel()
    return (None if task.cancelled() else task.result(), absorbed)


def is_safe_profile_id(value: str | int) -> bool:
    """Return True if value is a valid NextDNS profile ID."""
    return bool(SAFE_PROFILE_ID_PATTERN.match(str(value)))


def is_integer_shaped(value: str) -> bool:
    """Return True if value is a string that represents an integer.

    Decimal digits (optionally signed with ``-``) qualify, so non-decimal
    digit-like characters such as ``"²"`` are rejected instead of relying on
    ``int()`` accepting them inconsistently.
    """
    try:
        int(value)
        return value.isdecimal() or (value.startswith("-") and value[1:].isdecimal())
    except ValueError:
        return False


def is_float_shaped(value: str) -> bool:
    """Return True if value is a string that could represent a float.

    At most one ``.`` and one ``-`` are ignored when testing for decimal digits,
    so malformed values (``"3.14.15"``) and Unicode digit-like characters
    (``"1.²"``) are rejected. Parsing may still fail for an accepted shape; the
    caller is responsible for handling that.
    """
    value = value.removeprefix("-")
    return value.replace(".", "", 1).isdecimal()


def _missing_profile_payload() -> dict[str, Any]:
    """The payload for a call that named no profile id at all.

    An absent ``profile_id`` is an absent required argument like any other, so
    it reports the one uniform ``missing_required_argument`` code (ADR 0010
    §3) instead of a profile-id-specific code no other surface emits.
    """
    return error_payload(
        ErrorCode.MISSING_REQUIRED_ARGUMENT,
        "No profile_id provided and NEXTDNS_DEFAULT_PROFILE not set",
        hint="Provide profile_id parameter or set NEXTDNS_DEFAULT_PROFILE environment variable",
    )


def _profile_id_missing(value: str | int | None) -> bool:
    """True when a profile id names nothing: ``None`` or a blank string.

    "Missing" is an explicit test, not truthiness: ``profile_id=0`` is a caller
    error that must surface as ``invalid_profile_id``, not silently select the
    default. Whitespace-only strings carry no id and count as missing.
    """
    return value is None or (isinstance(value, str) and not value.strip())


def _current_default_profile() -> str | None:
    """The default profile for this call: the serving server's snapshot if one exists."""
    config = current_server_config()
    return get_default_profile() if config is None else config.default_profile


def _defaulted_profile(profile_id: str | int | None) -> str | int | None:
    """The explicit profile_id, or the configured default when the caller named none."""
    if _profile_id_missing(profile_id):
        return _current_default_profile()
    return profile_id


def _invalid_profile_id_payload(profile_id: str | int) -> dict[str, Any]:
    """The typed error for a profile id that fails the API-shape check.

    Both resolution paths report a bad format through this one payload so the
    message and hint cannot drift between the defaulted and the required path.
    """
    return error_payload(
        ErrorCode.INVALID_PROFILE_ID,
        f"Invalid profile_id format: {profile_id}",
        hint=PROFILE_ID_HINT,
    )


def resolve_profile_id(
    profile_id: str | int | None = None,
    *,
    allow_default: bool = True,
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve and validate a NextDNS profile ID with optional default fallback.

    Args:
        profile_id: The profile ID to resolve and validate, or None.
        allow_default: If True (default), fall back to the configured default
            profile when profile_id is None or empty. If False, profile_id is
            mandatory.

    Returns:
        A tuple of ``(resolved_profile_id, error_payload)``. On success, the
        first element is the validated profile ID string and the second is
        None. On failure, the first element is None and the second
        is a standardized error payload dict.
    """
    if allow_default:
        target_profile: str | int | None = _defaulted_profile(profile_id)
        if target_profile is None or _profile_id_missing(target_profile):
            return None, _missing_profile_payload()
        if not is_safe_profile_id(target_profile):
            return None, _invalid_profile_id_payload(target_profile)
        return str(target_profile), None

    return _resolve_required_profile_id(profile_id)


def _resolve_required_profile_id(profile_id: str | int | None) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve a mandatory profile_id: no NEXTDNS_DEFAULT_PROFILE fallback."""
    # Keep the explicit None check: _profile_id_missing returns bool, so mypy
    # only narrows profile_id to str | int through `is None` (as at line 122).
    if profile_id is None or _profile_id_missing(profile_id):
        return None, error_payload(
            ErrorCode.MISSING_REQUIRED_ARGUMENT,
            "profile_id is required for this tool; NEXTDNS_DEFAULT_PROFILE is not used by this operation",
        )
    if not is_safe_profile_id(profile_id):
        return None, _invalid_profile_id_payload(profile_id)
    return str(profile_id), None


def resolve_default_profile(profile_id: str | int | None = None) -> tuple[str, None] | tuple[None, dict[str, Any]]:
    """Resolve a profile id with the ``NEXTDNS_DEFAULT_PROFILE`` fallback, or the payload that stopped it.

    The three composite tools resolve with the fallback, and the guard against
    a resolver that answers with neither an id nor an error belongs here: a
    per-tool ``assert`` is stripped by ``python -O`` and the tool then builds
    a ``/profiles/None/...`` URL, and three copies of the same
    ``internal_error`` drift apart one tool at a time.
    """
    target, error = resolve_profile_id(profile_id, allow_default=True)
    if error is not None:
        return None, error
    if target is None:
        return None, error_payload(ErrorCode.INTERNAL_ERROR, "Profile resolution failed")
    return target, None


VALIDATION_DETAIL_LIMIT = 5
VALIDATION_DETAIL_MSG_CHARS = 300


def _format_error_location(loc: Sequence[Any], prefix: str = "") -> str:
    """Render one violation location as a dotted path (``<arguments>`` when root-level)."""
    parts = [str(part) for part in loc]
    if prefix:
        parts = [prefix, *parts]
    return ".".join(parts) if parts else "<arguments>"


def format_validation_entries(
    entries: Sequence[Mapping[str, Any]], *, prefix: str = "", total_count: int | None = None
) -> str:
    """Render structured validator violations as bounded text the caller can branch on.

    One reading of the bounded-violation contract shared by the generated-tool
    schema layer and the hand-written tool bases (ADR 0001 §7, ADR 0010 §3):
    at most ``VALIDATION_DETAIL_LIMIT`` violations are named, each message capped
    at ``VALIDATION_DETAIL_MSG_CHARS`` characters, and the rest are counted -
    never the raw exception text, which carries internal call-shape wrappers
    (``call[toolName]``) and validator documentation URLs.

    ``total_count`` is the exact number of violations behind ``entries`` for
    callers that keep only a bounded prefix in memory (the chunked body
    validator retains at most ``VALIDATION_DETAIL_LIMIT`` shifted entries and
    counts the rest): the ``and N more`` tail then stays exact without the
    caller ever materializing a million error dicts to count them. Without it,
    the count is read from ``len(entries)``.
    """
    rendered = [
        f"{_format_error_location(err.get('loc', ()), prefix)}: {str(err.get('msg', ''))[:VALIDATION_DETAIL_MSG_CHARS]}"
        for err in entries[:VALIDATION_DETAIL_LIMIT]
    ]
    extra = (total_count if total_count is not None else len(entries)) - VALIDATION_DETAIL_LIMIT
    if extra > 0:
        rendered.append(f"and {extra} more")
    return "; ".join(rendered)


def truncate_at_boundary(text: str, limit: int, *, sentence: bool = False) -> str:
    """Cut ``text`` to ``limit`` chars, preferring a boundary near the budget over a mid-word cut.

    Text at or below ``limit`` is returned unchanged. Otherwise the cut lands on
    the last newline at or after the halfway point of the budget (``limit // 2``)
    — and, when ``sentence`` is true, the last ``". "`` sentence break as well,
    keeping the sentence's period. A boundary earlier than halfway would discard
    more than half the budget, so it does not qualify: a text with no qualifying
    boundary is hard-cut at the budget itself, and the cut CAN land mid-sentence.
    Both truncate-to-budget callers (published spec descriptions and
    search-result descriptions) share this one boundary selection so the two
    paths cannot drift apart.
    """
    if len(text) <= limit:
        return text
    cut = text[:limit]
    boundary = cut.rfind("\n")
    if sentence:
        boundary = max(boundary, cut.rfind(". "))
    if boundary < limit // 2:
        return cut.rstrip()
    step = 1 if cut[boundary] == "\n" else 2
    return cut[: boundary + step].rstrip()


ANALYTICS_LIMIT_MIN = 1
ANALYTICS_LIMIT_MAX = 500


def is_usable_integer(value: Any) -> bool:
    """Whether ``value`` can be read as an integer argument by a range check.

    ``bool`` is refused rather than read as its integer value: a caller that
    sent a flag gets an error instead of a silent rewrite of its request.
    A ``float`` is refused as well, and not only when it is fractional: a
    range check cannot see either of the two ways a float escapes it.
    ``float("nan")`` compares False against BOTH bounds (``nan < 1`` and
    ``nan > 500``), so it passes a ``min <= value <= max`` gate without ever
    being named, and a fractional float sits inside every integer band, so
    ``1.5`` is answered as a request for one and a half of something. A
    direct Python caller reaches these validators without the tool schema
    in front of it.
    """
    return isinstance(value, int) and not isinstance(value, bool)


def limit_range_error(limit: Any) -> dict[str, Any] | None:
    """The typed error for a ``limit`` outside ``1..500``, or None when it is usable.

    The value must be an ``int`` in that band; see ``is_usable_integer`` for why
    ``bool`` and ``float`` are refused before the comparison rather than read
    through it. A non-numeric value (e.g. a string reaching this helper from a
    direct Python caller, bypassing the tool schema) is refused with the same
    typed payload instead of raising ``TypeError`` on the range comparison.
    """
    if not is_usable_integer(limit) or limit < ANALYTICS_LIMIT_MIN or limit > ANALYTICS_LIMIT_MAX:
        return error_payload(
            ErrorCode.INVALID_ARGUMENT,
            f"limit must be between {ANALYTICS_LIMIT_MIN} and {ANALYTICS_LIMIT_MAX}, got {limit}",
            min_limit=ANALYTICS_LIMIT_MIN,
            max_limit=ANALYTICS_LIMIT_MAX,
            limit=limit,
        )
    return None


def build_series_params(
    from_time: str | int | None = None,
    to_time: str | int | None = None,
    interval: int | None = None,
    alignment: str | None = None,
    timezone: str | None = None,
    partials: str | None = None,
) -> dict[str, Any]:
    """Build the query-param dict shared by the analytics ``;series`` endpoints.

    The ``/analytics/{metric};series`` endpoints (``getAnalyticsStatusSeries``
    and its metric-specific peers) are read by both ``plotAnalytics`` and the
    dashboard code, so they build the same parameter set through this one
    helper and cannot drift. The ``;series`` endpoints take no
    ``limit``, so a caller that exposes one (the dashboard) keeps it out of
    this set and validates it on its own.
    """
    return build_query_params(
        **{
            "from": from_time,
            "to": to_time,
            "interval": interval,
            "alignment": alignment,
            "timezone": timezone,
            "partials": partials,
        }
    )


# Unit letters are case-sensitive upstream: "-1M" means months, so do not fold it onto minutes.
RELATIVE_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}
RELATIVE_AMOUNT_PATTERN = r"\d+"
RELATIVE_UNIT_CLASS = "[" + "".join(sorted(RELATIVE_UNIT_SECONDS)) + "]"

NOW_OFFSET_RE = re.compile(rf"^(?i:now)\s*(?:-\s*({RELATIVE_AMOUNT_PATTERN}\s*{RELATIVE_UNIT_CLASS}))?$")
BARE_NEGATIVE_RE = re.compile(rf"^-{RELATIVE_AMOUNT_PATTERN}$")


def normalize_time_value(value: Any) -> Any:
    """Rewrite a ``from``/``to`` argument into a form the API accepts.

    Two shapes arrive live and both fail silently or obscurely upstream:

    - A bare negative number, ``from_time=-86400``. As an absolute Unix
      timestamp that is 1969, so the endpoint answers 200 with no rows and the
      caller has nothing to correct: across three runs the model retried that
      call ~40 times, varying the interval each time. A negative absolute time
      is not a thing, so it is read as the offset it means, in the API's own
      relative-seconds spelling (``-86400s``, verified accepted). Only integer
      seconds are accepted in that spelling; a fractional offset like
      ``-86400.5`` is truncated toward zero (``-86400s``) rather than emitted
      as ``-86400.5s``, which the API rejects, and a sub-second offset
      truncates to ``now``. Non-finite floats (``NaN``, ``Infinity``) survive
      Python's JSON decoder and keep the spelling they have always been sent
      in - ``NaN`` unchanged for the chart layer to resolve, ``-Infinity`` as
      the offset string upstream refuses.
    - ``now-1d``, the Grafana/Prometheus spelling. Upstream answers "`from` must
      be number"; the same span in its own spelling (``-1d``) works.

    Anything else - a Unix timestamp, ISO 8601, ``now``, ``-1d`` - is returned
    unchanged.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return _normalize_numeric_time(value)
    return _normalize_time_text(value)


def _normalize_numeric_time(value: float) -> Any:
    """The offset spelling for a negative number; the number itself otherwise."""
    if isinstance(value, float) and not math.isfinite(value):
        return _non_finite_time(value)
    if value >= 0:
        return value
    whole = int(value)
    return f"{whole}s" if whole else "now"


def _non_finite_time(value: float) -> Any:
    """A non-finite float in the spelling it has always been sent as."""
    return f"{value}s" if value < 0 else value


def _normalize_time_text(value: Any) -> Any:
    """Rewrite the two text spellings the API reads wrongly (see normalize_time_value)."""
    text = str(value).strip()
    match = NOW_OFFSET_RE.match(text)
    if match:
        # ``NOW_OFFSET_RE`` matches any whitespace between amount and unit, so
        # the rewrite strips all of it - an ASCII-space-only replace left
        # "now - 1\td" as the "-1\td" the API refuses.
        return "now" if match.group(1) is None else f"-{re.sub(r'\s+', '', match.group(1))}"
    if BARE_NEGATIVE_RE.match(text):
        return f"{text}s"
    return value


PARTIALS_VALUES = ("none", "all")
# Empty string is not a partials value; unlike environment flags, it must not become "none".
_PARTIALS_ALIASES = {
    **dict.fromkeys(sorted(BOOL_FALSE_TOKENS - {""}), "none"),
    **dict.fromkeys(sorted(BOOL_TRUE_TOKENS), "all"),
}


def normalize_partials(value: Any) -> Any:
    """Map a boolean-ish ``partials`` onto the value the API means by it.

    ``partials=false`` was sent live and answered 400 with an enum error that
    names no allowed values. "no partials" is ``none`` and "partials" is ``all``;
    anything else is left as sent so the tool can reject it by name.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    return _PARTIALS_ALIASES.get(text, text)


def _query_bool(value: Any) -> Any:
    """Render a bool the way the API reads it; every other value passes through."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def build_query_params(**kwargs: Any) -> dict[str, Any]:
    """Build a query-param dict, dropping None values and normalizing booleans."""
    return {k: _query_bool(v) for k, v in kwargs.items() if v is not None}


def tool_properties(tool: Any) -> dict[str, Any]:
    """The parameters a tool declares, as a name -> schema mapping (empty if none).

    One reading of the one contract: the tool's parameter schema is optional,
    and both search ranking and argument relaxation ask for the same mapping.
    """
    return parameters_properties(getattr(tool, "parameters", None))


def parameters_properties(parameters: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``properties`` mapping of an already-fetched parameters schema (empty if none)."""
    return (parameters or {}).get("properties") or {}


def schema_required(schema: dict[str, Any] | None) -> list[str]:
    """The ``required`` list of a JSON-Schema object, as strings ([] if absent).

    One reading of the one contract: the tools publish their parameter schema
    with a ``required`` list, and both the generated-tool layer and the
    disclosure layer name those arguments to callers. Two hand-rolled reads
    of the same field would be two chances to read it differently.
    """
    return [str(name) for name in ((schema or {}).get("required") or [])]


_MAX_LABEL_LENGTH = 200
_LABEL_TRUNCATION_MARKER = "…"


def sanitize_label(value: Any) -> str:
    """Render an upstream-controlled label as plain, bounded text.

    Dashboard rows, model-readable summaries, and chart series labels all carry
    strings from the analytics API, so every extraction point routes through
    this one helper instead of trusting the payload. Control and bidi characters
    are removed, and Prefab's ``{{ ... }}`` delimiters are split so an upstream
    label is never evaluated as a client-side template expression. Values longer
    than ``_MAX_LABEL_LENGTH`` are capped with an ellipsis. Sanitizing must happen
    exactly once, at extraction/shaping time: the cap appends a character, so
    a second pass would see a 201-character label and cut it again.
    """
    text = sanitize_template_text(str(value))
    capped, _ = cap_with_marker(text, _MAX_LABEL_LENGTH, _LABEL_TRUNCATION_MARKER)
    return capped
