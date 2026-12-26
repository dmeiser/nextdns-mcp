"""The MCP ``initialize`` instructions describe the surface truthfully (ADR 0003 §6).

SPDX-License-Identifier: MIT
"""

import pytest
from fastmcp import Client

from nextdns_mcp import usage
from nextdns_mcp.catalog import composite_tool_names
from nextdns_mcp.config import ServerConfig
from nextdns_mcp.server import build_mcp_server, published_tool_names
from nextdns_mcp.spec.loader import spec_tool_names
from nextdns_mcp.usage import server_instructions


class TestInstructionsBaseContract:
    @pytest.mark.parametrize("mode", ["off", "bm25"])
    def test_naming_roles_and_error_shape(self, mode: str) -> None:
        text = server_instructions(mode)
        assert "operationId" in text
        assert "one tool per endpoint" in text
        assert "no operation to choose" in text
        for role_tool in ("overviewDashboard", "plotAnalytics", "dohLookup"):
            assert f"`{role_tool}`" in text
        assert "error `code`" in text
        assert "`hint`" in text
        assert "profile_id" in text

    def test_off_mode_omits_disclosure_block(self) -> None:
        text = server_instructions("off", ["getProfile", "addToDenylist"])
        assert "search_tools" not in text
        assert "call_tool" not in text
        assert "disclosure" not in text.lower()

    def test_base_block_pins_replace_tool_guidance(self) -> None:
        """Whole-list replacement points at the replace* (PUT) tools in both modes.

        The live Lightning step ``lists.privacy_natives.replace`` stalled on this;
        the sentence sits in the base block so it holds without naming the
        disclosure tools, keeping ``test_off_mode_omits_disclosure_block`` green.
        """
        for mode in ("off", "bm25"):
            text = server_instructions(mode)
            assert "use the matching replace* tool (PUT) rather than add*/remove*" in text

    def test_catalog_threshold_constant_removed(self) -> None:
        assert not hasattr(usage, "ADVERTISE_CATALOG_MAX_TOOLS")

    @pytest.mark.parametrize("mode", ["off", "bm25"])
    def test_visual_tools_are_marked_ui_only(self, mode: str) -> None:
        """Both modes say the two always-visible tools render UI, never raw data."""
        text = server_instructions(mode)
        assert "visual UI tools ONLY" in text
        assert "never raw analytics JSON or profile" in text
        assert "configuration" in text


class TestInstructionsUnderBm25:
    @pytest.mark.parametrize("count", [0, 4, 81, 1000])
    def test_never_lists_catalog_or_claims_guessing_fails(self, count: int) -> None:
        names = [f"tool{i}" for i in range(count)]
        text = server_instructions("bm25", names)
        assert "tool0" not in text
        assert "getDenylist" not in text
        assert "Guessing tool names will fail" not in text
        assert "guessing" not in text.lower()
        assert "must first call" not in text.lower()
        assert "always search first" not in text.lower()

    def test_describes_listed_tools_search_and_direct_exact_calls(self) -> None:
        text = server_instructions("bm25")
        for name in ("overviewDashboard", "plotAnalytics", "search_tools", "call_tool"):
            assert f"`{name}`" in text
        assert "`inputSchema`" in text
        assert "listed directly" in text
        assert "exact tool name" in text
        assert "pass it to `call_tool` directly" in text

    def test_routes_raw_analytics_and_settings_away_from_the_visual_tools(self) -> None:
        """Raw analytics JSON and settings reads/writes go through search_tools, not the UI tools.

        Live E2E runs with Nemotron 3.5 Lightning kept calling the always-visible
        ``plotAnalytics``/``overviewDashboard`` for raw analytics and
        ``getSecuritySettings``; the instructions now name that route explicitly.
        """
        text = server_instructions("bm25")
        assert "never call `overviewDashboard` or `plotAnalytics`" in text
        assert "`search_tools` to discover the exact" in text
        assert "`getAnalytics*`" in text
        assert "`getAnalytics*Series`" in text
        assert "`get*Settings`" in text
        assert "invoke it via `call_tool`" in text
        assert "security settings" in text

    @pytest.mark.asyncio
    async def test_real_server_initialize_carries_matching_instructions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        shipped = published_tool_names()
        assert len(shipped) == 81

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        bm25_server = build_mcp_server(ServerConfig.from_env())
        async with Client(bm25_server) as client:
            instructions = client.instructions or ""
            assert instructions == server_instructions("bm25")
            assert "`search_tools`" in instructions
            examples = {"getAllowlist", "addToDenylist", "getAnalyticsDevices"}
            for name in spec_tool_names():
                if name not in examples:
                    assert f"`{name}`" not in instructions

        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        off_server = build_mcp_server(ServerConfig.from_env())
        async with Client(off_server) as client:
            assert client.instructions == server_instructions("off")
            assert "search_tools" not in (client.instructions or "")

    def test_shipped_catalog_still_has_81_tools(self) -> None:
        assert len([*spec_tool_names(), *composite_tool_names()]) == 81

    def test_no_client_names_or_profile_ids_in_instructions(self) -> None:
        for mode in ("off", "bm25"):
            blob = server_instructions(mode, ["abc123profile"]).casefold()
            assert "abc123" not in blob
            for marker in ("claude", "opencode", "code mode", "you should"):
                assert marker not in blob
