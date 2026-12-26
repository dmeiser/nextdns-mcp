"""Unit tests for the composite tools' Prefab renderer resource (issue #751).

``plotAnalytics`` and ``overviewDashboard`` advertise a
``ui://prefab/renderer/<digest>/renderer.html`` resource that FastMCP
synthesizes on demand from the tools a listing returns — and the ``bm25``
search transform hides every real tool from that listing, so under the default
disclosure mode ``resources/list`` came back empty and ``resources/read`` on
the advertised URI failed with ``Resource not found``.
``build_mcp_server`` registers the renderer explicitly; these tests pin that
listing and reading work under every disclosure mode, that the disclosed tool
catalog is untouched, and that the registered URI is the one the tools
advertise on the wire. The final test extends that guarantee to the whole
catalog: with the generative provider mounted there is still exactly one
renderer document, so no host transfers the same bundle twice.
"""

import base64
import gzip
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.tools import Tool
from fastmcp.utilities.mime import UI_MIME_TYPE

from nextdns_mcp.apps.renderer import (
    BUNDLED_RENDERER_CSP_META,
    _extract_bundled_assets,
    _find_bundled_html_path,
    bundled_renderer_html,
    canonical_renderer_uri,
)
from nextdns_mcp.server import build_mcp_server

_RENDERER_URI = canonical_renderer_uri()


def _renderer_uris(uris: list[str]) -> list[str]:
    return [uri for uri in uris if uri == _RENDERER_URI]


def _all_renderer_uris(resources: list[Any]) -> list[str]:
    """Every listed resource the server publishes as a renderer document."""
    return [str(resource.uri) for resource in resources if resource.mime_type == UI_MIME_TYPE]


def _advertised_renderer_uris(tools: list[Tool]) -> set[str]:
    """Every renderer URI a published tool points a host at."""
    return {
        str(tool.meta["ui"]["resourceUri"])
        for tool in tools
        if tool.meta and "ui" in tool.meta and "resourceUri" in tool.meta["ui"]
    }


def _payload_slot(document: str, element_id: str) -> str:
    """The base64 body of one inert ``text/plain`` payload slot in the document."""
    marker = f'<script type="text/plain" id="{element_id}">'
    start = document.index(marker) + len(marker)
    end = document.index("</script>", start)
    return document[start:end]


class TestCompositeRendererResource:
    """The renderer resource must list and read under both disclosure modes."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["bm25", "off", None])
    async def test_renderer_is_listed_once_and_readable(self, mock_api_key, monkeypatch, mode):
        """One renderer resource is listed and its URI reads as renderer HTML.

        ``None`` exercises the unset default, which resolves to ``bm25`` —
        the mode the defect was reported under.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        if mode is None:
            monkeypatch.delenv("NEXTDNS_TOOL_SEARCH", raising=False)
        else:
            monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", mode)

        server = build_mcp_server()
        async with Client(server) as client:
            listed = await client.list_resources()
            renderers = _renderer_uris([str(resource.uri) for resource in listed])
            assert len(renderers) == 1, f"expected exactly one renderer resource, got {renderers}"
            assert renderers[0] == _RENDERER_URI

            content = await client.read_resource(renderers[0])

        assert content[0].mime_type == UI_MIME_TYPE
        assert "<html" in content[0].text.lower()
        assert BUNDLED_RENDERER_CSP_META in content[0].text

    @pytest.mark.asyncio
    async def test_disclosed_tool_catalog_is_preserved(self, mock_api_key, monkeypatch):
        """Registering the renderer must not leak real tools into tools/list."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

        server = build_mcp_server()
        async with Client(server) as client:
            tools = await client.list_tools()

        assert {tool.name for tool in tools} == {
            "overviewDashboard",
            "plotAnalytics",
            "search_tools",
            "call_tool",
        }

    @pytest.mark.asyncio
    async def test_registered_uri_matches_the_advertised_one(self, mock_api_key, monkeypatch):
        """The listed renderer URI is byte-identical to the one the app tools advertise.

        Under ``off`` the tools reach ``tools/list`` with their UI metadata
        rewritten to the wire URI; the registered resource must carry exactly
        that URI or a host following the advertisement would read a different
        resource than the one listed.
        """
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")

        server = build_mcp_server()
        async with Client(server) as client:
            tools = await client.list_tools()
            listed = await client.list_resources()

        advertised = {
            tool.meta["ui"]["resourceUri"] for tool in tools if tool.name in ("plotAnalytics", "overviewDashboard")
        }
        assert len(advertised) == 1, "both app tools share one renderer configuration"
        assert _renderer_uris([str(resource.uri) for resource in listed]) == list(advertised)


@pytest.mark.asyncio
async def test_catalog_publishes_one_renderer_document(mock_api_key, monkeypatch):
    """Every renderer URI the catalog advertises resolves to one document, read once.

    The composite app tools and ``generate_prefab_ui`` display the same bundled
    Prefab document, and the generative provider published it a second time
    under upstream's own ``ui://prefab/generative.html``. A host that rendered a
    composite result and a generated result transferred 13,978,246 bytes for one
    6,989,123-byte document, and a resource cache keyed by URI could not
    deduplicate the pair.
    """
    monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")

    server = build_mcp_server()
    async with Client(server) as client:
        advertised = _advertised_renderer_uris(await client.list_tools())
        listed = _all_renderer_uris(await client.list_resources())
        payloads = [(await client.read_resource(uri))[0].text for uri in sorted(advertised)]

    assert advertised == {_RENDERER_URI}, f"tools advertise {sorted(advertised)}"
    assert listed == [_RENDERER_URI], f"resources/list publishes {sorted(listed)}"

    read_bytes = sum(len(payload.encode("utf-8")) for payload in payloads)
    distinct_documents = set(payloads)
    assert len(distinct_documents) == 1, "every advertised renderer URI resolves to the same bytes"
    assert read_bytes == len(distinct_documents.pop().encode("utf-8")) > 1024 * 1024, (
        "one read of the bundled renderer, and it is the bundle"
    )


def test_renderer_payloads_round_trip_to_the_exact_upstream_assets() -> None:
    """The packed payloads unpack to byte-identical upstream script and style bodies.

    The hosted app is only as trustworthy as the packing that ships it: if the
    base64/gzip round trip lost or altered even one byte of the upstream
    bundle, the renderer would run code the content-hash URI does not certify.
    This decodes both inert ``text/plain`` payload slots and compares them
    against the exact bodies extracted from ``prefab_ui/renderer/app.html``.
    """
    raw = _find_bundled_html_path().read_text(encoding="utf-8")
    expected_js, expected_css = _extract_bundled_assets(raw)
    document = bundled_renderer_html()
    css_b64 = _payload_slot(document, "prefab-css")
    js_b64 = _payload_slot(document, "prefab-js")
    assert gzip.decompress(base64.b64decode(css_b64)).decode("utf-8") == expected_css
    assert gzip.decompress(base64.b64decode(js_b64)).decode("utf-8") == expected_js
