r"""Dev-only FastMCP app server for ``fastmcp dev apps``; never shipped in the wheel.

Load it from the repository root with the dev CLI. The environment prefix keeps
the CLI's own ``fastmcp`` import - and its update check - from running before
this module can default the variable off:

    FASTMCP_CHECK_FOR_UPDATES=off uv run fastmcp dev apps \
        scripts/dev_apps_server.py:mcp --mcp-port 8765 --dev-port 8766 --no-reload --host 127.0.0.1

``build_dev_server()`` defaults ``FASTMCP_CHECK_FOR_UPDATES`` to ``off`` before
importing :mod:`nextdns_mcp.server`, the same ordering the package entrypoint
uses, so an offline dev session never stalls on FastMCP's update check. The
``fastmcp`` import stays type-only for the same reason: a runtime import here
would run that update check before ``build_dev_server()`` ever executes. The
module-level ``mcp`` is the attribute the dev CLI loads and serves.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp import FastMCP


def build_dev_server() -> FastMCP:
    """Default the update check off before the server import runs: importing
    first would execute FastMCP's update check, which stalls an offline dev
    session."""
    os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
    from nextdns_mcp.server import build_mcp_server

    return build_mcp_server()


mcp = build_dev_server()
