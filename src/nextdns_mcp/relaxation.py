"""Argument relaxation middleware for the NextDNS MCP server.

``StripExtraFieldsMiddleware`` drops top-level tool arguments the target
tool's published schema does not declare, coerces obvious string spellings of
typed fields, and reports the dropped names on the result instead of losing
them silently. The owner-hint helpers name the tool that actually declares
each dropped argument; the coercion helpers turn ``"true"``/``"42"``-shaped
strings into the typed values the schema expects.

This module deliberately keeps no import edge into ``spec_tools``: the
catalog argument-owner index is enumerated from the server's own registration
list, not from the document (see ``_catalog_argument_index``).

See docs/troubleshooting.md for details.

SPDX-License-Identifier: MIT
"""

import logging
import weakref
from collections.abc import Callable, Collection, Sequence
from typing import Any

import mcp.types
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

from .constants import SYNTHETIC_TOOL_NAMES, escape_control_chars
from .payload import is_prefab_payload
from .utils import (
    BARE_NEGATIVE_RE,
    NOW_OFFSET_RE,
    is_float_shaped,
    is_integer_shaped,
    parameters_properties,
    tool_properties,
)

logger = logging.getLogger(__name__)


def _tool_property_names(tool: Any) -> list[str]:
    return [str(prop) for prop in tool_properties(tool)]


