"""Type coercion utilities for NextDNS MCP Server.

SPDX-License-Identifier: MIT
"""

from typing import Annotated

from pydantic import BeforeValidator


def _coerce_profile_id(v: object) -> object:
    """Coerce int profile_id values to str; leave everything else as-is."""
    # bool is a subclass of int but is never a profile id; refuse to stringify it.
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    return v


_coerce_to_str = BeforeValidator(_coerce_profile_id)
OptionalProfileId = Annotated[str | None, _coerce_to_str]
