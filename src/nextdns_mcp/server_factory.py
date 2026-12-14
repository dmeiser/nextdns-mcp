"""Assemble the FastMCP instance, middleware, resources, lifespan, and HTTP routes.

The catalog uses FastMCP's OpenAPI parser with this server's transport (ADR
0001). Middleware ordering and call logging follow ADR 0003; per-server
resource ownership and shutdown follow ADR 0004.

SPDX-License-Identifier: MIT
"""

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.http import StarletteWithLifespan
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware

from .call_log import CallLogMiddleware
from .compat import register_compat_routes
from .config import ServerConfig
from .health import register_health_route
from .lifespan import ServerResources, register_server_resources, server_lifespan
from .relaxation import StripExtraFieldsMiddleware
from .spec_tools import endpoints_for_routes
from .tool_search import CallToolShapeMiddleware, build_search_transform
from .usage import server_instructions

logger = logging.getLogger(__name__)


def create_mcp_server(
    tool_names: Sequence[str] = (),
    endpoints: Mapping[str, tuple[str, str]] | None = None,
    config: ServerConfig | None = None,
) -> FastMCP:
    """Create and configure the NextDNS MCP server.

    The tools themselves are registered by ``src/nextdns_mcp/server.py`` — the
    generated ones and the three composite operations. What happens here is the machinery
    around them: disclosure, argument relaxation, the call log, the health
    endpoint, and ownership of the server's long-lived state — one
    ``ServerResources`` (the API client, probe transport, DoH client,
    download registry, and redirect client) is built here and registered for the
    instance, so every server owns its state explicitly and embedded servers
    never share it.

        Args:
        tool_names: The names of the tools registered after this call, so the
            initialize instructions can describe a small catalog directly.
        endpoints: ``tool name -> (method, path template)`` for the call log,
            built once from the parsed routes by the server, so the log and the
            tool surface are two views of one parse. ``None`` falls back to the
            shipped document's own parse; a caller registering tools from a
            modified document must pass the parse it registered from.
        config: The immutable configuration snapshot this server owns. A
            caller building a full server may take one snapshot and pass it
            here so the catalog and the resources agree; ``None`` snapshots
            the environment at creation.

    Returns:
        FastMCP: Configured MCP server instance
    """
    logger.info("Creating NextDNS MCP server...")
    snapshot = config if config is not None else ServerConfig.from_env()
    mcp, endpoints = _build_fastmcp_instance(tool_names, endpoints, snapshot)

    mcp.add_middleware(StripExtraFieldsMiddleware(tool_names=tool_names))

    _add_call_log_middleware(mcp, endpoints, snapshot)

    logger.info("MCP server created successfully")
    register_server_resources(mcp, ServerResources(config=snapshot))
    default_profile = snapshot.default_profile
    if default_profile:
        logger.info(f"Default profile: {default_profile}")

    register_health_route(mcp)
    register_compat_routes(mcp)

    return mcp


_HTTP_APP_PARAMS = (
    "path",
    "middleware",
    "json_response",
    "stateless_http",
    "transport",
    "event_store",
    "retry_interval",
    "host_origin_protection",
    "allowed_hosts",
    "allowed_origins",
    "session_idle_timeout",
    "max_request_body_size",
)


