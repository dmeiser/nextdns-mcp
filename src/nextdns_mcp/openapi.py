"""Compatibility shim re-exporting ``create_mcp_server`` from its new home.

The server wiring moved to :mod:`nextdns_mcp.server_factory` (OpenAPI parsing
lives in ``spec_*.py``). Kept so existing ``from nextdns_mcp.openapi import
create_mcp_server`` callers keep working; new code should import
``nextdns_mcp.server_factory`` directly.

SPDX-License-Identifier: MIT
"""

from .server_factory import create_mcp_server

__all__ = ["create_mcp_server"]
