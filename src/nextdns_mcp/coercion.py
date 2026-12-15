"""Type coercion utilities for NextDNS MCP Server.

SPDX-License-Identifier: MIT
"""

from typing import Annotated

from pydantic import BeforeValidator

from .utils import is_usable_integer


def _coerce_profile_id(value: object) -> object:
    """Coerce int profile_id values to str; leave everything else as-is."""
    # bool is a subclass of int but is never a profile id; refuse to stringify it.
    if is_usable_integer(value):
        return str(value)
    return value


_coerce_to_str = BeforeValidator(_coerce_profile_id)
OptionalProfileId = Annotated[str | None, _coerce_to_str]
