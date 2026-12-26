"""The tool-name catalog: the composite names, the generative-UI partition, and its gating decisions.

SPDX-License-Identifier: MIT

The three hand-written composite operations are named here as static metadata,
so a reader of the catalog - the initialize instructions, the schema validator,
the container pre-flight - derives the published names without importing the
tool modules, whose render path pulls the Prefab UI component tree into the
process.

Generative-UI tools partitioned by what they answer with. A content tool answers with an
interactive Prefab UI view, so no payload exists for a schema to describe and schema
validation excuses it from response checks; a data tool answers with a plain JSON payload
whose shape validation pins, because no endpoint returns it. The partition is the server's
classification to make, and it is declared once here, so validation imports it instead of
restating the names.

This module also owns the two gating decisions: whether the generative-UI
names join the published catalog, and whether the ``PrefabGenerativeUI``
provider is registered on the server. The entry point composes both through
:func:`enabled_generative_ui_tool_names` and :func:`register_generative_ui_provider`
rather than branching on ``is_generative_ui_enabled()`` itself.
"""

from fastmcp import FastMCP

from .apps.analytics import ANALYTICS_TOOL_DECLARATIONS
from .apps.analytics import analytics_app_only_tool_names as analytics_app_only_tool_names
from .apps.tool_base import TypedArgumentTool
from .config import is_generative_ui_enabled, is_read_only
from .constants import GENERATIVE_UI_CONTENT_TOOL_NAMES as _GENERATIVE_UI_CONTENT_TOOLS

_GENERATIVE_UI_DATA_TOOLS = ("search_prefab_components",)
_GENERATIVE_UI_TOOLS = (*_GENERATIVE_UI_CONTENT_TOOLS, *_GENERATIVE_UI_DATA_TOOLS)


def composite_tool_names() -> tuple[str, ...]:
    """Model-visible hand-written tool names derived from ``ANALYTICS_TOOL_DECLARATIONS`` + ``dohLookup``."""
    model_names = tuple(name for name, visibility in ANALYTICS_TOOL_DECLARATIONS if visibility == "model")
    return (model_names[0], "dohLookup", *model_names[1:])


def _generative_ui_enabled(enabled: bool | None) -> bool:
    """Use the decision a server already made, or read it for a direct caller."""
    return is_generative_ui_enabled() if enabled is None else enabled


def _read_only_decision(read_only: bool | None) -> bool:
    """Use the decision a server already made, or read it for a direct caller."""
    return is_read_only() if read_only is None else read_only


def generative_ui_tool_names() -> tuple[str, ...]:
    """The generative-UI tool names this server publishes, from its single source.

    Consumers that read the catalog (schema validation's completeness checks, the
    container pre-flight's expected-tool list) go through ``published_tool_names()``;
    this accessor is for the tests and scripts that need these names as a set of
    their own, so no second copy of the tuple can drift from the server that registers them.
    """
    return _GENERATIVE_UI_TOOLS


def generative_ui_content_tool_names() -> tuple[str, ...]:
    """The generative-UI tools that answer with UI content rather than a JSON payload.

    Schema validation imports this for its content-tool excuse: the content/data split
    lives only on the module that owns the catalog partition.
    """
    return _GENERATIVE_UI_CONTENT_TOOLS


def generative_ui_data_tool_names() -> tuple[str, ...]:
    """The generative-UI tools that answer with a plain JSON payload rather than UI content.

    Their answer has no endpoint that returns it, so validation pins the shape; importing
    the names keeps each pin attached to the tool that is actually registered.
    """
    return _GENERATIVE_UI_DATA_TOOLS


def enabled_generative_ui_tool_names(enabled: bool | None = None, read_only: bool | None = None) -> tuple[str, ...]:
    """The generative-UI names the published catalog includes, decided here.

    The catalog-inclusion gate, decided here instead of at the entry point:
    the names join the catalog only when generative UI is enabled, so a
    server built with the feature off publishes exactly the spec and
    composite tools and nothing generative. ``enabled`` is the decision the
    server already made for this build; a direct caller without one still
    reads the setting itself. ``read_only`` follows the same rule, so one build
    resolves the access decision once and both gates agree.

    ``NEXTDNS_READ_ONLY`` is an access-control input like every other write
    gate: executing generated code is not a read, so the content tool is
    withheld while the component search — annotated ``read_only_hint=True`` —
    stays published.
    """
    if not _generative_ui_enabled(enabled):
        return ()
    if _read_only_decision(read_only):
        return _GENERATIVE_UI_DATA_TOOLS
    return _GENERATIVE_UI_TOOLS


def register_generative_ui_provider(
    server: FastMCP,
    enabled: bool | None = None,
    read_only: bool | None = None,
    *,
    renderer_uri: str | None = None,
    include_renderer_resource: bool = True,
    tool_cls: type[TypedArgumentTool] = TypedArgumentTool,
) -> None:
    """Register the generative-UI provider on ``server``, sharing the canonical renderer URI.

    ``tool_cls`` is the tool base the composition layer injects: the server
    passes the normalization-wired subclass so the provider's tools strip
    unknown arguments and report the dropped names through the same reporter
    every other hand-written tool uses.
    """
    if _generative_ui_enabled(enabled):
        from .apps.generative.provider import PrefabGenerativeUI

        server.add_provider(
            PrefabGenerativeUI(
                include_generate_tool=not _read_only_decision(read_only),
                renderer_uri=renderer_uri,
                include_renderer_resource=include_renderer_resource,
                tool_cls=tool_cls,
            )
        )
