"""Shape predicates for tool payloads shared across layers (issue #804).

SPDX-License-Identifier: MIT

Testing whether a Python mapping carries an ``error`` field needs no client,
transport or server runtime. Keeping the one copy here lets the call log's row
builder and the E2E harness classify a payload without importing the network
stack, and lets ``transport`` re-export the same functions to its callers.
"""

from typing import Any


def has_error_field(payload: Any) -> bool:
    """True when ``payload`` is a dict carrying an ``error`` key.

    The one ``error``-field inspection behind the error-payload predicates
    (issue #804): the call log's row builder, the E2E harness and the
    container runner each used to test the key themselves. A caller that must
    tell a missing key from an empty value uses this; ``error_field_text``
    reports only a payload that actually carries error text.
    """
    return isinstance(payload, dict) and "error" in payload


def error_field_text(payload: Any) -> str | None:
    """The text of a dict payload's non-empty ``error`` field, else None."""
    if has_error_field(payload) and payload["error"]:
        return str(payload["error"])
    return None
