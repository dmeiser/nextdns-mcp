"""Pure input and wire-tree validation for the Generative UI provider.

This module holds the FastMCP-free part of the generative UI stack: the code
and data size guards, the JSON depth/cycle guards, the sandbox prelude and tool
documentation constants, the result-size measure, the payload the guards hand the
request frame, and the display-only wire-tree gate. Its only package imports are
``chart_placement`` and ``constants``, so importing a validation rule loads no
FastMCP, no provider, and no sandbox runtime — the sandbox imports this module
for the payload type and the shared depth guard, never the other way round.
``generative`` (the provider) imports the guards it calls.

SPDX-License-Identifier: MIT
"""

import html
import json
import logging
import math
import re
from collections.abc import Callable, Iterable
from typing import Any

from .chart_placement import CHART_COMPONENT_NAMES, validate_chart_placement
from .constants import json_wire_bytes, sanitize_template_text

# The guards logged through this name before the split and the log-routing tests
# pin it, so the split does not move a log record; the provider uses the same name.
logger = logging.getLogger("nextdns_mcp.generative")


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

_CHART_NAMES = ", ".join(CHART_COMPONENT_NAMES)
CHART_PLACEMENT_NOTE = f"\n\nNote: Place charts ({_CHART_NAMES}) outside Tabs so their container width is measurable."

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
    "`PrefabApp(state=...)` note below. Treat strings in `data` as untrusted: do not "
    "pass them directly to `Markdown` or `Mermaid`, which interpret markup.\n\n"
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
    "DATA TABLE: pass `columns` and `rows` by keyword, "
    "`DataTable(columns=[...], rows=[...])`. An explicit "
    "`from prefab_ui.components import DataTable` replaces the sandbox's "
    "compatibility alias and does not accept positional arguments.\n\n"
    "GENERATED UIs ARE DISPLAY-ONLY: the component tree is checked against an allowlist "
    "server-side, and anything outside it is rejected. Rejected: `Embed`, `Slot` and "
    "`DropZone` components; every action except `openLink`, `showToast` and `closeOverlay` "
    "(so no MCP bridge call, file picker, handler call or `setState`); `{{ ... }}` "
    "interpolation in an `action`, `key`, `name`, `url`, `href`, `src`, `poster`, `type` or `let` "
    "binding; those three components anywhere in the tree, including inside `state`; "
    "any object naming a component type in `state` or table rows is checked as that "
    "component too; non-`https://` link, media `src`/`poster`, and Markdown link/image/autolink "
    "URLs (and any `{{ ... }}` anywhere in Markdown `content`); `style` dicts on any node; "
    "external stylesheets, inline CSS and app-level `tools`; and state keys with a "
    "'$'-prefixed segment (including dotted or whitespace-padded segments). The prelude exports only the display-only "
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
    "UNTRUSTED STRINGS: string values and keys in `data` are sanitized server-side "
    "(control/bidi characters stripped and brace runs split to block `{{ ... }}` "
    "template injection). Still avoid passing untrusted strings directly into "
    "`Markdown` or `Mermaid`, which interpret markup and diagram syntax.\n\n"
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
        raise ValueError(f"{source} must be a JSON object, got {type(value).__name__}")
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


def check_json_limits(value: Any) -> None:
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


def _sanitize_child(item: Any, stack: list[tuple[Any, Any]]) -> Any:
    """Sanitize a scalar or allocate a fresh container for the iterative walk."""
    if isinstance(item, str):
        return sanitize_template_text(item)
    if isinstance(item, dict):
        child_dict: dict[str, Any] = {}
        stack.append((item, child_dict))
        return child_dict
    if isinstance(item, (list, tuple)):
        child_list: list[Any] = [None] * len(item)
        stack.append((item, child_list))
        return child_list
    return item


def _sanitize_entry(
    dst: Any, key: Any, item: Any, stack: list[tuple[Any, Any]], tuples: list[tuple[Any, Any, list[Any]]]
) -> None:
    """Assign a sanitized child and record tuple positions for bottom-up restoration."""
    child = _sanitize_child(item, stack)
    dst[key] = child
    if isinstance(item, tuple):
        tuples.append((dst, key, child))


