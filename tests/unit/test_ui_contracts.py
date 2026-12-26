"""Behavioral and wire contract tests for Phase 3A FastMCP Apps, renderer CSP, and hashed callbacks.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.mime import UI_MIME_TYPE
from prefab_ui.app import PrefabApp
from prefab_ui.components import Text

from nextdns_mcp.apps import analytics as analytics_mod
from nextdns_mcp.apps.dashboard import callbacks as callbacks_mod
from nextdns_mcp.apps.dashboard import components as dash_components
from nextdns_mcp.apps.dashboard.formatters import MAX_SUMMARY_BYTES, cap_summary_markdown
from nextdns_mcp.apps.renderer import (
    BUNDLED_RENDERER_CSP_META,
    MAX_RENDERER_HTML_BYTES,
    _extract_bundled_assets,
    _find_bundled_html_path,
    bundled_renderer_html,
    canonical_renderer_uri,
)
from nextdns_mcp.apps.themes import (
    bounded_app_view,
    build_chart_series,
    hex_color_or_default,
    sanitize_curated_label,
)
from nextdns_mcp.apps.tool_base import DigestTool, RenderedView
from nextdns_mcp.call_log import read_call_log_rows
from nextdns_mcp.call_log.middleware import resolve_tool_for_dispatch
from nextdns_mcp.config import ServerConfig
from nextdns_mcp.constants import MAX_RESULT_BYTES, is_write_tool
from nextdns_mcp.server import build_mcp_server

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_EMPTY_CSP: dict[str, list[str]] = {
    "resourceDomains": [],
    "connectDomains": [],
    "frameDomains": [],
    "baseUriDomains": [],
}


def _walk_nodes(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found.append(node)
        for value in node.values():
            found.extend(_walk_nodes(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_walk_nodes(item))
    return found


def _make_config(tmp_path: Path | None = None, **overrides: str) -> ServerConfig:
    env: dict[str, str] = {
        "NEXTDNS_API_KEY": "test-api-key",
        "NEXTDNS_READABLE_PROFILES": "ALL",
        "NEXTDNS_WRITABLE_PROFILES": "ALL",
        "NEXTDNS_PROTECTED_PROFILES": "",
        "NEXTDNS_READ_ONLY": "false",
        "NEXTDNS_DEFAULT_PROFILE": "abc123",
        "NEXTDNS_GENERATIVE_UI": "off",
        "NEXTDNS_TOOL_SEARCH": "bm25",
    }
    if tmp_path is not None:
        env["NEXTDNS_CALL_LOG"] = str(tmp_path / "calls.jsonl")
    env.update(overrides)
    return ServerConfig(env)


def _mock_analytics_dispatch(method: str, path: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    if path.endswith("/analytics/status"):
        return {
            "data": [
                {"status": "default", "queries": 900},
                {"status": "blocked", "queries": 100},
            ]
        }
    if "status;series" in path:
        return {
            "meta": {"pagination": {"cursor": None}},
            "data": [
                {"status": "default", "queries": [10, 20]},
                {"status": "blocked", "queries": [1, 2]},
            ],
            "times": ["2026-12-01T00:00:00Z", "2026-12-01T01:00:00Z"],
        }
    if path.endswith("/analytics/domains"):
        return {"data": [{"domain": "example.com", "queries": 420}, {"domain": "ads.test", "queries": 80}]}
    if path.endswith("/analytics/encryption"):
        return {"data": [{"encrypted": True, "queries": 90}, {"encrypted": False, "queries": 10}]}
    if path.endswith("/analytics/dnssec"):
        return {"data": [{"validated": True, "queries": 75}, {"validated": False, "queries": 25}]}
    if path.endswith("/analytics/destinations"):
        if params and params.get("type") == "gafam":
            return {"data": [{"company": "google", "queries": 50}]}
        return {"data": [{"name": "United States", "code": "US", "queries": 50, "domains": ["example.com"]}]}
    if path.endswith("/analytics/reasons"):
        return {"data": [{"name": "NextDNS Ads", "queries": 40}]}
    if path.endswith("/analytics/devices"):
        return {"data": [{"id": "dev1", "name": "Laptop", "model": "Mac", "queries": 40}]}
    if path.endswith("/analytics/ips"):
        return {"data": [{"ip": "1.2.3.4", "queries": 40, "geo": {"city": "NYC", "country": "US"}}]}
    return {"data": []}


def _curated_dispatch(method: str, path: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    """Fixture payloads for the curated-``Rx`` wire tests, in the API's real shape.

    Unlike :func:`_mock_analytics_dispatch`, the series fixture nests ``times``
    under ``meta.series`` because :func:`nextdns_mcp.charts.extract_series_fields`
    reads exactly there - ``plotAnalytics`` needs a plottable chart, not NO_DATA.
    """
    if "status;series" in path:
        return {
            "meta": {
                "series": {"times": ["2026-12-01T00:00:00Z", "2026-12-01T01:00:00Z", "2026-12-01T02:00:00Z"]},
                "pagination": {"cursor": None},
            },
            "data": [
                {"status": "default", "queries": [10, 20, 30]},
                {"status": "blocked", "queries": [1, 2, 3]},
            ],
        }
    if path.endswith("/analytics/status"):
        return {"data": [{"status": "default", "queries": 900}, {"status": "blocked", "queries": 100}]}
    if path.endswith("/analytics/domains"):
        return {
            "data": [
                {"domain": "alpha.example", "queries": 500},
                {"domain": "beta.test", "queries": 300},
                {"domain": "gamma.example", "queries": 200},
            ]
        }
    return {"data": []}


async def _curated_wire(server: FastMCP, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The real serialized wire tree an MCP Apps host receives for one entry tool.

    Goes through ``build_mcp_server(...)`` -> ``tools/call`` -> ``structured_content``
    so the assertions below read the exact bytes the Tier-2 browser test
    (``tests/integration/test_curated_apps_browser.py``) renders live.
    """
    with patch("nextdns_mcp.transport._api_request", AsyncMock(side_effect=_curated_dispatch)):
        res = await server.call_tool(tool, arguments)
    assert not res.is_error, f"{tool} failed: {res.structured_content}"
    structured = res.structured_content
    assert isinstance(structured, dict)
    return structured


