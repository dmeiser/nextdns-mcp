"""What this server says about itself in the MCP ``initialize`` handshake.

SPDX-License-Identifier: MIT

The instructions field is the spec's own server-to-client channel: clients put it in
the model's context, so this is where the server describes itself — what it exposes,
what its responses look like, and under progressive disclosure one directive: search
for a tool's exact name and schema before calling it. The directive is instruction,
not enforcement — a well-formed ``call_tool`` call that already names a registered
tool is executed without a prior search (``CallToolShapeMiddleware``). PR #919 added
that directive and raised ``ADVERTISE_CATALOG_MAX_TOOLS`` from 12 to 1000 among a
broader set of search-relevance changes, and the two live-model sweeps reached
100/100 with that set in place. It stays client-agnostic — no client names or
harness rules; a line like "do not undo
your own writes" would be a test harness's failure mode speaking through the
product.

The detailed guide this module used to publish (as a prompt and a ``nextdns://usage``
resource) walked the eight grouped tools and their ``operation`` argument. That
catalog is gone, and a guide describing tools the caller was never given is worse
than no guide: the contract now lives in the OpenAPI document each tool is generated
from, and each tool's own description carries what its endpoint accepts.
"""

import textwrap
from collections.abc import Sequence

ADVERTISE_CATALOG_MAX_TOOLS = 1000


def _catalog_advertisement(tool_names: Sequence[str]) -> list[str]:
    """Instruction lines telling a disclosing client where tool names live.

    Reached only under disclosure (``NEXTDNS_TOOL_SEARCH`` not ``off``). A
    non-empty catalog of ``ADVERTISE_CATALOG_MAX_TOOLS`` or fewer gets its names
    stated outright. Above that — and for an empty catalog, where there is
    nothing to list — the names are omitted and both discovery tools are
    described: ``search_tools`` and ``call_tool``. Either branch is followed by
    the search-first directive in ``server_instructions``.
    """
    if tool_names and len(tool_names) <= ADVERTISE_CATALOG_MAX_TOOLS:
        listed = textwrap.fill(
            ", ".join(f"`{name}`" for name in tool_names),
            width=72,
            initial_indent="  ",
            subsequent_indent="  ",
        )
        return [
            "- Its tools, each by the exact name `call_tool` takes it:",
            listed,
            "- `search_tools` matches the words of a task to the tools that fit",
            "  it and returns each one with its full schema.",
        ]
    return [
        "- This server does not advertise tool names. `search_tools` matches the",
        "  words of a task to the tools that fit it and returns their exact names",
        "  and schemas; `call_tool` runs one of those by that exact name.",
    ]


def server_instructions(tool_search_mode: str, tool_names: Sequence[str] = ()) -> str:
    """Short instructions sent in the MCP ``initialize`` handshake.

    The catalog block is emitted only under disclosure; ``NEXTDNS_TOOL_SEARCH=off``
    omits it and the closing directive together. Whether the disclosure block
    names the tools is a size question, not a secret: progressive disclosure
    exists so a large catalog does not eat context, so a non-empty catalog of
    ``ADVERTISE_CATALOG_MAX_TOOLS`` or fewer states its names outright, while a
    larger one — and an empty one, where there is nothing to state — omits the
    list and describes both ``search_tools`` and ``call_tool`` instead. In either
    branch the search answer carries the exact names and schemas, and the block
    closes with the same directive to search before calling, which #919 added
    together with raising the threshold from 12 to 1000. The directive is
    instruction, not enforcement: a well-formed ``call_tool`` call naming a
    registered tool is executed without a prior search. Either way this is the
    server choosing what it advertises about itself.

    ``tool_search_mode`` is the resolved NEXTDNS_TOOL_SEARCH value, so the
    discovery mechanism is only described when discovery is actually required.
    """
    lines = [
        "# NextDNS MCP server",
        "",
        "This server exposes the NextDNS API as one tool per endpoint. A tool is",
        "named for the API operation it performs (`getAllowlist`, `addToDenylist`,",
        "`getAnalyticsDevices`) and takes that endpoint's own arguments: `profile_id`",
        "plus the path, query and body fields the endpoint documents. The name says",
        "what the call does, so there is no operation to choose.",
        "",
        "- Composite visual tools (`overviewDashboard`, `plotAnalytics`) render",
        "  interactive charts, tables, and dashboards directly in the client interface;",
        "  `dohLookup` resolves a name through a profile's DNS-over-HTTPS resolver.",
        "- A failed call returns a JSON payload with an error `code`, plus a `hint`",
        "  whenever the server can say what to send instead.",
    ]
    if tool_search_mode and tool_search_mode != "off":
        lines += _catalog_advertisement(tool_names)
        lines += [
            "",
            "To use this server, you MUST first call `search_tools` with the words of",
            "your task. The search returns the exact tool names and schemas you need.",
            "Guessing tool names will fail - always search first.",
        ]
    return "\n".join(lines)