async def _catalog_argument_index(fastmcp_server: FastMCP, tool_names: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """Each argument name mapped to the registered tools that declare it.

    Enumerated BY NAME (the server's own registration list, passed in) rather
    than by ``list_tools()``: under the default BM25 disclosure the registry
    listing - with middleware or without it - answers only with the synthetic
    pair, so a listing-built index is empty and every dropped argument would
    read "matched no single other tool", exactly in the mode where callers
    most need the owner hint. ``get_tool`` resolves the real tool either way
    (it is how the call itself dispatches). The composite operations
    (``plotAnalytics``, ``dohLookup``) declare arguments too and live outside
    the spec surface, so the name list is the server's, not the spec's - and
    this module keeps no import edge into ``spec_tools`` for it. Synthetic
    entries are excluded: nobody should be told "these are parameters of
    call_tool".
    """
    index: dict[str, set[str]] = {}
    for name in tool_names:
        tool = None if name in SYNTHETIC_TOOL_NAMES else await fastmcp_server.get_tool(name)
        if tool is None:
            continue
        for prop in _tool_property_names(tool):
            index.setdefault(prop, set()).add(name)
    return _freeze_owner_index(index)


def _freeze_owner_index(index: dict[str, set[str]]) -> dict[str, tuple[str, ...]]:
    """The index in its served form: sorted owner tuples, stable for tests and diffs."""
    return {name: tuple(sorted(owners)) for name, owners in index.items()}


def _group_owners(
    ignored: list[str], tool_name: str, index: dict[str, tuple[str, ...]]
) -> tuple[dict[str, list[str]], list[str]]:
    """Group dropped arguments by the single other tool that declares each.

    Returns (grouped, unowned): an argument exactly one other tool declares is
    grouped under it; one no single other tool declares goes to unowned.
    """
    grouped: dict[str, list[str]] = {}
    unowned: list[str] = []
    for arg in ignored:
        owners = [op for op in index.get(arg, ()) if op != tool_name]
        if len(owners) == 1:
            grouped.setdefault(owners[0], []).append(arg)
        else:
            unowned.append(arg)
    return grouped, unowned


def _render_owner_hint(base: str, grouped: dict[str, list[str]], unowned: list[str]) -> str:
    """The actionable half of the owner annotation: who owns what, and what to do."""
    where = "; ".join(f"{', '.join(args)} are parameters of {tool}" for tool, args in sorted(grouped.items()))
    tail = " — call it with them" if len(grouped) == 1 else ": call each named tool with its own arguments"
    if unowned:
        where += f"; {', '.join(unowned)} matched no single other tool and was dropped too"
    return f"{base}. {where}{tail}"


def _split_time_aliases(ignored: list[str], own_params: Collection[str]) -> tuple[dict[str, str], list[str]]:
    """Split dropped args that are the called tool's own parameters from the rest.

    ``from`` and ``to`` belong to the generated series tools, so the owner
    index cannot name one owner for them; the UI tools declare the same window
    as ``from_time``/``to_time``. That is the correction a caller needs, and no
    cross-tool guess can produce it. A dropped name the tool declares outright
    is the same case at the identity spelling: on a ``call_tool`` wrapper it is
    the duplicate of a parameter the call already carried inside ``arguments``
    (the shape repair lifts a flat key only when ``arguments`` does not hold
    it), so it is this tool's argument sent at the wrong level — never another
    tool's, and it never reaches the owner index.
    """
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
    return aliases, rest


def _render_time_alias_note(aliases: dict[str, str]) -> str:
    """Say which dropped argument is this tool's own parameter, under what spelling."""
    return "; ".join(
        f"{arg} is this tool's own parameter — send it inside the `arguments` object (the nested copy wins)"
        if arg == alias
        else f"{arg} is this tool's `{alias}` parameter — resend under that name"
        for arg, alias in sorted(aliases.items())
    )


def _dropped_base(aliases: dict[str, str]) -> str:
    """The lead sentence for a hint: a duplicate's outer copy is redundant, not foreign.

    An identity drop means the target declares that exact parameter — and only
    leaves it on the wrapper when ``arguments`` already holds it — so calling
    it "not a parameter of this tool" contradicts the note beside it.
    """
    if any(arg == alias for arg, alias in aliases.items()):
        return "these top-level arguments were not applied"
    return "these arguments are not parameters of this tool and were not applied"


def _owner_hint(
    ignored: list[str],
    tool_name: str,
    index: dict[str, tuple[str, ...]],
    own_params: Collection[str] = (),
) -> str:
    """Name the tool that actually declares each dropped argument.

    'check the parameter list' left the caller to rediscover what it had
    already held: a model that sent updateSettings the keys belonging to
    updateSecuritySettings read the generic annotation as success and reported
    the wrong endpoint changed (live, target-model run). Naming the owning
    tool turns the ignored-arguments annotation into a correction the caller
    can act on; arguments no single other tool declares stay a generic note.
    A dropped ``from``/``to`` that this tool declares as ``from_time``/``to_time``
    is an alias of its own window, not another tool's argument; a dropped name
    the tool declares outright is that argument at the wrong level, still not
    another tool's.
    """
    aliases, rest = _split_time_aliases(ignored, own_params)
    grouped, unowned = _group_owners(rest, tool_name, index)
    base = _dropped_base(aliases)
    if aliases:
        base += "; " + _render_time_alias_note(aliases)
    if not grouped:
        if aliases and not unowned:
            return base
        return base + "; check the tool's parameter list before assuming the change happened"
    return _render_owner_hint(base, grouped, unowned)


def _annotate_structured_ignored(
    structured: dict[str, Any],
    ignored: list[str],
    hint: str,
    hint_for: Callable[[list[str]], str] | None = None,
) -> None:
    """Record dropped argument names and owner hint onto structured result dictionary."""
    already = structured.get("ignored_arguments")
    prior_names = already if isinstance(already, list) else []
    merged = list(dict.fromkeys([*prior_names, *ignored]))
    structured["ignored_arguments"] = merged
    if hint_for is not None and prior_names:
        _rerender_owner_annotation(structured, merged, hint_for)
        return
    _merge_ignored_hints(structured, hint)


def sync_result_content(result: ToolResult) -> None:
    """Re-render the JSON wire content after mutating ``structured_content`` in place.

    FastMCP serializes ``structured_content`` into ``content`` only in
    ``ToolResult.__init__``; without this the wire text keeps the pre-annotation
    payload for clients that read text content instead of ``structuredContent``.
    Rebuilding ``content`` on the existing result leaves ``meta``, ``is_error``,
    and any raw protocol result intact.
    """
    result.content = ToolResult(structured_content=result.structured_content).content


def _report_ignored_arguments(
    result: ToolResult,
    ignored: list[str],
    hint: str,
    hint_for: Callable[[list[str]], str] | None = None,
) -> None:
    """Name the arguments the relaxation dropped instead of dropping them silently.

    Dropping unknown top-level arguments is deliberate (AI clients send them),
    but a *silent* drop is how a model ends up believing a call that carried
    ``privacy={...}`` actually changed privacy settings: the tool then answers
    "name is required for update operation" and the model never learns its real
    intent was discarded. The call still succeeds; the result just says which
    arguments were not applied.

    The result's own ``hint`` is never clobbered. A payload that already
    carries a hint - the profile-id shape hint, a 404 diagnosis - is the
    tool's answer to what *was* applied; the ignored-arguments annotation is
    appended to it, and the full owner text stays available under
    ``ignored_arguments_hint`` even when the merged hint had to be compact.

    ``hint_for`` (when the caller can re-derive owner text for an arbitrary
    name set) makes the merge re-render the owner attribution for the FULL
    merged set instead of concatenating the two passes' sentences: a name
    the inner pass and the outer pass both dropped would otherwise be
    attributed twice.

    A Prefab result (``$prefab`` in the payload) is the renderer's wire
    document, not this server's response shape: the note is said in the
    content and the document is left exactly as the tool emitted it.
    """
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict):
        _annotate_content_only(result, ignored, hint)
        return
    if is_prefab_payload(structured):
        _annotate_content_only(result, ignored, hint)
        return
    _annotate_structured_ignored(structured, ignored, hint, hint_for)
    sync_result_content(result)


