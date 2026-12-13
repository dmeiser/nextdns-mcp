"""FastMCP GenerativeUI provider with NextDNS compatibility and sizing guards.

The sandbox worker lifecycle lives in ``generative_sandbox`` and the
chart-placement AST check in ``chart_placement``; this module owns the tool
factories that bind them to the MCP interface. The provider composes its own
components and its own worker instead of extending FastMCP's ``GenerativeUI``
and reaching into its private setup, registration and sandbox state — a rename
there would drop a guard at request time, invisibly to mypy.

SPDX-License-Identifier: MIT
"""

import asyncio
import json
import logging
import math
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from functools import cache
from typing import Any

import prefab_ui.generative as prefab_generative
from fastmcp.apps.config import AppConfig, ResourceCSP, app_config_to_meta_dict
from fastmcp.resources.base import Resource
from fastmcp.resources.types import TextResource
from fastmcp.server.providers.base import Provider
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolAnnotations, ToolResult
from fastmcp.utilities.mime import UI_MIME_TYPE
from prefab_ui.app import PrefabApp
from prefab_ui.renderer import get_generative_renderer_html
from pydantic import AnyUrl, PrivateAttr

from .call_log.projection import code_sha256
from .chart_placement import CHART_COMPONENT_NAMES, validate_chart_placement
from .config import is_read_only
from .constants import RENDERER_RESOURCE_URI
from .constants import MAX_RESULT_BYTES, json_wire_bytes
from .errors import ErrorCode, error_payload
from .generative_sandbox import (
    EXECUTION_TIMEOUT,
    SANDBOX_START_TIMEOUT,
    DenoPyodideSandbox,
    WirePayload,
    _ResultTooLarge,
)
from .transport import access_denied_payload
from .typed_error_tool import TypedArgumentTool

logger = logging.getLogger(__name__)

# Convenience only: generated code can import inside the sandbox, so this prelude
# cannot replace server-side validation of the returned tree. Embed, Slot and
# DropZone are omitted: an unsandboxed srcDoc iframe, a component read out of
# state, and a host file picker are the active primitives the renderer registers
# but a display-only app never needs. The actions it does export are exactly the
# display-only allowlist the tree gate accepts.
SANDBOX_PRELUDE = """from prefab_ui.actions import CloseOverlay, OpenLink, ShowToast
from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    ERROR, EVENT, H1, H2, H3, H4, INDEX, ITEM, RESULT, STATE,
    Accordion, AccordionItem, Alert, AlertDescription, AlertTitle, Audio, Badge,
    BlockQuote, Button, ButtonGroup, Calendar, Card, CardContent, CardDescription,
    CardFooter, CardHeader, CardTitle, Carousel, Checkbox, ChoiceCard, Code, Column,
    Combobox, ComboboxGroup, ComboboxLabel, ComboboxOption, ComboboxSeparator,
    Component, Container, ContainerComponent, Dashboard, DashboardItem, DataTable,
    DataTableColumn, DatePicker, Dialog, Div, Dot, ExpandableRow, Field,
    FieldContent, FieldDescription, FieldError, FieldTitle, Form, Grid, GridItem,
    Heading, Histogram, HoverCard, Icon, Image, Input, Kbd, Label, Large, Lead,
    Link, Loader, Markdown, Mermaid, Metric, Muted, P, Page, Pages, Popover,
    Progress, Radio, RadioGroup, Ring, Row, Rx, RxStr, Select, SelectGroup,
    SelectLabel, SelectOption, SelectSeparator, Separator, Slider, Small,
    Span, StatefulMixin, Svg, Switch, Tab, Table, TableBody, TableCaption,
    TableCell, TableFooter, TableHead, TableHeader, TableRow, Tabs, Text,
    Textarea, Tooltip, Video, defer, insert,
)
from prefab_ui.components.charts import (
    AreaChart, BarChart, ChartSeries, ChartValueFormat, LineChart, PieChart,
    RadarChart, RadialChart, ScatterChart, Sparkline, SparklineCurve,
    SparklineMode, SparklineVariant, WaterfallChart,
)
from prefab_ui.components.control_flow import Elif, Else, ForEach, If

def DonutChart(*args, **kwargs):
    kwargs.setdefault("inner_radius", 50)
    return PieChart(*args, **kwargs)

# DataTable positional argument compatibility wrapper
_BaseDataTable = DataTable

class DataTable(_BaseDataTable):
    def __init__(self, columns=None, rows=None, /, **kwargs):
        if columns is not None:
            kwargs["columns"] = columns
        if rows is not None:
            kwargs["rows"] = rows
        super().__init__(**kwargs)
"""

MAX_CODE_BYTES = 32 * 1024
MAX_DATA_BYTES = 128 * 1024
MAX_JSON_DEPTH = 100
# Each render owns a worker; its permit must cover the blocking reap so this
# bounds concurrent renders (issue #793). Idle pre-started workers wait outside
# the semaphore, so peak live Deno subprocesses per provider is
# WORKER_POOL_SIZE + MAX_CONCURRENT_SANDBOXES (issue #996).
MAX_CONCURRENT_SANDBOXES = 2
# Pre-started, never-executed workers keep the Deno/Pyodide cold start off the
# render path; each is still discarded after one render (issue #996).
WORKER_POOL_SIZE = MAX_CONCURRENT_SANDBOXES

_CHART_NAMES = ", ".join(CHART_COMPONENT_NAMES)
_CHART_PLACEMENT_NOTE = f"\n\nNote: Place charts ({_CHART_NAMES}) outside Tabs so their container width is measurable."

