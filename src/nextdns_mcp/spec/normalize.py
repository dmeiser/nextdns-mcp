"""Pure argument normalization, path-template shaping, and immutable ignored-argument reporting.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, NamedTuple

import mcp.types
from fastmcp.tools.base import ToolResult

from ..config import ServerConfig, current_server_config, get_default_profile
from ..constants import PROFILE_ID_HINT
from ..errors import ErrorCode, error_payload
from ..payload import is_prefab_payload
from ..utils import (
    is_float_shaped,
    is_integer_shaped,
    is_safe_profile_id,
    is_usable_integer,
    normalize_partials,
    normalize_time_value,
    parameters_properties,
)

logger = logging.getLogger(__name__)

WHOLE_BODY_ARG = "body"
PATH_PLACEHOLDER = re.compile(r"\{(\w+)\}")

_QUERY_NORMALIZERS: dict[str, Callable[[Any], Any]] = {
    "from": normalize_time_value,
    "to": normalize_time_value,
    "partials": normalize_partials,
}

# Reject `%` even when not a valid escape: double-encoded traversal such as
# `%252e%252e` survives one decode pass, and no valid NextDNS id contains `%`.
_UNSAFE_PATH_VALUE = re.compile(r"[\s/?#\\{}%]|\.\.|^\.{1,}$|[^\x21-\x7e]")


class NormalizedArgs(NamedTuple):
    """Result of normalizing one tool call's top-level arguments."""

    arguments: dict[str, Any]
    ignored: tuple[str, ...]
    coerced: tuple[str, ...]
    ignored_hint: str


def _schema_declared_types(schema: dict[str, Any]) -> set[str]:
    type_value = schema.get("type")
    if isinstance(type_value, str):
        return {type_value}
    if isinstance(type_value, list):
        return set(type_value)
    return set()


def _property_types(prop_schema: dict[str, Any]) -> set[str]:
    types = _schema_declared_types(prop_schema)
    for sub_key in ("anyOf", "oneOf"):
        for subschema in prop_schema.get(sub_key, ()):
            if isinstance(subschema, dict):
                types.update(_schema_declared_types(subschema))
    return types


def _items_schema(prop_schema: dict[str, Any]) -> dict[str, Any] | None:
    items: dict[str, Any] | None = prop_schema.get("items")
    if isinstance(items, dict):
        return items
    for sub_key in ("anyOf", "oneOf"):
        for subschema in prop_schema.get(sub_key, ()):
            if isinstance(subschema, dict) and isinstance(subschema.get("items"), dict):
                sub_items: dict[str, Any] = subschema["items"]
                return sub_items
    return None


def _to_float_or_original(value: str) -> Any:
    try:
        return float(value)
    except ValueError:
        return value


def _coerce_string_scalar(value: str, schema_types: set[str]) -> Any:
    if "string" in schema_types:
        return value
    lowered = value.lower()
    if "boolean" in schema_types and lowered in ("true", "false"):
        return lowered == "true"
    if "integer" in schema_types and is_integer_shaped(value):
        return int(value)
    if "number" in schema_types and is_float_shaped(value):
        return _to_float_or_original(value)
    return value


def _coerce_top_level_value(value: Any, prop_schema: Any) -> tuple[Any, bool]:
    if isinstance(value, str) and isinstance(prop_schema, dict):
        coerced = _coerce_string_scalar(value, _property_types(prop_schema))
        return coerced, coerced is not value
    if isinstance(value, list) and isinstance(prop_schema, dict):
        items_schema = _items_schema(prop_schema)
        if items_schema is None:
            return value, False
        items_types = _property_types(items_schema)
        if not (items_types & {"boolean", "integer", "number"}):
            return value, False
        out: list[Any] = []
        changed = False
        for item in value:
            if isinstance(item, str):
                new_item = _coerce_string_scalar(item, items_types)
                out.append(new_item)
                changed = changed or new_item is not item
            else:
                out.append(item)
        return (out, True) if changed else (value, False)
    return value, False


def _default_profile_from(config: ServerConfig | None) -> str | None:
    if config is not None:
        return config.default_profile
    current = current_server_config()
    return get_default_profile() if current is None else current.default_profile