def _merged_http_app_kwargs(
    args: tuple[Any, ...],
    middleware: list[Middleware] | None,
    json_response: bool | None,
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Merge ``http_app``'s arguments from whichever position they arrive in.

    FastMCP's signature is ``http_app(path, middleware, json_response, ...)``
    with every parameter positional-or-keyword. The override appends gzip
    compression to caller middleware and defaults ``json_response`` to
    ``True``, so every value — positional or keyword — is collapsed into one
    keyword dict before the super call. Positional arguments past the third
    map onto the remaining FastMCP parameters by name, and any other keyword
    argument passes through.
    """
    values: dict[str, Any] = dict(zip(_HTTP_APP_PARAMS, args))
    values.update(kwargs)
    values.setdefault("middleware", middleware)
    values.setdefault("json_response", json_response)
    combined = list(values.pop("middleware") or [])
    if not any(getattr(item, "cls", None) is GZipMiddleware for item in combined):
        combined.append(Middleware(GZipMiddleware, minimum_size=1024))
    values["middleware"] = combined
    if values.get("json_response") is None:
        values["json_response"] = True
    return values


class NextDNSMCP(FastMCP):
    """FastMCP subclass whose HTTP app negotiates gzip compression.

    FastMCP 4.x ships no compression middleware, so a streamable-HTTP read of
    the bundled renderer transferred its ~7 MB document uncompressed. The
    override appends Starlette's ``GZipMiddleware`` to whatever middleware the
    caller supplies, so both ``http_app()`` and ``run(transport="http")`` (which
    builds its app through ``http_app``) negotiate gzip when the client sends
    ``Accept-Encoding: gzip``. The app also defaults to JSON responses, so the
    >1 MiB renderer read is a plain JSON body rather than an SSE event.
    SSE streams are excluded by Starlette's default
    content-type list, so streaming is unaffected.
    """

    def http_app(
        self,
        *args: Any,
        middleware: list[Middleware] | None = None,
        json_response: bool | None = None,
        **kwargs: Any,
    ) -> StarletteWithLifespan:
        """Build the HTTP app, appending gzip compression to caller middleware.

        The signature mirrors ``FastMCP.http_app``'s first three parameters so
        the positional ``path``, ``middleware`` and ``json_response`` slots keep
        their positions. Caller values are merged from whichever position they
        arrive in by :func:`_merged_http_app_args`, and ``json_response``
        defaults to ``True``: with the FastMCP default (``False``) the reply is
        an SSE stream, whose content type the gzip responder excludes, so the
        renderer would stay uncompressed on the default app. The ``True``
        default is also the only mode the server's HTTP entrypoint serves
        (``get_mcp_run_options``), so an explicit ``json_response=False`` still
        opts out.
        """
        return super().http_app(**_merged_http_app_kwargs(args, middleware, json_response, kwargs))


def _build_fastmcp_instance(
    tool_names: Sequence[str],
    endpoints: Mapping[str, tuple[str, str]] | None,
    config: ServerConfig,
) -> tuple[FastMCP, Mapping[str, tuple[str, str]]]:
    """Build the ``FastMCP`` instance with progressive disclosure wired.

    Constructing the instance and the shape middleware stay one step because
    the middleware must exist on the instance before any tool call is served.
    The resolved endpoint map is returned beside the instance so the caller can
    add the strip and call-log middlewares between/after the shape middleware
    without re-deriving the map (or deriving one that disagrees with it).
    """
    if endpoints is None:
        endpoints = endpoints_for_routes()

    transforms: list[Any] = []
    tool_search_mode = config.tool_search_mode
    search_transform = build_search_transform(tool_search_mode, endpoints=endpoints)
    if search_transform is not None:
        transforms.append(search_transform)
        logger.info(
            "Tool search enabled (%s): tools/list exposes search_tools + call_tool instead of the full catalog",
            tool_search_mode,
        )
    mcp = NextDNSMCP(
        name="NextDNS MCP Server",
        instructions=server_instructions(tool_search_mode, tool_names),
        lifespan=server_lifespan,
        transforms=transforms,
    )

    if search_transform is not None:
        mcp.add_middleware(
            CallToolShapeMiddleware(
                transform=search_transform,
                endpoints=endpoints,
                tool_names=tool_names,
            )
        )

    return mcp, endpoints


def _add_call_log_middleware(mcp: FastMCP, endpoints: Mapping[str, tuple[str, str]], config: ServerConfig) -> None:
    """Attach the call log when the snapshot configures a path (see ``nextdns_mcp.call_log``).

    Record what this server actually executed. A read leaves no trace in the
    API, so a harness that verifies over REST cannot tell "the model read it"
    from "the model did nothing and the state was already right". The server
    can say, and it does so here. The path is read from the server's frozen
    configuration snapshot once and passed in, so the middleware cannot
    disagree with the "enabled" line logged beside it or follow a later
    environment change, and the endpoint map arrives from the server's single
    route parse rather than a registry this module would have to import and
    populate.
    """
    log_path = config.call_log_path
    if log_path:
        mcp.add_middleware(CallLogMiddleware(path=log_path, endpoints=endpoints))
        logger.info("Call log enabled: %s", log_path)