def _rerender_owner_annotation(
    structured: dict[str, Any], merged: list[str], hint_for: Callable[[list[str]], str]
) -> None:
    """Replace the earlier owner annotation with one rendering of the union.

    The tool's own base hint survives untouched; only the annotation this
    mechanism owns is swapped, so the result carries one owner sentence for
    all dropped names rather than two overlapping ones.
    """
    owner_text = hint_for(merged)
    prior_hint = structured.get("ignored_arguments_hint")
    structured["ignored_arguments_hint"] = owner_text
    base = structured.get("hint", "")
    if not isinstance(base, str):
        base = ""
    if isinstance(prior_hint, str) and prior_hint:
        base = base.replace(prior_hint, "").strip(" |")
    structured["hint"] = f"{base} | {owner_text}" if base else owner_text


def _merge_ignored_hints(structured: dict[str, Any], hint: str) -> None:
    """Keep the inner pass's owner text beside the outer pass's, then merge into the tool hint."""
    prior_hint = structured.get("ignored_arguments_hint")
    if isinstance(prior_hint, str) and prior_hint and prior_hint != hint:
        hint = f"{prior_hint} | {hint}"
    structured["ignored_arguments_hint"] = hint
    _merge_result_hint(structured, hint)


def append_content_note(result: Any, text: str) -> None:
    """Append a text note to the result's content, best-effort.

    A middleware report whose payload cannot carry it - a Prefab wire
    document, an image-only answer - says itself in the content instead,
    beside what the tool produced. The append never raises: losing the note is
    recoverable, replacing the tool's own answer with a failure because its
    content is not a list is not. It lives here because this module owns the
    ignored-arguments note; the call-shape middleware reuses it rather than
    growing a second copy of the try.
    """
    try:
        result.content.append(mcp.types.TextContent(type="text", text=text))
    except Exception:
        logger.debug("middleware note could not be appended to the result content", exc_info=True)


def _annotate_content_only(result: ToolResult, ignored: list[str], hint: str) -> None:
    """Say the annotation in the content when no plain-dict payload can carry it.

    A Prefab answer (plotAnalytics, overviewDashboard) is the renderer's wire
    document: its keys belong to that document, so a note added to it is not
    this server's response shape. A result with no structured payload at all
    has nothing else to carry the note either; without this the argument drop
    would be silent for exactly the tools whose names (from/to on the series
    endpoints) differ from this one's (from_time/to_time).
    """
    if not ignored:
        return
    append_content_note(result, f"Note: the server ignored argument(s) {', '.join(ignored)}; {hint}")


def _merge_result_hint(structured: dict[str, Any], hint: str) -> None:
    """Append the annotation hint to the tool's own hint without duplicating it."""
    existing = structured.get("hint")
    if isinstance(existing, str) and existing:
        if hint not in existing:
            structured["hint"] = f"{existing} | {hint}"
    else:
        structured["hint"] = hint


