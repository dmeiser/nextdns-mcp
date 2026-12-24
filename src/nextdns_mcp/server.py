"""NextDNS MCP Server - FastMCP-based implementation built from the NextDNS OpenAPI document.

SPDX-License-Identifier: MIT
"""

import inspect
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any, NamedTuple

from fastmcp import FastMCP
from fastmcp.apps.config import AppConfig, app_config_to_meta_dict
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.mime import UI_MIME_TYPE
from mcp.types import ToolAnnotations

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
from .client import get_api_client
from .config import (
    ServerConfig,
    configure_logging,
    get_api_base,
    get_http_timeout,
    is_generative_ui_enabled,
    validate_configuration,
)
from .constants import RENDERER_RESOURCE_URI
from .errors import StateOwnershipError
from .renderer_resource import bundled_renderer_csp, bundled_renderer_html
from .run_options import (
    _is_loopback_host as _is_loopback_host,
)
from .run_options import (
    _parse_port as _parse_port,
)
from .run_options import (
    _resolve_transport as _resolve_transport,
)
from .run_options import (
    get_mcp_run_options as get_mcp_run_options,
)
from .server_factory import create_mcp_server
from .spec_tools import (
    DelegatedHandler,
    endpoints_for_routes,
    register_spec_tools,
    spec_routes,
    spec_tool_names,
    title_of,
)
from .state import publish_owner, resolve_state_attribute
from .tools import logs as _logs
from .transport import is_error_payload
from .typed_error_tool import TypedArgumentTool

logger = logging.getLogger(__name__)


class _CompositeTool(NamedTuple):
    """One composite operation, and the FastMCP `app` flag it is registered with.

    `app` marks which composites carry an interactive Prefab view beside their
    payload; ``None`` keeps a tool plain request/response. ``build_mcp_server``
    turns the flag into an ``AppConfig`` pointing at the bundled renderer resource
    instead of letting FastMCP synthesize a CDN-backed one. It is named per entry
    rather than left to a positional slot so the difference between the chart and
    the lookup is readable where the catalog is declared.
    """

    tool: Callable[..., Any]
    app: bool | None


def _delegate_download_logs(profile_id: str) -> Awaitable[dict[str, Any]]:
    """Forward to the guarded downloader, resolved on its module at call time.

    The indirection is deliberate: capturing ``_download_logs_to_tempfile`` at
    import time would freeze the original function into the registry, and the
    tests that replace it on ``tools.logs`` would then be patching a name
    nobody calls.
    """
    return _logs.download_logs_to_tempfile(profile_id)


_DELEGATED_HANDLERS: dict[str, DelegatedHandler] = {"downloadLogs": _delegate_download_logs}

_COMPOSITE_ANNOTATIONS = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)


def _register_composite_renderer(server: FastMCP) -> None:
    """Publish the self-contained renderer the app-flagged composite tools point at."""

    @server.resource(
        RENDERER_RESOURCE_URI,
        name="NextDNS Prefab Renderer",
        mime_type=UI_MIME_TYPE,
        app=AppConfig(csp=bundled_renderer_csp()),
    )
    def _bundled_renderer() -> str:
        return bundled_renderer_html()


class CompositeTool(TypedArgumentTool):
    """A composite tool whose argument failures keep the typed JSON error contract.

    A ``Literal`` enum or type violation raises from the signature's pydantic
    model before ``_with_error_flag`` can answer, so the caller would get a
    bare message with no structured content and the middleware reporting
    ``ignored_arguments``/``resolved_from`` would never see a result to
    annotate. ``TypedArgumentTool`` converts that refusal into the flagged
    typed payload; the signature's own model still applies its coercions (an
    integer ``profile_id`` becomes a string) and the published schema,
    enums included, is untouched.
    """


def _composite_tools() -> tuple[_CompositeTool, ...]:
    """Import the composite tools and pair each with its FastMCP ``app`` flag.

    The imports live here, at the registration site, so that reading the
    catalog (``published_tool_names``) never pulls the Prefab UI component
    tree into a process that renders nothing (issue #780). Registration
    asserts the imported functions still carry the names ``catalog`` publishes.
    """
    from .tools.dashboard import overviewDashboard
    from .tools.doh import dohLookup
    from .tools.plots import plotAnalytics

    return (
        _CompositeTool(plotAnalytics, app=True),
        _CompositeTool(dohLookup, app=None),
        _CompositeTool(overviewDashboard, app=True),
    )


