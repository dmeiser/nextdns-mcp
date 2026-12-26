"""OpenWebUI compatibility routes served beside the MCP endpoint.

These routes exist for compatibility with third-party clients (e.g. OpenWebUI's
automatic model-discovery probe) rather than for the MCP protocol itself. They
are registered separately from the health endpoint so health and compat
concerns stay independent and independently testable.

SPDX-License-Identifier: MIT
"""

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse


def register_compat_routes(mcp: FastMCP) -> None:
    """Attach the compat routes the module docstring describes; they stay off the
    health app so a health regression cannot mask a client-compat break, or vice versa."""

    async def v1_models(_request: Request) -> JSONResponse:  # ruff: ignore[unused-async]
        """Answer OpenWebUI's automatic model-discovery probe to prevent noisy 404 logs."""
        return JSONResponse({"object": "list", "data": []})

    mcp.custom_route("/v1/models", methods=["GET"])(v1_models)
