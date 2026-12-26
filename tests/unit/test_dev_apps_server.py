"""The dev apps entrypoint must expose a built server, keep ``fastmcp`` a type-only
import, and default the update check off before the server is built."""

import os

import pytest
from fastmcp import FastMCP

from scripts.dev_apps_server import build_dev_server, mcp


def test_module_exposes_a_built_server() -> None:
    """``fastmcp dev apps`` loads the module-level ``mcp``; it must be the real server."""
    assert isinstance(mcp, FastMCP)
    assert mcp.name == "NextDNS MCP Server"


def test_fastmcp_import_is_type_only() -> None:
    """The module must not bind ``fastmcp`` at runtime: importing it eagerly
    would run the update check before ``build_dev_server()`` can default the
    variable off. ``FastMCP`` exists for the type checker only."""
    import scripts.dev_apps_server as module

    assert not hasattr(module, "FastMCP")


def test_update_check_defaults_off_before_the_server_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The env default lands before ``nextdns_mcp.server`` is imported, so the
    fastmcp update check never runs while the variable is still unset."""
    import nextdns_mcp.server as server_module

    monkeypatch.delenv("FASTMCP_CHECK_FOR_UPDATES", raising=False)
    seen: list[str | None] = []

    def spy() -> object:
        seen.append(os.environ.get("FASTMCP_CHECK_FOR_UPDATES"))
        return object()

    monkeypatch.setattr(server_module, "build_mcp_server", spy)
    build_dev_server()
    assert seen == ["off"]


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