def _schema_declared_types(schema: dict[str, Any]) -> set[str]:
    """The types a schema node declares directly: ``type`` as a string or list."""
    type_value = schema.get("type")
    if isinstance(type_value, str):
        return {type_value}
    if isinstance(type_value, list):
        return set(type_value)
    return set()


def _items_schema(prop_schema: dict[str, Any] | None) -> dict[str, Any] | None:
    """The ``items`` schema declared directly or inside an ``anyOf``/``oneOf`` subschema."""
    if not isinstance(prop_schema, dict):
        return None
    items: dict[str, Any] | None = prop_schema.get("items")
    if items is not None:
        return items
    return _subschema_items_schema(prop_schema)


def _subschema_items_schema(prop_schema: dict[str, Any]) -> dict[str, Any] | None:
    """The ``items`` schema of the first array ``anyOf``/``oneOf`` subschema, if any.

    Nullable arrays declare their items inside a subschema
    (``anyOf: [{type: array, items: ...}, {type: null}]``); a subschema
    whose ``items`` is not a schema object declares nothing.
    """
    subschemas = list(prop_schema.get("anyOf", [])) + list(prop_schema.get("oneOf", []))
    for subschema in subschemas:
        if isinstance(subschema, dict) and isinstance(subschema.get("items"), dict):
            items: dict[str, Any] = subschema["items"]
            return items
    return None


def _is_bool_shaped(value: str) -> bool:
    """Whether the string spells a boolean: ``true`` or ``false``, any case."""
    return value.lower() in ("true", "false")


def _to_bool(value: str) -> bool:
    """The boolean cast: only ``true`` in any capitalization reads as True."""
    return value.lower() == "true"


def _to_float_or_original(value: str) -> Any:
    """Apply the number cast; a ValueError leaves the original string unchanged.

    ``is_float_shaped`` is a shape test, not a parse, so an accepted string can
    still fail ``float()``; it comes back unchanged rather than raising out of
    the coercion layer. The integer row needs no such guard: ``is_integer_shaped``
    already ran ``int(value)`` and rejected anything it cannot parse.
    """
    try:
        return float(value)
    except ValueError:
        return value


# The coercion table: one row per JSON Schema scalar type — the declared type
# that authorizes the coercion, the shape guard the string must pass, and the
# cast to apply. The guards are lambdas resolving this module's globals at
# call time, so a test patching ``is_float_shaped`` here still reaches the
# guarded number cast. Built once at import: rebuilding the tuple for every
# string was a per-element allocation on the list-coercion path.
_STRING_COERCE_ROWS: tuple[tuple[str, Callable[[str], bool], Callable[[str], Any]], ...] = (
    ("boolean", lambda value: _is_bool_shaped(value), _to_bool),
    ("integer", lambda value: is_integer_shaped(value), int),
    ("number", lambda value: is_float_shaped(value), _to_float_or_original),
)


def _coerce_string_by_type(value: str, schema_types: set[str]) -> Any:
    """Coerce a string to the scalar type the schema declares, or leave it.

    The first matching row of :data:`_STRING_COERCE_ROWS` wins, so a schema
    declaring both ``integer`` and ``number`` gets the int. A string no row
    claims is returned as written — identifier-like values (profile and entry
    IDs) stay strings.
    """
    for declared_type, is_shaped, cast in _STRING_COERCE_ROWS:
        if declared_type in schema_types and is_shaped(value):
            return cast(value)
    return value


def _preserves_time_string(value: str, schema_types: set[str]) -> bool:
    """Whether a string time value must survive coercion untouched."""
    return "string" in schema_types and bool(BARE_NEGATIVE_RE.match(value) or NOW_OFFSET_RE.match(value))


