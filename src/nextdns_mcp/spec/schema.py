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

import time
from collections.abc import Mapping, Sequence
from typing import Any

import pydantic_core
from pydantic_core import SchemaValidator, ValidationError, core_schema

from ..errors import ConfigurationError, ErrorCode, error_payload
from ..utils import VALIDATION_DETAIL_LIMIT, VALIDATION_DETAIL_MSG_CHARS, format_validation_entries

SUPPORTED_VALIDATION_KEYWORDS = frozenset(
    {"type", "properties", "required", "pattern", "anyOf", "enum", "minimum", "maximum", "items"}
)
IGNORED_METADATA_KEYWORDS = frozenset({"title", "description", "default", "example", "examples", "format"})
SUPPORTED_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object"})
_TYPE_BOUND_KEYWORDS = ("properties", "required", "items", "minimum", "maximum", "pattern")

OFFLOAD_CONTAINER_LEN_THRESHOLD = 512
_BODY_CHUNK_ITEMS = 2048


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
    """Compiled once per route and reused for every call: compilation is the
    expensive step, and per-call compilation would stall the request path."""
    return SchemaValidator(_compile_core_schema(schema or {}), config=core_schema.CoreConfig(cache_strings="keys"))


def format_validation_errors(exc: ValidationError, *, prefix: str = "") -> str:
    """The refusal text is read by a model, so violations are rendered bounded
    with an exact remaining count instead of an unbounded list."""
    return format_validation_entries(exc.errors(include_input=False, include_url=False), prefix=prefix)


def _invalid_schema_payload(
    tool_name: str,
    entries: Sequence[Mapping[str, Any]],
    *,
    prefix: str = "",
    total_count: int | None = None,
) -> dict[str, Any]:
    """The typed refusal for schema violations, rendered through the shared bounded renderer.

    ``total_count`` lets a caller that kept only a bounded prefix of the
    violations in memory report the exact overflow count (see
    :func:`~nextdns_mcp.utils.format_validation_entries`).
    """
    detail = format_validation_entries(entries, prefix=prefix, total_count=total_count)
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        f"{tool_name} arguments do not match the published schema: {detail}",
        hint="the tool's inputSchema is the accepted shape: fix the named values, or omit optional arguments entirely",
    )


def schema_validation_payload(
    validator: SchemaValidator,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """``None`` values are stripped before validation: a model sending an
    explicit null for an optional argument means "not sent", and rejecting
    that would fail calls the upstream API would accept."""
    cleaned = {name: value for name, value in arguments.items() if value is not None}
    try:
        validator.validate_python(cleaned)
    except ValidationError as exc:
        return _invalid_schema_payload(tool_name, exc.errors(include_input=False, include_url=False))
    return None


def should_offload_body(body: Any) -> bool:
    """O(1) container-size check deciding whether body encoding/validation runs off the event loop."""
    return isinstance(body, (list, dict)) and len(body) > OFFLOAD_CONTAINER_LEN_THRESHOLD


def _unserializable_body_payload(tool_name: str, exc: BaseException) -> dict[str, Any]:
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        f"{tool_name} request body is not valid JSON: {str(exc)[:VALIDATION_DETAIL_MSG_CHARS]}",
    )


def _oversized_body_payload(tool_name: str, request_bytes: int, max_request_bytes: int) -> dict[str, Any]:
    return error_payload(
        ErrorCode.INVALID_ARGUMENT,
        f"{tool_name} request body is {request_bytes:,} bytes, over the "
        f"{max_request_bytes:,}-byte request ceiling (NEXTDNS_REQUEST_MAX_BYTES); "
        "send fewer items or raise the ceiling",
        request_bytes=request_bytes,
        max_request_bytes=max_request_bytes,
    )


def _shifted_entries(entries: Sequence[Mapping[str, Any]], offset: int) -> list[dict[str, Any]]:
    """Re-base one chunk's list-item violation locations onto full-body indices.

    A chunk validated on its own numbers its items from zero; adding the chunk's
    start index makes every reported violation path identical to what validating
    the whole list in one pass would report, so the bounded refusal text cannot
    drift between the two paths.
    """
    shifted: list[dict[str, Any]] = []
    for err in entries:
        loc = err.get("loc", ())
        if loc and isinstance(loc[0], int):
            shifted.append({**err, "loc": (loc[0] + offset, *loc[1:])})
        else:
            shifted.append(dict(err))
    return shifted


