"""Shared time-series primitives: range resolution, payload shape, chart rows, series budgets and render caps.

Both hand-written analytics surfaces consume this module - ``tools.plots`` plots one
series, ``tools.dashboard`` renders many - and neither one owns it. The primitives
used to live in ``tools.plots`` and be imported by name from there, which made a
rename inside the plotting tool a silent break in the dashboard and left a 1,100-line
module reaching across a module boundary for ``_``-prefixed names. Public names here
are the contract; the ``_``-prefixed helpers are this module's own detail.

Nothing in this module imports the Prefab UI component library. The builders that
need it - the dashboard theme, the ``ChartSeries`` metadata, the shared
``AreaChart`` factory - live beside it in ``chart_ui`` (issue #550). The split is
what lets ``spec_tools``, the door every generated tool stands behind, price a
series request through this module without pulling the component tree into a
process that renders nothing.

SPDX-License-Identifier: MIT
"""

import math
import re
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, NamedTuple

from .constants import BLOCKED_BAR_COLOR as BLOCKED_BAR_COLOR
from .constants import DEFAULT_BAR_COLOR as DEFAULT_BAR_COLOR
from .errors import ErrorCode, error_payload
from .utils import RELATIVE_AMOUNT_PATTERN, RELATIVE_UNIT_CLASS, RELATIVE_UNIT_SECONDS

PLOT_MAX_POINTS = 2000

# Downsample the visual payload independently of the upstream series budget to
# bound MCP/LLM context size.
PLOT_CHART_MAX_POINTS = 250

# Browser JSON.parse loses integer precision beyond this range (issue #763).
_MAX_EXACT_JSON_INTEGER = 2**53 - 1

# A 500-row upstream answer otherwise becomes 500 rendered bars or slices (issue #789).
CHART_MAX_CATEGORIES = 25

CHART_MAX_SERIES = 25

CHART_ROLLUP_LABEL = "Other"

# Shared series palette (issue #1262): the primary series and the blocked
# series take these colours on every hand-written analytics surface.
# They live here, in the UI-free module, so ``chart_ui`` and the dashboard
# builders reference one definition instead of repeating hex literals;
# putting them in ``chart_ui`` would drag ``prefab_ui`` into this module.

_RELATIVE_TIME_RE = re.compile(rf"^(-?)({RELATIVE_AMOUNT_PATTERN})({RELATIVE_UNIT_CLASS})$")


def _parse_series_timestamp(value: str) -> datetime:
    """Parse an ISO 8601 timestamp returned by the NextDNS API.

    Uses ``datetime.fromisoformat`` (which, on the supported Python >=3.12,
    already handles ``'Z'`` suffixes, offsets without colons, and microsecond
    fractions of any length).

    A value carrying no timezone is anchored to UTC, so the same string always
    denotes the same instant no matter which machine resolves it.

    Raises:
        ValueError: If the value matches none of the supported formats.
    """
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _bounded_int_count(value: int) -> int:
    """Keep only integers a JSON client can read exactly."""
    return value if abs(value) <= _MAX_EXACT_JSON_INTEGER else 0


def _finite_query_count(value: Any) -> int | float:
    """Return a JSON-plottable numeric query count, or 0 for anything else.

    Non-numeric strings, NaN/Infinity, and integers too large to survive JSON
    parsing are upstream data, not plottable counts. Coalescing them to 0 keeps
    the series shape intact without handing a value the chart renderer cannot
    draw (issue #763).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    # Python ints stay finite beyond the C-double range, but a JSON client
    # cannot represent them exactly. math.isfinite would overflow on conversion.
    if isinstance(value, int):
        return _bounded_int_count(value)
    return value if math.isfinite(value) else 0


class _PreparedSeries(NamedTuple):
    """One series' metadata paired with its validated query counts."""

    series: dict[str, Any]
    queries: list[int | float]


