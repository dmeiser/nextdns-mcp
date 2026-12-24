"""The dev apps entrypoint must expose a built server and default the update check off."""

import os

import pytest
from fastmcp import FastMCP

from scripts.dev_apps_server import build_dev_server, mcp


def test_module_exposes_a_built_server() -> None:
    """``fastmcp dev apps`` loads the module-level ``mcp``; it must be the real server."""
    assert isinstance(mcp, FastMCP)
    assert mcp.name == "NextDNS MCP Server"


def test_build_dev_server_defaults_the_update_check_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unset update-check variable defaults to off before the server is built."""
    monkeypatch.delenv("FASTMCP_CHECK_FOR_UPDATES", raising=False)
    server = build_dev_server()
    assert os.environ["FASTMCP_CHECK_FOR_UPDATES"] == "off"
    assert isinstance(server, FastMCP)


def test_build_dev_server_keeps_an_explicit_update_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """An operator-exported value always wins over the dev default."""
    monkeypatch.setenv("FASTMCP_CHECK_FOR_UPDATES", "operator-value")
    server = build_dev_server()
    assert os.environ["FASTMCP_CHECK_FOR_UPDATES"] == "operator-value"
    assert isinstance(server, FastMCP)
