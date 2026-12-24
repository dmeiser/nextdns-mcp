"""Assemble the FastMCP instance, middleware, resources, lifespan, and HTTP routes.

The catalog uses FastMCP's OpenAPI parser with this server's transport (ADR
0001). Middleware ordering and call logging follow ADR 0003; per-server
resource ownership and shutdown follow ADR 0004.

SPDX-License-Identifier: MIT
"""

import inspect
import logging
from collections.abc import Mapping, Sequence
from itertools import filterfalse
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.http import StarletteWithLifespan
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware

from .call_log import CallLogMiddleware
from .compat import register_compat_routes
from .compression import GzipNegotiationMiddleware
from .config import ServerConfig
from .health import register_health_route
from .relaxation import StripExtraFieldsMiddleware
from .resources import ServerResources, register_server_resources, server_lifespan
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

    call_log_mw = _add_call_log_middleware(mcp, endpoints, snapshot)

    logger.info("MCP server created successfully")
    resources = ServerResources(config=snapshot)
    resources.call_log_middleware = call_log_mw
    register_server_resources(mcp, resources)
    default_profile = snapshot.default_profile
    if default_profile:
        logger.info("Default profile: %s", default_profile)

    register_health_route(mcp)
    register_compat_routes(mcp)

    return mcp


_HTTP_APP_SIGNATURE = inspect.signature(FastMCP.http_app)


def _merged_http_app_kwargs(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Bind the caller's ``http_app`` arguments to FastMCP's parameter names.

    The override forwards its caller by keyword, so the positional names have
    to come from somewhere. They come from
    ``inspect.signature(FastMCP.http_app)`` rather than a copied list:
    ``bind_partial`` applies Python's real binding rules, so an argument given
    both positionally and by keyword, or a positional past the last parameter,
    raises ``TypeError`` exactly as the unhooked method does, and a FastMCP
    parameter reorder cannot silently bind a value to the wrong name.
    """
    bound = _HTTP_APP_SIGNATURE.bind_partial(None, *args, **kwargs)
    values = dict(bound.arguments)
    values.pop("self", None)
    return values


def _with_compression(values: dict[str, Any]) -> dict[str, Any]:
    """Add gzip and its Accept-Encoding negotiation, and default to JSON replies.

    Starlette treats the first middleware entry as the outermost, so exactly one
    negotiation step is hoisted to the front: it must read ``accept-encoding``
    before any gzip responder does, including one the caller supplied and
    including a responder the caller placed ahead of their own negotiation.
    ``GZipMiddleware`` itself is appended only when the caller brought none, so
    their ``minimum_size`` is kept.
    """
    combined = list(values.get("middleware") or [])
    if not _has_middleware(combined, GZipMiddleware):
        combined.append(Middleware(GZipMiddleware, minimum_size=1024))
    values["middleware"] = _negotiation_first(combined)
    if values.get("json_response") is None:
        values["json_response"] = True
    return values


def _has_middleware(middleware: list[Middleware], cls: type[Any]) -> bool:
    """Tell whether the caller already supplied this middleware class."""
    return any(getattr(item, "cls", None) is cls for item in middleware)


def _is_negotiation(item: Middleware) -> bool:
    """Tell whether a middleware entry is the Accept-Encoding negotiation step."""
    return getattr(item, "cls", None) is GzipNegotiationMiddleware


def _negotiation_first(middleware: list[Middleware]) -> list[Middleware]:
    """Return the list with one gzip negotiation step in the outermost slot."""
    moved = next(filter(_is_negotiation, middleware), None)
    kept = list(filterfalse(_is_negotiation, middleware))
    return [moved or Middleware(GzipNegotiationMiddleware), *kept]


class NextDNSMCP(FastMCP):
    """FastMCP subclass whose HTTP app negotiates gzip compression.

    FastMCP 4.x ships no compression middleware, so a streamable-HTTP read of
    the bundled renderer transferred its ~7 MB document uncompressed. The
    override appends Starlette's ``GZipMiddleware`` plus
    :class:`~nextdns_mcp.compression.GzipNegotiationMiddleware` to whatever
    middleware the caller supplies, so both ``http_app()`` and
    ``run(transport="http")`` (which builds its app through ``http_app``) answer
    with gzip when the client sends ``Accept-Encoding: gzip`` and without it
    when the client declines gzip with ``q=0``. The app also defaults to JSON
    responses, so the >1 MiB renderer read is a plain JSON body rather than an
    SSE event. SSE streams are excluded by Starlette's default content-type
    list, so streaming is unaffected.
    """

    def http_app(self, *args: Any, **kwargs: Any) -> StarletteWithLifespan:
        """Build the HTTP app, appending gzip compression to caller middleware.

        Every argument is forwarded, so ``http_app`` keeps FastMCP's own
        signature and binding rules: the caller's positional slots resolve by
        name through :func:`_merged_http_app_kwargs`, and a duplicate or
        overflowed argument fails with ``TypeError`` as it would unhooked.
        ``json_response`` defaults to ``True``: with the FastMCP default
        (``False``) the reply is an SSE stream, whose content type the gzip
        responder excludes, so the renderer would stay uncompressed on the
        default app. The ``True`` default is also the only mode the server's
        HTTP entrypoint serves (``get_mcp_run_options``), so an explicit
        ``json_response=False`` still opts out.
        """
        return super().http_app(**_with_compression(_merged_http_app_kwargs(args, kwargs)))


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


def _add_call_log_middleware(
    mcp: FastMCP, endpoints: Mapping[str, tuple[str, str]], config: ServerConfig
) -> CallLogMiddleware | None:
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
        middleware = CallLogMiddleware(path=log_path, endpoints=endpoints, default_profile=config.default_profile)
        mcp.add_middleware(middleware)
        logger.info("Call log enabled: %s", log_path)
        return middleware
    return None
