"""OpenAPI-generated tool engine, normalization, and compiled validation.

SPDX-License-Identifier: MIT
"""

from .descriptions import DESCRIPTION_MAX_CHARS, describe, required
from .loader import SPEC_PATH, WITHHELD_OPERATIONS, endpoints_for_routes, load_spec, spec_routes, spec_tool_names
from .normalize import (
    PATH_PLACEHOLDER,
    WHOLE_BODY_ARG,
    NormalizedArgs,
    append_content_note,
    malformed_profile_id_payload,
    mapped_location,
    normalize_arguments,
    query_value,
    split_arguments,
    unsafe_path_arguments,
    with_ignored_arguments,
)
from .schema import (
    OFFLOAD_CONTAINER_LEN_THRESHOLD,
    compile_route_validators,
    compile_schema,
    encode_and_validate_body,
    format_validation_errors,
    schema_validation_payload,
    should_offload_body,
)
from .series import (
    TransportCapabilities,
    capped_transport_kwargs,
    ceiling_measured_on_the_wire,
    series_budget_for_generated_call,
    series_refusal,
    transport_capabilities,
)
from .titles import title_of
from .tools import DelegatedHandler, SpecApiTool, register_spec_tools

__all__ = [
    "DESCRIPTION_MAX_CHARS",
    "OFFLOAD_CONTAINER_LEN_THRESHOLD",
    "PATH_PLACEHOLDER",
    "SPEC_PATH",
    "WHOLE_BODY_ARG",
    "WITHHELD_OPERATIONS",
    "DelegatedHandler",
    "NormalizedArgs",
    "SpecApiTool",
    "TransportCapabilities",
    "append_content_note",
    "capped_transport_kwargs",
    "ceiling_measured_on_the_wire",
    "compile_route_validators",
    "compile_schema",
    "describe",
    "encode_and_validate_body",
    "endpoints_for_routes",
    "format_validation_errors",
    "load_spec",
    "malformed_profile_id_payload",
    "mapped_location",
    "normalize_arguments",
    "query_value",
    "register_spec_tools",
    "required",
    "schema_validation_payload",
    "series_budget_for_generated_call",
    "series_refusal",
    "should_offload_body",
    "spec_routes",
    "spec_tool_names",
    "split_arguments",
    "title_of",
    "transport_capabilities",
    "unsafe_path_arguments",
    "with_ignored_arguments",
]
