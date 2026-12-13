"""Bounding what a failed upstream response contributes to an error payload.

The tool result is read by an LLM client, so neither a multi-hundred-KB error
page nor one huge field inside a structured error document may be copied
verbatim into the context window for a request that already failed. This module
owns the character cap, the spec that applies it to an upstream document, the
bounded read of a response body, and the cap-and-marker helper the package
publishes for consumers that cut their own strings. It imports no sibling module
in the package - the recursive bounder it delegates to is
:mod:`nextdns_mcp.json_bounds`, the shared bounder the call log uses too, which
neither this package nor the call log owns.

A name that crosses out of this module is public here (``bound_structured_fields``,
``read_response_body_prefix``, ``cap_with_marker``); the ``_``-prefixed helpers are
this module's own, which is what ``tests/unit/test_error_boundaries.py`` enforces.

SPDX-License-Identifier: MIT
"""

import json
from itertools import islice
from typing import Any

from ..json_bounds import BoundSpec, bound_json, bound_key

MAX_RESPONSE_BODY_CHARS = 2048

MAX_ERROR_PAYLOAD_CHARS = 16 * 1024
MAX_ESSENTIAL_PAYLOAD_CHARS = 4 * 1024

TRUNCATION_MARKER = "... [truncated]"

_TYPED_STRUCTURED_FIELDS = frozenset({"code", "error", "status_code"})
# Callers branch on the singular ``upstream_code`` (e.g. the 404 profile/entry
# hint); the plural ``upstream_codes`` list is kept whenever it fits the cap.
_ESSENTIAL_PAYLOAD_FIELDS = ("error", "code", "status_code", "upstream_code")

MAX_BODY_DEPTH = 64
MAX_BODY_KEYS = 50
MAX_BODY_ITEMS = 20

BODY_OMITTED_ITEMS_KEY = "_omitted_items"

_BODY_BOUNDS = BoundSpec(
    max_string_chars=MAX_RESPONSE_BODY_CHARS,
    string_marker=TRUNCATION_MARKER,
    max_items=MAX_BODY_ITEMS,
    omitted_key=BODY_OMITTED_ITEMS_KEY,
    max_keys=MAX_BODY_KEYS,
    max_depth=MAX_BODY_DEPTH,
    bound_keys=True,
)

# Applied only when the typed essentials alone still exceed the payload cap
# (for example a nested document hidden under ``error``). Small enough that
# even a worst-case container under each essential key fits the cap.
_ESSENTIAL_PAYLOAD_BOUNDS = BoundSpec(
    max_string_chars=512,
    string_marker=TRUNCATION_MARKER,
    max_items=2,
    omitted_key=BODY_OMITTED_ITEMS_KEY,
    max_keys=len(_ESSENTIAL_PAYLOAD_FIELDS),
    max_depth=2,
    bound_keys=True,
)

# ASCII JSON escapes a control character to 6 characters and a non-BMP code
# point to a 12-character surrogate pair (``\uXXXX\uXXXX``), so the essential
# pass above can still serialize past the cap when keys or values hold them.
# Applied per essential value at depth 1, so ``max_keys`` caps only nested
# containers and never drops a root essential key; 32 characters per
# key/string bounds even a fully surrogate-escaped result under the 4 KiB
# essentials budget.
_TIGHT_ESSENTIAL_PAYLOAD_BOUNDS = BoundSpec(
    max_string_chars=32,
    string_marker=TRUNCATION_MARKER,
    max_items=1,
    omitted_key=BODY_OMITTED_ITEMS_KEY,
    max_keys=1,
    max_depth=1,
    bound_keys=True,
)


# Headroom reserved while fitting optional fields for the truncation metadata
# added afterwards (``response_body_truncated`` and ``omitted_fields``).
_TRUNCATION_METADATA_RESERVE = 64

# A UTF-8 codepoint spans at most four bytes; this is the slack kept past the
# character cap so a decode slice ends near a whole codepoint (a trailing
# partial sequence is dropped by the decoder), and the slice is sized so that
# any body longer than it always decodes to more than the cap's worth of
# characters - the truncation flag therefore sees every body it must name.
_UTF8_MAX_CODEPOINT_BYTES = 4
BODY_SLICE_BYTES = MAX_RESPONSE_BODY_CHARS * _UTF8_MAX_CODEPOINT_BYTES + _UTF8_MAX_CODEPOINT_BYTES


def _bound_wide_numbers_in_mapping(value: dict[Any, Any], max_chars: int) -> tuple[dict[Any, Any], bool]:
    """Cap wide numbers inside a mapping, recursively."""
    bounded: dict[Any, Any] = {}
    cut = False
    for key, item in value.items():
        bounded[key], item_cut = _bound_wide_numbers(item, max_chars)
        cut = cut or item_cut
    return bounded, cut


def _bound_wide_numbers_in_sequence(value: list[Any], max_chars: int) -> tuple[list[Any], bool]:
    """Cap wide numbers inside a sequence, recursively."""
    bounded: list[Any] = []
    cut = False
    for item in value:
        bounded_item, item_cut = _bound_wide_numbers(item, max_chars)
        bounded.append(bounded_item)
        cut = cut or item_cut
    return bounded, cut