class TestCanonicalRendererAndCSP:
    """Single canonical content-hashed renderer resource and dual-layer CSP."""

    def test_canonical_uri_matches_sha256_of_final_csp_html(self) -> None:
        html = bundled_renderer_html()
        assert BUNDLED_RENDERER_CSP_META in html
        expected_digest = hashlib.sha256(html.encode("utf-8")).hexdigest()[:12]
        assert canonical_renderer_uri() == f"ui://nextdns/renderer-{expected_digest}.html"

    def test_bundled_renderer_stays_under_the_host_record_ceiling(self) -> None:
        """The packed document must fit the decimal 5 MB MCP Apps record ceiling.

        Open WebUI refuses UI resources at or above 5 MB, so a document that
        grows back toward the upstream ~6.7 MB would silently stop rendering
        there; the gzip+base64 packing keeps this one strictly under
        ``MAX_RENDERER_HTML_BYTES``.
        """
        assert len(bundled_renderer_html().encode("utf-8")) < MAX_RENDERER_HTML_BYTES

    def test_bundled_renderer_html_and_uri_are_deterministic(self) -> None:
        """Re-packing from scratch must reproduce byte-identical HTML and URI.

        ``gzip`` stamps an mtime header unless it is pinned to zero, which
        would drift the content-hash URI between processes and break host
        resource caches keyed by the URI; the determinism test proves the
        packing survives a full cache eviction.
        """
        first_html = bundled_renderer_html()
        first_uri = canonical_renderer_uri()
        bundled_renderer_html.cache_clear()
        canonical_renderer_uri.cache_clear()
        assert bundled_renderer_html() == first_html
        assert canonical_renderer_uri() == first_uri

    def test_extract_bundled_assets_fails_closed(self) -> None:
        """A bundle missing any of the four structural markers fails the resource.

        The packed document is only as trustworthy as the extraction feeding
        it: a mis-parsed upstream bundle must raise rather than serve a
        renderer with half its code missing, so both a document without the
        module-script marker and one without the stylesheet marker fail
        closed while the real bundle extracts both bodies.
        """
        raw = _find_bundled_html_path().read_text(encoding="utf-8")
        js_source, css_source = _extract_bundled_assets(raw)
        assert js_source and css_source
        without_script = raw.replace('<script type="module" crossorigin>', "", 1)
        with pytest.raises(RuntimeError, match="unexpected structure"):
            _extract_bundled_assets(without_script)
        without_style = raw.replace('<style rel="stylesheet" crossorigin>', "", 1)
        with pytest.raises(RuntimeError, match="unexpected structure"):
            _extract_bundled_assets(without_style)

    @pytest.mark.asyncio
    async def test_mcp_client_lists_single_renderer_with_explicit_empty_csp(self) -> None:
        server = build_mcp_server(_make_config(NEXTDNS_TOOL_SEARCH="off", NEXTDNS_GENERATIVE_UI="on"))
        expected_uri = canonical_renderer_uri()
        async with Client(server) as client:
            listed = await client.session.list_resources()
            raw_listed = [r.model_dump(by_alias=True, exclude_none=True) for r in listed.resources]
            nextdns_resources = [r for r in raw_listed if str(r["uri"]).startswith("ui://nextdns/")]
            assert len(nextdns_resources) == 1
            assert nextdns_resources[0]["uri"] == expected_uri
            assert nextdns_resources[0]["mimeType"] == UI_MIME_TYPE
            assert nextdns_resources[0]["_meta"]["ui"]["csp"] == _EMPTY_CSP

            read_result = await client.session.read_resource(expected_uri)
            raw_read = read_result.model_dump(by_alias=True, exclude_none=True)
            content = raw_read["contents"][0]
            assert content["_meta"]["ui"]["csp"] == _EMPTY_CSP
            assert BUNDLED_RENDERER_CSP_META in content["text"]

            tools = await client.list_tools()
            for tool in tools:
                ui_meta = (tool.meta or {}).get("ui") or {}
                uri = ui_meta.get("resourceUri")
                if uri is not None:
                    assert uri == expected_uri
                    assert not str(uri).startswith("ui://prefab/")


