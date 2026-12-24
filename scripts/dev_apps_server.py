"""Dev-only FastMCP app server for ``fastmcp dev apps``; never shipped in the wheel.

Load it from the repository root with the dev CLI:

    uv run fastmcp dev apps scripts/dev_apps_server.py:mcp --mcp-port 8765 --dev-port 8766 --no-reload --host 127.0.0.1

``build_dev_server()`` defaults ``FASTMCP_CHECK_FOR_UPDATES`` to ``off`` before
importing :mod:`nextdns_mcp.server`, the same ordering the package entrypoint
uses, so an offline dev session never stalls on FastMCP's update check. The
module-level ``mcp`` is the attribute the dev CLI loads and serves.
"""

from __future__ import annotations

import os

from fastmcp import FastMCP


def build_dev_server() -> FastMCP:
    """Default the update check off, then build the full NextDNS MCP server."""
    os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
    from nextdns_mcp.server import build_mcp_server

    return build_mcp_server()


mcp = build_dev_server()