def _encode_and_validate_chunked(
    tool_name: str,
    body: list[Any],
    body_validator: SchemaValidator | None,
    max_request_bytes: int,
    error_prefix: str,
) -> tuple[bytes | None, dict[str, Any] | None]:
    """Validate and encode a large list body in slices, inside the off-loop worker thread.

    Each slice is validated with ``validate_python`` and encoded with one
    ``pydantic_core.to_json`` pass (validating the Python values instead of
    re-parsing the encoded bytes removes the second parse and its throwaway
    allocations), the running byte total is charged against the ceiling so an
    oversized body is refused before the remaining slices are encoded, and
    ``time.sleep(0)`` between slices releases the GIL so the asyncio event loop
    keeps ticking within ADR 0011 §4's loop-delay budget.

    Violation memory is O(1) in the violation count: at most
    ``VALIDATION_DETAIL_LIMIT`` shifted entries are retained (the renderer
    names at most that many anyway) while every chunk's violations are counted
    into ``total_errors``, so a million-item invalid list cannot materialize a
    million error dicts - yet the refusal's ``and N more`` tail stays exact.
    """
    parts: list[bytes] = []
    kept: list[dict[str, Any]] = []
    total_errors = 0
    total = 2  # the two brackets around every joined slice
    for start in range(0, len(body), _BODY_CHUNK_ITEMS):
        chunk = body[start : start + _BODY_CHUNK_ITEMS]
        if body_validator is not None:
            try:
                body_validator.validate_python(chunk)
            except ValidationError as exc:
                chunk_errors = _shifted_entries(exc.errors(include_input=False, include_url=False), start)
                total_errors += len(chunk_errors)
                if len(kept) < VALIDATION_DETAIL_LIMIT:
                    kept.extend(chunk_errors[: VALIDATION_DETAIL_LIMIT - len(kept)])
        try:
            piece = pydantic_core.to_json(chunk)[1:-1]
        except (TypeError, ValueError, pydantic_core.PydanticSerializationError) as exc:
            return None, _unserializable_body_payload(tool_name, exc)
        total += len(piece) + (1 if parts else 0)
        if total > max_request_bytes:
            return None, _oversized_body_payload(tool_name, total, max_request_bytes)
        parts.append(piece)
        if start + _BODY_CHUNK_ITEMS < len(body):
            time.sleep(0)
    if total_errors:
        return None, _invalid_schema_payload(tool_name, kept, prefix=error_prefix, total_count=total_errors)
    return b"[" + b",".join(parts) + b"]", None


def encode_and_validate_body(
    tool_name: str,
    body: Any,
    body_validator: SchemaValidator | None,
    max_request_bytes: int,
    *,
    error_prefix: str = "",
) -> tuple[bytes | None, dict[str, Any] | None]:
    """Encode a request body once to compact UTF-8 JSON bytes, cap size, and validate.

    Small and non-list bodies take one ``validate_python`` plus one ``to_json``
    pass: strict int/float/bool and non-finite-float semantics are identical to
    validating the encoded bytes, without the second parse and allocation. A list
    longer than ``OFFLOAD_CONTAINER_LEN_THRESHOLD`` is validated and encoded in
    slices (see :func:`_encode_and_validate_chunked`) so no single GIL-held
    stretch starves the event loop.
    """
    if isinstance(body, list) and len(body) > OFFLOAD_CONTAINER_LEN_THRESHOLD:
        return _encode_and_validate_chunked(tool_name, body, body_validator, max_request_bytes, error_prefix)
    try:
        body_bytes = pydantic_core.to_json(body)
    except (TypeError, ValueError, pydantic_core.PydanticSerializationError) as exc:
        return None, _unserializable_body_payload(tool_name, exc)
    if len(body_bytes) > max_request_bytes:
        return None, _oversized_body_payload(tool_name, len(body_bytes), max_request_bytes)
    if body_validator is not None:
        try:
            body_validator.validate_python(body)
        except ValidationError as exc:
            return None, _invalid_schema_payload(
                tool_name, exc.errors(include_input=False, include_url=False), prefix=error_prefix
            )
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