class TestMountedNamespaceRebinding:
    """Mounted FastMCPApp entry tool keeps summary digest and rebinds CallTool refs."""

    @pytest.mark.asyncio
    async def test_mounted_overview_dashboard_rebinds_and_executes_callbacks(self) -> None:
        # The composition layer injects the DoH lookup into the analytics
        # app at build time, so the stand-in is patched where the build
        # reads it - the apps layer never imports the tools layer anymore.
        async def mock_doh(domain: str, profile_id: str | None = None, record_type: str = "A") -> dict[str, Any]:
            return {
                "data": {"Answer": [{"name": "example.com", "type": 1, "TTL": 300, "data": "93.184.216.34"}]},
                "_metadata": {"profile_id": "abc123"},
            }

        mock_doh.__name__ = "dohLookup"
        with patch("nextdns_mcp.server.dohLookup", mock_doh):
            sub = build_mcp_server(_make_config(NEXTDNS_TOOL_SEARCH="off"))
        parent = FastMCP("parent")
        parent.mount(sub, namespace="ns")

        mock_fetch = AsyncMock(side_effect=_mock_analytics_dispatch)
        with patch("nextdns_mcp.transport._api_request", mock_fetch):
            res = await parent.call_tool("ns_overviewDashboard", {"profile_id": "abc123", "section": "overview"})
            assert not res.is_error
            summary_text = getattr(res.content[0], "text", "")
            assert summary_text != "[Rendered Prefab UI]"
            assert len(summary_text.encode("utf-8")) <= MAX_SUMMARY_BYTES
            assert "1,000 queries" in summary_text

            structured = res.structured_content
            assert isinstance(structured, dict)
            assert structured["$prefab"] == {"version": "0.3"}

            tool_calls = [
                node for node in _walk_nodes(structured) if node.get("action") == "toolCall" and "tool" in node
            ]
            assert len(tool_calls) >= 2
            for call in tool_calls:
                rebound_name = call["tool"]
                assert isinstance(rebound_name, str)
                args = (
                    {"section": "overview", "from_time": "-30d", "to_time": "now", "profile_id": "abc123"}
                    if "refreshDashboardSection" in rebound_name
                    else {"domain": "example.com", "profile_id": "abc123"}
                )
                cb_res = await parent.call_tool(rebound_name, args)
                assert not cb_res.is_error
                assert isinstance(cb_res.structured_content, dict)
                assert "summary" in cb_res.structured_content
                assert "result_key" not in call


class TestVisibilityAndDisclosure:
    """``visibility=["app"]`` tools are hidden from ``search_tools`` and annotated on raw wire."""

    @pytest.mark.asyncio
    async def test_bm25_lists_exact_four_and_hides_app_callbacks_from_search(self) -> None:
        server = build_mcp_server(_make_config(NEXTDNS_TOOL_SEARCH="bm25"))
        async with Client(server) as client:
            tools = await client.list_tools()
            assert {t.name for t in tools} == {"overviewDashboard", "plotAnalytics", "search_tools", "call_tool"}

            for query in ("refresh", "dashboard", "lookup", "zzznomatchqqq"):
                search_res = await client.call_tool("search_tools", {"query": query})
                raw_text = search_res.content[0].text
                assert "refreshDashboardSection" not in raw_text
                assert "domainLookup" not in raw_text

    @pytest.mark.asyncio
    async def test_off_mode_includes_app_only_tools_with_metadata_and_read_only(self) -> None:
        server = build_mcp_server(_make_config(NEXTDNS_TOOL_SEARCH="off"))
        async with Client(server) as client:
            tools = {t.name: t for t in await client.list_tools()}
            for name in analytics_mod.analytics_app_only_tool_names():
                assert name in tools
                tool = tools[name]
                assert tool.meta is not None
                assert tool.meta["ui"]["visibility"] == ["app"]
                assert tool.annotations is not None
                assert tool.annotations.read_only_hint is True


class TestHashedBackendCallbacksAndCallLog:
    """Hashed ``__<12hex>_<name>`` callbacks enforce validation, ACL, and canonical call logging."""

    @pytest.mark.asyncio
    async def test_hashed_callbacks_validate_acl_and_log_canonical_name(self, tmp_path: Path) -> None:
        cfg = _make_config(
            tmp_path,
            NEXTDNS_TOOL_SEARCH="off",
            NEXTDNS_READABLE_PROFILES="abc123",
            NEXTDNS_WRITABLE_PROFILES="",
        )
        # The composition layer injects the DoH lookup into the analytics
        # app at build time, so the stand-in is patched where the build
        # reads it - the apps layer never imports the tools layer anymore.

        async def mock_doh(domain: str, profile_id: str | None = None, record_type: str = "A") -> dict[str, Any]:
            return {
                "data": {"Answer": [{"name": "example.com", "type": 1, "TTL": 60, "data": "1.2.3.4"}]},
                "_metadata": {"profile_id": "abc123"},
            }

        mock_doh.__name__ = "dohLookup"
        with patch("nextdns_mcp.server.dohLookup", mock_doh):
            server = build_mcp_server(cfg)
        log_file = tmp_path / "calls.jsonl"

        tool_refresh = await server.get_tool("refreshDashboardSection")
        tool_lookup = await server.get_tool("domainLookup")
        assert tool_refresh is not None and tool_lookup is not None
        assert tool_refresh.meta is not None and tool_lookup.meta is not None
        refresh_hash = tool_refresh.meta["fastmcp"]["tool_hash"]
        lookup_hash = tool_lookup.meta["fastmcp"]["tool_hash"]
        hashed_refresh = f"__{refresh_hash}_refreshDashboardSection"
        hashed_lookup = f"__{lookup_hash}_domainLookup"

        resolved = await resolve_tool_for_dispatch(server, hashed_refresh)
        assert resolved is not None and resolved.name == "refreshDashboardSection"
        assert await resolve_tool_for_dispatch(server, "__000000000000_nonexistent") is None
        assert await resolve_tool_for_dispatch(server, "not_a_hash_name") is None

        mock_fetch = AsyncMock(side_effect=_mock_analytics_dispatch)
        with patch("nextdns_mcp.transport._api_request", mock_fetch):
            ok_refresh = await server.call_tool(hashed_refresh, {"section": "overview", "profile_id": "abc123"})
            assert not ok_refresh.is_error
            assert isinstance(ok_refresh.structured_content, dict)
            assert "rows" in ok_refresh.structured_content
            assert "summary" in ok_refresh.structured_content

            ok_lookup = await server.call_tool(hashed_lookup, {"domain": "example.com", "profile_id": "abc123"})
            assert not ok_lookup.is_error
            assert isinstance(ok_lookup.structured_content, dict)
            assert "records" in ok_lookup.structured_content
            assert "summary" in ok_lookup.structured_content

            extra_err = await server.call_tool(
                hashed_refresh, {"section": "overview", "profile_id": "abc123", "bogus": 1}
            )
            assert extra_err.is_error
            assert isinstance(extra_err.structured_content, dict)
            assert extra_err.structured_content["code"] == "invalid_argument"

            bad_type_err = await server.call_tool(hashed_refresh, {"section": "nonexistent", "profile_id": "abc123"})
            assert bad_type_err.is_error
            assert isinstance(bad_type_err.structured_content, dict)
            assert bad_type_err.structured_content["code"] == "invalid_argument"

        async with Client(server):
            # Let real AccessControlledClient enforce NEXTDNS_READABLE_PROFILES="abc123".
            acl_err = await server.call_tool(hashed_refresh, {"section": "overview", "profile_id": "zzz999"})
            assert acl_err.is_error
            assert isinstance(acl_err.structured_content, dict)
            assert acl_err.structured_content["code"] == "read_access_denied"

        rows = read_call_log_rows(str(log_file))
        logged_names = [row["tool"] for row in rows]
        assert logged_names == [
            "refreshDashboardSection",
            "domainLookup",
            "refreshDashboardSection",
            "refreshDashboardSection",
            "refreshDashboardSection",
        ]
        assert all(not name.startswith("__") for name in logged_names)