def _query_values(series: dict[str, Any]) -> list[Any] | tuple[Any, ...]:
    """Return a series' query entries, tolerating a missing/null field."""
    queries = series.get("queries")
    return queries if isinstance(queries, (list, tuple)) else []


def _validated_series_queries(series: dict[str, Any]) -> list[int | float]:
    """Return one series' query entries as finite numbers, in interval order."""
    return [_finite_query_count(value) for value in _query_values(series)]


def _validated_pairs(series_data: list[dict[str, Any]]) -> list[_PreparedSeries]:
    """Validate each series' query counts once, keeping the source metadata."""
    return [_PreparedSeries(series, _validated_series_queries(series)) for series in series_data]


def _with_queries(pair: _PreparedSeries, queries: list[int | float]) -> _PreparedSeries:
    """Pair a series' metadata with new query counts, keeping the dict in sync."""
    return _PreparedSeries({**pair.series, "queries": queries}, queries)


def _extract_series_queries(series_data: list[dict[str, Any]]) -> list[list[int | float]]:
    """Read and validate each series' query list once, in series order.

    A missing or null ``queries`` value becomes an empty list here, which is the
    same coalescing the per-point build used to repeat for every timestamp.
    Every retained entry is a finite number so neither this builder nor the
    bucketer downstream can put an unplottable value in the chart.
    """
    return [_validated_series_queries(series) for series in series_data]


def _build_chart_point(
    time_str: str,
    time_index: int,
    query_lists: list[list[int | float]],
    series_keys: list[str],
) -> dict[str, Any]:
    """Validate timestamp and return a single time-aligned data point.

    ``query_lists`` is each series' query list prepared once by the caller (see
    ``_extract_series_queries``) and ``series_keys`` the matching ``series_<n>`` keys,
    so building a point does no per-series lookups or key formatting.
    """
    _parse_series_timestamp(time_str)
    point: dict[str, Any] = {"time": time_str}
    for key, queries in zip(series_keys, query_lists, strict=True):
        point[key] = queries[time_index] if time_index < len(queries) else 0
    return point