def _profile_id_missing(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _apply_aliases(
    arguments: Mapping[str, Any],
    known_params: Collection[str],
    aliases: Mapping[str, str] | None,
) -> tuple[dict[str, Any], list[str]]:
    if not aliases:
        kept = {k: v for k, v in arguments.items() if k in known_params}
        ignored = sorted(k for k in arguments if k not in known_params)
        return kept, ignored
    kept = {key: value for key, value in arguments.items() if key in known_params}
    ignored = []
    for key, value in arguments.items():
        if key in known_params:
            continue
        if key in aliases and aliases[key] in known_params:
            canonical = aliases[key]
            if kept.get(canonical) is None:
                kept[canonical] = value
            else:
                ignored.append(key)
        else:
            ignored.append(key)
    ignored.sort()
    return kept, ignored


def ignored_arguments_hint(ignored: Sequence[str], own_params: Collection[str]) -> str:
    """Explain dropped arguments, naming tool parameters and window aliases separately from unknown keys."""
    if not ignored:
        return ""
    aliases: dict[str, str] = {}
    rest: list[str] = []
    for arg in ignored:
        alias = f"{arg}_time"
        if alias in own_params:
            aliases[arg] = alias
        elif arg in own_params:
            aliases[arg] = arg
        else:
            rest.append(arg)
    parts: list[str] = []
    for arg, alias in sorted(aliases.items()):
        if arg == alias:
            parts.append(f"{arg} is this tool's own parameter — send it inside the `arguments` object")
        else:
            parts.append(f"{arg} is this tool's `{alias}` parameter — resend under that name")
    details: list[str] = []
    if rest:
        details.append("these arguments are not parameters of this tool and were not applied")
    details.extend(parts)
    if rest:
        details.append("check the tool's parameter list before assuming the change happened")
    return "; ".join(details)


def normalize_arguments(
    schema: Mapping[str, Any] | None,
    arguments: Mapping[str, Any] | None,
    *,
    config: ServerConfig | None = None,
    parameter_map: Mapping[str, Any] | None = None,
    aliases: Mapping[str, str] | None = None,
    tool_name: str = "",
) -> NormalizedArgs:
    """Normalize top-level arguments once against a tool's parameter schema.

    1. Drops unknown top-level keys and records them with an actionable hint.
    2. Resolves explicit caller aliases (such as ``from``/``to`` -> ``from_time``/``to_time``).
    3. Coerces stringified scalars only when input is a ``str`` (never ``bool`` -> ``int``
       or nested body dicts).
    4. Coerces integer ``profile_id`` values (excluding ``bool``) to ``str``.
    5. Applies ``NEXTDNS_DEFAULT_PROFILE`` uniformly when ``profile_id`` is declared
       and omitted or blank.
    6. Applies analytics query normalizers (``from``, ``to``, ``partials``) when mapped
       as query parameters.
    """
    properties = parameters_properties(schema)
    raw = arguments or {}
    kept, ignored = _apply_aliases(raw, properties, aliases)
    coerced: list[str] = []
    out: dict[str, Any] = {}
    pmap = parameter_map or {}

    for key, value in kept.items():
        if key == "profile_id" and is_usable_integer(value):
            out[key] = str(value)
            coerced.append(key)
            continue
        new_value, changed = _coerce_top_level_value(value, properties.get(key))
        if changed:
            coerced.append(key)
        openapi_name, location = mapped_location(pmap, key)
        if location == "query" and new_value is not None:
            normalized_query = query_value(openapi_name, new_value)
            if normalized_query is not new_value:
                coerced.append(key)
            new_value = normalized_query
        out[key] = new_value

    if "profile_id" in properties and _profile_id_missing(out.get("profile_id")):
        default_profile = _default_profile_from(config)
        if default_profile:
            out["profile_id"] = default_profile

    if ignored:
        logger.debug("Tool '%s': dropped unknown arguments: %s", tool_name, ignored)
    hint = ignored_arguments_hint(ignored, properties)
    return NormalizedArgs(out, tuple(ignored), tuple(dict.fromkeys(coerced)), hint)


def mapped_location(parameter_map: Mapping[str, Any], name: str) -> tuple[str, Any]:
    """Return ``(openapi_name, location)`` for a flattened parameter name."""
    mapped = parameter_map.get(name) or {}
    return str(mapped.get("openapi_name") or name), mapped.get("location")


def query_value(openapi_name: str, value: Any) -> Any:
    """Rewrite one query argument into the form the NextDNS API accepts."""
    normalizer = _QUERY_NORMALIZERS.get(openapi_name)
    return normalizer(value) if normalizer is not None else value


def _path_value_present(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def _rendered_path(template: str, located: list[tuple[str, str, Any]], arguments: Mapping[str, Any]) -> str:
    values = {openapi_name: arguments[name] for name, openapi_name, location in located if location == "path"}

    def substitute(match: re.Match[str]) -> str:
        value = values.get(match.group(1))
        return match.group(0) if not _path_value_present(value) else str(value)

    return PATH_PLACEHOLDER.sub(substitute, template)


def split_arguments(route: Any, arguments: Mapping[str, Any]) -> tuple[str, dict[str, Any], Any]:
    """Split flat tool arguments into ``(rendered path, query params, request body)``."""
    parameter_map = route.parameter_map or {}
    located = [(name, *mapped_location(parameter_map, name)) for name in arguments]
    path = _rendered_path(route.path, located, arguments)
    query: dict[str, Any] = {}
    whole_body: Any = None
    body_properties: dict[str, Any] = {}
    for name, openapi_name, location in located:
        value = arguments[name]
        if location == "query" and value is not None:
            query[openapi_name] = query_value(openapi_name, value)
        elif location == "body":
            if openapi_name == WHOLE_BODY_ARG:
                whole_body = value
            elif value is not None:
                body_properties[openapi_name] = value
    body = whole_body if whole_body is not None else (body_properties or None)
    return path, query, body


def _path_argument_names(route: Any, arguments: Mapping[str, Any]) -> list[tuple[str, str]]:
    parameter_map = route.parameter_map or {}
    pairs: list[tuple[str, str]] = []
    for name in arguments:
        mapped = parameter_map.get(name)
        if isinstance(mapped, dict) and mapped.get("location") == "path":
            pairs.append((name, str(mapped.get("openapi_name") or name)))
    return pairs


def unsafe_path_arguments(route: Any, arguments: Mapping[str, Any]) -> list[str]:
    """Return path argument names carrying characters unsafe for URL substitution."""
    return [
        openapi_name
        for name, openapi_name in _path_argument_names(route, arguments)
        if _path_value_present(arguments[name]) and _UNSAFE_PATH_VALUE.search(str(arguments[name]))
    ]


def malformed_profile_id_payload(route: Any, arguments: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a typed refusal when a sent ``profile_id`` fails the NextDNS shape check."""
    for name, openapi_name in _path_argument_names(route, arguments):
        if openapi_name != "profile_id":
            continue
        value = arguments[name]
        if _path_value_present(value) and not is_safe_profile_id(value):
            return error_payload(
                ErrorCode.INVALID_PROFILE_ID,
                f"{route.operation_id} was given a profile id that is not shaped like one: {value!r}",
                hint=PROFILE_ID_HINT,
            )
    return None


def append_content_note(result: Any, text: str) -> None:
    """Append a text note to a result's content list, best-effort."""
    try:
        result.content.append(mcp.types.TextContent(type="text", text=text))
    except Exception:
        logger.debug("note could not be appended to result content", exc_info=True)


def _merge_hint(structured: dict[str, Any], hint: str) -> None:
    prior_hint = structured.get("ignored_arguments_hint")
    if isinstance(prior_hint, str) and prior_hint and prior_hint != hint:
        hint = f"{prior_hint} | {hint}"
    structured["ignored_arguments_hint"] = hint
    existing = structured.get("hint")
    if isinstance(existing, str) and existing:
        if hint not in existing:
            structured["hint"] = f"{existing} | {hint}"
    else:
        structured["hint"] = hint


def with_ignored_arguments(result: ToolResult, ignored: Sequence[str], hint: str) -> ToolResult:
    """Return a fresh immutable ``ToolResult`` recording dropped arguments and hints.

    Never mutates ``result`` or ``result.structured_content``. Custom summary
    text in ``result.content`` is preserved; auto-generated JSON text content is
    left for ``ToolResult`` to regenerate from the updated payload.
    """
    if not ignored:
        return result
    structured = result.structured_content
    if not isinstance(structured, dict) or is_prefab_payload(structured):
        note = mcp.types.TextContent(
            type="text",
            text=f"Note: the server ignored argument(s) {', '.join(ignored)}; {hint}",
        )
        existing_content = list(result.content) if result.content is not None else []
        return ToolResult(
            content=[*existing_content, note],
            structured_content=structured,
            meta=result.meta,
            is_error=result.is_error,
        )
    copied = dict(structured)
    already = copied.get("ignored_arguments")
    prior_names = already if isinstance(already, list) else []
    copied["ignored_arguments"] = list(dict.fromkeys([*prior_names, *ignored]))
    _merge_hint(copied, hint)
    generated = ToolResult(structured_content=structured).content
    if result.content and list(result.content) != list(generated):
        return ToolResult(
            content=list(result.content),
            structured_content=copied,
            meta=result.meta,
            is_error=result.is_error,
        )
    return ToolResult(
        structured_content=copied,
        meta=result.meta,
        is_error=result.is_error,
    )
