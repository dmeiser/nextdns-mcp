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
"""

import re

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
