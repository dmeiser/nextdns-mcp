"""Parity checks for the shipped OpenAPI document's ``x-mcp-divergences`` metadata."""

from nextdns_mcp.catalog import composite_tool_names
from nextdns_mcp.spec.loader import load_spec


def test_declared_composite_tools_match_the_catalog():
    """The document's composite map names exactly the catalog's composite operations."""
    declared = load_spec()["x-mcp-divergences"]["composite-tools"]
    assert set(declared) == set(composite_tool_names())
    assert all(declared[name] for name in composite_tool_names())
