"""Generate one ``SpecApiTool`` per operation in the shipped OpenAPI document.

SPDX-License-Identifier: MIT

This module composes route parsing, descriptions, argument handling, schema
validation, and series budgets. The document owns the published names,
descriptions, and schemas; requests use this server's access-controlled
transport. ``downloadLogs`` is delegated to ``tools.logs`` so this layer does
not import the tool package. ADR 0001 owns the generation decision and its
exceptions.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

import jsonschema
from fastmcp import FastMCP
from fastmcp.tools.base import Tool, ToolResult
from fastmcp.utilities.openapi import HTTPRoute
from mcp.types import ToolAnnotations

from .config import current_server_config, get_request_max_bytes
from .constants import PROFILE_ID_HINT
from .errors import ErrorCode, error_payload
from .spec_arguments import PATH_PLACEHOLDER, malformed_profile_id_payload, split_arguments, unsafe_path_arguments
from .spec_descriptions import DESCRIPTION_MAX_CHARS, describe, required
from .spec_routes import SPEC_PATH, WITHHELD_OPERATIONS, endpoints_for_routes, load_spec, spec_routes, spec_tool_names
from .spec_series import (
    TransportCapabilities,
    capped_transport_kwargs,
    ceiling_measured_on_the_wire,
    series_budget_for_generated_call,
    series_refusal,
    transport_capabilities,
)
from .spec_validation import normalized_for_validation, schema_validation_payload
from .transport import MAX_SERIES_RESPONSE_BYTES, api_request_payload, is_error_payload
from .utils import resolve_profile_id

__all__ = [
    "DESCRIPTION_MAX_CHARS",
    "MAX_SERIES_RESPONSE_BYTES",
    "SPEC_PATH",
    "WITHHELD_OPERATIONS",
    "SpecApiTool",
    "describe",
    "endpoints_for_routes",
    "is_error_payload",
    "load_spec",
    "register_spec_tools",
    "spec_routes",
    "spec_tool_names",
    "split_arguments",
]

logger = logging.getLogger(__name__)


def _probe_target(transport: Callable[..., Any] | None) -> Callable[..., Any]:
    """The callable a tool probes at construction: the injection, or the default global."""
    return transport if transport is not None else api_request_payload


DelegatedHandler = Callable[[str], Awaitable[dict[str, Any]]]

_WORD_RE = re.compile(r"[A-Z]{2,}s?(?![a-z])|[A-Z]?[a-z]+|[A-Z]|[0-9]+")
_SIGNAL_WORD = re.compile(r"^[A-Z]{2,}s?$")


def title_of(operation_id: str) -> str:
    """The human-readable title of an operation, from its camelCase id.

    FastMCP derives a title by capitalising the name, which turns camelCase into
    one run-on word: the published surface read ``Getprofile``,
    ``Replacesecuritytlds``, ``Getparentalcontrolservices``. A title is the first
    line a caller reads in a search result, so a small model searching "read the
    current parental_services" had no word boundary to match on.

    Acronyms stay whole, including a plural ``s``, so the API's own vocabulary
    survives: ``getAnalyticsIPsSeries`` -> "Get analytics IPs series",
    ``replaceSecurityTLDs`` -> "Replace security TLDs".
    """
    words = _WORD_RE.findall(str(operation_id))
    if not words:
        return str(operation_id)
    kept = [word if _SIGNAL_WORD.match(word) else word.lower() for word in words]
    kept[0] = kept[0].capitalize() if not _SIGNAL_WORD.match(words[0]) else kept[0]
    return " ".join(kept)


class SpecApiTool(Tool):
    """One NextDNS API endpoint, published from the spec and executed through the ACL client.

    ``transport`` overrides the request function (the default, resolved as a
    module global at call time, is ``api_request_payload``); it exists so a
    caller can inject a transport per tool instead of patching module state,
    while tests that do patch the module keep working.

    ``delegated_handler`` replaces the endpoint call for an operation this
    server performs itself (``downloadLogs``). It arrives from the composition
    root that knows the tool layer, so this module never imports it.
    """

    def __init__(
        self,
        route: HTTPRoute,
        transport: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        delegated_handler: DelegatedHandler | None = None,
    ) -> None:
        method = str(route.method).upper()
        # downloadLogs is a GET that writes a CSV, so readOnlyHint must stay false.
        read_only = method in {"GET", "HEAD"} and route.operation_id != "downloadLogs"
        destructive = method in {"DELETE", "PUT", "PATCH"} or bool(
            (getattr(route, "extensions", None) or {}).get("x-mcp-destructive")
        )
        super().__init__(
            name=str(route.operation_id),
            title=title_of(str(route.operation_id)),
            description=describe(route),
            parameters=route.flat_param_schema,
            tags={"nextdns", "spec"},
            annotations=ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=destructive,
                open_world_hint=True,
            ),
        )
        self._route = route
        self._transport = transport
        self._delegated_handler = delegated_handler
        self._probed_transport: Callable[..., Any] = _probe_target(transport)
        self._transport_capabilities: TransportCapabilities = transport_capabilities(self._probed_transport)
        self._validator = jsonschema.Draft202012Validator(route.flat_param_schema or {})

    def __repr__(self) -> str:
        return f"SpecApiTool(name={self.name!r}, method={self._route.method}, path={self._route.path})"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Call the endpoint and report the result as a typed payload.

        Refusal comes before dispatch in two halves: what may not be *shaped*
        into this endpoint at all (path-unsafe values, an impossible profile
        id) is refused for every operation, delegated ones included - the
        delegation used to run ahead of these checks, which let a crafted
        ``profile_id`` steer the guarded downloader's URL. What this endpoint
        still needs or rejects (an unfilled placeholder, arguments that
        violate the published schema, a series request beyond the point
        budget) is checked on the generated path, after the call is split.

        Whether the write may happen at all is not among them: that is the
        access-controlled client's decision, taken from one snapshot per
        request on every path a write can take, so this method never reads
        the ACL environment for itself.
        """
        args = arguments or {}
        refused = self._request_refusal(args)
        if refused is not None:
            return ToolResult(structured_content=refused, is_error=True)
        if self._delegated_handler is not None:
            return await self._run_delegated(args, self._delegated_handler)
        path, query, body = split_arguments(self._route, args)
        return await self._dispatch_rendered(path, query, body, args)

    def _request_refusal(self, args: dict[str, Any]) -> dict[str, Any] | None:
        """The payload when this call's path arguments must not be sent at all."""
        unsafe = unsafe_path_arguments(self._route, args)
        if unsafe:
            # The record names this tool and the published argument names, both from
            # the shipped document. The refused values never reach it: one can carry
            # a credential, and the caller-facing payload already reports them.
            logger.warning("Spec tool %s refused unsafe path arguments: %s", self.name, ", ".join(unsafe))
            return self._unsafe_path_payload(unsafe)
        payload = malformed_profile_id_payload(self._route, args)
        if payload is not None:
            logger.warning("Spec tool %s refused a malformed profile_id", self.name)
        return payload

    async def _dispatch_rendered(self, path: str, query: dict[str, Any], body: Any, args: dict[str, Any]) -> ToolResult:
        unfilled = PATH_PLACEHOLDER.findall(path)
        if unfilled:
            return ToolResult(structured_content=self._missing_payload(unfilled), is_error=True)
        oversized = self._request_body_refusal(body)
        if oversized is not None:
            return oversized
        invalid = schema_validation_payload(self._validator, self.name, normalized_for_validation(self._route, args))
        if invalid is not None:
            return ToolResult(structured_content=invalid, is_error=True)
        refused = self._budget_or_empty_refusal(query, body)
        if refused is not None:
            return refused
        return await self._call_endpoint(path, query, body)

    def _budget_or_empty_refusal(self, query: dict[str, Any], body: Any) -> ToolResult | None:
        """A query past the series point budget, or a write with nothing to apply."""
        budget = series_budget_for_generated_call(self._route, query)
        if budget is not None:
            return ToolResult(structured_content=budget, is_error=True)
        return self._empty_write_refusal(self._route.method, body)

    def _request_body_refusal(self, body: Any) -> ToolResult | None:
        """Refuse a body over ``NEXTDNS_REQUEST_MAX_BYTES`` before schema validation walks it.

        A byte ceiling bounds collection item count implicitly: an array too
        large for the body budget is refused whole rather than walked element
        by element. Bodiless routes carry no payload to bound.
        """
        if body is None:
            return None
        request_bytes = len(json.dumps(body, separators=(",", ":")).encode("utf-8"))
        config = current_server_config()
        max_request_bytes = get_request_max_bytes() if config is None else config.request_max_bytes
        if request_bytes <= max_request_bytes:
            return None
        return ToolResult(
            structured_content=error_payload(
                ErrorCode.INVALID_ARGUMENT,
                f"{self.name} request body is {request_bytes:,} bytes, over the "
                f"{max_request_bytes:,}-byte request ceiling (NEXTDNS_REQUEST_MAX_BYTES); "
                "send fewer items or raise the ceiling",
                request_bytes=request_bytes,
                max_request_bytes=max_request_bytes,
            ),
            is_error=True,
        )

    def _empty_write_refusal(self, method: Any, body: Any) -> ToolResult | None:
        """A PATCH/PUT with nothing to apply is an error, not a silent success."""
        if str(method).upper() not in {"PATCH", "PUT"}:
            return None
        if body is not None and body != {}:
            return None
        return ToolResult(
            structured_content=error_payload(ErrorCode.INVALID_ARGUMENT, "no applicable fields to update"),
            is_error=True,
        )

    async def _call_endpoint(self, path: str, query: dict[str, Any], body: Any) -> ToolResult:
        """Send the request this route describes and wrap its payload.

        A ``;series`` route runs under ``MAX_SERIES_RESPONSE_BYTES`` *inside
        the transport*, and other routes under the configured REST ceiling:
        the response streams and the refusal fires while the body is still
        arriving, so an over-wide answer never fills transport memory and is
        never JSON-decoded. That ceiling is enforced by the shipped
        transport: an injected transport predating the cap keeps its legacy
        four-argument signature (see
        :func:`nextdns_mcp.spec_series._transport_accepts_cap`) and is
        called the old way with no cap, and the serialized backstop prices
        only ``;series`` answers - an injected transport owns its own bound
        (see :func:`capped_transport_kwargs`). Either way ``series_refusal``
        renders the ``;series`` ceiling as the typed series refusal.
        """
        request = self._transport or api_request_payload
        capabilities = self._capabilities_for(request)
        transport_kwargs = capped_transport_kwargs(self._route, capabilities)
        payload = await request(
            self._route.method,
            path,
            params=query or None,
            json_body=body,
            **transport_kwargs,
        )
        return self._wrap_call_result(payload, ceiling_measured_on_the_wire(capabilities, transport_kwargs))

    def _capabilities_for(self, request: Callable[..., Any]) -> TransportCapabilities:
        """This tool's transport capabilities, re-read only if the transport changed under it."""
        if request is self._probed_transport:
            return self._transport_capabilities
        return transport_capabilities(request)

    def _wrap_call_result(self, payload: Any, ceiling_measured_on_the_wire: bool = False) -> ToolResult:
        """Turn a transport payload into a typed ToolResult.

        ``ceiling_measured_on_the_wire`` says the transport already bounded the
        ``;series`` body byte-for-byte as it arrived, which is what lets the
        serialized backstop stay out of a successful call's way.
        """
        refused = series_refusal(self._route, payload, ceiling_measured_on_the_wire)
        if refused is not None:
            return ToolResult(structured_content=refused, is_error=True)
        return ToolResult(structured_content=payload, is_error=is_error_payload(payload))

    async def _run_delegated(self, arguments: dict[str, Any], handler: DelegatedHandler) -> ToolResult:
        """Serve a delegated operation with its own guarded handler.

        The profile id gets the same shape check the generated path gets: a
        malformed id must fail as ``invalid_profile_id`` here rather than being
        smuggled into a path the downloader builds from it. Unsafe path
        characters are already refused by the guard ``run`` applies before
        dispatch.
        """
        resolved = self._resolve_delegated_profile(arguments)
        if resolved[1] is not None:
            return resolved[1]
        payload = await handler(resolved[0])
        return ToolResult(structured_content=payload, is_error=is_error_payload(payload))

    def _resolve_delegated_profile(self, arguments: dict[str, Any]) -> tuple[str, None] | tuple[None, ToolResult]:
        """Resolve a delegated operation's profile id, or the typed refusal that stopped it."""
        profile_id = arguments.get("profile_id")
        resolved, error = resolve_profile_id("" if profile_id is None else str(profile_id).strip(), allow_default=False)
        if error is not None:
            if error.get("code") == ErrorCode.MISSING_PROFILE_ID:
                return None, ToolResult(structured_content=self._missing_payload(["profile_id"]), is_error=True)
            return None, ToolResult(structured_content=error, is_error=True)
        if resolved is None:
            return None, ToolResult(
                structured_content=error_payload(ErrorCode.INTERNAL_ERROR, "Profile resolution failed"),
                is_error=True,
            )
        return resolved, None

    def _unsafe_path_payload(self, names: list[str]) -> dict[str, Any]:
        """A typed error refusing to put an id-shaped argument anywhere but a path segment."""
        code = ErrorCode.INVALID_PROFILE_ID if "profile_id" in names else ErrorCode.INVALID_ENTRY_ID
        hint = (
            PROFILE_ID_HINT
            if "profile_id" in names
            else "the id is the `id` field of the entry in this endpoint's list response"
        )
        return error_payload(
            code,
            f"{self.name} cannot send {', '.join(names)} as a path segment: it must not contain a slash, "
            "a query or fragment separator, whitespace, '..' or '%', or a brace",
            hint=hint,
        )

    def _missing_payload(self, missing: list[str]) -> dict[str, Any]:
        """A typed error naming what the endpoint still needs and where it comes from."""
        hints = {
            "profile_id": PROFILE_ID_HINT,
            "entry_id": "the entry id is the `id` field of the entry in this endpoint's list response",
            "id": "the id is the identifier of the entry in this endpoint's list response",
        }
        return error_payload(
            ErrorCode.MISSING_REQUIRED_ARGUMENT,
            f"{self.name} needs {', '.join(missing)} for {self._route.method} {self._route.path}",
            hint=hints.get(missing[0], "required by this endpoint: " + ", ".join(required(self._route))),
        )


def register_spec_tools(
    server: FastMCP,
    routes: list[HTTPRoute] | None = None,
    delegated_handlers: dict[str, DelegatedHandler] | None = None,
) -> list[str]:
    """Register one tool per offerable operation and return their names.

    ``routes`` is the already-parsed list the server passes in; the tool
    surface, the call-log endpoint map and the published-name list are then
    three views of a single parse of the shipped document, not three parses of
    it.

    ``delegated_handlers`` maps an operation id to the handler that performs it
    when no endpoint call does (``downloadLogs``). The composition root owns
    that mapping because it is the module allowed to know the tool layer; a
    route with no entry here is generated against its endpoint like any other.
    """
    handlers = delegated_handlers or {}
    names: list[str] = []
    for route in spec_routes() if routes is None else routes:
        operation_id = str(route.operation_id)
        server.add_tool(SpecApiTool(route, delegated_handler=handlers.get(operation_id)))
        names.append(operation_id)
    logger.info("Spec tool surface: %d tools registered from %s", len(names), SPEC_PATH.name)
    return names