def _bound_scalar_number(value: Any, max_chars: int) -> tuple[Any, bool]:
    """Cap a JSON number wider than ``max_chars`` to a marked string."""
    text = str(value)
    if len(text) <= max_chars:
        return value, False
    return text[:max_chars] + TRUNCATION_MARKER, True


def _bound_wide_numbers(value: Any, max_chars: int) -> tuple[Any, bool]:
    """Cap JSON numbers wider than ``max_chars`` to a marked string, recursively.

    The shared bounder passes scalars through unchanged; an upstream integer
    with thousands of digits would otherwise survive every string pass intact.
    """
    if isinstance(value, bool):
        return value, False
    if isinstance(value, (int, float)):
        return _bound_scalar_number(value, max_chars)
    if isinstance(value, dict):
        return _bound_wide_numbers_in_mapping(value, max_chars)
    if isinstance(value, list):
        return _bound_wide_numbers_in_sequence(value, max_chars)
    return value, False


def _bound_value(value: Any, spec: BoundSpec = _BODY_BOUNDS, depth: int = 1) -> tuple[Any, bool]:
    """Bound every free-form string and oversized number in a JSON value.

    Strings and numbers are capped at ``spec.max_string_chars`` (at most
    ``MAX_RESPONSE_BODY_CHARS``) and cut values carry ``TRUNCATION_MARKER``;
    dicts and lists are rebuilt with their elements bounded.

    Args:
        value: Any JSON-decoded value.
        spec: The bounds to apply; defaults to the document field spec.
        depth: The level of ``value`` in the document (1 by default: the value
            sits one level below the document root).

    Returns:
        A ``(bounded_value, truncated)`` pair.
    """
    bounded, cut = bound_json(value, spec, depth=depth)
    bounded_numbers, numbers_cut = _bound_wide_numbers(bounded, spec.max_string_chars)
    return bounded_numbers, cut or numbers_cut