class StripExtraFieldsMiddleware(Middleware):
    """Middleware that strips unknown fields and coerces types in tool arguments.

    AI clients (like OpenAI) often send extra/unknown fields with tool calls
    that don't match the tool's input schema. Docker MCP CLI also passes values
    as strings (e.g., "true" instead of true). This middleware:
    1. Filters arguments to only include fields defined in the tool's parameter schema
    2. Coerces string values to proper types (booleans, integers, floats)
    3. Reports the dropped names on the result (``ignored_arguments``) with a
       hint naming the tool that declares each

    Example:
        A tool with parameters {"domain": str, "enabled": bool} receiving
        {"domain": "example.com", "enabled": "true", "extra_field": "ignored"}
        will have arguments filtered and coerced to {"domain": "example.com", "enabled": true}

    The per-tool parameter schema and the catalog argument-owner index are
    memoized: the tool catalog is complete and static before the first call is
    served (everything is registered at startup), so re-fetching each tool's
    schema through FastMCP re-decodes the same large JSON Schema on every
    single call, and rebuilding the owner index re-walks the whole catalog.
    The caches key on the server object itself — never ``id(server)``, whose
    value Python recycles after garbage collection — so a second server
    instance in the same process cannot read a dead server's catalog.
    """

    def __init__(self, tool_names: Sequence[str] = ()) -> None:
        self._schema_cache: weakref.WeakKeyDictionary[FastMCP, dict[str, dict[str, Any]]] = weakref.WeakKeyDictionary()
        self._owner_cache: weakref.WeakKeyDictionary[FastMCP, dict[str, tuple[str, ...]]] = weakref.WeakKeyDictionary()
        self._tool_names: tuple[str, ...] = tuple(tool_names)

    async def _tool_parameters(self, fastmcp_server: FastMCP, tool_name: str) -> dict[str, Any] | None:
        """The tool's parameter schema, memoized; None when the tool is unknown.

        Unknown tools are not cached: a tool registered after a miss must not
        be shadowed by it, and misses are off the served path anyway (FastMCP
        rejects unknown names right after this middleware returns).
        """
        server_cache = self._schema_cache.get(fastmcp_server)
        if server_cache is None:
            server_cache = {}
            self._schema_cache[fastmcp_server] = server_cache
        cached = server_cache.get(tool_name)
        if cached is not None:
            return cached
        tool = await fastmcp_server.get_tool(tool_name)
        if tool is None:
            return None
        parameters: dict[str, Any] = tool.parameters or {}
        server_cache[tool_name] = parameters
        return parameters

    async def _owner_index(self, fastmcp_server: FastMCP) -> dict[str, tuple[str, ...]]:
        """The registered catalog's argument-owner index, built once per server."""
        cached = self._owner_cache.get(fastmcp_server)
        if cached is None:
            cached = await _catalog_argument_index(fastmcp_server, self._tool_names)
            self._owner_cache[fastmcp_server] = cached
        return cached

    def _get_schema_property_types(self, prop_schema: Any) -> set[str]:
        """Extract JSON Schema type(s) from a property schema.

        Handles ``type`` (string or list) and ``anyOf``/``oneOf`` subschemas.
        A value that is not a schema object (including None) declares nothing.
        """
        if not isinstance(prop_schema, dict):
            return set()
        types = _schema_declared_types(prop_schema)
        for sub_key in ("anyOf", "oneOf"):
            for subschema in prop_schema.get(sub_key, []):
                if isinstance(subschema, dict):
                    types.update(_schema_declared_types(subschema))
        return types

    def _coerce_string_value(self, value: str, schema_types: set[str]) -> Any:
        """Coerce a string based on the expected JSON Schema types.

        Only coerces to bool, int, or float when the schema explicitly expects
        that type. Identifier-like strings (e.g. profile IDs, entry IDs) declared
        as ``string`` are left untouched.
        """
        if _preserves_time_string(value, schema_types):
            return value
        return _coerce_string_by_type(value, schema_types)

    def _coerce_value(
        self, value: Any, prop_schema: dict[str, Any] | None = None, item_types: set[str] | None = None
    ) -> Any:
        """Coerce a value using its property schema.

        A value with no schema comes back as it went in: there is nothing to
        coerce against, and rebuilding its nested dicts/lists allocated deep
        copies of containers the caller already held. Top-level values are
        coerced according to the declared schema. A dict is returned
        untouched - nested values carry no schema context, so identifier-like
        strings inside opaque objects were never coerced anyway.
        """
        coerced, _changed = self._coerce_value_tracked(value, prop_schema, item_types)
        return coerced

    def _coerce_value_tracked(
        self, value: Any, prop_schema: dict[str, Any] | None = None, item_types: set[str] | None = None
    ) -> tuple[Any, bool]:
        """Coerce a value, reporting whether any part of it actually changed.

        Change is tracked as it happens instead of by comparing the result
        afterwards: an unchanged string comes back as the very object it went
        in as, and a list with no changed element comes back as the caller's
        own list. That keeps the unchanged check off the deep-equality walk
        a ``!=`` comparison performs over large array bodies.
        """
        if prop_schema is None:
            return value, False
        if isinstance(value, str):
            types = item_types if item_types is not None else self._get_schema_property_types(prop_schema)
            coerced = self._coerce_string_value(value, types)
            return coerced, coerced is not value
        if isinstance(value, list):
            return self._coerce_list_value_tracked(value, prop_schema)
        return value, False

    def _coerce_list_value(self, value: list[Any], prop_schema: dict[str, Any] | None) -> list[Any]:
        """Recurse into list items with the list's own item schema."""
        coerced, _changed = self._coerce_list_value_tracked(value, prop_schema)
        return coerced

    def _coerce_list_value_tracked(
        self, value: list[Any], prop_schema: dict[str, Any] | None
    ) -> tuple[list[Any], bool]:
        """Recurse into list items with the list's own item schema.

        The item types are extracted once for the whole list: every element
        shares the one items schema, so re-deriving its declared types per
        element was pure repeated work. A list in which no element changed
        is returned as the caller's own list, so callers can tell "unchanged"
        from "rebuilt" by identity instead of re-walking the elements.
        """
        items_schema = _items_schema(prop_schema)
        items_types = self._get_schema_property_types(items_schema)
        coerced_items: list[Any] = []
        changed = False
        for item in value:
            coerced_item, item_changed = self._coerce_value_tracked(item, items_schema, items_types)
            coerced_items.append(coerced_item)
            changed = changed or item_changed
        if not changed:
            return value, False
        return coerced_items, True

    async def _prepare_arguments(
        self,
        fastmcp_server: FastMCP,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], list[str]]:
        """Fetch the tool schema, strip unknown fields, and coerce argument types.

        Returns the prepared arguments plus the names of any arguments that were
        dropped, so the caller can report them instead of losing them silently.

        Fails closed: if the tool's parameter schema cannot be fetched, the call
        is aborted with a ToolError instead of passing arguments through
        unstripped/un-coerced, so callers see a clear error rather than the
        downstream validation failures the middleware exists to prevent.
        """
        prepared, ignored, _changed = await self._prepare_arguments_tracked(fastmcp_server, tool_name, arguments)
        return prepared, ignored

    async def _prepare_arguments_tracked(
        self,
        fastmcp_server: FastMCP,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], list[str], bool]:
        """Like :meth:`_prepare_arguments`, plus whether anything changed.

        The flag is True when a field was stripped or a value was coerced, so
        the call path can pass the caller's own context downstream when the
        call arrived already clean. ``_prepare_arguments`` keeps its
        two-tuple shape for its existing callers.
        """
        try:
            parameters = await self._tool_parameters(fastmcp_server, tool_name)
            if parameters is None:
                # Let FastMCP return its unknown-tool error; no request can run without a resolved tool.
                return arguments, [], False

            return self._filter_and_coerce(tool_name, parameters, arguments)
        except NotFoundError:
            raise
        except Exception as e:
            logger.exception(
                "Failed to prepare arguments for tool '%s'; aborting call",
                escape_control_chars(tool_name),
            )
            raise ToolError(
                f"Tool call for '{tool_name}' failed closed: could not fetch its parameter "
                f"schema to validate arguments (root cause: {e})"
            ) from e

    def _filter_and_coerce(
        self, tool_name: str, parameters: dict[str, Any], arguments: dict[str, Any]
    ) -> tuple[dict[str, Any], list[str], bool]:
        """Strip keys the tool's schema does not declare, then coerce what remains.

        The stripped names are returned so the caller can report them instead of
        losing them silently: silently dropping e.g. a `disguisedTrackers` field
        from an updateSettings call leaves the model believing it acted.
        """
        properties = parameters_properties(parameters)
        known_params = set(properties.keys())
        filtered_args = {k: v for k, v in arguments.items() if k in known_params}
        stripped_keys = set(arguments) - known_params
        if stripped_keys:
            logger.debug("Tool '%s': Stripped unknown fields: %s", tool_name, stripped_keys)
        coerced_args, coerced_changed = self._coerce_arguments(tool_name, properties, filtered_args)
        return coerced_args, sorted(stripped_keys), bool(stripped_keys) or coerced_changed

    def _coerce_arguments(
        self, tool_name: str, properties: dict[str, Any], filtered_args: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Coerce string values to the types the parameter schema declares.

        Whether anything changed is tracked during coercion (see
        :meth:`_coerce_value_tracked`) rather than decided by comparing the
        result against the input, so a call whose arguments are already
        valid pays no recursive equality walk over its values - however
        large an array body it carries - just to decide whether to log.
        Nothing changed means the filtered mapping itself comes back.
        """
        coerced_args: dict[str, Any] = {}
        changed = False
        for key, value in filtered_args.items():
            coerced_value, value_changed = self._coerce_value_tracked(value, properties.get(key))
            coerced_args[key] = coerced_value
            changed = changed or value_changed
        if not changed:
            return filtered_args, False
        logger.debug("Tool '%s': Coerced types in arguments", tool_name)
        return coerced_args, True

    async def on_call_tool(
        self,
        context: MiddlewareContext[mcp.types.CallToolRequestParams],
        call_next: CallNext[mcp.types.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        """Filter tool arguments to only include known parameters and coerce types.

        The prepared arguments go downstream on a COPY of the call, never by
        rewriting the message this middleware was handed: the call log, an
        earlier link in the chain, or a retry all still see the call exactly as
        it arrived, and only the tool body sees the filtered, coerced arguments.

        Fails closed: if the tool's parameter schema cannot be fetched, the call
        is aborted with a ToolError instead of passing arguments through
        unstripped/un-coerced.
        """
        arguments = context.message.arguments
        ignored: list[str] = []
        downstream = context
        if arguments and context.fastmcp_context:
            prepared, ignored, changed = await self._prepare_arguments_tracked(
                context.fastmcp_context.fastmcp, context.message.name, arguments
            )
            if changed:
                downstream = context.copy(message=context.message.model_copy(update={"arguments": prepared}))

        result = await call_next(downstream)
        if ignored:
            await self._annotate_ignored(result, context, ignored)
        return result

    async def _annotate_ignored(self, result: ToolResult, context: MiddlewareContext, ignored: list[str]) -> None:
        """Report this pass's dropped arguments, able to re-render the union's owner text.

        ``ignored`` is only non-empty when a FastMCP context was present (the
        strip needs the tool's schema), but the None path keeps a defensive
        generic hint rather than an assumption about harness shape.
        """
        server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
        index = await self._owner_index(server) if server is not None else {}
        target_name = await self._annotation_target(server, context) if server is not None else context.message.name
        own_params = await self._own_property_names(server, target_name) if server is not None else ()
        _report_ignored_arguments(
            result,
            ignored,
            _owner_hint(ignored, target_name, index, own_params),
            hint_for=lambda names: _owner_hint(names, target_name, index, own_params),
        )

    async def _annotation_target(self, server: FastMCP, context: MiddlewareContext) -> str:
        """The tool whose parameter schema owns the ignored arguments.

        ``call_tool``'s own schema only declares ``name`` and ``arguments``:
        the arguments dropped beside them belong to the tool it names. Resolving
        that target (when ``name`` is a string naming a registered tool) keeps
        the target's own ``*_time`` aliases in re-rendered union hints and
        attributes outer aliases and owners to the right tool; an unresolvable
        target falls back to the called tool's name.
        """
        arguments = context.message.arguments
        name: str = context.message.name
        if name != "call_tool" or not isinstance(arguments, dict):
            return name
        target = arguments.get("name")
        if not isinstance(target, str) or await self._tool_parameters(server, target) is None:
            return name
        return target

    async def _own_property_names(self, server: FastMCP, tool_name: str) -> tuple[str, ...]:
        """The called tool's own parameter names, read from its cached schema."""
        parameters = await self._tool_parameters(server, tool_name)
        return tuple(parameters_properties(parameters))
