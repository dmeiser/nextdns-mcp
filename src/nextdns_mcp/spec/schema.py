"""Compiled ``pydantic_core`` JSON Schema validator for OpenAPI tool inputs.

Supports exactly the 9 validation keywords required by the NextDNS OpenAPI
contract: ``type``, ``properties``, ``required``, ``pattern``, ``anyOf``,
``enum``, ``minimum``, ``maximum``, and ``items``. Metadata keys are ignored;
any other validation keyword raises ``ConfigurationError`` at startup, as
does ``properties``/``required``/``items``/``minimum``/``maximum``/``pattern``
without ``type`` or an object's ``required`` naming keys absent from ``properties``.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

from typing import Any

import pydantic_core
from pydantic_core import SchemaValidator, ValidationError, core_schema

from ..errors import ConfigurationError, ErrorCode, error_payload

SUPPORTED_VALIDATION_KEYWORDS = frozenset(
    {"type", "properties", "required", "pattern", "anyOf", "enum", "minimum", "maximum", "items"}
)
IGNORED_METADATA_KEYWORDS = frozenset({"title", "description", "default", "example", "examples", "format"})
SUPPORTED_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object"})
_TYPE_BOUND_KEYWORDS = ("properties", "required", "items", "minimum", "maximum", "pattern")

_SCHEMA_ERROR_LIMIT = 5
_SCHEMA_ERROR_MSG_CHARS = 300
OFFLOAD_CONTAINER_LEN_THRESHOLD = 512


def _check_keywords(schema: dict[str, Any]) -> None:
    for key in schema:
        if key in SUPPORTED_VALIDATION_KEYWORDS or key in IGNORED_METADATA_KEYWORDS or key.startswith("x-"):
            continue
        raise ConfigurationError(f"Unsupported JSON Schema keyword {key!r} in tool parameter schema")


def _compile_primitive(schema: dict[str, Any], schema_type: str) -> core_schema.CoreSchema:
    if schema_type == "string":
        pattern = schema.get("pattern")
        return core_schema.str_schema(pattern=str(pattern) if pattern is not None else None)
    if schema_type == "integer":
        return core_schema.int_schema(
            strict=True,
            ge=schema.get("minimum"),
            le=schema.get("maximum"),
        )
    if schema_type == "number":
        return core_schema.float_schema(
            strict=True,
            allow_inf_nan=False,
            ge=schema.get("minimum"),
            le=schema.get("maximum"),
        )
    return core_schema.bool_schema(strict=True)


def _compile_array(schema: dict[str, Any]) -> core_schema.CoreSchema:
    items = schema.get("items")
    if isinstance(items, dict):
        return core_schema.list_schema(items_schema=_compile_core_schema(items))
    return core_schema.list_schema()


def _compile_object(schema: dict[str, Any]) -> core_schema.CoreSchema:
    properties = schema.get("properties")
    required_keys = frozenset(str(k) for k in schema.get("required", ()))
    if not isinstance(properties, dict):
        if "required" in schema:
            raise ConfigurationError("JSON Schema 'required' requires 'properties' on object schemas")
        return core_schema.dict_schema()
    missing_required = sorted(required_keys - {str(name) for name in properties})
    if missing_required:
        raise ConfigurationError(
            f"JSON Schema 'required' names keys missing from 'properties': {', '.join(missing_required)}"
        )
    fields = {
        str(name): core_schema.typed_dict_field(_compile_core_schema(prop_schema), required=(name in required_keys))
        for name, prop_schema in properties.items()
    }
    return core_schema.typed_dict_schema(fields, extra_behavior="allow")


def _compile_typed(schema: dict[str, Any], schema_type: Any) -> core_schema.CoreSchema:
    if not isinstance(schema_type, str) or schema_type not in SUPPORTED_TYPES:
        raise ConfigurationError(f"Unsupported JSON Schema type {schema_type!r} in tool parameter schema")
    if schema_type == "array":
        return _compile_array(schema)
    if schema_type == "object":
        return _compile_object(schema)
    return _compile_primitive(schema, schema_type)


def _compile_core_schema(schema: dict[str, Any]) -> core_schema.CoreSchema:
    _check_keywords(schema)
    if "type" not in schema:
        for keyword in _TYPE_BOUND_KEYWORDS:
            if keyword in schema:
                raise ConfigurationError(
                    f"JSON Schema keyword {keyword!r} without 'type' is not supported in tool parameter schemas"
                )
    steps: list[core_schema.CoreSchema] = []
    if "type" in schema:
        steps.append(_compile_typed(schema, schema["type"]))
    if "enum" in schema:
        enum_values = schema["enum"]
        steps.append(core_schema.literal_schema(list(enum_values)))
    if "anyOf" in schema:
        subschemas: list[core_schema.CoreSchema | tuple[core_schema.CoreSchema, str]] = [
            _compile_core_schema(sub) for sub in schema["anyOf"]
        ]
        steps.append(core_schema.union_schema(subschemas))
    if not steps:
        return core_schema.any_schema()
    if len(steps) == 1:
        return steps[0]
    return core_schema.chain_schema(steps)


def compile_schema(schema: dict[str, Any] | None) -> SchemaValidator:
    """Compile a JSON Schema dict into one reusable ``pydantic_core.SchemaValidator``."""
    return SchemaValidator(_compile_core_schema(schema or {}), config=core_schema.CoreConfig(cache_strings="keys"))


def _format_location(loc: tuple[int | str, ...], prefix: str = "") -> str:
    parts = [str(part) for part in loc]
    if prefix:
        parts = [prefix, *parts]
    return ".".join(parts) if parts else "<arguments>"


def format_validation_errors(exc: ValidationError, *, prefix: str = "") -> str:
    """Render at most 5 violations capped at 300 chars each, plus remaining count."""
    errors = exc.errors(include_input=False, include_url=False)
    rendered = [
        f"{_format_location(err['loc'], prefix)}: {str(err['msg'])[:_SCHEMA_ERROR_MSG_CHARS]}"
        for err in errors[:_SCHEMA_ERROR_LIMIT]
    ]
    extra = len(errors) - _SCHEMA_ERROR_LIMIT
    if extra > 0:
        rendered.append(f"and {extra} more")
    return "; ".join(rendered)


def _invalid_schema_payload(tool_name: str, exc: ValidationError, *, prefix: str = "") -> dict[str, Any]:
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        f"{tool_name} arguments do not match the published schema: {format_validation_errors(exc, prefix=prefix)}",
        hint="the tool's inputSchema is the accepted shape: fix the named values, or omit optional arguments entirely",
    )


def schema_validation_payload(
    validator: SchemaValidator,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Validate non-null top-level arguments against a compiled ``SchemaValidator``."""
    cleaned = {name: value for name, value in arguments.items() if value is not None}
    try:
        validator.validate_python(cleaned)
    except ValidationError as exc:
        return _invalid_schema_payload(tool_name, exc)
    return None