# Upstream execute() documents parameters this published tool does not expose.
GENERATE_DOC = (
    "Execute Prefab Python code in a sandbox and render the result.\n\n"
    "Arguments:\n"
    "- `code`: Python code that builds a Prefab component tree. It runs in a Pyodide "
    "WASM sandbox; import everything you use, and use `PrefabApp` as the outermost "
    "container. The tool returns once the whole tree is built and validated: the "
    "renderer displays the completed result, it does not stream partial output.\n"
    "- `data`: optional dict, or a JSON object string, of values injected as global "
    "variables in the sandbox namespace. `data` is not client-side state; see the "
    "`PrefabApp(state=...)` note below.\n\n"
    "Use the `search_prefab_components` tool to look up available components, their "
    "import paths, argument names, and examples before writing code.\n\n"
    f"CRITICAL CHART SIZING RULE: NEVER place charts ({_CHART_NAMES}) "
    "inside Tabs or Tab components. Tab panels initialize with 0px width, which causes Recharts "
    "to render completely blank/invisible. Always place charts in Column, Row, Grid, or Card "
    "containers outside of Tabs.\n\n"
    "TAB COMPONENTS: Prefab's native form is a `Tabs` container whose children are `Tab` "
    "components, and each `Tab` holds its own panel content: `with Tabs():` wrapping "
    "`with Tab('General'):` blocks. `TabsList`, `TabsTrigger` and `TabsContent` are NOT available "
    "and code that uses them fails.\n\n"
    "DATA TABLE: always pass `columns` and `rows` by keyword, "
    "`DataTable(columns=[...], rows=[...])`; positional arguments are not supported.\n\n"
    "GENERATED UIs ARE DISPLAY-ONLY: the component tree is checked against an allowlist "
    "server-side, and anything outside it is rejected. Rejected: `Embed`, `Slot` and "
    "`DropZone` components; every action except `openLink`, `showToast` and `closeOverlay` "
    "(so no MCP bridge call, file picker, handler call or `setState`); `{{ ... }}` "
    "interpolation in an `action`, `key`, `name`, `url`, `href`, `src`, `type` or `let` "
    "binding; those three components anywhere in the tree, including inside `state`; "
    "any object naming a component type in `state` or table rows is checked as that "
    "component too; non-`https://` link and media `src` "
    "URLs; `style` dicts on any node; external stylesheets, inline CSS and app-level "
    "`tools`; and state keys starting with '$'. The prelude exports only the display-only "
    "actions `OpenLink`, `ShowToast` and `CloseOverlay`.\n\n"
    "Charts live in `prefab_ui.components.charts`. Import and build them with their own "
    "`data` and `series` arguments, e.g. `BarChart(data=[...], "
    'series=[ChartSeries(data_key="rev", label="Revenue")], x_axis="month")`.\n\n'
    "INTERACTIVE UIs: client-side state is set by `PrefabApp(state=...)`, not by "
    "`data`, which only seeds Python globals in the sandbox. A value that comes from "
    "`data` still has to be handed to `state`: "
    '`with PrefabApp(state={"threshold": threshold}) as app:`. Then `.rx` on a '
    'stateful component binds it: `Text(f"{slider.rx}")` renders a client-side '
    "`{{ threshold }}` expression.\n\n"
    "Layout: prefer `Grid(columns=N, gap=4)` for equal-width panels; `Row` and `Column` "
    "accept `gap`, `align`, and `justify` props; Card sub-components (CardHeader, "
    "CardContent, CardFooter) carry their own padding.\n\n"
)


def _reject_json_constant(name: str) -> float:
    """Reject the ``NaN``/``Infinity`` spellings the default decoder accepts but ``JSON.parse`` does not."""
    raise ValueError(f"Invalid JSON in data parameter: {name} is not a valid JSON number")