def bound_structured_fields(payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Bound free-form keys and values in a copy of an inlined structured error document.

    Every free-form string is capped at ``MAX_RESPONSE_BODY_CHARS`` (dict keys,
    and strings nested in dicts and lists too) and cut strings are flagged with
    ``TRUNCATION_MARKER``, so a multi-hundred-KB upstream ``details`` field
    cannot crowd the LLM context for a request that already failed (issue
    #297), and neither can a field whose *name* is the blob (issue #600).
    Typed fields (``code``, ``error``, ``status_code``) are exempt from the
    key-count cap because the issue #148 contract has callers branch on them,
    but their string values and containers are bounded like every other field.

    Public by name because ``errors.http`` composes the payload this walk bounds.

    The walk is bounded in every dimension, not just string length: nesting
    past ``MAX_BODY_DEPTH`` is projected to None, lists keep their leading
    ``MAX_BODY_ITEMS`` items with the dropped ones named, and the document
    keeps its leading ``MAX_BODY_KEYS`` free-form keys, so no upstream
    document can stall or crash the failure handler with its shape alone
    (issue #753). Any key, item, or subtree the caps dropped flags the cut,
    so the payload's ``response_body_truncated`` marker still names a
    shortened document.

    Args:
        payload: The structured error document; read only, never written to.

    Returns:
        A ``(bounded_payload, truncated)`` pair: the bounded copy the caller
        serves, and True when at least one key or value was truncated. The
        document handed in keeps its contents, so a caller that still holds it
        (a log line, a retry, the next failure built from the same parsed body)
        cannot be handed a half-rewritten version of it.
    """
    typed, free = _split_typed_fields(payload)
    bounded: dict[str, Any] = {}
    collisions: dict[str, int] = {}
    cuts: list[bool] = []
    for key, value in typed.items():
        bounded[key], value_cut = _bound_value(value)
        cuts.append(value_cut)
    for key, value in islice(free.items(), _BODY_BOUNDS.max_keys):
        bounded_key, key_cut = bound_key(bounded, key, _BODY_BOUNDS, collisions)
        bounded[bounded_key], value_cut = _bound_value(value)
        cuts.extend((key_cut, value_cut))
    if len(bounded) < len(payload):
        cuts.append(True)
    return bounded, any(cuts)


def _split_typed_fields(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[Any, Any]]:
    """The typed fields of a structured error document, and the free-form rest.

    The typed fields (``_TYPED_STRUCTURED_FIELDS``) survive the key cap
    whatever their value type - the issue #148 contract has callers branch on
    them, and ``status_code`` is a number - so they are lifted out before the
    cap counts. Their values are still bounded at every depth and string length.
    """
    typed: dict[str, Any] = {}
    free: dict[Any, Any] = {}
    for key, value in payload.items():
        if key in _TYPED_STRUCTURED_FIELDS:
            typed[key] = value
        else:
            free[key] = value
    return typed, free


def read_response_body_prefix(response: Any) -> tuple[str | None, bool]:
    """A leading slice of the response body as text, and whether more follows it.

    ``(text, more)``; ``text`` is None when the body cannot be read at all.
    Two failures of the obvious ``response.text`` are handled here:

    - A streaming response whose body was never read raises
      ``httpx.ResponseNotRead`` (a ``RuntimeError``) from ``.text`` and
      ``.json()``. An error payload exists to describe a failed request; it
      must not turn the failure handler into a second crash because the
      failure happened mid-stream (reproduced on a streaming 503). The body is
      then reported as absent.
    - A large unparseable body (a multi-hundred-KB HTML error page) used to be
      decoded whole just so the first 2 KB could be sliced off it. The bytes
      are sliced first, with a multibyte margin, and only the slice is
      decoded; whatever came after it is never paid for.

    Public by name because ``errors.http`` reports the truncation the ``more``
    flag carries; ``response_body_text`` below is the reading that does not
    need it.
    """
    try:
        raw = getattr(response, "content", None)
    except RuntimeError:
        return None, False
    if raw is None:
        try:
            return getattr(response, "text", None), False
        except RuntimeError:
            return None, False
    return raw[:BODY_SLICE_BYTES].decode("utf-8", errors="ignore"), len(raw) > BODY_SLICE_BYTES


def response_body_text(response: Any) -> str | None:
    """The response body as text, or None when it cannot be read.

    Safe on every shape a failure arrives in: a streaming response that was
    never read (``ResponseNotRead`` from ``.text``) and a very large body
    (sliced with a multibyte margin rather than decoded whole). See
    ``read_response_body_prefix``.
    """
    text, _ = read_response_body_prefix(response)
    return text


def cap_with_marker(text: str, limit: int, marker: str) -> tuple[str, bool]:
    """Cut ``text`` past ``limit`` characters, marking the cut and flagging it.

    Shared cap-and-marker implementation: the comparison, prefix slice, marker
    append, and truncation flag live in :func:`json_bounds.bound_json` (via
    :class:`json_bounds.BoundSpec`), so this is a thin adapter keeping the
    ``(text, limit, marker)`` call shape both callers use.

    Public by name because ``nextdns_mcp.utils`` borrows it from the package
    root: a name that crosses a module boundary is that module's API, and
    ``utils.sanitize_label`` must reach the one cap without naming a private.
    """
    return bound_json(text, BoundSpec(max_string_chars=limit, string_marker=marker))


def _payload_size(payload: dict[str, Any]) -> int:
    """The caller-visible JSON character count of a composed error payload (ASCII-escaped)."""
    return len(json.dumps(payload, default=str))


def _bound_essentials(essential: dict[str, Any], spec: BoundSpec) -> dict[str, Any]:
    """Bound each essential value separately so nested key caps keep every root essential key."""
    return {key: _bound_value(value, spec)[0] for key, value in essential.items()}


def _extract_essentials(payload: dict[str, Any]) -> dict[str, Any]:
    """The typed fields callers branch on, present in ``payload``."""
    result: dict[str, Any] = {}
    for key in _ESSENTIAL_PAYLOAD_FIELDS:
        if key in payload:
            result[key] = payload[key]
    return result


def _essential_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """The typed fields callers branch on, verified by serialized size."""
    essential = _extract_essentials(payload)
    if _payload_size(essential) <= MAX_ESSENTIAL_PAYLOAD_CHARS:
        return essential
    bounded = _bound_essentials(essential, _ESSENTIAL_PAYLOAD_BOUNDS)
    if _payload_size(bounded) <= MAX_ESSENTIAL_PAYLOAD_CHARS:
        return bounded
    tightened = _bound_essentials(bounded, _TIGHT_ESSENTIAL_PAYLOAD_BOUNDS)
    return tightened


def _fit_payload_fields(payload: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """The essentials plus the leading remaining fields that fit the cap, and the drop count."""
    kept = _essential_payload(payload)
    dropped = 0
    for key, value in payload.items():
        if key in kept:
            continue
        candidate_size = _payload_size({**kept, key: value})
        if candidate_size + _TRUNCATION_METADATA_RESERVE <= MAX_ERROR_PAYLOAD_CHARS:
            kept[key] = value
        else:
            dropped += 1
    return kept, dropped


def bound_error_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Cap the total caller-visible error payload at ``MAX_ERROR_PAYLOAD_CHARS``.

    Bounding each field and container separately still lets a wide or nested
    upstream document add up to tens of kilobytes. When the composed payload
    crosses the total cap, the typed fields callers branch on are kept and the
    leading remaining fields that fit are kept; the dropped count is named in
    ``omitted_fields`` and the cut is flagged with ``response_body_truncated``.
    """
    if _payload_size(payload) <= MAX_ERROR_PAYLOAD_CHARS:
        return payload
    kept, dropped = _fit_payload_fields(payload)
    kept["response_body_truncated"] = True
    if dropped:
        kept["omitted_fields"] = dropped
    return kept