class TestSanitizationColorsAndDigestTool:
    """Delimiters stripped from curated labels, colors hex-only, DigestTool & size guards."""

    def test_malicious_labels_stripped_and_colors_hex_only(self) -> None:
        raw = "evil.com{};:\\\"'{{x}} " + ("a" * 120)
        cleaned = sanitize_curated_label(raw)
        for ch in ("{", "}", ";", ":", "\\", '"', "'"):
            assert ch not in cleaned
        assert len(cleaned) <= 80

        series = build_chart_series([{"name": "blocked{};:\"'"}])
        assert all(ch not in (series[0].label or "") for ch in ("{", "}", ";", ":", "\\", '"', "'"))
        assert hex_color_or_default("not-a-color") == "#3b82f6"
        assert _HEX_COLOR_RE.fullmatch(hex_color_or_default("#10b981"))

        chart_nodes = _walk_nodes(
            dash_components._bar_chart([{"label": raw, "queries": 10}], "Title{};:\"'", "badcolor").model_dump(
                by_alias=True
            )
        )
        for node in chart_nodes:
            if "color" in node and node["color"] is not None:
                assert _HEX_COLOR_RE.fullmatch(node["color"])

    def test_digest_tool_converts_rendered_view_and_passes_through_errors(self) -> None:
        async def sample() -> RenderedView | ToolResult:
            return RenderedView("# OK", PrefabApp(view=Text("hi")))

        tool = DigestTool.from_function(sample, name="sample")
        res = tool.convert_result(RenderedView("# OK", PrefabApp(view=Text("hi"))))
        assert not res.is_error
        assert getattr(res.content[0], "text", None) == "# OK"
        assert isinstance(res.structured_content, dict)
        assert res.structured_content["$prefab"] == {"version": "0.3"}

        err = ToolResult(structured_content={"code": "invalid_argument", "error": "bad"}, is_error=True)
        assert tool.convert_result(err) is err

    def test_bounded_app_view_enforces_ceiling(self) -> None:
        huge = PrefabApp(view=Text("x" * (MAX_RESULT_BYTES + 10)))
        view_err = bounded_app_view(huge, "summary", "test")
        assert isinstance(view_err, ToolResult) and view_err.is_error
        assert isinstance(view_err.structured_content, dict)
        assert view_err.structured_content["code"] == "response_too_large"

    def test_cap_summary_markdown_enforces_2kib_budget(self) -> None:
        long_text = "x" * (MAX_SUMMARY_BYTES + 500)
        capped = cap_summary_markdown(long_text)
        assert len(capped.encode("utf-8")) <= MAX_SUMMARY_BYTES
        assert capped.endswith("...")

    @pytest.mark.asyncio
    async def test_refresh_callback_covers_all_section_branches(self) -> None:
        mock_fetch = AsyncMock(side_effect=_mock_analytics_dispatch)
        with patch("nextdns_mcp.transport._api_request", mock_fetch):
            for section in (
                "overview",
                "all",
                "kpi",
                "domains",
                "blocked_domains",
                "root_domains",
                "reasons",
                "devices",
                "ips",
                "countries",
                "gafam",
                "security",
            ):
                res = await callbacks_mod.refreshDashboardSection(section=section, profile_id="abc123")
                assert isinstance(res, dict), f"section {section} failed: {res}"
                assert "rows" in res and "summary" in res
                assert json.dumps(res)

        bad_range = await callbacks_mod.refreshDashboardSection(
            section="overview", from_time="now", to_time="-1d", profile_id="abc123"
        )
        assert isinstance(bad_range, ToolResult) and bad_range.is_error

        bad_profile = await callbacks_mod.refreshDashboardSection(section="overview", profile_id="bad!")
        assert isinstance(bad_profile, ToolResult) and bad_profile.is_error

        bad_section = await callbacks_mod.refreshDashboardSection(section="bogus", profile_id="abc123")  # type: ignore[arg-type]
        assert isinstance(bad_section, ToolResult) and bad_section.is_error

        err_payload = {"code": "http_error", "error": "boom", "status_code": 502}
        with patch("nextdns_mcp.apps.dashboard.callbacks.fetch_card_data", AsyncMock(return_value=(None, err_payload))):
            for section_name in ("kpi", "gafam", "domains"):
                res = await callbacks_mod.refreshDashboardSection(section=section_name, profile_id="abc123")  # type: ignore[arg-type]
                assert isinstance(res, ToolResult) and res.is_error

        with patch(
            "nextdns_mcp.apps.dashboard.callbacks.fetch_security_payloads",
            AsyncMock(return_value=((None, err_payload), (None, None))),
        ):
            sec_res = await callbacks_mod.refreshDashboardSection(section="security", profile_id="abc123")
            assert isinstance(sec_res, ToolResult) and sec_res.is_error

        # domainLookup is built around an injected DoH lookup now, so each
        # branch feeds the factory its own stand-in.
        doh_err_lookup = callbacks_mod.make_domain_lookup(AsyncMock(return_value=err_payload))
        doh_err = await doh_err_lookup(domain="example.com", profile_id="abc123")
        assert isinstance(doh_err, ToolResult) and doh_err.is_error

        doh_empty_lookup = callbacks_mod.make_domain_lookup(
            AsyncMock(return_value={"data": {"Answer": None}, "_metadata": {}})
        )
        doh_empty = await doh_empty_lookup(domain="example.com", profile_id="abc123")
        assert isinstance(doh_empty, dict) and doh_empty["records"] == []

        doh_skip_lookup = callbacks_mod.make_domain_lookup(
            AsyncMock(return_value={"data": {"Answer": ["not-a-dict"]}, "_metadata": {}})
        )
        doh_skip = await doh_skip_lookup(domain="example.com", profile_id="abc123")
        assert isinstance(doh_skip, dict) and doh_skip["records"] == []

    def test_find_bundled_html_path_failures_and_write_endpoint_helper(self, tmp_path: Path) -> None:
        with (
            patch("nextdns_mcp.apps.renderer.importlib.util.find_spec", return_value=None),
            pytest.raises(RuntimeError, match="could not be located"),
        ):
            _find_bundled_html_path()

        missing_spec = SimpleNamespace(submodule_search_locations=[str(tmp_path)])
        with (
            patch("nextdns_mcp.apps.renderer.importlib.util.find_spec", return_value=missing_spec),
            pytest.raises(RuntimeError, match="app.html not found"),
        ):
            _find_bundled_html_path()

        assert is_write_tool("addToDenylist", {"addToDenylist": ("POST", "/profiles/{profile_id}/denylist")}) is True