def _decode_ui_json(data: str) -> Any:
    """Decode a JSON string, raising a clear validation error on failure.

    ``parse_constant`` closes the non-finite hole in the default decoder, and the
    recursion catch reports a decoder stack blowout — the C scanner recurses once
    per nesting level — as the same validation error the value walk reports.
    """
    try:
        return json.loads(data, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in data parameter: {exc}") from exc
    except RecursionError as exc:
        raise ValueError(f"data exceeds maximum nesting depth of {MAX_JSON_DEPTH}") from exc


def _require_ui_object(value: Any, source: str) -> dict[str, Any]:
    """Ensure a decoded/passed value is a dict or None-compatible object."""
    if not isinstance(value, dict):
        raise ValueError(  # noqa: TRY004
            f"{source} must be a JSON object, got {type(value).__name__}"
        )
    return value


def _parse_ui_string(data: str) -> dict[str, Any] | None:
    """Parse a (possibly blank) JSON string into a dict or None."""
    if not data.strip():
        return None
    value = _decode_ui_json(data)
    if value is None:
        return None
    return _require_ui_object(value, "data parameter")


def _json_children(node: Any) -> Iterable[Any]:
    """The values a JSON container holds; an empty tuple for a scalar.

    Tuples count as containers because ``json.dumps`` encodes them as arrays: a
    tuple chain reaching the serializer is just as deep as a list chain.
    """
    if isinstance(node, dict):
        return node.values()
    if isinstance(node, (list, tuple)):
        return node
    return ()


def _guard_json_number(node: Any) -> None:
    """Refuse a non-finite float, which the worker's ``JSON.parse`` cannot read."""
    if isinstance(node, float) and not math.isfinite(node):
        raise ValueError("data contains a number JSON.parse cannot read: NaN or Infinity")


def _guard_json_children(node: Any, level: int, active: set[int]) -> Iterable[Any]:
    """Return a node's children, refusing a too-deep or cyclic container first.

    ``active`` holds the ids of containers on the current descent path: a
    repeated id is a cycle, while an object shared by two sibling branches is
    fine because its id is released when that branch is left.
    """
    children = _json_children(node)
    if not children:
        return ()
    if level >= MAX_JSON_DEPTH:
        raise ValueError(f"data exceeds maximum nesting depth of {MAX_JSON_DEPTH}")
    ident = id(node)
    if ident in active:
        raise ValueError("data contains a circular reference")
    active.add(ident)
    return children


def _check_json_limits(value: Any) -> None:
    """Bound nesting depth and reject non-finite numbers and cycles in UI data.

    The walk is iterative and depth-first on purpose. Recursion would raise
    ``RecursionError`` at exactly the depth it exists to report; breadth-first
    traversal would queue an entire generation before checking it, which a
    branching cycle can grow without bound. The stack holds only the current
    path plus its siblings, and an active-path id set rejects a cycle as soon
    as a branch reaches an ancestor while still allowing shared subobjects.
    Depth is counted in container levels — the document root is level 1, and a
    value may sit no deeper than level ``MAX_JSON_DEPTH``. Both limits protect
    the worker: the runner parses this document with ``JSON.parse``, which
    rejects ``NaN``/``Infinity`` outright and deepens its own parse stack with
    every level. The string path rejects non-finite numbers at parse time; a
    dict the host handed over never passed a parser, so the value itself is
    walked here.
    """
    active: set[int] = set()
    stack: list[tuple[Any, int, bool]] = [(value, 1, False)]
    while stack:
        node, level, leaving = stack.pop()
        if leaving:
            active.discard(id(node))
            continue
        _guard_json_number(node)
        children = _guard_json_children(node, level, active)
        if children:
            stack.append((node, level, True))
            stack.extend((child, level + 1, False) for child in reversed(tuple(children)))


def _parse_ui_data(data: str | dict[str, Any] | None) -> dict[str, Any] | None:
    """Parse JSON string data or return dictionary."""
    if isinstance(data, str):
        parsed = _parse_ui_string(data)
    elif data is None or isinstance(data, dict):
        parsed = data
    else:
        raise ValueError(f"data parameter must be a dict or JSON object string, got {type(data).__name__}")
    if parsed is not None:
        _check_json_limits(parsed)
    return parsed


def _byte_limit_message(measured_bytes: int, limit: int, source: str) -> str | None:
    """The refusal sentence for a byte count over its limit, ``None`` when it fits.

    Every size guard on the generate path charges a byte count against a limit
    and names the refusal the same way, so the comparison and the sentence live
    once. The caller keeps its own failure class: the input guards raise the
    sentence as ``ValueError`` (the tool answers it as ``invalid_argument``) and
    the result guard answers it as ``response_too_large``.
    """
    if measured_bytes > limit:
        return f"{source} exceeds maximum size of {limit} bytes"
    return None


def _require_byte_limit(text: str, limit: int, source: str) -> None:
    """Refuse an input payload bigger than its byte limit, measured as UTF-8.

    The refusal is logged: a rejected payload is a rejected execution attempt,
    and a payload answer means FastMCP's own error logging never sees it.
    """
    size = len(text.encode("utf-8"))
    message = _byte_limit_message(size, limit, source)
    if message is not None:
        logger.warning(
            "generate_prefab_ui refused the %s argument: %d bytes exceeds the %d byte cap", source, size, limit
        )
        raise ValueError(message)


def _guard_string_data(data: str) -> dict[str, Any] | None:
    """Measure the JSON string as sent, then parse it."""
    _require_byte_limit(data, MAX_DATA_BYTES, "data")
    return _parse_ui_data(data)


def _guard_object_data(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate the type before serializing so non-dict values raise ValueError, not TypeError from json.dumps.

    The serialization that measures ``MAX_DATA_BYTES`` is the one the request
    frame needs, so it is handed on instead of measured and thrown away; see
    :class:`WirePayload`.
    """
    parsed_data = _parse_ui_data(data)
    if parsed_data is None:
        return None
    data_json = json.dumps(parsed_data, allow_nan=False)
    _require_byte_limit(data_json, MAX_DATA_BYTES, "data")
    return WirePayload(parsed_data, data_json)


def _validated_payload(code: str, data: str | dict[str, Any] | None) -> dict[str, Any] | None:
    """Apply the code and data guards and return the parsed data payload."""
    _require_byte_limit(code, MAX_CODE_BYTES, "code")
    validate_chart_placement(code)
    if isinstance(data, str):
        return _guard_string_data(data)
    return _guard_object_data(data)


def _result_size_bytes(result: Any) -> int:
    """Measure the serialized byte size of a sandbox result.

    This cap is not the bounded stdout read's cap. That one limits the worker's
    whole answer line, in the worker's own compact wire form, to stop the host
    buffering a runaway view; this one limits the JSON the client is handed. The
    two measures are not equivalent, so both stay — folding them would move a
    user-visible cap.

    JSON is measured as UTF-8, not as ASCII-escaped text, so multibyte output is
    not charged six bytes per character. A serializer that fails is an error:
    falling back to ``str(result)`` let short representations sneak an
    otherwise unserializable result past the size guard.

    A payload with a ``to_json`` goes through :func:`json_wire_bytes`, the one
    measure every result ceiling in this package uses, so this cap and the
    chart surface's ceiling count the same bytes for the same document.

    The app a render returns is a :class:`RenderedApp`, so the payload measured
    here is the same payload FastMCP's Prefab conversion hands to the client: the
    response is serialized once per render, not once per reader.
    """
    to_json = getattr(result, "to_json", None)
    if callable(to_json):
        try:
            return json_wire_bytes(to_json())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"result serialization via to_json failed: {exc}") from exc
    dump_json = getattr(result, "model_dump_json", None)
    if callable(dump_json):
        try:
            return len(dump_json().encode("utf-8"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"result serialization via model_dump_json failed: {exc}") from exc
    return len(str(result).encode("utf-8"))


class RenderedApp(PrefabApp):
    """The app one render produced, holding the payload its size guard serialized.

    ``generate_prefab_ui`` serializes the rendered app to measure
    ``MAX_RESULT_BYTES``, again to walk it for blocked content, and FastMCP's
    Prefab conversion then asks that same app for the same payload to build the
    tool result. This class keeps the payload from the first serialization, so
    every reader shares one serialized response instead of each asking for its
    own.

    Prefab's serializer consults ``tool_resolver`` for callable tool references.
    Instances are made only by :func:`_rendered_app`, from the app prefab-ui built
    out of the worker's wire frame — every value in it was parsed out of JSON, so
    no callable reference is there for a resolver to rewrite, and the cached
    payload is what ``to_json`` would have returned with one. That premise is
    pinned by ``test_wire_built_payload_ignores_the_tool_resolver``.

    The cache lives in a Pydantic private attribute, not in a field, so it
    reaches neither ``model_dump`` nor the wire payload. Only a serialization
    without a resolver is cached: that is the one the size guard measures. A
    caller that brings a resolver before the guard does (nothing in this server
    does) still reaches Prefab's serializer with it forwarded.
    """

    _wire_payload: dict[str, Any] | None = PrivateAttr(default=None)

    @classmethod
    def from_app(cls, app: PrefabApp) -> "RenderedApp":
        """Build a fresh ``RenderedApp`` carrying ``app``'s fields, leaving ``app`` untouched."""
        return cls.model_construct(**{name: getattr(app, name) for name in app.model_fields_set})

    def to_json(self, *, tool_resolver: Callable[..., Any] | None = None) -> dict[str, Any]:
        """Serialize on the first call; give every reader its own top-level dict.

        FastMCP annotates the payload it receives with tool-reference identities
        and middleware may attach more metadata, so every call hands out a fresh
        shallow copy of the cached payload: a consumer's edits cannot change the
        bytes the guard measured or what a later reader sees. Nested values
        remain shared, so those must not be mutated by consumers.
        """
        payload = self._wire_payload
        if payload is None:
            payload = super().to_json(tool_resolver=tool_resolver)
            if tool_resolver is None:
                self._wire_payload = payload
        return dict(payload)


def _rendered_app(app: PrefabApp) -> PrefabApp:
    """Wrap the app one render produced, so its payload is serialized once.

    A fresh :class:`RenderedApp` carries the app's fields across explicitly,
    rather than re-tagging ``app``'s class in place or writing into its instance
    dictionary. Anything that is not a plain :class:`PrefabApp` (a stub injected
    by a test, or an app already wrapped) is handed on untouched.
    """
    if type(app) is not PrefabApp:
        return app
    return RenderedApp.from_app(app)


# PrefabApp.from_json uses model_construct, bypassing pydantic validation
# (nextdns-mcp#749), so this gate is an allowlist over the shapes the shipped
# renderer may display. ``_ALLOWED_COMPONENT_TYPES`` is every component type the
# renderer registers (the ``type`` -> props dispatch map in
# ``prefab_ui/renderer/app.html``) except the active primitives named in
# ``_ACTIVE_COMPONENT_TYPES``, which it registers but a display-only app never needs.
_ALLOWED_COMPONENT_TYPES = frozenset(
    {
        "Accordion",
        "AccordionItem",
        "Alert",
        "AlertDescription",
        "AlertTitle",
        "AreaChart",
        "Audio",
        "Badge",
        "BarChart",
        "BlockQuote",
        "Button",
        "ButtonGroup",
        "Calendar",
        "Card",
        "CardContent",
        "CardDescription",
        "CardFooter",
        "CardHeader",
        "CardTitle",
        "Carousel",
        "Checkbox",
        "ChoiceCard",
        "Code",
        "Column",
        "Combobox",
        "ComboboxGroup",
        "ComboboxLabel",
        "ComboboxOption",
        "ComboboxSeparator",
        "Condition",
        "Container",
        "Dashboard",
        "DashboardItem",
        "DataTable",
        "DatePicker",
        "Dialog",
        "Div",
        "Dot",
        "Field",
        "FieldContent",
        "FieldDescription",
        "FieldError",
        "FieldTitle",
        "ForEach",
        "Form",
        "Grid",
        "GridItem",
        "H1",
        "H2",
        "H3",
        "H4",
        "Heading",
        "HoverCard",
        "Icon",
        "Image",
        "Input",
        "Kbd",
        "Label",
        "Large",
        "Lead",
        "LineChart",
        "Link",
        "Loader",
        "Markdown",
        "Mermaid",
        "Metric",
        "Muted",
        "P",
        "Page",
        "Pages",
        "PieChart",
        "Popover",
        "Progress",
        "RadarChart",
        "RadialChart",
        "Radio",
        "RadioGroup",
        "Ring",
        "Row",
        "ScatterChart",
        "Select",
        "SelectGroup",
        "SelectLabel",
        "SelectOption",
        "SelectSeparator",
        "Separator",
        "Slider",
        "Small",
        "Span",
        "Sparkline",
        "Svg",
        "Switch",
        "Tab",
        "Table",
        "TableBody",
        "TableCaption",
        "TableCell",
        "TableFooter",
        "TableHead",
        "TableHeader",
        "TableRow",
        "Tabs",
        "Text",
        "Textarea",
        "Tooltip",
        "Video",
        "WaterfallChart",
    }
)

# Embed is an unsandboxed srcDoc iframe, Slot renders ``state.get(name)`` through the
# recursive component renderer, and DropZone opens a host file picker. They are named
# apart from the allowlist because they are refused everywhere in the tree, not only in
# component position: a poisoned tree hides them in ``state`` or a ``let`` binding.
#
# A prelude name that is a Python-side shim rather than a wire type is absent here on
# purpose: ``Histogram`` bins its values in Python and ships a standard ``BarChart``
# payload, so the renderer never sees a ``Histogram`` type.
_ACTIVE_COMPONENT_TYPES = frozenset({"Embed", "Slot", "DropZone"})

# The renderer resolves ``{{ ... }}`` over every property before it dispatches an action,
# so these are the fields whose value it reads as an action name, a state key, a
# component type, or a navigation and media target.
_INTERPOLATION_MARKERS = ("{{", "}}")
_INTERPOLATION_SENSITIVE_KEYS = frozenset({"action", "key", "name", "url", "href", "src", "type"})

# Display-only actions. Every state mutation (``setState``, ``toggleState``,
# ``appendState``, ``popState``), every MCP bridge action (``toolCall``, ``sendMessage``,
# ``updateContext``, ``fetch``), and every host-primitive action (``openFilePicker``,
# ``invokeAppTool``, ``callHandler``, ``requestDisplayMode``, ``setInterval``) sits
# outside this set.
_ALLOWED_ACTIONS = frozenset({"openLink", "showToast", "closeOverlay"})
_OPEN_LINK_ACTION = "openLink"


# The renderer parses a property as an action, or a chain of actions, by property name:
# every ``on``+camelCase slot (``onMount``, ``onClick``, ``onChange``, ``onSubmit``,
# ``onRowClick``, ``onSuccess``/``onError``, ``onTick``/``onComplete``) plus ``actions``.
# Name-based is what keeps a data column called ``action`` from being read as one, and it
# is the same convention the call-log walker uses (``_is_action_key``,
# ``src/nextdns_mcp/call_log/evidence.py``), so a slot the pinned ``prefab_ui`` adds later
# cannot slip past the action allowlist.
def _is_action_property(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    if key == "actions":
        return True
    return len(key) > 2 and key.startswith("on") and key[2].isupper()


# Media components fetch their bytes in the host renderer, so their source is held to the
# same rule as a link target.
_MEDIA_COMPONENT_TYPES = frozenset({"Image", "Audio", "Video"})

# Where a serialized component keeps its children: ``children``, and the ``else`` branch
# of an If/Elif/Else chain (its cases are pushed by ``_extend_condition_cases``).
_COMPONENT_CHILD_KEYS = ("children", "else")
_LINK_COMPONENT_TYPE = "Link"
_RESERVED_STATE_PREFIX = "$"


def _reject_tree(rule: str, reason: str | None = None) -> None:
    """Refuse a generated tree, and make the refusal visible in the log.

    Only ``rule`` reaches the record. It is this module's own wording, optionally
    qualified by a context word the call site passes as a literal. The
    caller-facing message additionally quotes the rejected value so a caller can
    fix its payload - and a rejected value can carry a credential outright (URL
    userinfo survives query stripping, and any of these fields can hold a token),
    so the value stays out of every log record.
    """
    logger.warning("Generated UI tree refused: %s", rule)
    raise ValueError(f"Generated UI rejected: {reason if reason is not None else rule}")


def _has_interpolation(value: str) -> bool:
    return any(marker in value for marker in _INTERPOLATION_MARKERS)


def _is_reserved_state_key(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(_RESERVED_STATE_PREFIX)


def _require_https_url(value: Any, context: str) -> None:
    if not isinstance(value, str) or not value.strip().lower().startswith("https://"):
        _reject_tree(f"{context} must be an https:// URL", f"{context} must be an https:// URL, got {value!r}")


def _reject_reserved_key(value: Any, context: str) -> None:
    if _is_reserved_state_key(value):
        _reject_tree(
            "state key uses the reserved '$' state-key prefix",
            f"{context} {value!r} uses the reserved '$' state-key prefix",
        )


def _check_reserved_state_map(state: Any) -> None:
    if isinstance(state, dict) and any(_is_reserved_state_key(key) for key in state):
        _reject_tree("initial state uses a reserved '$'-prefixed state key")


def _check_active_component_type(node: dict[str, Any]) -> None:
    """Refuse an active primitive wherever it sits, including as a state value.

    ``Slot`` renders ``state.get(name)`` as a component, so the injection point for an
    active primitive is the state map, not only the view. Data rows carry non-string
    ``type`` fields (a DNS record type is a list), which select no component.
    """
    node_type = node.get("type")
    if not isinstance(node_type, str):
        # Data rows and state values may carry non-string "type" fields; only
        # string component types are checkable here.
        return
    if node_type in _ACTIVE_COMPONENT_TYPES:
        _reject_tree(
            "component type is not allowed in generated UIs",
            f"component type {node_type!r} is not allowed in generated UIs",
        )


def _check_link_target(node: dict[str, Any]) -> None:
    if node.get("type") == _LINK_COMPONENT_TYPE and node.get("href") is not None:
        _require_https_url(node.get("href"), "Link href")


def _check_state_key_name(node: dict[str, Any]) -> None:
    node_type = node.get("type")
    if node_type is not None:
        _reject_reserved_key(node.get("name"), f"{node_type} component state key")


def _check_interpolation_fields(node: dict[str, Any]) -> None:
    """Refuse a dispatch name, key or target the renderer would resolve at runtime.

    Displayed text may hold ``{{ }}`` — that is how a reactive value renders — but these
    fields are read as a name, a key, a type or a URL, so an interpolated value is a name
    the tree chose at render time instead of the one this gate checked.
    """
    for key, value in node.items():
        if key in _INTERPOLATION_SENSITIVE_KEYS and isinstance(value, str) and _has_interpolation(value):
            _reject_tree("field uses reactive interpolation", f"{key} {value!r} uses reactive interpolation")


def _check_let_bindings(node: dict[str, Any]) -> None:
    """A ``let`` binding names a scope key for its children, so the name is checked."""
    bindings = node.get("let")
    if not isinstance(bindings, dict):
        return
    for binding in bindings:
        _reject_reserved_key(binding, "let binding")
        if isinstance(binding, str) and _has_interpolation(binding):
            _reject_tree(
                "let binding uses reactive interpolation", f"let binding {binding!r} uses reactive interpolation"
            )


def _check_action_node(node: dict[str, Any]) -> None:
    """An action reached through an action property has to be a display-only one."""
    action = node.get("action")
    if not isinstance(action, str) or action not in _ALLOWED_ACTIONS:
        _reject_tree("action is not allowed in generated UIs", f"action {action!r} is not allowed in generated UIs")
    if action == _OPEN_LINK_ACTION:
        _require_https_url(node.get("url"), "openLink action url")
    _reject_reserved_key(node.get("key"), f"{action} action state key")


def _check_action_property_value(key: str, value: Any) -> None:
    if value is not None and not isinstance(value, (dict, list, tuple)):
        _reject_tree("action property is not an action object", f"{key} is not an action object")


def _check_action_property_values(node: dict[str, Any]) -> None:
    """Refuse an action property holding something the action walk cannot check."""
    for key, value in node.items():
        if _is_action_property(key):
            _check_action_property_value(key, value)


# Walk positions. The renderer builds components, dispatches actions, and displays data,
# and one JSON shape means something different in each place: ``{"type": "MX"}`` is a DNS
# record under ``rows`` and a component under ``children``; an ``actions`` column is text
# while an ``actions`` property is a chain of actions. So the walk carries where a node is
# instead of running one rule set over every object it finds. Coverage of components in
# data is shape-based and closed-world: an object whose ``type`` names a wire component is
# a component wherever it sits, because the renderer mounts such values in table cells,
# expandable details, and state lists reached through bindings or ``let`` aliases, and
# parsing the reactive expressions that can deliver them would always trail the renderer.
_POS_ENVELOPE = "envelope"
_POS_COMPONENT = "component"
_POS_ACTION = "action"
_POS_DATA = "data"


def _is_component_shaped(value: Any) -> bool:
    """Whether a value names one of the wire component types the shipped renderer builds."""
    if not isinstance(value, dict):
        return False
    node_type = value.get("type")
    return isinstance(node_type, str) and (
        node_type in _ALLOWED_COMPONENT_TYPES or node_type in _ACTIVE_COMPONENT_TYPES
    )


def _check_wire_node(node: dict[str, Any]) -> None:
    """The checks that hold wherever the object sits: dispatch names, keys, active types."""
    _check_active_component_type(node)
    _check_link_target(node)
    _check_state_key_name(node)
    _check_reserved_state_map(node.get("state"))
    _check_interpolation_fields(node)
    _check_let_bindings(node)


def _needs_component_check(node: dict[str, Any], position: str) -> bool:
    """Whether this node is checked against the component rules as well as its slot's."""
    return position == _POS_COMPONENT or (position == _POS_ACTION and _is_component_shaped(node))


def _check_positioned_node(node: dict[str, Any], position: str) -> None:
    """The checks that only the renderer's component and action slots carry.

    A node in an action slot that also names a wire component gets both checks: it
    is not mistaken for an action to lose the component rules, or vice versa.
    """
    if position in (_POS_ENVELOPE, _POS_COMPONENT, _POS_ACTION):
        _check_action_property_values(node)
    if _needs_component_check(node, position):
        _check_component_node(node)
    if position == _POS_ACTION:
        _check_action_node(node)


def _check_scalar_node(node: Any, position: str) -> None:
    """A place that has to hold an object, holding something else, is refused there.

    A null is the property being absent, which ``_check_action_property_value`` already
    exempts, so it is exempt here too.
    """
    if node is None:
        return
    if position == _POS_ACTION:
        _reject_tree(
            "action chain entry is not an action object", f"action chain entry {node!r} is not an action object"
        )
    if position == _POS_COMPONENT:
        _reject_tree("every component in a generated UI must be an object")


def _envelope_child_position(key: Any) -> str:
    """The envelope dispatches actions and starts components; it holds no component itself."""
    if _is_action_property(key):
        return _POS_ACTION
    return _POS_COMPONENT if key in ("view", "defs") else _POS_DATA


def _component_child_position(key: Any) -> str:
    if _is_action_property(key):
        return _POS_ACTION
    return _POS_COMPONENT if key in _COMPONENT_CHILD_KEYS else _POS_DATA


def _action_child_position(key: Any, value: Any) -> str:
    return _POS_ACTION if _is_action_property(key) else _POS_DATA


_CHILD_POSITIONS: dict[str, Callable[[Any, Any], str]] = {
    _POS_ENVELOPE: lambda key, value: _envelope_child_position(key),
    _POS_COMPONENT: lambda key, value: _component_child_position(key),
    _POS_ACTION: _action_child_position,
    _POS_DATA: lambda key, value: _POS_DATA,
}


def _child_position(key: Any, value: Any, position: str) -> str:
    """Where a property leads, given the position of the node that carries it."""
    return _CHILD_POSITIONS[position](key, value)


def _extend_envelope_defs(stack: list[tuple[Any, str]], position: str, key: Any, value: Any) -> bool:
    """The envelope's ``defs`` map holds one entry per component template, not a node."""
    if position != _POS_ENVELOPE or key != "defs" or not isinstance(value, dict):
        return False
    stack.extend((template, _POS_COMPONENT) for template in value.values())
    return True


def _extend_wire_stack(stack: list[tuple[Any, str]], node: dict[str, Any], position: str) -> None:
    for key, value in node.items():
        if _extend_envelope_defs(stack, position, key, value):
            continue
        stack.append((value, _child_position(key, value, position)))


def _extend_condition_cases(stack: list[tuple[Any, str]], node: dict[str, Any]) -> None:
    """An If/Elif/Else chain serializes to a ``Condition`` node whose bodies sit in ``cases``."""
    cases = node.get("cases")
    if not isinstance(cases, list):
        return
    for case in cases:
        children = case.get("children") if isinstance(case, dict) else None
        if children is not None:
            stack.append((children, _POS_COMPONENT))


def _effective_position(node: dict[str, Any], position: str) -> str:
    """A component-shaped object in data position is a component wherever it sits.

    Classifying at the visit — rather than only when a parent pushes a child — covers
    a payload dictionary directly inside an action as well as a table cell or a list.
    """
    if position == _POS_DATA and _is_component_shaped(node):
        return _POS_COMPONENT
    return position


def _visit_wire_node(stack: list[tuple[Any, str]], node: Any, position: str) -> None:
    """Check one node at its position and push its children at theirs."""
    if isinstance(node, dict):
        position = _effective_position(node, position)
        _check_wire_node(node)
        _check_positioned_node(node, position)
        if position == _POS_COMPONENT:
            _extend_condition_cases(stack, node)
        _extend_wire_stack(stack, node, position)
    elif isinstance(node, (list, tuple)):
        stack.extend((child, position) for child in node)
    else:
        _check_scalar_node(node, position)


def _walk_wire_tree(wire: dict[str, Any]) -> None:
    """Walk the whole wire tree iteratively (no recursion), carrying each node's position.

    Every object is checked for the names and keys the renderer resolves; objects in
    component position — and any component-shaped object in data — against the component
    allowlist; and objects in an action slot against the action allowlist.
    """
    stack: list[tuple[Any, str]] = [(wire, _POS_ENVELOPE)]
    while stack:
        node, position = stack.pop()
        _visit_wire_node(stack, node, position)


def _check_media_src(node: dict[str, Any], node_type: str) -> None:
    if node_type in _MEDIA_COMPONENT_TYPES and node.get("src") is not None:
        _require_https_url(node.get("src"), f"{node_type} src")


def _check_node_style(node: dict[str, Any], node_type: str) -> None:
    """A per-node ``style`` dict is inline CSS, which the tool description refuses."""
    if node.get("style") is not None:
        _reject_tree(
            "component per-node inline style is not allowed in generated UIs",
            f"{node_type} per-node inline style is not allowed in generated UIs",
        )


def _check_component_node(node: dict[str, Any]) -> None:
    """A node the renderer builds as a component has to be an allowed passive type."""
    node_type = node.get("type")
    if not isinstance(node_type, str):
        # The renderer validates node.type as a string literal before it selects a
        # component, so a non-string type selects nothing and is left to it.
        return
    if node_type not in _ALLOWED_COMPONENT_TYPES:
        _reject_tree(
            "component type is not allowed in generated UIs",
            f"component type {node_type!r} is not allowed in generated UIs",
        )
    _check_media_src(node, node_type)
    _check_node_style(node, node_type)


def _wire_dict(result: Any) -> dict[str, Any]:
    to_json = getattr(result, "to_json", None)
    wire = to_json() if callable(to_json) else None
    if not isinstance(wire, dict):
        logger.warning("Generated UI tree refused: non-app result")
        raise ValueError(  # noqa: TRY004
            "generate_prefab_ui expected the sandbox to return a Prefab app"
        )
    return wire


def _reject_app_level_assets(wire: dict[str, Any]) -> None:
    if wire.get("stylesheets"):
        _reject_tree("external stylesheets are not allowed in generated UIs")
    if wire.get("css"):
        _reject_tree("inline CSS is not allowed in generated UIs")
    if wire.get("tools"):
        _reject_tree("app-level tools are not allowed in generated UIs")


def _validate_generated_tree(result: Any) -> None:
    """Keep a sandbox-built Prefab tree inside the passive display-only allowlist.

    The sandbox hands back ``PrefabApp.from_json`` output, which is built with
    ``model_construct`` and bypasses pydantic validation, so this gate checks the
    serialized wire tree — iteratively, before the result leaves the server — against
    what the shipped renderer may show: component types from ``_ALLOWED_COMPONENT_TYPES``
    in component position, with ``Embed``/``Slot``/``DropZone`` refused everywhere; actions
    from ``_ALLOWED_ACTIONS`` under an action property; no ``{{ }}`` in a dispatch name,
    state key, component type, target or ``let`` binding; no ``$``-prefixed state or
    ``let`` key; no per-node ``style``; HTTPS-only link and media targets; no injected
    stylesheets or CSS (including theme CSS, which serializes into ``css``); and no
    app-level ``tools``.
    """
    wire = _wire_dict(result)
    _reject_app_level_assets(wire)
    _walk_wire_tree(wire)


def _renderer_csp() -> ResourceCSP:
    """CSP for the bundled renderer: generated Python runs server-side, not here.

    The bundle carries a browser-side Pyodide streaming bridge, but no external
    origin is needed to display a completed result. An empty CSP keeps that
    bridge from fetching its loader, so partial tool input cannot execute Python
    in the browser while the guarded Deno sandbox remains the only executor.
    """
    return ResourceCSP(
        resource_domains=[],
        connect_domains=[],
        frame_domains=[],
        base_uri_domains=[],
    )


@cache
def _renderer_html() -> str:
    """Read the packaged renderer document once per process.

    Every provider builds the same bundled resource; without memoization each
    new ``PrefabGenerativeUI`` re-reads the multi-megabyte HTML file.
    """
    return get_generative_renderer_html(mode="bundled")


def _build_renderer_resource(csp: Any) -> TextResource:
    """Build the renderer HTML resource the generative tool points at.

    Published at ``RENDERER_RESOURCE_URI``, the URI the composite app tools
    advertise too: upstream's ``prefab_generative.RESOURCE_URI`` resolves to a
    second URI over a byte-identical copy of this document, so a host that
    rendered a composite result and a generated result transferred the same
    multi-megabytes twice, with no URI its cache could deduplicate.
    """
    resource_config = AppConfig(csp=csp)
    return TextResource(
        # RENDERER_RESOURCE_URI is the bare string this package's provider declares, and
        # TextResource.uri is typed AnyUrl; pydantic coerces the string, so the
        # constructor would accept it as-is. Written as AnyUrl to keep that
        # coercion in the source instead of suppressing the report for it.
        uri=AnyUrl(RENDERER_RESOURCE_URI),
        name="Prefab Generative Renderer",
        text=_renderer_html(),
        mime_type=UI_MIME_TYPE,
        meta={"ui": app_config_to_meta_dict(resource_config)},
    )


async def _start_within_budget(worker: DenoPyodideSandbox) -> None:
    """Cold-start the worker on its own budget so Pyodide boot cannot eat EXECUTION_TIMEOUT (#541)."""
    try:
        await asyncio.wait_for(worker.start(), timeout=SANDBOX_START_TIMEOUT)
    except TimeoutError:
        logger.warning("Generative UI sandbox cold start exceeded %ss; the worker was discarded", SANDBOX_START_TIMEOUT)
        raise TimeoutError(f"Pyodide sandbox cold start exceeded {SANDBOX_START_TIMEOUT}s") from None


async def _await_uninterruptibly(task: asyncio.Future[Any]) -> bool:
    """Wait for ``task`` to finish even if this caller is cancelled repeatedly.

    Teardown work that owns a subprocess cannot be abandoned part-way: the
    thread running it outlives the await. Returns ``True`` when a cancellation
    reached the caller, so the caller can finish its work and re-raise it
    afterwards instead of swallowing it (issue #996).
    """
    cancelled = False
    while not task.done():
        try:
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


async def _execute_within_budget(code: str, data: dict[str, Any] | None, worker: DenoPyodideSandbox) -> PrefabApp:
    """Run the generated code on the execution timeout, and tag the app it rendered.

    The tag anchors the render's single response serialization: the app prefab-ui
    returns is the one it built from the worker's wire frame, which is what
    :class:`RenderedApp` requires (see there).
    """
    try:
        app = await asyncio.wait_for(
            prefab_generative.execute(code, data=data, sandbox=worker),
            timeout=EXECUTION_TIMEOUT,
        )
    except TimeoutError:
        # asyncio.wait_for cancels the inner task; DenoPyodideSandbox.run
        # discards the worker on CancelledError, so the lock is released.
        logger.warning("generate_prefab_ui execution exceeded %ss; the worker was discarded", EXECUTION_TIMEOUT)
        raise TimeoutError(f"generate_prefab_ui execution exceeded {EXECUTION_TIMEOUT}s") from None
    return _rendered_app(app)


class PrefabGenerativeUI(Provider):
    """Generative UI provider for this server: guarded Prefab tools plus the renderer resource.

    Composition, not inheritance from FastMCP's ``GenerativeUI``: this class
    builds its own tools and resource, starts a sandbox worker per render, and
    reaps those workers itself. What it uses from upstream is ``Provider``'s
    documented extension points (``_list_tools``, ``_list_resources``,
    ``lifespan``) and prefab-ui's public ``generative`` and ``renderer``
    functions.

    Tool names, descriptions, annotations, the renderer resource, the size and
    placement guards, the separate cold-start and execution timeouts, and the
    per-server teardown are the contract this class owns.
    """

    def __init__(
        self,
        *,
        tool_name: str = "generate_prefab_ui",
        include_components_tool: bool = True,
        components_tool_name: str = "search_prefab_components",
        include_generate_tool: bool = True,
    ) -> None:
        super().__init__()
        app_config = AppConfig(resource_uri=RENDERER_RESOURCE_URI)
        self._tools: list[Tool] = []
        if include_generate_tool:
            self._tools.append(_build_generate_tool(tool_name, app_config, self._run_in_sandbox))
        if include_components_tool:
            self._tools.append(_build_components_tool(components_tool_name))
        self._resources: list[TextResource] = [_build_renderer_resource(_renderer_csp())]
        self._active_workers: set[DenoPyodideSandbox] = set()
        self._ready_workers: deque[DenoPyodideSandbox] = deque()
        self._warm_tasks: set[asyncio.Task[None]] = set()
        self._pool_open = False
        self._pool_size = WORKER_POOL_SIZE if include_generate_tool else 0
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_SANDBOXES)

    async def _list_tools(self) -> Sequence[Tool]:
        return list(self._tools)

    async def _list_resources(self) -> Sequence[Resource]:
        return list(self._resources)

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        """Own every worker this provider starts for exactly one server runtime.

        FastMCP enters each provider's lifespan inside the lifespan of the
        server it was added to, so teardown here stops only this instance's
        subprocesses - the server that is shutting down. Registering instances in
        a process-global set instead (issue #542) made one embedded server's
        shutdown kill the sandboxes of every live sibling.
        """
        self._pool_open = True
        self._fill_pool()
        try:
            yield
        finally:
            self._pool_open = False
            await self._stop_workers()

    def _fill_pool(self) -> None:
        """Start background warm-up tasks up to the idle pool bound."""
        if not self._pool_open:
            return
        self._warm_tasks = self._pending_warm_tasks()
        missing = self._pool_size - len(self._ready_workers) - len(self._warm_tasks)
        for _ in range(missing):
            self._warm_tasks.add(asyncio.create_task(self._warm_worker()))

    def _pending_warm_tasks(self) -> set[asyncio.Task[None]]:
        """Return unfinished warm-up tasks, logging any failure a finished task left unretrieved."""
        pending: set[asyncio.Task[None]] = set()
        for task in self._warm_tasks:
            if not task.done():
                pending.add(task)
            elif not task.cancelled() and task.exception() is not None:
                logger.warning("Generative UI sandbox warm-up task failed", exc_info=task.exception())
        return pending

    async def _warm_worker(self) -> None:
        """Pre-start one worker for the idle pool, or discard it if boot fails or teardown begins."""
        worker = self._new_worker()
        try:
            await _start_within_budget(worker)
            if self._pool_open:
                self._ready_workers.append(worker)
                return
        except (RuntimeError, OSError, TimeoutError) as exc:
            logger.warning("Generative UI sandbox warm-up failed: %s", exc)
        finally:
            if worker not in self._ready_workers:
                await self._discard_worker(worker)

    def _checkout_worker(self) -> tuple[DenoPyodideSandbox, bool]:
        """Return a ready pooled worker (already started) or a fresh one (needs cold start)."""
        prestarted = bool(self._ready_workers)
        worker = self._ready_workers.popleft() if prestarted else self._new_worker()
        self._fill_pool()
        return worker, prestarted

    async def _discard_worker(self, worker: DenoPyodideSandbox) -> None:
        """Reap one worker off the event loop, owning it until the reap ends.

        The reap survives repeated cancellation and the worker stays tracked
        until its thread ends, so no teardown can return over a subprocess still
        being stopped. A stop failure reached through a cancellation is logged
        rather than allowed to replace that cancellation; on an uncancelled
        render it still propagates to the caller's typed error contract (#996).
        """
        stop_task = asyncio.create_task(asyncio.to_thread(worker.stop))
        cancelled = await _await_uninterruptibly(stop_task)
        self._active_workers.discard(worker)
        if not cancelled:
            stop_task.result()
            return
        error = stop_task.exception()
        if error is not None:
            logger.warning("Failed to stop the Generative UI sandbox subprocess", exc_info=error)
        raise asyncio.CancelledError

    def _new_worker(self) -> DenoPyodideSandbox:
        """Create a hardened, bounded Pyodide worker owned by exactly one render.

        Registered in ``_active_workers`` so server shutdown still reaps a
        render that is in flight, and dropped by that render as soon as it ends.
        """
        worker = DenoPyodideSandbox()
        self._active_workers.add(worker)
        return worker

    async def _join_warm_tasks(self, warm_tasks: set[asyncio.Task[None]]) -> bool:
        """Join cancelled warm-ups uninterruptibly; ``True`` when a cancel reached us."""
        if not warm_tasks:
            return False
        join = asyncio.ensure_future(asyncio.gather(*warm_tasks, return_exceptions=True))
        cancelled = await _await_uninterruptibly(join)
        for result in join.result():
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                logger.warning("Failed to stop a Generative UI sandbox warm-up worker", exc_info=result)
        return cancelled

    async def _stop_workers(self) -> None:
        """Cancel warm-up tasks and stop every worker this provider owns, off the event loop.

        ``DenoPyodideSandbox.stop`` terminates the process and waits up to 5s
        for it, which is blocking I/O: it runs in a worker thread so a slow
        teardown cannot stall the rest of the server's shutdown. It is also what
        closes a sandbox whose cold start is still in flight, so that start
        reclaims its own worker instead of leaving it running (#746). A warm-up
        cancelled during that join whose own reap fails is logged: the join
        swallows cancellations, and a lost reap failure would leave the pooled
        path as the only teardown reap with no trace (#996).
        """
        warm_tasks, self._warm_tasks = self._warm_tasks, set()
        for task in warm_tasks:
            task.cancel()
        cancelled = await self._join_warm_tasks(warm_tasks)
        self._ready_workers.clear()
        workers, self._active_workers = self._active_workers, set()
        if await self._stop_active_workers(workers):
            cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def _stop_active_workers(self, workers: set[DenoPyodideSandbox]) -> bool:
        """Stop each worker uninterruptibly; ``True`` when a cancel reached us."""
        cancelled = False
        for worker in workers:
            stop_task = asyncio.create_task(asyncio.to_thread(worker.stop))
            if await _await_uninterruptibly(stop_task):
                cancelled = True
            error = stop_task.exception()
            if error is not None:
                logger.warning("Failed to stop the Generative UI sandbox subprocess", exc_info=error)
        return cancelled

    async def _run_in_sandbox(self, code: str, data: dict[str, Any] | None) -> PrefabApp:
        """Execute on a pooled pre-started worker or cold-start one, then discard it.

        A worker is never returned to the pool after its single render, so no
        interpreter state survives a call (ADR 0002). The semaphore is held
        through the reap, bounding concurrent renders while up to
        ``WORKER_POOL_SIZE`` idle pre-started workers wait outside it (peak
        ``WORKER_POOL_SIZE + MAX_CONCURRENT_SANDBOXES`` live processes).
        """
        async with self._semaphore:
            worker, prestarted = self._checkout_worker()
            try:
                # _start is idempotent while the worker is live and decides
                # liveness under the same lock _execute takes, so a boot is
                # always charged to SANDBOX_START_TIMEOUT, never to
                # EXECUTION_TIMEOUT; a pool worker that died idle is logged and
                # re-started here. A death in the window between this call and
                # dispatch takes the published worker once and never re-polls
                # it, so a death in that window answers with the exchange's
                # dead-worker error: _execute never re-boots, because a cold
                # start does not fit inside EXECUTION_TIMEOUT (#996).
                if prestarted and not worker.has_live_worker():
                    logger.warning("Pooled Generative UI sandbox worker died while idle; it was re-started")
                await _start_within_budget(worker)
                return await _execute_within_budget(code, data, worker)
            finally:
                await self._discard_worker(worker)


async def _run_guarded(
    run: Callable[[str, dict[str, Any] | None], Awaitable[PrefabApp]], code: str, payload: dict[str, Any] | None
) -> PrefabApp | ToolResult:
    """Execute validated code in the sandbox, mapping every failure class to the typed contract.

    The sandbox surfaces a cold start or execution timeout as ``TimeoutError``,
    an answer past the wire cap as ``_ResultTooLarge``, and a dead worker, a
    missing Deno, a failed spawn, a serializer failure, or the generated
    code's own failure as ``RuntimeError``/``ValueError``/``OSError`` — each
    becomes the flagged typed payload callers branch on instead of a bare
    exception FastMCP renders as text. The runtime classes are logged:
    returning a payload instead of raising means FastMCP's own error logging
    no longer sees them.
    """
    try:
        result = await run(f"{SANDBOX_PRELUDE}\n{code}", payload)
        result_size = _result_size_bytes(result)
    except TimeoutError as exc:
        logger.warning("generate_prefab_ui timed out: %s", exc)
        return _generation_error(ErrorCode.TIMEOUT, str(exc))
    except _ResultTooLarge as exc:
        logger.warning("generate_prefab_ui refused its own result: %s", exc)
        return _generation_error(ErrorCode.RESPONSE_TOO_LARGE, str(exc))
    except (RuntimeError, ValueError, OSError) as exc:
        logger.warning("generate_prefab_ui execution failed: %s", exc, exc_info=True)
        return _generation_error(ErrorCode.INTERNAL_ERROR, str(exc))
    too_large = _byte_limit_message(result_size, MAX_RESULT_BYTES, "result")
    if too_large is not None:
        # A result inside the wire slack never raises _ResultTooLarge; log the
        # cap refusal here too so neither branch is invisible to the audit log.
        logger.warning(
            "generate_prefab_ui refused its own result: %d bytes exceeds the %d byte cap", result_size, MAX_RESULT_BYTES
        )
        return _generation_error(ErrorCode.RESPONSE_TOO_LARGE, too_large)
    return result


def _generation_error(code: str, message: str) -> ToolResult:
    """A generation failure as the typed, flagged error payload callers branch on.

    A raised exception reaches the caller as bare text with no structured
    content; the server's error contract is ``{"error": ..., "code": ...}``
    with ``isError`` set, so every refusal and failure here answers that shape.
    """
    return ToolResult(structured_content=error_payload(code, message), is_error=True)


def _build_generate_tool(
    name: str, app_config: AppConfig, run: Callable[[str, dict[str, Any] | None], Awaitable[PrefabApp]]
) -> Tool:
    """The generate_prefab_ui tool: size and placement guards, the sandbox run, then tree validation."""

    async def generate_ui(code: str, data: str | dict[str, Any] | None = None) -> PrefabApp | ToolResult:
        if is_read_only():
            # The catalog withholds this tool in read-only mode; this refusal covers a
            # server that registers the provider directly, so the gate is not bypassable.
            logger.warning("generate_prefab_ui refused: read-only mode denies every operation that changes state")
            return ToolResult(
                structured_content=access_denied_payload(
                    ErrorCode.WRITE_ACCESS_DENIED,
                    "generate_prefab_ui is unavailable while NEXTDNS_READ_ONLY is enabled",
                    "",
                ),
                is_error=True,
            )
        try:
            payload = _validated_payload(code, data)
        except ValueError as exc:
            return _generation_error(ErrorCode.INVALID_ARGUMENT, str(exc))
        # Logged after validation: a refused submission never reaches the sandbox,
        # and must not be described as an execution.
        logger.info(
            "generate_prefab_ui executing submitted code (sha256=%s, %d bytes)",
            code_sha256(code),
            len(code.encode("utf-8")),
        )
        result = await _run_guarded(run, code, payload)
        if isinstance(result, ToolResult):
            return result
        try:
            _validate_generated_tree(result)
        except ValueError as exc:
            # Rejection reasons can quote a caller-supplied URL with a query
            # string; the safe rule is already logged by _reject_tree, and the
            # caller-facing payload carries the full reason.
            return _generation_error(ErrorCode.INVALID_ARGUMENT, str(exc))
        return result

    # Plain Tool.from_function would reject wrong-typed arguments (e.g.
    # data=["value"]) before generate_ui could return a typed error payload.
    # The subclass preserves that contract and the signature-derived input schema.
    return TypedArgumentTool.from_function(
        generate_ui,
        name=name,
        description=GENERATE_DOC,
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False),
        meta={"ui": app_config_to_meta_dict(app_config)},
    )


def _build_components_tool(name: str) -> Tool:
    """The search_prefab_components tool.

    A server-owned wrapper publishes only the caller's three parameters:
    upstream's ``components`` argument is test dependency injection, and a
    client that supplied a registry would never reach the sandbox the search
    actually runs in.
    """

    def search_prefab_components(query: str = "", detail: bool | None = None, limit: int | None = None) -> str:
        """Search the Prefab component library (see the tool description)."""
        return prefab_generative.search_components(query, detail=detail, limit=limit)

    doc = (prefab_generative.search_components.__doc__ or "") + _CHART_PLACEMENT_NOTE
    # Plain Tool.from_function would reject wrong-typed arguments before the
    # body runs with bare ValidationError text; keep the typed error contract.
    return TypedArgumentTool.from_function(
        search_prefab_components,
        name=name,
        description=doc,
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
    )