def build_chart_data(
    times: list[str],
    series_data: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build the list of data rows for the Prefab LineChart.

    Each series' query list is extracted before the timestamp loop, so a chart of
    N intervals over M series reads M query lists instead of N x M of them
    (issue #434).
    """
    query_lists = _extract_series_queries(series_data)
    series_keys = [f"series_{idx}" for idx in range(len(query_lists))]
    return [_build_chart_point(t, idx, query_lists, series_keys) for idx, t in enumerate(times)]


def _bounded_total(total: Any) -> int | float:
    """Apply the JSON exact-integer bound to a final numeric aggregate."""
    return _bounded_int_count(total) if isinstance(total, int) else total


def _sum_validated(values: Iterable[int | float]) -> int | float:
    """Sum validated counts without the JSON integer bound, guarding float overflow."""
    total: int | float = 0
    for value in values:
        try:
            total += value
        except OverflowError:
            return 0
        if isinstance(total, float) and not math.isfinite(total):
            return 0
    return total


def _sum_query_bucket(values: Iterable[int | float]) -> int | float:
    """Sum one bucket, falling back to 0 when the aggregate is unplottable.

    Valid counts are JSON-safe integers or finite floats. Adding a large int
    to a float at the edge of the double range can raise during conversion, and
    a sum of finite floats can reach infinity. Either makes the whole bucket
    unplottable, so it falls back to zero (issue #763). An integer sum past
    the JSON exact-integer range likewise falls back to zero.
    """
    return _bounded_total(_sum_validated(values))


def _bucket_validated_queries(queries: list[int | float], point_count: int, bucket_size: int) -> list[int | float]:
    """Sum already-validated query counts into chunks of ``bucket_size``."""
    return [
        _sum_query_bucket(queries[start : min(start + bucket_size, point_count)])
        for start in range(0, point_count, bucket_size)
    ]


def _downsample_prepared(
    times: list[str],
    prepared: list[_PreparedSeries],
    max_points: int,
) -> tuple[list[str], list[_PreparedSeries]]:
    """Bucket already-validated series into at most ``max_points`` intervals."""
    point_count = len(times)
    if point_count <= max_points:
        return times, prepared
    bucket_size = math.ceil(point_count / max_points)
    new_times = [times[i] for i in range(0, point_count, bucket_size)]
    new_series = [
        _with_queries(pair, _bucket_validated_queries(pair.queries, point_count, bucket_size)) for pair in prepared
    ]
    return new_times, new_series


def downsample_chart_series(
    times: list[str],
    series_data: list[dict[str, Any]],
    max_points: int = PLOT_CHART_MAX_POINTS,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Downsample the visual chart series into at most ``max_points`` buckets.

    Aggregates each series' per-point query counts by summing within a
    bucket and keeps a representative timestamp per bucket, so the visual
    chart stays compact while totals are preserved. Full-resolution data is
    not retained in the rendered chart.

    Callers that also *report* the interval count report the upstream
    ``len(times)``, not the downsampled length: the chart was drawn with
    fewer points, but the series the caller asked for still had all of them.
    """
    if len(times) <= max_points:
        return times, series_data
    chart_times, prepared = _downsample_prepared(times, _validated_pairs(series_data), max_points)
    return chart_times, [pair.series for pair in prepared]


def _chart_row_queries(row: dict[str, Any]) -> int:
    """The query count a rendered chart row carries; a missing or null value prices at zero."""
    return row.get("queries") or 0


def cap_chart_categories(
    rows: list[dict[str, Any]],
    max_categories: int = CHART_MAX_CATEGORIES,
    rollup_label: str = CHART_ROLLUP_LABEL,
) -> list[dict[str, Any]]:
    """Cap a category chart to its busiest rows, rolling the rest into one entry.

    Bar and pie charts render one row per category, so a caller that asked for 500
    top domains embedded 500 rows in the result for every such chart. The busiest
    ``max_categories - 1`` rows are kept and every omitted query count is summed
    into a final rollup row: the chart stays bounded, and its totals stay the
    caller's. A chart already inside the budget comes back untouched, order
    included - the cap never reshapes a chart the caller can see in full.
    """
    if len(rows) <= max_categories:
        return rows
    ranked = sorted(rows, key=_chart_row_queries, reverse=True)
    kept, omitted = ranked[: max_categories - 1], ranked[max_categories - 1 :]
    rollup = {"label": rollup_label, "queries": sum(_chart_row_queries(row) for row in omitted)}
    return [*kept, rollup]


def _series_rollup(omitted: list[_PreparedSeries], width: int, rollup_label: str) -> _PreparedSeries:
    """Sum the omitted validated series into the one rollup series."""
    totals: list[int | float] = [
        _sum_query_bucket(pair.queries[index] for pair in omitted if index < len(pair.queries))
        for index in range(width)
    ]
    return _PreparedSeries({"name": rollup_label, "queries": totals}, totals)


def _cap_prepared(
    prepared: list[_PreparedSeries],
    max_series: int,
    rollup_label: str,
) -> list[_PreparedSeries]:
    """Cap already-validated series, reusing their validated query lists."""
    if len(prepared) <= max_series:
        return prepared
    ranked = sorted(prepared, key=lambda pair: _sum_validated(pair.queries), reverse=True)
    kept, omitted = ranked[: max_series - 1], ranked[max_series - 1 :]
    width = max((len(pair.queries) for pair in prepared), default=0)
    return [*kept, _series_rollup(omitted, width, rollup_label)]


def cap_chart_series(
    series_data: list[dict[str, Any]],
    max_series: int = CHART_MAX_SERIES,
    rollup_label: str = CHART_ROLLUP_LABEL,
) -> list[dict[str, Any]]:
    """Cap a time-series chart to its busiest series, rolling the rest into one.

    The series a ``;series`` endpoint returns is bounded only by what upstream
    groups - a devices metric on a large network answers one series per device -
    and each one costs a value in every chart row (issue #789). The busiest
    ``max_series - 1`` series are kept and the omitted ones are summed interval by
    interval into a final rollup series, so the chart still accounts for every
    query it was given. A payload already inside the budget comes back untouched.
    """
    if len(series_data) <= max_series:
        return series_data
    prepared = _cap_prepared(_validated_pairs(series_data), max_series, rollup_label)
    return [pair.series for pair in prepared]


def _prepared_total(prepared: list[_PreparedSeries]) -> int | float:
    """Total already-validated query counts, bounded to a JSON-safe integer."""
    return _sum_query_bucket(value for pair in prepared for value in pair.queries)


def series_total_queries(series_data: list[dict[str, Any]]) -> int | float:
    """Total a payload's validated query counts, bounded to a JSON-safe integer."""
    return _prepared_total(_validated_pairs(series_data))


def prepare_chart_series(
    times: list[str],
    series_data: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int | float]:
    """Validate, cap, downsample, and build rows for a chart, plus the validated total.

    Both analytics surfaces run the same ``cap -> downsample -> build``
    pipeline. Validating each series once up front lets the summary total and
    every stage reuse the validated query lists instead of re-reading and
    re-sanitizing them.
    """
    prepared = _validated_pairs(series_data)
    total_queries = _prepared_total(prepared)
    prepared = _cap_prepared(prepared, CHART_MAX_SERIES, CHART_ROLLUP_LABEL)
    chart_times, prepared = _downsample_prepared(times, prepared, PLOT_CHART_MAX_POINTS)
    series_keys = [f"series_{idx}" for idx in range(len(prepared))]
    query_lists = [pair.queries for pair in prepared]
    chart_data = [_build_chart_point(t, idx, query_lists, series_keys) for idx, t in enumerate(chart_times)]
    return chart_data, [pair.series for pair in prepared], total_queries


def current_time() -> float:
    """Return the current Unix time in seconds (indirection keeps tests deterministic)."""
    return time.time()


def _relative_offset_seconds(match: re.Match[str]) -> int:
    """One relative match as whole seconds, with the multiply kept in ``int``.

    A ``float`` sign converts the amount to a double before the unit multiplies,
    so a ~305-digit offset finishes past the float range and answers
    ``inf``/``-inf`` with no ``OverflowError`` for the caller to catch
    (issue #979). Python ints overflow nothing, so only the caller's final
    ``now + offset`` can raise.
    """
    sign = -1 if match.group(1) else 1
    return sign * int(match.group(2)) * RELATIVE_UNIT_SECONDS[match.group(3)]


def _relative_time_seconds(text: str, now: float) -> float | None:
    """Resolve ``now`` and relative offsets (``-1d``, ``+2h``) to Unix seconds.

    Total: an offset with a huge digit count (``-9`` + 400 digits + ``d``) is
    syntactically a relative offset but cannot be added to a float - the
    unresolvable-None path covers it, same as an unparseable one. Past
    CPython's 4300-digit integer-string limit (issue #544) ``int()`` itself
    raises ``ValueError`` on the same kind of input, and the same None is
    the answer.

    The multiplication stays in ``int`` all the way to the addition (see
    ``_relative_offset_seconds``), and the ``isfinite`` read-back covers the
    window where the amount itself is still a representable double but the sum
    is not - an ``inf`` range would have reached ``series_budget_error`` as
    malformed diagnostics.
    """
    if text.lower() == "now":
        return now
    match = _RELATIVE_TIME_RE.match(text)
    if not match:
        return None
    try:
        resolved = now + _relative_offset_seconds(match)
    except (ValueError, OverflowError):
        return None
    return resolved if math.isfinite(resolved) else None


def _absolute_or_iso_seconds(text: str) -> float | None:
    """A bare Unix-seconds number, else an ISO 8601 instant, else None.

    Total over the caller's input domain, not just the well-formed part of it:
    ``float()`` on an integer past the float range and ``datetime.timestamp()``
    on an unrepresentable instant raise ``OverflowError`` (or ``OSError`` on
    some platforms), and an unresolvable value is exactly what the None means
    here - the caller reports an unresolved range through the typed error, so
    an extreme value must not escape as a crash. (Reproduced: a 400-digit
    numeric ``from``.)
    """
    try:
        return float(int(text))
    except (ValueError, OverflowError):
        pass
    try:
        return _parse_series_timestamp(text).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _numeric_seconds(value: float) -> float | None:
    """A finite float for a numeric time point, or None when it cannot be one.

    Non-finite floats (JSON ``Infinity``/``NaN`` survive Python's json decoder)
    resolve to nothing: they bound no range, and letting them through would
    put them in the budget arithmetic and the error text. A Python int past
    the float range (JSON carries arbitrary integers) raises OverflowError on
    the conversion - same unresolvable answer.
    """
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) else None


def resolve_time_point(value: str | int, now: float) -> float | None:
    """Resolve a ``from``/``to`` argument to Unix seconds, or None if unparseable.

    Accepts the forms the analytics endpoints accept: Unix timestamps, ISO 8601
    timestamps, ``now``, and relative offsets such as ``-1d`` or ``-7d``. A
    relative offset's unit letter is read case-sensitively, and an ISO 8601
    value with no timezone is read as UTC. An unparseable value yields None so
    the caller can reject the request instead of forwarding a range whose size
    it cannot bound.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _numeric_seconds(value)
    text = str(value).strip()
    relative = _relative_time_seconds(text, now)
    if relative is not None:
        return relative
    return _absolute_or_iso_seconds(text)


def _format_resolved(seconds: float | None) -> str:
    """Render a resolved time point so an error can name the range it computed.

    An error that only reports the span leaves the caller guessing which of its
    two arguments was wrong: a model that passed from_time=-86400 (a bare
    number, so an absolute Unix timestamp in seconds, i.e. 1969) retried three
    different intervals before anything said so.

    Total: ``fromtimestamp`` refuses values outside the platform's range with
    OverflowError/OSError, and this runs *while reporting* such a refusal - a
    reporter that crashes on its own subject replaces one bad timestamp with
    an internal error. Out-of-range values are named as what they are.
    """
    if seconds is None:
        return "unresolved"
    try:
        return datetime.fromtimestamp(seconds, tz=UTC).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return f"out of range ({seconds!r})"


def _unresolved_range_error(from_time: str | int, to_time: str | int) -> dict[str, Any]:
    """Typed error for a range whose endpoints do not resolve to instants."""
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        (
            f"Could not interpret the requested time range ({from_time!r} to {to_time!r}); "
            "use a Unix timestamp, an ISO 8601 timestamp, 'now', or a relative offset such as '-7d'"
        ),
        from_time=from_time,
        to_time=to_time,
    )


def _empty_range_error(from_time: str | int, to_time: str | int) -> dict[str, Any]:
    """Typed error for a range that does not end after it starts."""
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        f"Requested time range must end after it starts, got {from_time!r} to {to_time!r}",
        from_time=from_time,
        to_time=to_time,
    )


def _budget_exceeded_error(start: float, end: float, span: float, interval: int) -> dict[str, Any]:
    """Typed error naming the point budget the resolved range blows and what to change."""
    max_span = PLOT_MAX_POINTS * interval
    # Two finite endpoints can still subtract to ``inf`` (e.g. -1e308 to +1e308),
    # so the span gets the same out-of-range honesty as its endpoints (issue #979).
    span_text = f"{span:.0f}s" if math.isfinite(span) else "more than 1e308s"
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        (
            f"Requested range spans {span_text} "
            f"({_format_resolved(start)} to {_format_resolved(end)}), more than the {PLOT_MAX_POINTS}-point "
            f"series budget allows at interval={interval}s (at this interval the span must stay under "
            f"{max_span}s to answer at most {PLOT_MAX_POINTS} points); use a larger interval or a "
            "shorter range. A bare number is an absolute Unix timestamp in seconds - a relative range "
            "needs a unit, such as '-1d'"
        ),
        max_points=PLOT_MAX_POINTS,
        max_span_seconds=max_span,
        interval=interval,
        resolved_from=_format_resolved(start),
        resolved_to=_format_resolved(end),
    )


def _range_bounds_or_error(
    from_time: str | int, to_time: str | int, now: float
) -> tuple[float, float] | dict[str, Any]:
    """The resolved ``(start, end)`` of a readable, ordered window, or the typed error for one that is not.

    The check fails closed: a range that does not resolve to a positive span is
    rejected, because an unbounded request is exactly what the budget below
    exists to prevent.
    """
    start = resolve_time_point(from_time, now)
    end = resolve_time_point(to_time, now)
    if start is None or end is None:
        return _unresolved_range_error(from_time, to_time)
    if end <= start:
        return _empty_range_error(from_time, to_time)
    return start, end


def analytics_range_error(
    from_time: str | int,
    to_time: str | int,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Typed error for a ``from``/``to`` window that cannot be read or does not end after it starts.

    Every analytics call owes this much, series or not: an unparseable window
    reaches upstream as a value the API reads differently, where it answers 200
    with no rows or a 400 that names neither argument, so the caller has nothing
    to correct. The point budget in ``series_budget_error`` is the stricter
    check only a ``;series`` call can breach - a non-series endpoint answers
    top-N rows, so its response is bounded by ``limit``, not by the span.
    """
    bounds = _range_bounds_or_error(from_time, to_time, current_time() if now is None else now)
    return bounds if isinstance(bounds, dict) else None


def series_budget_error(
    from_time: str | int,
    to_time: str | int,
    interval: int,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Return a typed error when the series response would exceed the point budget.

    The API returns one point per interval across the requested range, so a wide
    range with a small interval asks for hundreds of thousands of points. A
    ``;series`` call under this budget is streamed by ``_api_request`` under
    ``MAX_SERIES_RESPONSE_BYTES`` (enforced mid-stream, with a serialized
    backstop in ``spec_series.series_refusal``), and ``plotAnalytics`` renders
    it through ``tools.plots._plot_rendered_series`` and ``_build_series_chart``.
    The point budget is enforced where the series request is constructed - as a
    rejection naming the limit, never as a silent substitution of the caller's
    interval, which would return a different series than the one asked for
    (issue #267).

    The budget boundary is exact, not approximate: a series answers one point
    per interval *including both endpoints*, so a span of ``n * interval`` is
    ``n + 1`` points. A span must stay strictly under
    ``PLOT_MAX_POINTS * interval`` for the answer to fit inside the
    ``PLOT_MAX_POINTS`` cap - the old ``<=`` admitted exactly the span that
    answers 2001 points while naming a 2000-point budget.
    """
    bounds = _range_bounds_or_error(from_time, to_time, current_time() if now is None else now)
    if isinstance(bounds, dict):
        return bounds
    start, end = bounds
    # Both endpoints finite still leaves the subtraction able to answer ``inf``,
    # which is over every budget and is formatted without ``inf`` below.
    span = end - start
    if span < PLOT_MAX_POINTS * interval:
        return None
    return _budget_exceeded_error(start, end, span, interval)


def extract_series_fields(payload: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    """Extract the time axis and data rows from a time-series payload.

    Nulls are normalized with ``or`` rather than ``dict.get(key, default)``:
    the default only applies when a key is *absent*, so a JSON ``null`` from
    the API would otherwise reach ``.get()`` and raise ``AttributeError``
    (issue #286). Any other unexpected shape raises and is normalized to an
    ``internal_error`` payload by the caller, like every other failure path.
    """
    meta = payload.get("meta") or {}
    series_meta = meta.get("series") or {}
    return series_meta.get("times") or [], payload.get("data") or []
