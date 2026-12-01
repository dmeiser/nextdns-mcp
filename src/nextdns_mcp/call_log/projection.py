"""How much of a value one row may carry: the bounded projection.

SPDX-License-Identifier: MIT

Bounded *before* serialization, not by truncating a full dump afterwards, so
a 2,000-point series is never serialized whole just to be sliced; over-cap
result text is a ``{"truncated": true, "head": ...}`` envelope, not a slice.
The walk itself is the shared bounder (`json_bounds.bound_json`, which also
bounds the documents `errors` inlines — issue #614); this module owns only the
caps and the omission key a call-log row applies.
"""

import json
import math
from collections.abc import Mapping
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

from ..json_bounds import BoundSpec, bound_json

# Bound on the recorded result text. Enough to tell an answered read from an
# empty one (and to match on a few expected substrings) without letting one
# large analytics payload dominate the log.
RESULT_CHARS = 2000

# Bound on the recorded arguments row and the error text. Named because the
# harness matches against them and a bare number in the code says nothing.
ARGS_CHARS = 600
ERROR_CHARS = 300

# Bounds of the result projection, applied *before* serialization: lists keep
# this many leading entries (then an omission marker) and strings are capped,
# so a 2,000-point series or a 10,000-entry allowlist never has to be
# serialized whole just to be sliced to RESULT_CHARS afterwards.
PROJECT_MAX_ITEMS = 5
PROJECT_MAX_KEYS = 50
PROJECT_MAX_STRING_CHARS = 200
PROJECT_MAX_DEPTH = 64

# The caps this module applies to a result: strings are cut, lists keep a few
# leading items and name the dropped ones, dicts keep the leading keys, and
# anything deeper than the depth cap is dropped whole. The walk itself is the
# shared bounder; only these numbers and the marker key are call-log's own.
OMITTED_ITEMS_KEY = "_omitted_items"
_PROJECTION_BOUNDS = BoundSpec(
    max_string_chars=PROJECT_MAX_STRING_CHARS,
    max_items=PROJECT_MAX_ITEMS,
    omitted_key=OMITTED_ITEMS_KEY,
    max_keys=PROJECT_MAX_KEYS,
    max_depth=PROJECT_MAX_DEPTH,
)


def _project_value(value: Any, depth: int = 0) -> Any:
    """A size-bounded projection of one result value (see ``PROJECT_*``)."""
    return bound_json(value, _PROJECTION_BOUNDS, depth)[0]


def _safe_float(value: Any) -> Any:
    """A non-finite float becomes its JSON-safe string form."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def _json_safe(value: Any) -> Any:
    """Replace non-finite numbers so every column stays strict JSON.

    A rejected call can carry a number outside the float range; the MCP SDK
    decodes it as infinity, which ``json.dumps`` would write as a bare
    ``Infinity`` token. Keeping the row and its digest matters more than that
    token: the value becomes its JSON string form instead.
    """
    value = _safe_float(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def project_result(structured: Any) -> Any:
    """The bounded, still-structured form of a result for the log row.

    Keys a caller (or a harness) matches on survive - names, ids, statuses -
    because only list length and string length are trimmed. The projection runs
    before ``json.dumps``, so the serializer never sees the unbounded payload
    and the row is bounded by construction, not by slicing a finished dump.
    """
    return _project_value(structured)


def result_text(result: Any, cap: int = RESULT_CHARS) -> str:
    """Bounded text form of a tool result, for matching read outcomes.

    Always valid JSON, even when bounded: a slice cut mid-document is what a
    verifying reader (the harness json.loads-es this column) would choke on,
    so an over-cap result records a ``{"truncated": true, "head": ...}``
    envelope instead of a fragment.
    """
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        # No sort_keys here: the row serializer in ``_append_row`` sorts the
        # whole row once, so sorting this intermediate dump would serialize
        # twice for nothing (same reasoning as the ``args`` column).
        raw = json.dumps(_json_safe(project_result(structured)), default=str, allow_nan=False)
        if len(raw) <= cap:
            return raw
        # json.dumps of a string can double it (quote/backslash escaping), so
        # the head takes at most half the budget minus the envelope.
        return json.dumps({"truncated": True, "head": raw[: (cap - 64) // 2]}, sort_keys=True)
    # No structured payload (e.g. a call that raised before answering is recorded
    # with no result at all): record the shape of what came back rather than the bytes.
    blocks = getattr(result, "content", None) or []
    kinds = [getattr(b, "type", type(b).__name__) for b in blocks]
    return json.dumps({"content": kinds}, sort_keys=True)[:cap]


def code_sha256(arguments: Mapping[str, Any] | str) -> str:
    """Digest of submitted code, '' when the call carried none. No code in the row.

    Takes the call's arguments or the code string itself: the call-log row and
    the generator's execution log line carry the same handle, so they compute
    it through this one helper and cannot drift apart.
    """
    code = arguments if isinstance(arguments, str) else arguments.get("code")
    if not isinstance(code, str):
        return ""
    return sha256(code.encode("utf-8")).hexdigest()


def args_text(arguments: Mapping[str, Any], digest: str) -> str:
    """Bounded, always-parseable args JSON; the digest leads so a cut keeps it.

    Slicing a finished dump used to cut inside a string and produce invalid
    JSON; the shared truncation envelope keeps the row readable instead. The
    submitted code itself is replaced by its digest: the row identifies what
    ran without copying executable source into the log, and dropping the
    caller's own ``code_sha256`` keeps a forged value from overriding ours.
    """
    if digest:
        client_args = {key: value for key, value in arguments.items() if key not in {"code", "code_sha256"}}
        projected = {"code_sha256": digest, **client_args}
    else:
        projected = dict(arguments)
    return result_text(SimpleNamespace(structured_content=projected), ARGS_CHARS)
