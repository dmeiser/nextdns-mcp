"""NextDNS MCP Server - FastMCP-based implementation built from the NextDNS OpenAPI document.

SPDX-License-Identifier: MIT
"""

import inspect
import logging
import os
import sys
from collections.abc import Awaitable
from functools import wraps
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import ToolAnnotations

from .apps.analytics import build_analytics_app
from .apps.renderer import register_canonical_renderer
from .apps.tool_base import TypedArgumentTool, bind_normalization
from .catalog import (
    composite_tool_names as composite_tool_names,
)
from .catalog import (
    enabled_generative_ui_tool_names as enabled_generative_ui_tool_names,
)
from .catalog import (
    generative_ui_content_tool_names as generative_ui_content_tool_names,
)
from .catalog import (
    generative_ui_data_tool_names as generative_ui_data_tool_names,
)
from .catalog import (
    generative_ui_tool_names as generative_ui_tool_names,
)
from .catalog import (
    register_generative_ui_provider as register_generative_ui_provider,
)
from .config import (
    ServerConfig,
    apply_fastmcp_update_default,
    configure_logging,
    get_api_base,
    get_http_timeout,
    has_environ_var,
    is_generative_ui_enabled,
    process_environ,
    validate_configuration,
)
from .run_options import (
    get_mcp_run_options as get_mcp_run_options,
)
from .server_factory import create_mcp_server
from .spec.loader import endpoints_for_routes, spec_routes, spec_tool_names
from .spec.normalize import normalize_arguments, with_ignored_arguments
from .spec.titles import title_of
from .spec.tools import DelegatedHandler, register_spec_tools
from .tools import logs as _logs
from .tools.doh import dohLookup
from .transport import is_error_payload

logger = logging.getLogger(__name__)


def _delegate_download_logs(profile_id: str) -> Awaitable[dict[str, Any]]:
    """Forward to the guarded downloader, resolved on its module at call time."""
    return _logs.download_logs_to_tempfile(profile_id)


_DELEGATED_HANDLERS: dict[str, DelegatedHandler] = {"downloadLogs": _delegate_download_logs}

_COMPOSITE_ANNOTATIONS = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)

# The composition layer wires the spec layer's normalizers into the tool base
# here, once: ``server`` sits above both layers, so this is the one place the
# two meet. The apps/spec packages stay independent of each other. The bound
# base serves every hand-written tool family - the DoH tool and the
# generative-UI provider's tools - so all of them strip unknown arguments and
# report the dropped names through the same reporter.
_NormalizedToolBase = bind_normalization(
    TypedArgumentTool, normalizer=normalize_arguments, with_ignored_fn=with_ignored_arguments
)


def _with_error_flag(tool_fn: Any) -> Any:
    """Wrap a plain JSON tool so typed error payloads surface with ``is_error=True``."""

    @wraps(tool_fn)
    async def _wrapped(*args: Any, **kwargs: Any) -> Any:
        payload = await tool_fn(*args, **kwargs)
        if is_error_payload(payload):
            return ToolResult(structured_content=payload, is_error=True)
        return payload

    return _wrapped


def _register_doh_tool(server: FastMCP) -> None:
    """Register the plain JSON ``dohLookup`` tool alongside ``FastMCPApp("analytics")``."""
    server.add_tool(
        _NormalizedToolBase.from_function(
            _with_error_flag(dohLookup),
            name=dohLookup.__name__,
            title=title_of(dohLookup.__name__),
            description=inspect.getdoc(dohLookup) or "",
            annotations=_COMPOSITE_ANNOTATIONS,
        )
    )


def published_tool_names(generative_ui_enabled: bool | None = None, read_only: bool | None = None) -> list[str]:
    """Every tool name this server publishes, before any of them is registered.

    The ``initialize`` instructions describe the catalog, and they are written when
    the server is constructed — before the tools exist — so the names have to be
    derivable without registering anything. A server passes the generative-UI
    decision it already made so the setting is not read again here, and the
    read-only decision for the same reason.
    """
    return [
        *spec_tool_names(),
        *composite_tool_names(),
        *enabled_generative_ui_tool_names(generative_ui_enabled, read_only),
    ]


