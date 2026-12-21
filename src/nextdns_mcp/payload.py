"""Shape predicates and shared helpers for tool payloads across layers (issue #804).

SPDX-License-Identifier: MIT

Testing whether a Python mapping carries an ``error`` field needs no client,
transport or server runtime. Keeping the one copy here lets the call log's row
builder and the E2E harness classify a payload without importing the network
stack. The digest of a call's submitted code lives here for the same reason:
the call-log row and the Generative UI execution log line carry the same
handle, so both compute it through this one helper, and neither the log
package nor the generator has to import the other to say what ran.
"""

from collections.abc import Mapping
from hashlib import sha256
from typing import Any


def has_error_field(payload: Any) -> bool:
    """True when ``payload`` is a dict carrying an ``error`` key.

    The one ``error``-field inspection behind the error-payload predicates
    (issue #804): the call log's row builder, the E2E harness and the
    container runner each used to test the key themselves. A caller that must
    tell a missing key from an empty value uses this; ``has_error_field_text``
    tests that without formatting the value, and ``error_field_text`` reports
    its text.
    """
    return isinstance(payload, dict) and "error" in payload


def has_error_field_text(payload: Any) -> bool:
    """True when ``payload`` is a dict carrying a non-empty ``error`` field.

    The test is truthiness only, because a caller that has to decide whether a
    body is a structured error must not pay for the value's text first:
    ``str()`` on a list or object traverses the whole container and allocates a
    string for content a bounder is about to cut by depth, key, and item count.
    ``error_field_text`` below is the caller that wants the text; this is the
    caller that only wants the decision.
    """
    return has_error_field(payload) and bool(payload["error"])


def error_field_text(payload: Any) -> str | None:
    """The text of a dict payload's non-empty ``error`` field, else None."""
    if has_error_field_text(payload):
        return str(payload["error"])
    return None


def typed_error_text(payload: Any) -> str | None:
    """The error text of a typed failure payload (``code`` + ``error``, no ``data``), else None.

    ADR 0010: a typed failure carries ``code`` and ``error`` and never a
    ``data`` key; a 2xx body that merely happens to carry an ``error`` key is
    data. Dependency-free so the call log's row builder classifies structured
    content without importing the transport.
    """
    if isinstance(payload, dict) and "code" in payload and "data" not in payload:
        return error_field_text(payload)
    return None


def is_prefab_payload(payload: Any) -> bool:
    """True when ``payload`` is a mapping carrying a ``$prefab`` wire-envelope key."""
    return isinstance(payload, Mapping) and "$prefab" in payload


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