def _with_error_flag(tool_fn: Any) -> Any:
    """Wrap a composite tool so its typed error payloads surface as ``isError``.

    The composites answer failures as typed payload dicts, exactly like the
    generated tools - but a bare dict return is wrapped by FastMCP as a
    SUCCESSFUL result, so every one of those failure payloads used to reach
    callers with ``isError=False``. The generated SpecApiTool sets the flag
    explicitly via ``transport.is_error_payload``; this wrapper applies the same rule
    to the three composite tools (plotAnalytics, dohLookup, overviewDashboard), so a refusal or failure never
    masquerades as a normal answer.
    """

    @wraps(tool_fn)
    async def _wrapped(*args: Any, **kwargs: Any) -> Any:
        payload = await tool_fn(*args, **kwargs)
        if is_error_payload(payload):
            return ToolResult(structured_content=payload, is_error=True)
        return payload

    return _wrapped


def _register_composite_tools(server: FastMCP) -> None:
    """Register the three hand-written composites, refusing catalog drift."""
    composites = _composite_tools()
    _assert_composite_catalog_parity(composites)
    for composite in composites:
        server.add_tool(
            CompositeTool.from_function(
                _with_error_flag(composite.tool),
                name=composite.tool.__name__,
                title=title_of(composite.tool.__name__),
                description=inspect.getdoc(composite.tool) or "",
                annotations=_COMPOSITE_ANNOTATIONS,
                meta=_composite_meta(composite),
            )
        )


def _composite_meta(composite: _CompositeTool) -> dict[str, Any] | None:
    """Point an app-flagged composite at the bundled renderer resource."""
    if composite.app:
        return {"ui": app_config_to_meta_dict(AppConfig(resource_uri=RENDERER_RESOURCE_URI))}
    return None


def _assert_composite_catalog_parity(composites: tuple[_CompositeTool, ...]) -> None:
    """Refuse registration when the imported functions drift from the catalog.

    The names in ``catalog`` drive the initialize instructions and the
    validation scripts, so a registered function that no longer carries its
    published name fails here instead of shipping a catalog that describes
    tools the server never registered.
    """
    registered_names = [composite.tool.__name__ for composite in composites]
    if registered_names != list(composite_tool_names()):
        raise RuntimeError(
            f"Composite tool registration drifted from the catalog: registered {registered_names}, "
            f"catalog publishes {list(composite_tool_names())}"
        )


class McpServerOwner:
    """Owns one lazily built FastMCP server for one explicit lifetime.

    Explicit owner for the server instance that used to live in the
    module-global ``_mcp_server`` singleton. ``configure()`` publishes one
    owner into the calling context, so repeated ``configure()`` calls and the
    ``mcp_server``/``mcp`` compatibility attributes return that same
    instance; embedded servers go through :func:`build_mcp_server` and never
    touch it. Two owners in one process hold two independent servers.
    """

    def __init__(self) -> None:
        self._server: FastMCP | None = None

    def get(self) -> FastMCP:
        """Return this owner's server, building it on first use."""
        if self._server is None:
            self._server = build_mcp_server()
        return self._server


mcp_server_owner: ContextVar[McpServerOwner | None] = ContextVar("nextdns_mcp_server_owner", default=None)


def current_mcp_server_owner() -> McpServerOwner:
    """Return the owner of the MCP server instance for the current context.

    Raises:
        StateOwnershipError: When no owner is active. The entrypoint path
            publishes one via :func:`configure`; embedded servers build their
            own with :func:`build_mcp_server`.
    """
    owner = mcp_server_owner.get()
    if owner is None:
        raise StateOwnershipError(
            "No MCP server owner is active in this context. The entrypoint publishes one via "
            "server.configure(); embedded servers build their own with build_mcp_server()."
        )
    return owner


