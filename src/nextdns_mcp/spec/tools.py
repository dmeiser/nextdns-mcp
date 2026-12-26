"""Generate one ``SpecApiTool`` per offerable OpenAPI operation.

Executes every call in ADR 0001 §7 order: unsafe-path and malformed
``profile_id`` guards (re-checked after ``normalize_arguments`` so a
``NEXTDNS_DEFAULT_PROFILE`` fill is guarded too) -> ``normalize_arguments``
-> single body encoding &
compiled ``pydantic_core`` validation (off-loop for large containers) ->
series point-budget and empty-write checks -> ``api_request_payload`` with
pre-encoded ``content=body_bytes`` -> immutable ``ToolResult``.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools.base import Tool, ToolResult
from fastmcp.utilities.openapi import HTTPRoute
from mcp.types import ToolAnnotations

from ..config import current_server_config, get_request_max_bytes
from ..constants import PROFILE_ID_HINT
from ..errors import ErrorCode, error_payload
from ..transport import MAX_SERIES_RESPONSE_BYTES, api_request_payload, is_error_payload
from .descriptions import DESCRIPTION_MAX_CHARS, describe, required
from .loader import SPEC_PATH, WITHHELD_OPERATIONS, endpoints_for_routes, load_spec, spec_routes, spec_tool_names
from .normalize import (
    PATH_PLACEHOLDER,
    NormalizedArgs,
    malformed_profile_id_payload,
    normalize_arguments,
    split_arguments,
    unsafe_path_arguments,
    with_ignored_arguments,
)
from .schema import (
    compile_route_validators,
    encode_and_validate_body,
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

__all__ = [
    "DESCRIPTION_MAX_CHARS",
    "MAX_SERIES_RESPONSE_BYTES",
    "SPEC_PATH",
    "WITHHELD_OPERATIONS",
    "DelegatedHandler",
    "SpecApiTool",
    "describe",
    "endpoints_for_routes",
    "is_error_payload",
    "load_spec",
    "register_spec_tools",
    "spec_routes",
    "spec_tool_names",
    "split_arguments",
    "title_of",
]

logger = logging.getLogger(__name__)

DelegatedHandler = Callable[[str], Awaitable[dict[str, Any]]]


def _max_request_bytes() -> int:
    config = current_server_config()
    return get_request_max_bytes() if config is None else config.request_max_bytes


class SpecApiTool(Tool):
    """One NextDNS API endpoint generated from OpenAPI and executed through our transport."""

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
        schema = route.flat_param_schema or {}
        super().__init__(
            name=str(route.operation_id),
            title=title_of(str(route.operation_id)),
            description=describe(route),
            parameters=schema,
            tags={"nextdns", "spec"},
            annotations=ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=destructive,
                open_world_hint=True,
            ),
        )
        self._route = route
        self._schema = schema
        self._transport = transport
        self._delegated_handler = delegated_handler
        self._probed_transport: Callable[..., Any] = transport if transport is not None else api_request_payload
        self._transport_capabilities: TransportCapabilities = transport_capabilities(self._probed_transport)
        (
            self._param_validator,
            self._non_body_validator,
            self._body_validator,
            self._body_prefix,
        ) = compile_route_validators(schema, route.parameter_map)

    def __repr__(self) -> str:
        return f"SpecApiTool(name={self.name!r}, method={self._route.method}, path={self._route.path})"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Execute one tool call following ADR 0001 §7 ordering."""
        raw_args = arguments or {}
        refused = self._request_refusal(raw_args)
        if refused is not None:
            return ToolResult(structured_content=refused, is_error=True)

        normalized = normalize_arguments(
            self._schema,
            raw_args,
            config=current_server_config(),
            parameter_map=self._route.parameter_map,
            tool_name=self.name,
        )
        refused = self._request_refusal(normalized.arguments)
        if refused is not None:
            return ToolResult(structured_content=refused, is_error=True)
        if self._delegated_handler is not None:
            result = await self._run_delegated(normalized.arguments, self._delegated_handler)
        else:
            result = await self._dispatch_normalized(normalized)
        if normalized.ignored:
            return with_ignored_arguments(result, normalized.ignored, normalized.ignored_hint)
        return result

    def _request_refusal(self, args: dict[str, Any]) -> dict[str, Any] | None:
        unsafe = unsafe_path_arguments(self._route, args)
        if unsafe:
            logger.warning("Spec tool %s refused unsafe path arguments: %s", self.name, ", ".join(unsafe))
            return self._unsafe_path_payload(unsafe)
        payload = malformed_profile_id_payload(self._route, args)
        if payload is not None:
            logger.warning("Spec tool %s refused a malformed profile_id", self.name)
        return payload

    async def _dispatch_normalized(self, normalized: NormalizedArgs) -> ToolResult:
        args = normalized.arguments
        path, query, body = split_arguments(self._route, args)
        unfilled = PATH_PLACEHOLDER.findall(path)
        if unfilled:
            return ToolResult(structured_content=self._missing_payload(unfilled), is_error=True)

        body_bytes: bytes | None = None
        if body is not None:
            body_bytes, body_err = await self._encode_and_validate_body(body)
            if body_err is not None:
                return ToolResult(structured_content=body_err, is_error=True)
            invalid = schema_validation_payload(self._non_body_validator, self.name, args)
        else:
            invalid = schema_validation_payload(self._param_validator, self.name, args)
        if invalid is not None:
            return ToolResult(structured_content=invalid, is_error=True)

        refused = self._budget_or_empty_refusal(query, body)
        if refused is not None:
            return refused
        return await self._call_endpoint(path, query, body, body_bytes)

    async def _encode_and_validate_body(self, body: Any) -> tuple[bytes | None, dict[str, Any] | None]:
        max_bytes = _max_request_bytes()
        if should_offload_body(body):
            return await asyncio.to_thread(
                encode_and_validate_body,
                self.name,
                body,
                self._body_validator,
                max_bytes,
                error_prefix=self._body_prefix,
            )
        return encode_and_validate_body(
            self.name,
            body,
            self._body_validator,
            max_bytes,
            error_prefix=self._body_prefix,
        )

    def _budget_or_empty_refusal(self, query: dict[str, Any], body: Any) -> ToolResult | None:
        budget = series_budget_for_generated_call(self._route, query)
        if budget is not None:
            return ToolResult(structured_content=budget, is_error=True)
        return self._empty_write_refusal(self._route.method, body)

    def _empty_write_refusal(self, method: Any, body: Any) -> ToolResult | None:
        if str(method).upper() not in {"PATCH", "PUT"}:
            return None
        if body is not None and body != {}:
            return None
        return ToolResult(
            structured_content=error_payload(ErrorCode.INVALID_ARGUMENT, "no applicable fields to update"),
            is_error=True,
        )

    async def _call_endpoint(
        self,
        path: str,
        query: dict[str, Any],
        body: Any,
        body_bytes: bytes | None,
    ) -> ToolResult:
        request = self._transport or api_request_payload
        capabilities = self._capabilities_for(request)
        transport_kwargs = capped_transport_kwargs(self._route, capabilities)
        if body_bytes is not None and capabilities.accepts_content:
            payload = await request(
                self._route.method,
                path,
                params=query or None,
                content=body_bytes,
                **transport_kwargs,
            )
        else:
            payload = await request(
                self._route.method,
                path,
                params=query or None,
                json_body=body,
                **transport_kwargs,
            )
        return self._wrap_call_result(payload, ceiling_measured_on_the_wire(capabilities, transport_kwargs))

    def _capabilities_for(self, request: Callable[..., Any]) -> TransportCapabilities:
        if request is self._probed_transport:
            return self._transport_capabilities
        return transport_capabilities(request)

    def _wrap_call_result(self, payload: Any, ceiling_measured_on_the_wire: bool = False) -> ToolResult:
        refused = series_refusal(self._route, payload, ceiling_measured_on_the_wire)
        if refused is not None:
            return ToolResult(structured_content=refused, is_error=True)
        return ToolResult(structured_content=payload, is_error=is_error_payload(payload))

    async def _run_delegated(self, arguments: dict[str, Any], handler: DelegatedHandler) -> ToolResult:
        """Validate a delegated call through the compiled schema before handing it over.

        The missing-id guard answers first (an absent argument is the uniform
        ``missing_required_argument``, ADR 0010 §3); the surviving arguments then
        go through this route's ``SchemaValidator`` exactly like every generated
        route (ADR 0001 §7), so a delegated handler never receives a stringified
        value the published schema would have refused.
        """
        profile_id = arguments.get("profile_id")
        if profile_id is None or (isinstance(profile_id, str) and not profile_id.strip()):
            return ToolResult(structured_content=self._missing_payload(["profile_id"]), is_error=True)
        invalid = schema_validation_payload(self._param_validator, self.name, arguments)
        if invalid is not None:
            return ToolResult(structured_content=invalid, is_error=True)
        payload = await handler(str(profile_id))
        return ToolResult(structured_content=payload, is_error=is_error_payload(payload))

    def _unsafe_path_payload(self, names: list[str]) -> dict[str, Any]:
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
    """The returned names are the published surface: callers record them for
    disclosure and call-log attribution instead of re-deriving them from the spec."""
    handlers = delegated_handlers or {}
    names: list[str] = []
    for route in spec_routes() if routes is None else routes:
        operation_id = str(route.operation_id)
        server.add_tool(SpecApiTool(route, delegated_handler=handlers.get(operation_id)))
        names.append(operation_id)
    logger.info("Spec tool surface: %d tools registered from %s", len(names), SPEC_PATH.name)
    return names