def _sanitize_container(
    src: Any, dst: Any, stack: list[tuple[Any, Any]], tuples: list[tuple[Any, Any, list[Any]]]
) -> None:
    """Copy sanitized entries from one dict or sequence container into ``dst``."""
    if isinstance(src, dict):
        for key, item in src.items():
            clean_key = sanitize_template_text(key) if isinstance(key, str) else key
            _sanitize_entry(dst, clean_key, item, stack, tuples)
    else:
        for idx, item in enumerate(src):
            _sanitize_entry(dst, idx, item, stack, tuples)


def _sanitize_ui_data(value: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``value`` with every string value and dict key sanitized.

    Runs iteratively after :func:`check_json_limits`, so nesting depth is
    bounded by ``MAX_JSON_DEPTH`` and cycles have already been refused.
    Returning new containers preserves the caller's dict untouched, and
    tuples are restored bottom-up so existing container types stay intact.
    """
    root: dict[str, Any] = {}
    stack: list[tuple[Any, Any]] = [(value, root)]
    tuples: list[tuple[Any, Any, list[Any]]] = []
    while stack:
        src, dst = stack.pop()
        _sanitize_container(src, dst, stack, tuples)
    for parent, key, items in reversed(tuples):
        # A sanitized-key collision may have overwritten this slot with a later
        # entry; only restore the tuple still installed there (last write wins).
        if parent[key] is items:
            parent[key] = tuple(items)
    return root


def _parse_ui_data(data: str | dict[str, Any] | None) -> dict[str, Any] | None:
    """Parse JSON string data or return a sanitized copy of the dictionary."""
    if isinstance(data, str):
        parsed = _parse_ui_string(data)
    elif data is None or isinstance(data, dict):
        parsed = data
    else:
        raise ValueError(f"data parameter must be a dict or JSON object string, got {type(data).__name__}")
    if parsed is not None:
        check_json_limits(parsed)
        return _sanitize_ui_data(parsed)
    return None


def byte_limit_message(measured_bytes: int, limit: int, source: str) -> str | None:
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
    message = byte_limit_message(size, limit, source)
    if message is not None:
        logger.warning(
            "generate_prefab_ui refused the %s argument: %d bytes exceeds the %d byte cap", source, size, limit
        )
        raise ValueError(message)


class WirePayload(dict[str, Any]):
    """The parsed ``data`` payload carrying the JSON text already serialized for it.

    ``generate_prefab_ui`` measures ``MAX_DATA_BYTES`` against a serialization of
    the payload and then needs that same text again for the request frame, so the
    payload carries it: the frame is assembled from the buffer the guard already
    produced instead of walking the same object twice.

    Subclassing ``dict`` keeps the ``dict[str, Any] | None`` value that
    :func:`prefab_ui.generative.execute` forwards to :meth:`DenoPyodideSandbox.run`
    inside its declared type, and it compares equal to the plain dict it wraps, so
    nothing between the tool and the wire can tell the difference. Only
    ``generative_sandbox._request_frame`` reads :attr:`json_text`; re-serializing an
    instance yields the same JSON, so a payload that never reaches the wire costs
    nothing.

    No-mutation contract: ``json_text`` is a snapshot of the dict at guard time,
    and the shallow ``super().__init__(data)`` copy shares nested values with the
    caller. The tool hands this payload straight to the sandbox without changing
    it; a caller that mutates it between the guard and the frame must not expect
    the spliced bytes to follow.
    """

    __slots__ = ("json_text",)

    def __init__(self, data: dict[str, Any], json_text: str) -> None:
        super().__init__(data)
        self.json_text = json_text


def _guarded_wire_payload(parsed_data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Charge ``MAX_DATA_BYTES`` against the JSON text the request frame will carry.

    One serialization both measures and is sent: the guard hands it on as a
    :class:`WirePayload` instead of measuring a document and throwing the text
    away. That is also what makes the two shapes of one document cost the same —
    the frame writes the payload with ``ensure_ascii`` on, so measuring the
    payload by any other serialization charges a different number of bytes for
    the same data.
    """
    if parsed_data is None:
        return None
    try:
        data_json = json.dumps(parsed_data, allow_nan=False)
    except TypeError as exc:
        raise ValueError(f"data parameter contains a non-JSON-serializable value: {exc}") from exc
    _require_byte_limit(data_json, MAX_DATA_BYTES, "data")
    return WirePayload(parsed_data, data_json)


def _guard_string_data(data: str) -> dict[str, Any] | None:
    """Refuse an oversized JSON string before parsing it, then charge what is sent.

    The pre-check on the text as it arrived is what keeps a runaway argument out
    of the parser; it is not the limit that decides. A JSON string is parsed and
    re-serialized for the frame, so the document's cost is its serialization, and
    charging the input text instead let non-ASCII data inside the cap reach the
    worker past it — every non-ASCII character costs six bytes on the wire.
    """
    _require_byte_limit(data, MAX_DATA_BYTES, "data")
    return _guarded_wire_payload(_parse_ui_data(data))


def _guard_object_data(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate the type before serializing so non-dict values raise ValueError, not TypeError from json.dumps.

    The serialization that measures ``MAX_DATA_BYTES`` is the one the request
    frame needs, so it is handed on instead of measured and thrown away; see
    :class:`WirePayload`.
    """
    return _guarded_wire_payload(_parse_ui_data(data))


def validated_payload(code: str, data: str | dict[str, Any] | None) -> dict[str, Any] | None:
    """Apply the code and data guards and return the parsed data payload."""
    _require_byte_limit(code, MAX_CODE_BYTES, "code")
    validate_chart_placement(code)
    if isinstance(data, str):
        return _guard_string_data(data)
    return _guard_object_data(data)


def result_size_bytes(result: Any) -> int:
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

    The app a render returns is a :class:`~nextdns_mcp.chart_ui.RenderedApp`, so the payload measured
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

ALLOWED_COMPONENT_TYPES = _ALLOWED_COMPONENT_TYPES
ACTIVE_COMPONENT_TYPES = _ACTIVE_COMPONENT_TYPES

# The renderer resolves ``{{ ... }}`` over every property before it dispatches an action,
# so these are the fields whose value it reads as an action name, a state key, a
# component type, or a navigation and media target.
_INTERPOLATION_MARKERS = ("{{", "}}")
_INTERPOLATION_SENSITIVE_KEYS = frozenset({"action", "key", "name", "url", "href", "src", "poster", "type"})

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
# of an If/Elif/Else chain (whose ``cases`` entries are pushed by ``_extend_condition_cases``
# and keep their own bodies in ``children``).
_COMPONENT_CHILD_KEYS = ("children", "else")
_LINK_COMPONENT_TYPE = "Link"
_MARKDOWN_COMPONENT_TYPE = "Markdown"
_MARKDOWN_REF_DEF_RE = re.compile(
    r"^[ \t]*(?:(?:>[ \t]*)|(?:[-*+]|\d+[.)])[ \t]+)*"
    r"\[(?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])+\]:"
    r"[ \t]*(?:\r?\n[ \t]*)?(<[^>]*>|\S+)",
    re.MULTILINE,
)
_MARKDOWN_AUTOLINK_RE = re.compile(r"<([A-Za-z][A-Za-z0-9+.\-]{1,31}:[^<>\s]*|[^<>\s@]+@[^<>\s@]+)>")
_MARKDOWN_BARE_AUTOLINK_RE = re.compile(
    r"(?<![\w@./-])((?:https?|ftp)://[^\s<>)\]]+|www\.[^\s<>)\]]+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
_MARKDOWN_HTML_ATTR_RE = re.compile(
    r"\b(?:href|src)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
    re.IGNORECASE,
)
_MARKDOWN_DECODE_RE = re.compile(
    r"\\([!\"#$%&'()*+,./:;<=>?@\[\]\\^`{|}~-])|&(#x[0-9a-fA-F]+|#\d+|[A-Za-z][A-Za-z0-9]+);"
)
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
    return isinstance(value, str) and any(part.strip().startswith(_RESERVED_STATE_PREFIX) for part in value.split("."))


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
_POS_CASE = "case"
_POS_DATA = "data"
# Positions that hold no component of their own: a component-shaped object anywhere in one
# of them is still a component the renderer can reach (see ``_effective_position``).
_DATA_LIKE_POSITIONS = (_POS_DATA, _POS_CASE)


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
    _POS_CASE: lambda key, value: _case_child_position(key),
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


def _case_child_position(key: Any) -> str:
    """A serialized case map renders its body from ``children``; its other keys are data."""
    return _POS_COMPONENT if key == "children" else _POS_DATA


def _extend_condition_cases(stack: list[tuple[Any, str]], position: str, key: Any, value: Any) -> bool:
    """An If/Elif/Else chain serializes to a ``Condition`` node whose bodies sit in ``cases``.

    Each case entry is a map holding its rendered body in ``children``, so the entries go on
    the stack at ``_POS_CASE``, where ``children`` is a component position and everything
    else is data. Taking the key here is also what keeps the subtree walked once: pushing
    ``cases`` again as an ordinary child re-enters every case as data, and a ``Condition``
    nested in another's cases then doubles the walk per level.
    """
    if position != _POS_COMPONENT or key != "cases" or not isinstance(value, list):
        return False
    stack.extend((case, _POS_CASE) for case in value)
    return True


def _extend_wire_stack(stack: list[tuple[Any, str]], node: dict[str, Any], position: str) -> None:
    for key, value in node.items():
        if _extend_envelope_defs(stack, position, key, value) or _extend_condition_cases(stack, position, key, value):
            continue
        stack.append((value, _child_position(key, value, position)))


def _effective_position(node: dict[str, Any], position: str) -> str:
    """A component-shaped object in a data-like position is a component wherever it sits.

    Classifying at the visit — rather than only when a parent pushes a child — covers
    a payload dictionary directly inside an action as well as a table cell, a list, or a
    serialized condition's ``cases`` entry.
    """
    if position in _DATA_LIKE_POSITIONS and _is_component_shaped(node):
        return _POS_COMPONENT
    return position


def _visit_wire_node(stack: list[tuple[Any, str]], node: Any, position: str) -> None:
    """Check one node at its position and push its children at theirs."""
    if isinstance(node, dict):
        position = _effective_position(node, position)
        _check_wire_node(node)
        _check_positioned_node(node, position)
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


_PAREN_DELTAS = {"(": 1, ")": -1}


def _markdown_scan_step(ch: str, depth: int, escaped: bool) -> tuple[int, bool, bool]:
    """Advance paren depth for one destination char; return (depth, escaped, stop).

    An escaped char (``\\(``, ``\\)``, ``\\\\``) never changes depth, and any whitespace
    stops the destination (CommonMark forbids it in non-angle destinations at any depth).
    """
    if escaped:
        # Backslash escapes punctuation only (cf. _MARKDOWN_DECODE_RE); a backslash
        # before whitespace is literal, so whitespace must still stop the destination.
        return depth, False, ch.isspace()
    if ch == "\\":
        return depth, True, False
    depth += _PAREN_DELTAS.get(ch, 0)
    return depth, escaped, depth < 0 or ch.isspace()


def _scan_balanced_markdown_dest(content: str) -> str:
    depth = 0
    escaped = False
    for idx, ch in enumerate(content):
        depth, escaped, stop = _markdown_scan_step(ch, depth, escaped)
        if stop:
            return content[:idx]
    return content


def _extract_inline_markdown_dest(segment: str) -> str:
    """Return the destination at the start of a ``](``-bounded segment.

    The segment ends at the next ``](`` (or end of content), so an unclosed or
    ``>``-consuming earlier destination can never hide a later link: every
    ``](`` the renderer could read is visited and checked (fail-closed).
    """
    rest = segment.lstrip()
    if rest.startswith("<"):
        end = rest.find(">", 1)
        return rest[1:end] if end != -1 else rest[1:]
    return _scan_balanced_markdown_dest(rest)


def _iter_inline_markdown_destinations(content: str) -> Iterable[str]:
    pos = content.find("](")
    while pos != -1:
        next_pos = content.find("](", pos + 2)
        segment = content[pos + 2 :] if next_pos == -1 else content[pos + 2 : next_pos]
        yield _extract_inline_markdown_dest(segment)
        pos = next_pos


def _iter_ref_def_destinations(content: str) -> Iterable[str]:
    for match in _MARKDOWN_REF_DEF_RE.finditer(content):
        raw = match.group(1)
        yield raw[1:-1] if raw.startswith("<") and raw.endswith(">") else raw


def _iter_autolink_destinations(content: str) -> Iterable[str]:
    for match in _MARKDOWN_AUTOLINK_RE.finditer(content):
        yield match.group(1)


def _iter_bare_autolink_destinations(content: str) -> Iterable[str]:
    for match in _MARKDOWN_BARE_AUTOLINK_RE.finditer(content):
        yield match.group(1)


def _iter_html_attr_destinations(content: str) -> Iterable[str]:
    for match in _MARKDOWN_HTML_ATTR_RE.finditer(content):
        yield next(value for value in match.groups() if value is not None)


def _iter_markdown_destinations(content: str) -> Iterable[str]:
    yield from _iter_inline_markdown_destinations(content)
    yield from _iter_ref_def_destinations(content)
    yield from _iter_autolink_destinations(content)
    yield from _iter_bare_autolink_destinations(content)
    yield from _iter_html_attr_destinations(content)


def _decode_markdown_match(match: re.Match[str]) -> str:
    escaped = match.group(1)
    if escaped is not None:
        return escaped
    return html.unescape(match.group(0))


def _decode_markdown_dest(value: str) -> str:
    """Resolve HTML entities and backslash escapes in one left-to-right pass, as the renderer does.

    Single-pass matters: ``\\&`` escapes the ampersand and must not let the following
    ``#58;`` decode as an entity.
    """
    return _MARKDOWN_DECODE_RE.sub(_decode_markdown_match, value)


def _check_markdown_targets(node: dict[str, Any], node_type: str) -> None:
    if node_type != _MARKDOWN_COMPONENT_TYPE:
        return
    content = node.get("content")
    if not isinstance(content, str):
        return
    if _has_interpolation(content):
        # Interpolation anywhere can assemble a destination after validation (e.g. the
        # whole content, or a link label, resolving to "[x](http://...)"). Fail closed:
        # Markdown content is checked as written, with no reactive resolution parsed.
        _reject_tree(
            "Markdown content uses reactive interpolation",
            "Markdown content uses reactive interpolation",
        )
    # Renderers normalize CR/CRLF line endings; scan the same lines they parse.
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    for target in _iter_markdown_destinations(normalized):
        _require_https_url(_decode_markdown_dest(target), "Markdown target")


def _check_media_src(node: dict[str, Any], node_type: str) -> None:
    if node_type in _MEDIA_COMPONENT_TYPES and node.get("src") is not None:
        _require_https_url(node.get("src"), f"{node_type} src")
    if node_type == "Video" and node.get("poster") is not None:
        _require_https_url(node.get("poster"), "Video poster")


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
    _check_markdown_targets(node, node_type)
    _check_node_style(node, node_type)


def _wire_dict(result: Any) -> dict[str, Any]:
    to_json = getattr(result, "to_json", None)
    wire = to_json() if callable(to_json) else None
    if not isinstance(wire, dict):
        logger.warning("Generated UI tree refused: non-app result")
        raise ValueError("generate_prefab_ui expected the sandbox to return a Prefab app")
    return wire


def _reject_app_level_assets(wire: dict[str, Any]) -> None:
    if wire.get("stylesheets"):
        _reject_tree("external stylesheets are not allowed in generated UIs")
    if wire.get("css"):
        _reject_tree("inline CSS is not allowed in generated UIs")
    if wire.get("tools"):
        _reject_tree("app-level tools are not allowed in generated UIs")


def validate_generated_tree(result: Any) -> None:
    """Keep a sandbox-built Prefab tree inside the passive display-only allowlist.

    The sandbox hands back ``PrefabApp.from_json`` output, which is built with
    ``model_construct`` and bypasses pydantic validation, so this gate checks the
    serialized wire tree — iteratively, before the result leaves the server — against
    what the shipped renderer may show: component types from ``_ALLOWED_COMPONENT_TYPES``
    in component position, with ``Embed``/``Slot``/``DropZone`` refused everywhere; actions
    from ``_ALLOWED_ACTIONS`` under an action property; no ``{{ }}`` in a dispatch name,
    state key, component type, target or ``let`` binding, and no ``{{ }}`` anywhere in
    Markdown ``content``; no ``$``-prefixed segment in a state or ``let`` key; no per-node
    ``style``; HTTPS-only link, media ``src``/``poster``, and Markdown link/image targets; no injected
    stylesheets or CSS (including theme CSS, which serializes into ``css``); and no
    app-level ``tools``.
    """
    wire = _wire_dict(result)
    _reject_app_level_assets(wire)
    _walk_wire_tree(wire)
