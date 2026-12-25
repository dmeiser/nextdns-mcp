"""Human-readable titles derived from OpenAPI ``operationId`` word boundaries.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import re

_WORD_RE = re.compile(r"[A-Z]{2,}s?(?![a-z])|[A-Z]?[a-z]+|[A-Z]|[0-9]+")
_SIGNAL_WORD = re.compile(r"^[A-Z]{2,}s?$")


def title_of(operation_id: str) -> str:
    """Turn a camelCase ``operationId`` into a title while keeping acronyms whole."""
    words: list[str] = _WORD_RE.findall(str(operation_id))
    if not words:
        return str(operation_id)
    kept = [word if _SIGNAL_WORD.match(word) else word.lower() for word in words]
    kept[0] = kept[0].capitalize() if not _SIGNAL_WORD.match(words[0]) else kept[0]
    return " ".join(kept)
