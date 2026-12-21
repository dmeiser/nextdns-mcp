"""Cross-layer constants shared by the client, transport and observability layers.

SPDX-License-Identifier: MIT

These live here so the direction of dependency is a straight line: the access
control layer (``client``), the API transport (``transport``), the call log
(``call_log``) and the run-options module (``run_options``) all read these
definitions, and none of them has to import another to say what a profile id
looks like, which HTTP methods change state, which tool names belong to the
disclosure transform, which hosts count as loopback, or which bytes may not
appear in a log line. A shared home breaks the old ``utils`` -> ``client`` edge
and keeps the synthetic-tool name set a single definition shared by the log and
the transform. The control-character class lives here rather than in ``utils``
because the logging layer cannot reach ``utils``: ``utils`` imports ``config``
and ``config`` imports ``logging_config``, so that edge would close a cycle.
The DoH answer
vocabulary (``VALID_DNS_RECORD_TYPES``, ``DNS_STATUS_CODES``) lives here for the
same reason: ``config`` publishes those names to its callers and must never
reach up into the tool layer to spell them, and this module imports nothing from
the package, so the edge cannot close a cycle.

The ceiling on one tool result (``MAX_RESULT_BYTES``) and the serialization its
measurement uses (``WIRE_SEPARATORS``, :func:`json_wire_bytes`) live here for
the same reason: the generative render and the hand-written chart surfaces each
enforced their own copy of the limit, measured with their own separators, and
could only drift.
"""

import re
from collections.abc import Mapping
from typing import Any

from pydantic import TypeAdapter

LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})

# The anchors are ``\A``/``\Z``, not ``^``/``$``: ``$`` also matches just before a
# trailing newline, so ``"abc123\n"`` validated as a profile id. An upstream
# ``/profiles/abc123%0a/settings`` decodes to exactly that, and the newline keeps
# the id out of the ``NEXTDNS_PROTECTED_PROFILES`` denylist comparison, so the
# request was classified against a profile the ACL never named (issue #747).
SAFE_PROFILE_ID_PATTERN = re.compile(r"\A[a-z0-9]{6,10}\Z")

PROFILE_ID_HINT = "the profile id is 6 to 10 characters; listProfiles() returns the ids this API key can access"

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# The one renderer document this server advertises. The composite app tools and
# the generative tool publish the same bundled HTML (``prefab_ui`` builds both
# resources from ``get_renderer_html(mode="bundled")``), so advertising it under
# upstream's second ``ui://prefab/generative.html`` URI made a host that rendered
# a composite result and a generated result transfer the same bytes twice, with
# no URI a host cache could deduplicate. The name lives here because both
# consumers publish it and ``server`` must not import ``generative`` at module
# scope (issue #780 keeps the Prefab UI tree out of catalog reads).
RENDERER_RESOURCE_URI = "ui://nextdns/renderer.html"

SYNTHETIC_TOOL_NAMES = frozenset({"search_tools", "call_tool"})

VALID_DNS_RECORD_TYPES = [
    "A",
    "AAAA",
    "CNAME",
    "MX",
    "NS",
    "PTR",
    "SOA",
    "TXT",
    "SRV",
    "CAA",
    "DNSKEY",
    "DS",
]

DNS_STATUS_CODES = {
    0: "NOERROR - Success",
    1: "FORMERR - Format error",
    2: "SERVFAIL - Server failure",
    3: "NXDOMAIN - Non-existent domain",
    4: "NOTIMP - Not implemented",
    5: "REFUSED - Query refused",
}


CONTROL_CHARS_PATTERN = re.compile(r"[\r\n\x00-\x1f\x7f-\x9f]")

# Upstream labels are data, not client formatting: strip invisible bidi/zero-width controls and
# U+2028/U+2029, which some clients render as line breaks (issue #763).
_BIDI_CHARS_PATTERN = re.compile(
    r"[\u061c\u180e\u200b-\u200f\u202a-\u202e\u2028-\u2029\u2060-\u206f\ufeff\U000e0000-\U000e007f]"
)
# Split each maximal brace run in one pass: replace("{{", ...) can re-form a delimiter on longer runs.
_BRACE_RUN_PATTERN = re.compile(r"\{+|\}+")