def should_offload_body(body: Any) -> bool:
    """O(1) container-size check deciding whether body encoding/validation runs off the event loop."""
    return isinstance(body, (list, dict)) and len(body) > OFFLOAD_CONTAINER_LEN_THRESHOLD


def encode_and_validate_body(
    tool_name: str,
    body: Any,
    body_validator: SchemaValidator | None,
    max_request_bytes: int,
    *,
    error_prefix: str = "",
) -> tuple[bytes | None, dict[str, Any] | None]:
    """Encode a request body once to compact UTF-8 JSON bytes, cap size, and validate via ``validate_json``."""
    try:
        body_bytes = pydantic_core.to_json(body)
    except (TypeError, ValueError, pydantic_core.PydanticSerializationError) as exc:
        return None, error_payload(
            ErrorCode.INVALID_ARGUMENT,
            f"{tool_name} request body is not valid JSON: {str(exc)[:_SCHEMA_ERROR_MSG_CHARS]}",
        )
    request_bytes = len(body_bytes)
    if request_bytes > max_request_bytes:
        return None, error_payload(
            ErrorCode.INVALID_ARGUMENT,
            f"{tool_name} request body is {request_bytes:,} bytes, over the "
            f"{max_request_bytes:,}-byte request ceiling (NEXTDNS_REQUEST_MAX_BYTES); "
            "send fewer items or raise the ceiling",
            request_bytes=request_bytes,
            max_request_bytes=max_request_bytes,
        )
    if body_validator is not None:
        try:
            body_validator.validate_json(body_bytes)
        except ValidationError as exc:
            return None, _invalid_schema_payload(tool_name, exc, prefix=error_prefix)
    return body_bytes, None


def _subset_object_schema(schema: dict[str, Any], include: frozenset[str]) -> dict[str, Any]:
    props = schema.get("properties") or {}
    req = [k for k in schema.get("required", ()) if k in include]
    sub: dict[str, Any] = {
        "type": "object",
        "properties": {k: v for k, v in props.items() if k in include},
    }
    if req:
        sub["required"] = req
    return sub


def compile_route_validators(
    flat_param_schema: dict[str, Any] | None,
    parameter_map: dict[str, Any] | None,
) -> tuple[SchemaValidator, SchemaValidator, SchemaValidator | None, str]:
    """Compile full, non-body, and body validators once for a route.

    Returns ``(full_validator, non_body_validator, body_validator, body_error_prefix)``.
    """
    schema = flat_param_schema or {}
    full_validator = compile_schema(schema)
    props = schema.get("properties") or {}
    pmap = parameter_map or {}
    body_keys = frozenset(
        name for name in props if isinstance(pmap.get(name), dict) and pmap[name].get("location") == "body"
    )
    if not body_keys:
        return full_validator, full_validator, None, ""
    non_body_keys = frozenset(props) - body_keys
    non_body_validator = compile_schema(_subset_object_schema(schema, non_body_keys))
    if "body" in body_keys and (pmap.get("body") or {}).get("openapi_name", "body") == "body":
        return full_validator, non_body_validator, compile_schema(props["body"]), "body"
    body_schema = _subset_object_schema(schema, body_keys)
    return full_validator, non_body_validator, compile_schema(body_schema), ""