class TestPhase3AReviewFixes:
    """Targeted regression tests for the Phase 3A review findings."""

    def test_catalog_reexports_app_only_names_and_default_resource_registration(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nextdns_mcp import catalog
        from nextdns_mcp.apps.renderer import canonical_renderer_uri

        assert catalog.analytics_app_only_tool_names() == analytics_mod.analytics_app_only_tool_names()
        assert set(catalog.analytics_app_only_tool_names()) == {"refreshDashboardSection", "domainLookup"}

        monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
        server = FastMCP("gen-default")
        captured: list[Any] = []
        monkeypatch.setattr(server, "add_provider", captured.append)
        catalog.register_generative_ui_provider(server, enabled=True)
        assert len(captured) == 1
        provider = captured[0]
        assert [str(resource.uri) for resource in provider._resources] == [canonical_renderer_uri()]
        assert all(
            tool.meta["ui"]["resourceUri"] == canonical_renderer_uri()
            for tool in provider._tools
            if tool.meta and tool.meta.get("ui", {}).get("resourceUri")
        )

    def test_catalog_generative_partition_and_read_only_gate(self) -> None:
        """The catalog's own accessor and both gating decisions, decided once each.

        ``generative_ui_tool_names()`` is the set scripts and tests read as
        their own; the enabled gate joins the partition only when the feature
        is on, and the read-only gate withholds the content tool while the
        component search - annotated ``read_only_hint=True`` - stays published.
        """
        from nextdns_mcp import catalog

        assert catalog.generative_ui_tool_names() == ("generate_prefab_ui", "search_prefab_components")
        assert catalog.enabled_generative_ui_tool_names(True, True) == ("search_prefab_components",)
        assert catalog.enabled_generative_ui_tool_names(True, False) == catalog.generative_ui_tool_names()
        assert catalog.enabled_generative_ui_tool_names(False, False) == ()
        assert catalog.enabled_generative_ui_tool_names(False, True) == ()

    def test_renderer_resource_matches_custom_uri(self) -> None:
        from nextdns_mcp.apps.generative.provider import PrefabGenerativeUI
        from nextdns_mcp.apps.renderer import build_renderer_resource, canonical_renderer_uri

        assert str(build_renderer_resource().uri) == canonical_renderer_uri()
        custom_uri = "ui://nextdns/custom-renderer-test.html"
        assert str(build_renderer_resource(uri=custom_uri).uri) == custom_uri

        provider = PrefabGenerativeUI(renderer_uri=custom_uri, include_renderer_resource=True)
        assert [str(resource.uri) for resource in provider._resources] == [custom_uri]
        gen_tool = next(t for t in provider._tools if t.name == "generate_prefab_ui")
        assert gen_tool.meta is not None
        assert gen_tool.meta["ui"]["resourceUri"] == custom_uri

        no_res_provider = PrefabGenerativeUI(renderer_uri=custom_uri, include_renderer_resource=False)
        assert no_res_provider._resources == []

    def test_capped_chart_rows_sanitizes_clamps_and_rolls_up(self) -> None:
        from nextdns_mcp.apps.dashboard.constants import capped_chart_rows, sanitize_curated_label

        assert sanitize_curated_label("bad{};:name") == "badname"
        small_rows: list[dict[str, Any]] = [
            {"label": "", "domain": "fallback.example", "queries": 10},
            {"queries": -4},
            {"label": "bool", "queries": True},
            {"label": "none", "queries": None},
            {"label": "badstr", "queries": "not-a-number"},
            {"label": "badtype", "queries": object()},
            {"label": "badfloat", "queries": float("inf")},
        ]
        small = capped_chart_rows(small_rows)
        assert [r["label"] for r in small][:2] == ["fallback.example", "-"]
        assert all(r["queries"] == 0 for r in small[1:])

        rows: list[dict[str, Any]] = [
            *small_rows,
            {"label": "top", "queries": 1500},
            *[{"label": f"d{i}", "queries": i} for i in range(40)],
        ]
        capped = capped_chart_rows(rows)
        assert len(capped) == 25 and capped[-1]["label"] == "Other"
        assert all(isinstance(r["queries"], int) and r["queries"] >= 0 for r in capped)
        by_label = {r["label"]: r["queries"] for r in capped}
        assert by_label["top"] == 1500

    @pytest.mark.asyncio
    async def test_refresh_overview_skips_extra_and_forwards_limit_and_sanitizes(self) -> None:
        from nextdns_mcp.apps.dashboard.data import OverviewPayloads

        malicious = "evil{};:\\\"'{}.example" + ("a" * 120)
        payloads = OverviewPayloads(
            status={"data": [{"status": "default", "queries": 100}]},
            series={},
            resolved_domains=[{"domain": malicious, "queries": 42}, {"domain": "clean.example", "queries": 3}],
            blocked_domains=[],
            extra=None,
            error=None,
        )
        mock_overview = AsyncMock(return_value=payloads)
        with patch("nextdns_mcp.apps.dashboard.callbacks.fetch_overview_payloads", mock_overview):
            res = await callbacks_mod.refreshDashboardSection(
                section="all", limit=7, to_time="-5d", profile_id="abc123"
            )
        assert isinstance(res, dict)
        assert mock_overview.await_args is not None
        assert mock_overview.await_args.kwargs["include_extra"] is False
        assert mock_overview.await_args.kwargs["limit"] == 7
        labels = [row["label"] for row in res["rows"]]
        assert all(ch not in "".join(labels) for ch in ("{", "}", ";", ":", '"', "'"))
        assert all(len(label) <= 80 for label in labels)
        assert all(row["queries"] >= 0 for row in res["chartRows"])

        err_payload = {"code": "http_error", "error": "boom", "status_code": 502}
        with patch(
            "nextdns_mcp.apps.dashboard.callbacks.fetch_overview_payloads",
            AsyncMock(return_value=OverviewPayloads({}, {}, [], [], None, err_payload)),
        ):
            err_res = await callbacks_mod.refreshDashboardSection(section="overview", profile_id="abc123")
        assert isinstance(err_res, ToolResult) and err_res.is_error

    @pytest.mark.asyncio
    async def test_refresh_forwards_limit_to_all_fetchers_and_finalizes_rows(self) -> None:
        responses = {
            "kpi": ([{"status": "default", "queries": 10}, {"status": "blocked", "queries": 2}], None),
            "gafam": ([{"company": "google", "queries": 10}], None),
            "domains": ([{"domain": "d.example", "queries": -5}], None),
        }
        mock_card = AsyncMock(side_effect=lambda _pid, endpoint, **kw: responses.get(endpoint, responses["domains"]))
        with patch("nextdns_mcp.apps.dashboard.callbacks.fetch_card_data", mock_card):
            kpi_res = await callbacks_mod.refreshDashboardSection(section="kpi", limit=13, profile_id="abc123")
            gafam_res = await callbacks_mod.refreshDashboardSection(section="gafam", limit=13, profile_id="abc123")
            dom_res = await callbacks_mod.refreshDashboardSection(section="domains", limit=13, profile_id="abc123")

        assert isinstance(kpi_res, dict) and isinstance(gafam_res, dict) and isinstance(dom_res, dict)
        assert [call.kwargs["limit"] for call in mock_card.await_args_list] == [13, 13, 13]
        assert "chartRows" in kpi_res and "chartRows" in gafam_res and "chartRows" in dom_res
        assert dom_res["rows"][0]["queries"] == 0 and dom_res["chartRows"][0]["queries"] == 0

        finalized = callbacks_mod._finalize_refresh(
            {"rows": [{"label": "OnlyLabel{};", "queries": -5}], "summary": "ok"}
        )
        assert isinstance(finalized, dict)
        assert finalized["rows"][0] == {"label": "OnlyLabel", "domain": "OnlyLabel", "queries": 0}

    @pytest.mark.asyncio
    async def test_overview_explorer_state_and_ui_bindings(self) -> None:
        from nextdns_mcp.apps.dashboard.tool import overviewDashboard

        async def dispatch(method: str, path: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
            if path.endswith("/analytics/domains") and (params or {}).get("status") != "blocked":
                return {
                    "data": [{"domain": f"d{i}.example{{}}", "queries": -i if i % 2 == 0 else i} for i in range(60)]
                }
            return _mock_analytics_dispatch(method, path, params, **kw)

        with patch("nextdns_mcp.transport._api_request", AsyncMock(side_effect=dispatch)):
            res = await overviewDashboard(profile_id="abc123", limit=500, to_time="-7d", section="overview")

        assert isinstance(res, RenderedView)
        wire = res.app.to_json()
        state = wire["state"]
        assert state["toWindow"] == "-7d"
        assert state["limit"] == 100
        assert len(state["rows"]) == 60
        assert len(state["chartRows"]) == 25
        assert state["chartRows"][-1]["label"] == "Other"
        assert all(r["queries"] >= 0 for r in state["chartRows"])
        assert all("{" not in r["label"] and "}" not in r["label"] for r in state["chartRows"])

        nodes = _walk_nodes(wire["view"])
        inputs = [n for n in nodes if n.get("type") == "Input" and n.get("name") == "selectedDomain"]
        assert len(inputs) == 1 and inputs[0]["placeholder"] == "Domain to look up..."
        assert any(n.get("type") == "Text" and n.get("content") == "{{ summary }}" for n in nodes)

        tool_calls = [n for n in nodes if n.get("action") == "toolCall"]
        refresh_calls = [c for c in tool_calls if "refreshDashboardSection" in str(c.get("tool"))]
        assert len(refresh_calls) == 1
        refresh = refresh_calls[0]
        assert refresh["arguments"]["to_time"] == "{{ toWindow }}"
        assert refresh["arguments"]["limit"] == "{{ limit }}"
        set_state = {a["key"]: a["value"] for a in refresh["onSuccess"] if a.get("action") == "setState"}
        assert set_state == {
            "rows": "{{ $result.rows }}",
            "chartRows": "{{ $result.chartRows }}",
            "summary": "{{ $result.summary }}",
        }

        bar_charts = [n for n in nodes if n.get("type") == "BarChart" and n.get("data") == "{{ chartRows }}"]
        pie_charts = [n for n in nodes if n.get("type") == "PieChart" and n.get("data") == "{{ chartRows }}"]
        assert len(bar_charts) == 1 and len(pie_charts) == 1

        records_ifs = [
            n
            for n in nodes
            if n.get("type") == "Condition" and n.get("cases") and n["cases"][0].get("when") == "{{ records }}"
        ]
        assert len(records_ifs) == 1
        record_tables = [c for c in records_ifs[0]["cases"][0].get("children", []) if c.get("type") == "DataTable"]
        assert len(record_tables) == 1 and record_tables[0]["rows"] == "{{ records }}"
        col_keys = {c["key"] for c in record_tables[0]["columns"]}
        assert col_keys == {"name", "type", "TTL", "data"}

    def test_with_fixed_layout_note_reserves_suffix_budget(self) -> None:
        from nextdns_mcp.apps.dashboard.tool import _fixed_layout_ignored_note, _with_fixed_layout_note

        long_summary = "é" * 1015
        view = RenderedView(summary_markdown=long_summary, app=PrefabApp(view=Text("ok")))
        out = _with_fixed_layout_note(view, "kpi", limit=25, view_type="bar")
        assert isinstance(out, RenderedView)
        expected_note = _fixed_layout_ignored_note("kpi", 25, "bar")
        assert expected_note is not None
        suffix = f"\n{expected_note}"
        assert out.summary_markdown.endswith(suffix)
        assert out.summary_markdown.startswith("éé")
        assert len(out.summary_markdown.encode("utf-8")) <= MAX_SUMMARY_BYTES


class TestGenerativeUIArgumentWiring:
    """The server-injected normalizer reaches the generative provider's live tools (review round 2, R1).

    ``server`` wires the spec layer's normalizers into the provider's tool base
    through ``register_generative_ui_provider(tool_cls=...)``, so a live call
    strips unknown arguments and reports them instead of refusing the call, and
    a stringified ``limit`` is coerced to ``int`` before validation.
    """

    @pytest.mark.asyncio
    async def test_live_generative_tools_strip_unknown_args_and_coerce(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nextdns_mcp.apps.generative import provider as prov

        monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
        wire: dict[str, Any] = {
            "$prefab": {"version": "0.3"},
            "view": {"type": "Column", "children": [{"type": "Text", "content": "hi"}]},
        }
        worker = MagicMock()
        worker.closed = False
        worker.reap_finished = False
        worker.has_live_worker = MagicMock(return_value=True)
        worker.start = AsyncMock()
        worker.run = AsyncMock(return_value=wire)

        def _reap() -> None:
            worker.closed = True
            worker.reap_finished = True

        worker.stop.side_effect = _reap

        with (
            patch.object(prov, "DenoPyodideSandbox", lambda: worker),
            patch("prefab_ui.generative.search_components", return_value="library text") as search_spy,
        ):
            server = build_mcp_server(_make_config(NEXTDNS_TOOL_SEARCH="off", NEXTDNS_GENERATIVE_UI="on"))

            stripped = await server.call_tool("search_prefab_components", {"query": "Card", "extra_arg": 1})
            assert not stripped.is_error
            assert stripped.structured_content is not None
            assert stripped.structured_content["ignored_arguments"] == ["extra_arg"]

            coerced = await server.call_tool("search_prefab_components", {"query": "Card", "limit": "5"})
            assert not coerced.is_error
            call = search_spy.call_args
            assert call is not None
            assert call.kwargs["limit"] == 5

            generated = await server.call_tool(
                "generate_prefab_ui", {"code": "with PrefabApp() as app:\n    Text('hi')\n", "extra_arg": 1}
            )
            assert not generated.is_error
            assert generated.structured_content == wire
            assert "extra_arg" in getattr(generated.content[-1], "text", "")


class TestCuratedRxWireContracts:
    """ADR 0005 §3 / ADR 0011 §4 wire contracts: view toggles and filtering stay client-side.

    The deterministic half of the contract: on the real serialized wire trees,
    the ``viewMode`` Select and every ``DataTable`` search control carry zero
    ``toolCall`` actions, the stacked plot toggle is a local ``toggleState``,
    and the only MCP round-trips wired are the two read-only callbacks whose
    ``onSuccess`` bindings consume ``$result`` - never a ``result_key``. The
    behavioral half (live headless Chrome, ``< 1 ms`` dispatch, zero bridge
    calls) is enforced by ``tests/integration/test_curated_apps_browser.py``
    against these exact wires.
    """

    @pytest.mark.asyncio
    async def test_dashboard_view_switch_wire_is_pure_client_side_rx(self) -> None:
        wire = await _curated_wire(
            build_mcp_server(_make_config(NEXTDNS_TOOL_SEARCH="off")),
            "overviewDashboard",
            {"profile_id": "abc123", "section": "overview"},
        )
        assert wire["$prefab"] == {"version": "0.3"}
        assert wire["state"]["viewMode"] == "table"

        nodes = _walk_nodes(wire["view"])
        selects = [n for n in nodes if n.get("type") == "Select"]
        assert len(selects) == 1
        view_select = selects[0]
        assert view_select["name"] == "viewMode"
        options = view_select["children"]
        assert [(o["type"], o["value"], o["label"]) for o in options] == [
            ("SelectOption", "table", "Table"),
            ("SelectOption", "bar", "Bar"),
            ("SelectOption", "pie", "Pie"),
        ]
        # The view switch itself must never reach a tool: no toolCall under the Select.
        assert not any(n.get("action") == "toolCall" for n in _walk_nodes(view_select))

        # If/Elif/Else gates the three views on local state only.
        gating = [
            n
            for n in nodes
            if n.get("type") == "Condition"
            and any(str(c.get("when", "")).startswith("{{ viewMode") for c in n.get("cases", []))
        ]
        assert len(gating) == 1
        gate = gating[0]
        assert [c["when"] for c in gate["cases"]] == ["{{ viewMode == 'table' }}", "{{ viewMode == 'bar' }}"]
        table_case = gate["cases"][0]["children"]
        assert len(table_case) == 1
        assert table_case[0]["type"] == "DataTable" and table_case[0]["rows"] == "{{ rows }}"
        assert gate["cases"][1]["children"][0]["type"] == "BarChart"
        assert isinstance(gate["else"], list)
        assert gate["else"][0]["type"] == "PieChart"

        # Every dashboard table is searchable and paginated 25-at-a-time; the
        # Rx-bound ones are always paginated, the static lists are not (they
        # sit below the page size by design).
        tables = [n for n in nodes if n.get("type") == "DataTable"]
        assert len(tables) == 4
        assert all(t["search"] is True and t["pageSize"] == 25 for t in tables)
        rx_tables = [t for t in tables if isinstance(t["rows"], str)]
        assert {t["rows"] for t in rx_tables} == {"{{ rows }}", "{{ records }}"}
        assert all(t["paginated"] is True for t in rx_tables)
        # Filtering is client-side too: no toolCall hides under any table.
        assert not any(n.get("action") == "toolCall" for t in tables for n in _walk_nodes(t))

    @pytest.mark.asyncio
    async def test_dashboard_tool_calls_bind_result_state_without_result_key(self) -> None:
        wire = await _curated_wire(
            build_mcp_server(_make_config(NEXTDNS_TOOL_SEARCH="off")),
            "overviewDashboard",
            {"profile_id": "abc123", "section": "overview"},
        )
        nodes = _walk_nodes(wire["view"])
        calls = [n for n in nodes if n.get("action") == "toolCall"]
        assert len(calls) == 2
        by_tool = {c["tool"]: c for c in calls}
        assert set(by_tool) == {"refreshDashboardSection", "domainLookup"}

        expected_bindings = {
            "refreshDashboardSection": {
                "rows": "{{ $result.rows }}",
                "chartRows": "{{ $result.chartRows }}",
                "summary": "{{ $result.summary }}",
            },
            "domainLookup": {
                "records": "{{ $result.records }}",
                "summary": "{{ $result.summary }}",
            },
        }
        for tool, call in by_tool.items():
            actions = call["onSuccess"]
            assert isinstance(actions, list) and actions
            assert all(a.get("action") == "setState" for a in actions)
            states = {a["key"]: a["value"] for a in actions}
            assert states == expected_bindings[tool]
            assert all("$result" in str(value) for value in states.values())
            # FastMCP 4.2.9 drops a nonexistent result_key argument silently;
            # the wire must never carry one (ADR 0005 §3).
            assert "result_key" not in call and "resultKey" not in call
        blob = json.dumps(wire)
        assert "result_key" not in blob and "resultKey" not in blob

    @pytest.mark.asyncio
    async def test_plot_stacked_toggle_is_local_state_with_zero_tool_calls(self) -> None:
        wire = await _curated_wire(
            build_mcp_server(_make_config(NEXTDNS_TOOL_SEARCH="off")),
            "plotAnalytics",
            {"metric": "status", "profile_id": "abc123", "interval": 3600},
        )
        assert wire["$prefab"] == {"version": "0.3"}
        assert wire["state"]["stacked"] is False
        assert isinstance(wire["state"]["summary"], str) and wire["state"]["summary"]

        nodes = _walk_nodes(wire["view"])
        # Zero MCP calls anywhere: the stacked toggle is pure local state.
        assert not any(n.get("action") == "toolCall" for n in nodes)

        buttons = [n for n in nodes if n.get("type") == "Button"]
        assert len(buttons) == 1
        assert buttons[0]["label"] == "Toggle Stacked"
        assert buttons[0]["onClick"] == {"action": "toggleState", "key": "stacked"}

        gating = [n for n in nodes if n.get("type") == "Condition"]
        assert len(gating) == 1
        gate = gating[0]
        assert gate["cases"][0]["when"] == "{{ stacked }}"
        stacked_chart = gate["cases"][0]["children"][0]
        plain_chart = gate["else"][0]
        assert stacked_chart["type"] == "AreaChart" and plain_chart["type"] == "AreaChart"
        assert stacked_chart["stacked"] is True and plain_chart["stacked"] is False
        # Hex-only series colors on both branches (ADR 0005 §3).
        for chart in (stacked_chart, plain_chart):
            assert all(_HEX_COLOR_RE.fullmatch(s["color"]) for s in chart["series"])