@contextmanager
def mcp_server_owned(owner: McpServerOwner) -> Generator[McpServerOwner]:
    """Publish ``owner`` as the current context's MCP server owner for the block."""
    with publish_owner(mcp_server_owner, owner) as published:
        yield published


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
    _register_composite_renderer(server)
    _register_composite_tools(server)
    register_generative_ui_provider(server, snapshot.generative_ui_enabled, read_only)
    return server


def get_mcp_server() -> FastMCP:
    """Return the current owner's shared MCP server instance, creating it on first use."""
    return current_mcp_server_owner().get()


def configure() -> FastMCP:
    """Perform this process's server side effects explicitly and return the server.

    Importing this module has no side effects (issue #190): it neither builds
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
       this function writes to FastMCP's live settings object (issue #643) -
       that hidden second side channel is gone, and
    2. publish this context's owner of the shared server instance, building
       the server on purpose instead of at import time.

    The first ``configure()`` call in a context publishes an owner and later
    calls return that owner's server, so calling this repeatedly is cheap and
    returns the same instance. Embedded servers that need their own instance
    build one explicitly with :func:`build_mcp_server` instead.

    Returns:
        FastMCP: The shared, configured MCP server instance.
    """
    os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
    try:
        owner = current_mcp_server_owner()
    except StateOwnershipError:
        owner = McpServerOwner()
        mcp_server_owner.set(owner)
    return get_mcp_server()


def __getattr__(name: str) -> Any:
    """Lazily expose the ``mcp_server``/``mcp`` server and ``api_client`` singletons for backward compatibility.

    The composite tool functions resolve lazily too: they used to be module
    attributes through the eager imports, and ``server.plotAnalytics`` (and
    siblings) is read that way. Resolving them here keeps that surface without
    pulling the Prefab UI component tree into every catalog read (issue #780).

    An absent owner answers as an absent attribute so ``hasattr()`` and
    ``getattr(..., default)`` stay ordinary probes (issue #1049).
    """
    if name in ("mcp_server", "mcp"):
        return resolve_state_attribute(get_mcp_server, name, __name__)
    if name == "api_client":
        return resolve_state_attribute(get_api_client, name, __name__)
    return _composite_tool_attr(name)


def _composite_tool_attr(name: str) -> Any:
    """Resolve one composite tool function by name, or raise ``AttributeError``."""
    if name not in composite_tool_names():
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    try:
        composites = _composite_tools()
    except ImportError as err:
        # Convert ImportError so hasattr()/getattr() still see a missing attribute during partial installs.
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from err
    for composite in composites:
        if composite.tool.__name__ == name:
            return composite.tool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def run_server() -> None:
    """Validate configuration and start the MCP server (blocking)."""
    configure_logging()
    logger.info("Starting NextDNS MCP Server...")
    logger.info("  Base URL: %s", get_api_base())
    logger.info("  Timeout: %ss", get_http_timeout())
    validate_configuration()
    configure().run(**get_mcp_run_options())


def _reexec_through_package_entrypoint() -> None:  # pragma: no cover
    # os.execvpe replaces the process, so this call cannot return under in-process coverage.
    os.execvpe(sys.executable, [sys.executable, "-m", "nextdns_mcp", *sys.argv[1:]], os.environ)


def _run_module_entrypoint() -> None:
    """Run the server from the ``python -m nextdns_mcp.server`` entrypoint.

    Importing this module pulls fastmcp in at module import time, so FastMCP's
    settings object is already built before this function runs. When
    ``FASTMCP_CHECK_FOR_UPDATES`` was not exported by the parent shell, a
    value from ``.env`` (or the ``"off"`` default) cannot reach those settings
    in this process, so re-exec through the package entrypoint, which applies
    it before fastmcp is first imported (issue #643). A shell-exported value
    already took effect at import time and runs here in-process.
    """
    from dotenv import load_dotenv

    shell_exported_update_check = "FASTMCP_CHECK_FOR_UPDATES" in os.environ
    load_dotenv()
    if not shell_exported_update_check:
        os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
        _reexec_through_package_entrypoint()
    run_server()


if __name__ == "__main__":  # pragma: no cover
    # This guard runs only as a module entrypoint; its body is covered through _run_module_entrypoint().
    _run_module_entrypoint()