def build_mcp_server(config: ServerConfig | None = None) -> FastMCP:
    """Create the MCP server: one tool per OpenAPI operation, plus the three composite tools.

    Publishes ``plotAnalytics``, ``dohLookup``, and ``overviewDashboard`` alongside the spec tools.

    The catalog is generated from the shipped OpenAPI document by ``spec_tools`` — a
    tool per operation, named by its ``operationId``, with the spec's own description
    and parameter schemas. Registered on top of it are the three operations this server
    performs itself (``plotAnalytics``, ``dohLookup``, ``overviewDashboard``), which the document cannot
    describe because there is no endpoint to describe.

    Args:
        config: A configuration snapshot taken by the caller. Without one, the
            build takes its own snapshot — including exactly one read of the
            generative-UI setting — and uses it for the catalog, the provider,
            and the resources attached to the server.

    Returns:
        FastMCP: Configured MCP server instance with all tools registered
    """
    snapshot = config
    if snapshot is None:
        snapshot = ServerConfig.from_env(generative_ui_enabled=is_generative_ui_enabled())
    read_only = snapshot.read_only
    logger.info("Configuring MCP server for %s", snapshot.api_base)
    routes = spec_routes()
    server = create_mcp_server(
        tool_names=published_tool_names(snapshot.generative_ui_enabled, read_only),
        endpoints=endpoints_for_routes(routes),
        config=snapshot,
    )
    register_spec_tools(server, routes, _DELEGATED_HANDLERS)
    renderer_uri = register_canonical_renderer(server)
    _register_doh_tool(server)
    server.add_provider(
        build_analytics_app(
            renderer_uri,
            title_fn=title_of,
            doh_lookup=dohLookup,
            normalizer=normalize_arguments,
            with_ignored_fn=with_ignored_arguments,
        )
    )
    register_generative_ui_provider(
        server,
        snapshot.generative_ui_enabled,
        read_only,
        renderer_uri=renderer_uri,
        include_renderer_resource=False,
        tool_cls=_NormalizedToolBase,
    )
    return server


def configure() -> FastMCP:
    """Perform this process's server side effects explicitly and return the server.

    Importing this module has no side effects: it neither builds
    a FastMCP instance nor mutates the environment. Callers that actually
    serve traffic - the ``__main__`` entrypoint and the tests - call this to

    1. default ``FASTMCP_CHECK_FOR_UPDATES`` to ``"off"`` in this process's
       environment, which disables FastMCP's automatic update check - a call
       that delays startup and can hang in offline/CI environments. FastMCP
       builds its settings object at import time and reads this variable only
       then, so the default must be applied before ``fastmcp`` is first
       imported to take effect: the ``python -m nextdns_mcp.server``
       entrypoint re-executes through the package entrypoint to arrange that,
       and ``configure()`` repeats the default here for direct callers. An
       explicit value the operator set is always preserved, and nothing in
       this function writes to FastMCP's live settings object; the
       environment variable is the only channel, and
    2. build the server on purpose instead of at import time.

    Every ``configure()`` call builds a fresh, independent server - there is
    no cached owner to hand back - so repeated calls do not share state.
    Embedded servers that need their own instance build one explicitly with
    :func:`build_mcp_server` instead.

    Returns:
        FastMCP: The configured MCP server instance.
    """
    apply_fastmcp_update_default()
    return build_mcp_server()


def run_server() -> None:
    """Validate configuration and start the MCP server (blocking)."""
    configure_logging()
    logger.info("Starting NextDNS MCP Server...")
    logger.info("  Base URL: %s", get_api_base())
    logger.info("  Timeout: %ss", get_http_timeout())
    validate_configuration()
    configure().run(**get_mcp_run_options())


def _reexec_through_package_entrypoint() -> None:
    # os.execvpe replaces the process image and never returns; the entrypoint
    # tests stub os.execvpe itself to model the hand-off.
    os.execvpe(sys.executable, [sys.executable, "-m", "nextdns_mcp", *sys.argv[1:]], dict(process_environ()))


def _run_module_entrypoint() -> None:
    """Run the server from the ``python -m nextdns_mcp.server`` entrypoint.

    Importing this module pulls fastmcp in at module import time, so FastMCP's
    settings object is already built before this function runs. When
    ``FASTMCP_CHECK_FOR_UPDATES`` was not exported by the parent shell, a
    value from ``.env`` (or the ``"off"`` default) cannot reach those settings
    in this process, so re-exec through the package entrypoint, which applies
    it before fastmcp is first imported. A shell-exported value
    already took effect at import time and runs here in-process.
    """
    from dotenv import load_dotenv

    shell_exported_update_check = has_environ_var("FASTMCP_CHECK_FOR_UPDATES")
    load_dotenv()
    if not shell_exported_update_check:
        apply_fastmcp_update_default()
        _reexec_through_package_entrypoint()
    run_server()


if __name__ == "__main__":
    _run_module_entrypoint()
