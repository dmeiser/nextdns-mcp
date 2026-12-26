"""What this server says about itself in the MCP ``initialize`` handshake (ADR 0003 §6).

SPDX-License-Identifier: MIT
"""

from collections.abc import Sequence


def server_instructions(tool_search_mode: str, tool_names: Sequence[str] = ()) -> str:
    """Concise directives sent in ``initialize`` for the resolved disclosure mode.

    ``tool_names`` is accepted for caller compatibility and never enumerated:
    ``bm25`` lists only the four disclosure entry tools directly, and ``off``
    omits the disclosure block entirely.
    """
    del tool_names
    lines = [
        "# NextDNS MCP server",
        "",
        "This server exposes the NextDNS API as one tool per endpoint, named for its",
        "OpenAPI `operationId` (`getAllowlist`, `addToDenylist`, `getAnalyticsDevices`).",
        "Each tool takes that endpoint's own arguments (`profile_id` plus documented",
        "path, query, and body fields); there is no operation to choose.",
        "When replacing an entire list, use the matching replace* tool (PUT) rather than add*/remove*.",
        "",
        "- `overviewDashboard` and `plotAnalytics` are visual UI tools ONLY: interactive",
        "  dashboards, widgets, and charts — never raw analytics JSON or profile",
        "  configuration. `dohLookup` resolves a name via a profile's DNS-over-HTTPS resolver.",
        "- Failed calls return typed error payloads with an error `code` and a `hint`",
        "  describing what to send instead.",
    ]
    if tool_search_mode == "bm25":
        lines += [
            "",
            "Progressive disclosure:",
            "- `overviewDashboard`, `plotAnalytics`, `search_tools`, and `call_tool` are listed directly.",
            "- `search_tools` returns exact tool names and `inputSchema` for the rest of the catalog.",
            "- Callers that already know an exact tool name may pass it to `call_tool` directly.",
            "- For raw analytics queries, time-series JSON, or profile configuration reads/writes",
            "  (including security settings), never call `overviewDashboard` or `plotAnalytics` — use",
            "  `search_tools` to discover the exact `getAnalytics*`, `getAnalytics*Series`, or",
            "  `get*Settings` endpoint and invoke it via `call_tool`.",
        ]
    return "\n".join(lines)