def sanitize_template_text(value: Any) -> str:
    """Render untrusted text so Prefab's client-side ``{{ ... }}`` evaluator never sees a delimiter.

    Control and bidi characters are removed and each brace run is split, without a
    length cap: callers that bound displayed labels apply their own cap afterwards.
    """
    text = CONTROL_CHARS_PATTERN.sub("", str(value))
    text = _BIDI_CHARS_PATTERN.sub("", text)
    return _BRACE_RUN_PATTERN.sub(lambda match: " ".join(match.group()), text)


# The ceiling on one tool result, in bytes. The render path
# (``generative.generate_prefab_ui``), the hand-written chart and dashboard
# surfaces (``chart_ui.bounded_app_result``) and the sandbox's bounded stdout
# read (``generative_sandbox``, which derives its wire-line cap from it) all
# measure against this one number. It was written out separately in the render
# and chart layers, which is how the two ceilings came to measure the same
# payload differently.
MAX_RESULT_BYTES = 256 * 1024

# The separators the compact stdlib form uses. ``json.dumps`` defaults put a
# space after ``:`` and ``,``; the wire never carries those, so any code that
# still measures with stdlib must use these. ``json_wire_bytes`` itself does
# not: it serializes with pydantic, which is what the stdio transport actually
# writes, and pydantic's float encoding differs from stdlib's (e.g. ``1e-5``
# -> ``0.00001``), so stdlib cannot be trusted even with compact separators.
WIRE_SEPARATORS: tuple[str, str] = (",", ":")

# Serializes a JSON-shaped value the way pydantic writes the tool result's
# ``structuredContent`` on the wire. ``Any`` matches the ``Any`` type of that
# field, so floats, ints, strings and containers all take pydantic's encoding.
_WIRE_ADAPTER: TypeAdapter[Any] = TypeAdapter(Any)


def json_wire_bytes(value: Any) -> int:
    """Return the size in bytes of ``value`` as the MCP wire would carry it.

    Every result-size ceiling measures with this one call, so the ceiling a
    response is refused against and the bytes the client receives are the same
    measure. Pydantic's ``model_dump_json`` is the serializer the stdio
    transport uses for the tool result, so this uses pydantic's encoding rather
    than ``json.dumps``: the two agree on separators and on raw UTF-8, but
    pydantic writes some finite floats differently (``1e-5`` -> ``0.00001``),
    and stdlib would undercount those and admit a payload above the ceiling.
    """
    return len(_WIRE_ADAPTER.dump_json(value))


def _escape_one_control_char(match: re.Match[str]) -> str:
    """Render one matched control character as the visible escape a reader can check."""
    return match.group(0).encode("unicode_escape").decode("ascii")


def escape_control_chars(value: object) -> str:
    """Return ``value`` as text with every control character written out as a visible escape.

    Escaped rather than removed: silently deleting the bytes would merge the
    injected text into the real record and erase the one piece of evidence that
    a caller tried to forge a log line. The escapes keep it readable
    (``\n`` -> ``\\n``, ESC -> ``\\x1b``) and are idempotent, because a backslash
    is not in the class - a value that passes through this helper twice, once at
    the call site and once in the formatter, comes out the same either way.
    """
    return CONTROL_CHARS_PATTERN.sub(_escape_one_control_char, str(value))


def is_write_operation(method: str) -> bool:
    """True when a request with this method changes server state."""
    return method.upper() in WRITE_METHODS


def _annotation_says_write(tool: Any) -> bool:
    """Whether a tool's own annotations state that calling it is not a read.

    The route map can only speak for spec operations. A tool it does not carry
    (``generate_prefab_ui``, the three composite operations) has no HTTP method
    to read, and its annotations are the only place its side effects are
    declared: ``readOnlyHint is False`` is the server saying the call does
    something. An unset or read-only annotation keeps the traditional reading
    that a name off the map reads, which is what the composites rely on.
    """
    return getattr(getattr(tool, "annotations", None), "read_only_hint", None) is False


def is_write_tool(name: str, endpoints: Mapping[str, tuple[str, str]] | None, tool: Any = None) -> bool:
    """Whether calling ``name`` changes something: a write route or a write-annotated tool.

    A route the map marks as a write is a write. A GET route whose tool
    declares ``read_only_hint=False`` (``downloadLogs`` writes a CSV) is a
    write too: honouring only the map let a loose match dispatch it as a read.
    Only when the map does not carry the name - or carries a read method -
    does an unset or read-only annotation keep the traditional reading, which
    is what the composites rely on.
    """
    endpoint = (endpoints or {}).get(name)
    if endpoint is not None and is_write_operation(endpoint[0]):
        return True
    return _annotation_says_write(tool)
