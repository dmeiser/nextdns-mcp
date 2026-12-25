"""100,000-case differential parity tests: compiled ``pydantic_core`` vs ``Draft202012Validator``.

Covers all 78 OpenAPI route schemas plus compiler unit tests, unsupported keyword
guards, error truncation bounds, strict bool-vs-int handling, and body encoding.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import math
import random
from typing import Any
from unittest import mock

import jsonschema
import pydantic_core
import pytest

from nextdns_mcp.errors import ConfigurationError, ErrorCode
from nextdns_mcp.spec.loader import spec_routes
from nextdns_mcp.spec.schema import (
    _shifted_entries,
    compile_route_validators,
    compile_schema,
    encode_and_validate_body,
    format_validation_errors,
    schema_validation_payload,
    should_offload_body,
)

TOTAL_PARITY_CASES = 100_000


def _gen_valid(schema: dict[str, Any], rng: random.Random) -> Any:
    if "enum" in schema:
        return rng.choice(schema["enum"])
    if "anyOf" in schema:
        return _gen_valid(rng.choice(schema["anyOf"]), rng)
    t = schema.get("type")
    if t == "string":
        if schema.get("pattern") == "^[a-z0-9]{6,10}$":
            chars = "abcdefghijklmnopqrstuvwxyz0123456789"
            return "".join(rng.choice(chars) for _ in range(rng.randint(6, 10)))
        return rng.choice(["", "example.com", "abc123", "now", "-1d", "hello"])
    if t == "integer":
        lo = int(schema.get("minimum", -100))
        hi = int(schema.get("maximum", 1000))
        return rng.randint(lo, hi)
    if t == "number":
        lo_f = float(schema.get("minimum", -100.0))
        hi_f = float(schema.get("maximum", 1000.0))
        return round(rng.uniform(lo_f, hi_f), 2)
    if t == "boolean":
        return rng.choice([True, False])
    if t == "array":
        items = schema.get("items") or {"type": "string"}
        return [_gen_valid(items, rng) for _ in range(rng.randint(0, 3))]
    if t == "object":
        props = schema.get("properties") or {}
        req = set(schema.get("required") or ())
        out: dict[str, Any] = {}
        for k, v in props.items():
            if k in req or rng.random() < 0.65:
                out[k] = _gen_valid(v, rng)
        return out
    return rng.choice([1, "x", True, []])


def _mutate(value: Any, schema: dict[str, Any], rng: random.Random) -> Any:
    if not isinstance(value, dict):
        return value
    out = dict(value)
    props = schema.get("properties") or {}
    if not props:
        out["extra"] = rng.choice([1, "x", True])
        return out
    action = rng.randrange(5)
    key = rng.choice(list(props))
    prop_schema = props[key]
    if action == 0:
        out.pop(key, None)
    elif action == 1:
        # Strict bool-vs-int / wrong-type mutations (exclude float-as-int 1.0 and trailing \n,
        # which are tested separately as deliberate strictness improvements).
        out[key] = rng.choice([True, False, "wrong", 1.5, [], {}, "UPPER_BAD", "a", "abc1234567890"])
    elif action == 2:
        if prop_schema.get("type") == "integer":
            lo = prop_schema.get("minimum", 0)
            hi = prop_schema.get("maximum", 100)
            out[key] = rng.choice([lo - 1, hi + 1, True, False, "12"])
        elif prop_schema.get("type") == "string" and "enum" in prop_schema:
            out[key] = "__not_in_enum__"
        elif prop_schema.get("type") == "array" and "items" in prop_schema:
            out[key] = [{}]
        elif prop_schema.get("type") == "object" and "properties" in prop_schema:
            out[key] = _mutate(_gen_valid(prop_schema, rng), prop_schema, rng)
        else:
            out[key] = "bad_value"
    elif action == 3:
        out[f"unknown_{rng.randint(0, 9)}"] = "extra"
    else:
        out[key] = _gen_valid(prop_schema, rng)
    return out


def test_100k_differential_parity_across_all_routes() -> None:
    rng = random.Random(20261224)
    routes = spec_routes()
    assert len(routes) == 78

    compiled = [
        (
            str(route.operation_id),
            route.flat_param_schema or {},
            compile_schema(route.flat_param_schema or {}),
            jsonschema.Draft202012Validator(route.flat_param_schema or {}),
        )
        for route in routes
    ]

    per_route = TOTAL_PARITY_CASES // len(compiled)
    remainder = TOTAL_PARITY_CASES % len(compiled)
    checked = 0
    mismatches: list[str] = []

    for idx, (op_id, schema, pc_validator, js_validator) in enumerate(compiled):
        count = per_route + (1 if idx < remainder else 0)
        for i in range(count):
            sample = _gen_valid(schema, rng)
            if i % 2 == 1:
                sample = _mutate(sample, schema, rng)
            try:
                pc_validator.validate_python(sample)
                pc_ok = True
            except pydantic_core.ValidationError:
                pc_ok = False
            js_ok = js_validator.is_valid(sample)
            if pc_ok != js_ok:
                mismatches.append(f"{op_id}: pc={pc_ok} js={js_ok} sample={sample!r}")
                if len(mismatches) >= 10:
                    break
            checked += 1
        if mismatches:
            break

    assert not mismatches, "Differential parity mismatches:\n" + "\n".join(mismatches)
    assert checked == TOTAL_PARITY_CASES


def test_strict_semantics_and_deliberate_improvements() -> None:
    int_v = compile_schema({"type": "integer", "minimum": 1, "maximum": 10})
    obj_int_v = compile_schema(
        {"type": "object", "properties": {"n": {"type": "integer", "minimum": 1, "maximum": 10}}}
    )
    assert schema_validation_payload(obj_int_v, "t", {}) is None
    with pytest.raises(pydantic_core.ValidationError):
        int_v.validate_python(True)
    with pytest.raises(pydantic_core.ValidationError):
        int_v.validate_python("5")
    with pytest.raises(pydantic_core.ValidationError):
        int_v.validate_python(5.0)
    assert int_v.validate_python(5) == 5

    num_v = compile_schema({"type": "number", "minimum": 0, "maximum": 10})
    with pytest.raises(pydantic_core.ValidationError):
        num_v.validate_python(math.nan)
    with pytest.raises(pydantic_core.ValidationError):
        num_v.validate_python(math.inf)
    with pytest.raises(pydantic_core.ValidationError):
        num_v.validate_python(True)

    bool_v = compile_schema({"type": "boolean"})
    with pytest.raises(pydantic_core.ValidationError):
        bool_v.validate_python(1)
    with pytest.raises(pydantic_core.ValidationError):
        bool_v.validate_python("true")

    pat_v = compile_schema({"type": "string", "pattern": "^[a-z0-9]{6,10}$"})
    assert pat_v.validate_python("abc123") == "abc123"
    with pytest.raises(pydantic_core.ValidationError):
        pat_v.validate_python("abc123\n")


def test_unsupported_keywords_and_types_raise_configuration_error() -> None:
    for bad_schema in (
        {"type": "string", "minLength": 1},
        {"type": "string", "maxLength": 10},
        {"type": "object", "additionalProperties": False},
        {"allOf": [{"type": "string"}]},
        {"oneOf": [{"type": "string"}]},
        {"not": {"type": "integer"}},
        {"type": "array", "minItems": 1},
        {"type": "null"},
        {"type": ["string", "number"]},
    ):
        with pytest.raises(ConfigurationError):
            compile_schema(bad_schema)

    # Metadata keys and x-* extensions are ignored cleanly.
    ok = compile_schema(
        {"type": "string", "title": "t", "description": "d", "default": "a", "example": "b", "x-custom": True}
    )
    assert ok.validate_python("hello") == "hello"

    # Untyped array and untyped object and chained schema and empty schema compile cleanly.
    assert compile_schema({}).validate_python({"anything": 1}) == {"anything": 1}
    assert compile_schema({"type": "array"}).validate_python([1, "a"]) == [1, "a"]
    assert compile_schema({"type": "object"}).validate_python({"k": "v"}) == {"k": "v"}
    chained = compile_schema({"type": "string", "enum": ["a", "b"]})
    assert chained.validate_python("a") == "a"


@pytest.mark.parametrize(
    ("keyword", "value"),
    [
        ("properties", {"a": {"type": "string"}}),
        ("required", ["a"]),
        ("items", {"type": "string"}),
        ("minimum", 1),
        ("maximum", 10),
        ("pattern", "^a$"),
    ],
)
def test_type_bound_keywords_without_type_fail_closed(keyword: str, value: Any) -> None:
    fragment = {keyword: value}
    with pytest.raises(ConfigurationError, match="without 'type'"):
        compile_schema(fragment)
    with pytest.raises(ConfigurationError, match="without 'type'"):
        compile_schema({"type": "object", "properties": {"nested": fragment}})
    with pytest.raises(ConfigurationError, match="without 'type'"):
        compile_schema({"type": "array", "items": fragment})
    with pytest.raises(ConfigurationError, match="without 'type'"):
        compile_schema({"anyOf": [{"type": "string"}, fragment]})

    assert compile_schema({"enum": ["a", "b"]}).validate_python("a") == "a"
    assert compile_schema({"anyOf": [{"type": "string"}, {"type": "integer"}]}).validate_python(7) == 7


def test_object_required_must_match_declared_properties() -> None:
    for bad_schema in (
        {"type": "object", "required": ["id"]},
        {"type": "object", "required": []},
        {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id", "missing_key"]},
        {
            "type": "object",
            "properties": {
                "inner": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]},
            },
        },
    ):
        with pytest.raises(ConfigurationError):
            compile_schema(bad_schema)

    validator = compile_schema({"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]})
    assert validator.validate_python({"id": "a"}) == {"id": "a"}
    with pytest.raises(pydantic_core.ValidationError):
        validator.validate_python({})


def test_error_formatting_caps_count_and_length_without_huge_echoes() -> None:
    schema = {
        "type": "array",
        "items": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
    }
    validator = compile_schema(schema)
    bad: list[dict[str, Any]] = [{"id": "x" * 10_000} if i == 0 else {} for i in range(10)]
    bad[0] = {"id": 123}
    with pytest.raises(pydantic_core.ValidationError) as exc_info:
        validator.validate_python(bad)
    formatted = format_validation_errors(exc_info.value, prefix="body")
    assert "body.0.id" in formatted
    assert "and 5 more" in formatted

    huge_str = "Z" * 50_000
    enum_v = compile_schema({"type": "object", "properties": {"mode": {"type": "string", "enum": ["a", "b"]}}})
    payload = schema_validation_payload(enum_v, "demo", {"mode": huge_str})
    assert payload is not None
    assert payload["code"] == ErrorCode.INVALID_ARGUMENT
    assert huge_str not in payload["error"]


def test_encode_and_validate_body_and_offload_threshold() -> None:
    assert should_offload_body([1] * 512) is False
    assert should_offload_body([1] * 513) is True
    assert should_offload_body({str(i): i for i in range(513)}) is True
    assert should_offload_body("x" * 10_000) is False

    body_v = compile_schema(
        {"type": "array", "items": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}}
    )
    encoded, err = encode_and_validate_body("replaceDenylist", [{"id": "a.com"}], body_v, 1024, error_prefix="body")
    assert err is None
    assert encoded == b'[{"id":"a.com"}]'

    encoded_over, err_over = encode_and_validate_body(
        "replaceDenylist", [{"id": "a.com"}], body_v, 5, error_prefix="body"
    )
    assert encoded_over is None
    assert err_over is not None
    assert err_over["code"] == ErrorCode.INVALID_ARGUMENT

    encoded_bad, err_bad = encode_and_validate_body("replaceDenylist", [{"nope": 1}], body_v, 1024, error_prefix="body")
    assert encoded_bad is None
    assert err_bad is not None
    assert err_bad["code"] == ErrorCode.INVALID_ARGUMENT
    assert "body.0.id" in err_bad["error"]

    encoded_unser, err_unser = encode_and_validate_body("replaceDenylist", object(), body_v, 1024)
    assert encoded_unser is None
    assert err_unser is not None
    assert err_unser["code"] == ErrorCode.INVALID_ARGUMENT

    encoded_noval, err_noval = encode_and_validate_body("raw", {"a": 1}, None, 1024)
    assert err_noval is None
    assert encoded_noval == b'{"a":1}'

    # Root-level validation error with empty loc formats as "<arguments>"
    root_v = compile_schema({"type": "integer"})
    with pytest.raises(pydantic_core.ValidationError) as exc_info:
        root_v.validate_python("not-int")
    assert format_validation_errors(exc_info.value).startswith("<arguments>:")


def _denylist_item_schema() -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
    }


def test_chunked_body_encoding_is_byte_identical_to_one_pass() -> None:
    """A 3,000-item list encodes identically sliced or in a single pass.

    The chunked path joins per-slice ``to_json`` output with commas inside one
    pair of brackets, so the compact JSON bytes cannot drift from what one
    ``to_json`` over the whole list produces - with or without a validator.
    """
    body_v = compile_schema(_denylist_item_schema())
    items = [{"id": f"item{i}.example.com", "active": i % 2 == 0} for i in range(3_000)]
    ceiling = 32 * 1024 * 1024

    encoded, err = encode_and_validate_body("replaceDenylist", items, body_v, ceiling, error_prefix="body")
    assert err is None
    assert encoded == pydantic_core.to_json(items)

    encoded_noval, err_noval = encode_and_validate_body("replaceDenylist", items, None, ceiling)
    assert err_noval is None
    assert encoded_noval == pydantic_core.to_json(items)


def test_chunked_validation_reports_whole_list_locations() -> None:
    """A bad item 2,500 in reports exactly what one pass over the whole list reports.

    Each slice numbers its items from zero; re-basing the slice's locations by
    its start index makes the bounded refusal text identical to the single-pass
    rendering, so a caller cannot tell which path produced it.
    """
    body_v = compile_schema(_denylist_item_schema())
    items: list[Any] = [{"id": f"item{i}.example.com"} for i in range(3_000)]
    items[2_500] = {"nope": 1}

    with pytest.raises(pydantic_core.ValidationError) as exc_info:
        body_v.validate_python(items)
    expected = format_validation_errors(exc_info.value, prefix="body")

    encoded, err = encode_and_validate_body("replaceDenylist", items, body_v, 32 * 1024 * 1024, error_prefix="body")
    assert encoded is None
    assert err is not None
    assert err["code"] == ErrorCode.INVALID_ARGUMENT
    assert "body.2500.id" in err["error"]
    assert expected in err["error"]


def test_chunked_invalid_list_bounds_stored_violations_and_counts_exactly() -> None:
    """A multi-chunk invalid list refuses in O(1) violation memory.

    The chunked path retains at most ``VALIDATION_DETAIL_LIMIT`` shifted
    violation dicts - the renderer names at most that many anyway - and counts
    every chunk's violations into one total, so a list of thousands (or
    millions) of bad items cannot materialize one error dict per bad item.
    The reported ``and N more`` overflow count stays exact across chunks, and
    the first violations stay named with their whole-list locations.
    """
    from nextdns_mcp.spec import schema as schema_module
    from nextdns_mcp.utils import VALIDATION_DETAIL_LIMIT

    body_v = compile_schema(_denylist_item_schema())
    total_bad = 5_000  # spans three 2,048-item chunks
    items: list[Any] = [{"nope": i} for i in range(total_bad)]

    real_payload = schema_module._invalid_schema_payload
    retained: list[tuple[int, int | None]] = []

    def spy(tool_name: str, entries: Any, *, prefix: str = "", total_count: int | None = None) -> dict[str, Any]:
        retained.append((len(entries), total_count))
        return real_payload(tool_name, entries, prefix=prefix, total_count=total_count)

    with mock.patch.object(schema_module, "_invalid_schema_payload", spy):
        encoded, err = encode_and_validate_body("replaceDenylist", items, body_v, 32 * 1024 * 1024, error_prefix="body")

    assert encoded is None
    assert err is not None
    assert err["code"] == ErrorCode.INVALID_ARGUMENT
    assert len(retained) == 1, "the refusal is rendered once, through the patched payload builder"
    stored, reported = retained[0]
    assert stored <= VALIDATION_DETAIL_LIMIT, "the chunked path must not retain every violation"
    assert reported == total_bad, "the overflow count must be exact across chunks"
    assert f"and {total_bad - VALIDATION_DETAIL_LIMIT} more" in err["error"]
    assert "body.0.id" in err["error"], "the first violations stay named, locations re-based"


def test_chunked_oversize_fails_fast_after_the_first_slice() -> None:
    """The byte ceiling stops the slice loop instead of encoding all 4,000 items."""
    body_v = compile_schema(_denylist_item_schema())
    items = [{"id": "a.com"} for _ in range(4_000)]
    calls = 0
    real_to_json = pydantic_core.to_json

    def counting_to_json(obj: Any) -> bytes:
        nonlocal calls
        calls += 1
        return real_to_json(obj)

    with mock.patch.object(pydantic_core, "to_json", new=counting_to_json):
        encoded, err = encode_and_validate_body("replaceDenylist", items, body_v, 50, error_prefix="body")
    assert encoded is None
    assert err is not None
    assert err["code"] == ErrorCode.INVALID_ARGUMENT
    assert "request ceiling" in err["error"]
    assert calls == 1, "the ceiling must stop the slice loop after the first slice"


def test_shifted_entries_leave_a_root_level_violation_alone() -> None:
    """A violation with no item index passes through the re-basing unchanged."""
    entries = [{"type": "list_type", "loc": (), "msg": "Input should be a valid list"}]
    shifted = _shifted_entries(entries, 2048)
    assert shifted == entries


def test_chunked_body_with_an_unserializable_item_is_refused() -> None:
    """A slice that cannot be encoded reports the same not-valid-JSON refusal as one pass."""
    items: list[Any] = [{"id": f"item{i}.example.com"} for i in range(3_000)]
    items[2_500] = object()
    encoded, err = encode_and_validate_body("replaceDenylist", items, None, 32 * 1024 * 1024)
    assert encoded is None
    assert err is not None
    assert err["code"] == ErrorCode.INVALID_ARGUMENT
    assert "not valid JSON" in err["error"]


def test_compile_route_validators_covers_all_routes() -> None:
    for route in spec_routes():
        full_v, non_body_v, body_v, prefix = compile_route_validators(route.flat_param_schema, route.parameter_map)
        assert full_v is not None
        assert non_body_v is not None
        if body_v is None:
            assert prefix == ""
