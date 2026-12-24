"""Behavioral contract tests for stock BM25 progressive disclosure (ADR 0003).

Drives real ``server.call_tool`` calls, MCP wire ``Client`` calls, and direct
middleware/serializer calls. Never greps or walks source trees.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.middleware import CallNext, MiddlewareContext
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import CallToolRequestParams

from nextdns_mcp.call_log import CallLogMiddleware
from nextdns_mcp.config import ConfigurationError, ServerConfig, get_tool_search_mode
from nextdns_mcp.constants import SYNTHETIC_TOOL_NAMES
from nextdns_mcp.disclosure import (
    CallToolShapeMiddleware,
    build_search_transform,
    compact_serializer,
)
from nextdns_mcp.server import build_mcp_server
from nextdns_mcp.server_factory import create_mcp_server

EXPECTED_BM25_TOOLS = {"overviewDashboard", "plotAnalytics", "search_tools", "call_tool"}


def _make_config(environ: dict[str, str]) -> ServerConfig:
    return ServerConfig(environ, False)


def _config_with(tmp_path: Path | None = None, mode: str = "bm25", call_log: bool = False) -> ServerConfig:
    env: dict[str, str] = {
        "NEXTDNS_API_KEY": "sk-test",
        "NEXTDNS_TOOL_SEARCH": mode,
        "NEXTDNS_GENERATIVE_UI": "off",
    }
    if call_log and tmp_path is not None:
        env["NEXTDNS_CALL_LOG"] = str(tmp_path / "calls.jsonl")
    return _make_config(env)


def _register_echo_tools(server: FastMCP) -> None:
    @server.tool
    def echoTarget(profile_id: str, limit: int = 5, from_time: str | None = None) -> dict[str, Any]:
        """Echo target arguments for shape tests."""
        out: dict[str, Any] = {"profile_id": profile_id, "limit": limit}
        if from_time is not None:
            out["from_time"] = from_time
        return out

    @server.tool(meta={"ui": {"visibility": ["app"]}})
    def appOnlySecretCallback(value: str) -> dict[str, str]:
        """Hidden app-only secretcallbacktool target."""
        return {"value": value}


class TestConfigAndWiring:
    @pytest.mark.parametrize("value", ["bm25", "off"])
    def test_accepted_modes(self, value: str) -> None:
        cfg = _config_with(mode=value)
        assert cfg.tool_search_mode == value

    def test_default_mode_is_bm25(self) -> None:
        cfg = _make_config({"NEXTDNS_API_KEY": "sk-test"})
        assert cfg.tool_search_mode == "bm25"

    @pytest.mark.parametrize("value", ["semantic", "regex", "true", "1"])
    def test_invalid_mode_raises_configuration_error(self, value: str) -> None:
        with pytest.raises(ConfigurationError):
            get_tool_search_mode({"NEXTDNS_TOOL_SEARCH": value})
        with pytest.raises(ConfigurationError):
            create_mcp_server(config=_make_config({"NEXTDNS_API_KEY": "sk-test", "NEXTDNS_TOOL_SEARCH": value}))

    def test_bm25_middleware_order_and_transform(self, tmp_path: Path) -> None:
        server = create_mcp_server(config=_config_with(tmp_path, "bm25", call_log=True))
        kinds = [type(m) for m in server.middleware]
        assert kinds.index(CallToolShapeMiddleware) < kinds.index(CallLogMiddleware)
        transform_types = [type(t) for t in server.transforms]
        assert BM25SearchTransform in transform_types

    def test_off_mode_mounts_no_search_transform_or_shape_middleware(self, tmp_path: Path) -> None:
        server = create_mcp_server(config=_config_with(tmp_path, "off", call_log=True))
        kinds = [type(m) for m in server.middleware]
        assert CallToolShapeMiddleware not in kinds
        assert CallLogMiddleware in kinds
        assert BM25SearchTransform not in [type(t) for t in server.transforms]

    def test_off_without_call_log_mounts_no_custom_middleware(self, tmp_path: Path) -> None:
        server = create_mcp_server(config=_config_with(tmp_path, "off"))
        assert CallToolShapeMiddleware not in [type(m) for m in server.middleware]
        assert CallLogMiddleware not in [type(m) for m in server.middleware]

    def test_synthetic_tool_names_exported(self) -> None:
        assert sorted(SYNTHETIC_TOOL_NAMES) == ["call_tool", "search_tools"]
        from nextdns_mcp import disclosure

        assert disclosure.SYNTHETIC_TOOL_NAMES is SYNTHETIC_TOOL_NAMES

    def test_build_search_transform_uses_public_config(self) -> None:
        transform = build_search_transform()
        assert isinstance(transform, BM25SearchTransform)
        assert type(transform) is BM25SearchTransform


class TestDisclosureListingsAndSearch:
    @pytest.mark.asyncio
    async def test_bm25_lists_exactly_four_tools_on_wire_and_server(self, mock_api_key: str, monkeypatch: Any) -> None:
        from nextdns_mcp.spec import tools as spec_tools

        async def fake_payload(method: str, url: str, params: Any = None, json_body: Any = None) -> dict[str, Any]:
            return {"data": [{"id": "abc123"}]}

        monkeypatch.setattr(spec_tools, "api_request_payload", fake_payload)
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        server = build_mcp_server(ServerConfig.from_env())

        listed_direct = await server.list_tools()
        assert {t.name for t in listed_direct} == EXPECTED_BM25_TOOLS

        async with Client(server) as client:
            listed = await client.list_tools()
            assert {t.name for t in listed} == EXPECTED_BM25_TOOLS

            direct_call = await server.call_tool("listProfiles", {})
            assert direct_call.structured_content == {"data": [{"id": "abc123"}]}

            proxied = await client.call_tool(
                "call_tool", {"name": "listProfiles", "arguments": {}}, raise_on_error=False
            )
            assert proxied.structured_content == {"data": [{"id": "abc123"}]}

    @pytest.mark.asyncio
    async def test_off_lists_every_real_tool_and_no_synthetic_pair(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        server = build_mcp_server(ServerConfig.from_env())
        async with Client(server) as client:
            names = {t.name for t in await client.list_tools()}
        assert len(names) == 83
        assert {"refreshDashboardSection", "domainLookup"} <= names
        assert "search_tools" not in names and "call_tool" not in names

    @pytest.mark.asyncio
    async def test_app_only_tools_excluded_from_search_and_catalog_still_callable(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        server = create_mcp_server(config=_config_with(mode="bm25"))
        _register_echo_tools(server)

        async with Client(server) as client:
            listed = {t.name for t in await client.list_tools()}
            assert listed == {"search_tools", "call_tool"}

            res = await client.call_tool("search_tools", {"query": "secretcallbacktool appOnlySecretCallback"})
            text = res.content[0].text
            entries = (res.structured_content or {})["result"]
            assert "appOnlySecretCallback" not in text
            assert all("inputSchema" not in entry for entry in entries)
            assert "broader keywords" in json.dumps(entries)

            found = await client.call_tool("search_tools", {"query": "echoTarget profile_id limit"})
            found_names = [e["name"] for e in (found.structured_content or {})["result"]]
            assert "echoTarget" in found_names

    @pytest.mark.asyncio
    async def test_zero_hit_search_under_2kib_and_no_catalog_dump(self) -> None:
        server = build_mcp_server(_config_with(mode="bm25"))
        async with Client(server) as client:
            for query in ("zzzqqqxxxyyy_nonexistent_zzz", "zzzzzzzz"):
                res = await client.call_tool("search_tools", {"query": query})
                text = "".join(getattr(b, "text", "") for b in res.content)
                structured_json = json.dumps(res.structured_content)
                assert len(text.encode("utf-8")) < 2000
                assert len(structured_json.encode("utf-8")) < 2000
                assert "inputSchema" not in text
                blob = text + structured_json
                for term in ("denylist", "analytics series", "rewrite", "security", "dashboard"):
                    assert term in blob
                assert "broader keywords" in blob
                assert "exact" in blob

    @pytest.mark.asyncio
    async def test_normal_search_bounded_and_descriptions_trimmed(self) -> None:
        server = build_mcp_server(_config_with(mode="bm25"))
        async with Client(server) as client:
            for query in ("denylist", "analytics", "profile settings"):
                res = await client.call_tool("search_tools", {"query": query})
                text = "".join(getattr(b, "text", "") for b in res.content)
                assert len(text.encode("utf-8")) <= 8192
                assert len(json.dumps(res.structured_content).encode("utf-8")) <= 8192
                entries = (res.structured_content or {})["result"]
                assert 1 <= len(entries) <= 6
                for entry in entries:
                    assert set(entry) == {"name", "title", "description", "inputSchema"}
                    assert len(entry["description"]) <= 1400
                    assert isinstance(entry["inputSchema"], dict)

    def test_compact_serializer_pure_fallbacks_and_byte_budget(self) -> None:
        no_doc = Tool(name="noDocTool", parameters={"type": "object", "properties": {}}, description=None)
        entries = compact_serializer([no_doc])
        assert entries == [
            {
                "name": "noDocTool",
                "title": "noDocTool",
                "description": "",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]

        titled = Tool(
            name="longDesc",
            title="Custom Title",
            description="d" * 3000,
            parameters={"type": "object", "properties": {"body": {"type": "string"}}},
        )
        tiny = Tool(name="tiny", title="Tiny", description="short", parameters={"type": "object", "properties": {}})
        result = compact_serializer([titled, tiny])
        serialized_bytes = len(json.dumps(result).encode("utf-8"))
        assert serialized_bytes <= 8192
        names = [e["name"] for e in result]
        assert "longDesc" in names and "tiny" in names
        long_entry = next(e for e in result if e["name"] == "longDesc")
        assert len(long_entry["description"]) == 1400
        assert long_entry["title"] == "Custom Title"

        # Pure function: same inputs give equal fresh outputs, and zero-hit returns guidance list.
        again = compact_serializer([titled, tiny])
        assert result == again
        zero = compact_serializer([])
        assert zero == compact_serializer(())
        assert len(json.dumps(zero).encode("utf-8")) < 2048
        assert "denylist" in json.dumps(zero)

    def test_compact_serializer_drops_entries_exceeding_budget(self) -> None:
        giant = Tool(
            name="giantSchema",
            description="d" * 1400,
            parameters={
                "type": "object",
                "properties": {f"k{i}": {"type": "string", "description": "z" * 2000} for i in range(20)},
            },
        )
        result = compact_serializer([giant])
        assert result == []
        assert len(json.dumps(result).encode("utf-8")) <= 8192


class TestCallToolShapeMiddleware:
    @pytest.mark.asyncio
    async def test_passthrough_and_lifting_on_server_call_and_wire(self, monkeypatch: Any) -> None:
        from nextdns_mcp.spec import tools as spec_tools

        async def fake_payload(method: str, url: str, params: Any = None, json_body: Any = None) -> dict[str, Any]:
            return {"data": []}

        monkeypatch.setattr(spec_tools, "api_request_payload", fake_payload)
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = build_mcp_server(_config_with(mode="bm25"))
        _register_echo_tools(server)

        # Direct FastMCP.call_tool (bypasses wire): exact call passes through unchanged.
        direct = await server.call_tool(
            "call_tool", {"name": "echoTarget", "arguments": {"profile_id": "abc123", "limit": 2}}
        )
        assert direct.is_error is False
        assert direct.structured_content == {"profile_id": "abc123", "limit": 2}

        async with Client(server) as client:
            lifted = await client.call_tool(
                "call_tool",
                {"name": "echoTarget", "profile_id": "abc123", "limit": 7},
            )
            assert lifted.is_error is False
            assert lifted.structured_content == {"profile_id": "abc123", "limit": 7}
            assert (lifted.structured_content or {}).get("ignored_arguments") is None

            # Inner arguments win over redundant outer copies; unknown wrapper keys reported.
            mixed = await client.call_tool(
                "call_tool",
                {
                    "name": "echoTarget",
                    "arguments": {"profile_id": "inner12", "limit": 3},
                    "profile_id": "outer12",
                    "unknownWrapperKey": True,
                },
            )
            mixed_sc = mixed.structured_content or {}
            assert mixed_sc["profile_id"] == "inner12"
            assert mixed_sc["limit"] == 3
            assert mixed_sc["ignored_arguments"] == ["profile_id", "unknownWrapperKey"]
            hint = mixed_sc["hint"]
            assert "profile_id is this tool's own parameter" in hint
            assert "not parameters of this tool" in hint

            # Outer from/to aliases on a tool declaring from_time: reported via hint, not applied.
            aliased = await client.call_tool(
                "call_tool",
                {
                    "name": "echoTarget",
                    "arguments": {"profile_id": "abc123"},
                    "from": "24h",
                    "from_time": "1h",
                },
            )
            aliased_sc = aliased.structured_content or {}
            assert aliased_sc["from_time"] == "1h"
            assert aliased_sc["ignored_arguments"] == ["from"]
            assert "from is this tool's `from_time` parameter" in aliased_sc["hint"]

            # arguments omitted entirely with no siblings: middleware shapes to empty dict.
            no_inner = await client.call_tool("call_tool", {"name": "listProfiles"}, raise_on_error=False)
            assert (no_inner.structured_content or {}).get("code") != "invalid_argument"

            # arguments=None explicitly is treated as empty arguments and forwarded to the tool.
            none_inner = await client.call_tool(
                "call_tool", {"name": "echoTarget", "arguments": None}, raise_on_error=False
            )
            assert none_inner.is_error is True
            none_text = "".join(getattr(b, "text", "") for b in none_inner.content)
            assert "profile_id" in none_text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            {"name": [{"name": "addToDenylist"}, {"name": "getDenylist"}], "arguments": {}},
            {"name": [{"name": "getDenylist"}, {"name": "listProfiles"}], "arguments": {}},
            {"name": {"name": "addToDenylist"}, "arguments": {}},
            {"name": None, "arguments": {}},
            {"name": "", "arguments": {}},
            {"name": "   ", "arguments": {}},
            {"name": 123, "arguments": {}},
            {"name": "call_tool", "arguments": {}},
            {"name": "search_tools", "arguments": {}},
            {"name": "echoTarget", "arguments": "not-a-dict"},
            {"name": "echoTarget", "arguments": [1, 2]},
            {"name": "echoTarget", "arguments": 42},
            {"name": "totallyUnknownToolName123", "arguments": {}},
        ],
    )
    async def test_unsafe_shapes_return_typed_invalid_argument_never_tool_error(
        self, monkeypatch: Any, payload: dict[str, Any]
    ) -> None:
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        server = create_mcp_server(config=_config_with(mode="bm25"))
        _register_echo_tools(server)

        # Programmatic server.call_tool returns a ToolResult (does not raise bare ToolError).
        direct = await server.call_tool("call_tool", payload)
        assert isinstance(direct, ToolResult)
        assert direct.is_error is True
        direct_sc = direct.structured_content or {}
        assert direct_sc["code"] == "invalid_argument"
        assert "error" in direct_sc and "hint" in direct_sc

        # MCP wire Client also receives the typed refusal payload, not a transport/ToolError raise.
        async with Client(server) as client:
            wire = await client.call_tool("call_tool", payload, raise_on_error=False)
        assert wire.is_error is True
        assert (wire.structured_content or {})["code"] == "invalid_argument"

    @pytest.mark.asyncio
    async def test_ambiguous_write_answer_does_not_execute_write(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        calls: list[dict[str, Any]] = []

        async def fake_payload(method: str, url: str, params: Any = None, json_body: Any = None) -> dict[str, Any]:
            calls.append({"method": method, "url": url, "json_body": json_body})
            return {"data": []}

        from nextdns_mcp.spec import tools as spec_tools

        monkeypatch.setattr(spec_tools, "api_request_payload", fake_payload)
        server = build_mcp_server(_config_with(mode="bm25"))
        async with Client(server) as client:
            res = await client.call_tool(
                "call_tool",
                {"name": [{"name": "addToDenylist"}, {"name": "getDenylist"}], "arguments": {}},
                raise_on_error=False,
            )
        assert res.is_error is True
        assert res.structured_content["code"] == "invalid_argument"
        assert calls == []

    @pytest.mark.asyncio
    async def test_non_call_tool_message_and_non_dict_outer_args_and_missing_context(self) -> None:
        mw = CallToolShapeMiddleware()
        seen: list[Any] = []

        async def call_next(ctx: MiddlewareContext) -> Any:
            seen.append(ctx.message.arguments)
            return ToolResult(structured_content={"ok": True})

        next_cb = cast("CallNext", call_next)
        base = MiddlewareContext(
            message=CallToolRequestParams(name="getDenylist", arguments={"profile_id": "abc123"}),
            method="tools/call",
        )
        out = await mw.on_call_tool(base, next_cb)
        assert out.structured_content == {"ok": True}

        none_args = MiddlewareContext(
            message=CallToolRequestParams(name="call_tool", arguments=None),
            method="tools/call",
        )
        refused = await mw.on_call_tool(none_args, next_cb)
        assert refused.is_error is True and refused.structured_content["code"] == "invalid_argument"

        # Non-ready call with fastmcp_context=None delegates untouched to call_next.
        no_ctx = MiddlewareContext(
            message=CallToolRequestParams(name="call_tool", arguments={"name": "echoTarget", "profile_id": "abc"}),
            method="tools/call",
            fastmcp_context=None,
        )
        delegated = await mw.on_call_tool(no_ctx, next_cb)
        assert delegated.structured_content == {"ok": True}
        assert len(seen) == 2


class TestCallLogWithDisclosure:
    @pytest.mark.asyncio
    async def test_one_canonical_row_per_executed_real_call_and_skips_proxies(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        log_path = tmp_path / "calls.jsonl"
        env = {
            "NEXTDNS_API_KEY": "sk-test",
            "NEXTDNS_TOOL_SEARCH": "bm25",
            "NEXTDNS_CALL_LOG": str(log_path),
        }
        server = create_mcp_server(config=_make_config(env))
        _register_echo_tools(server)

        async with Client(server) as client:
            await client.call_tool("search_tools", {"query": "echoTarget"})
            # Lifted wrapper arguments are applied before execution and logged once for inner tool.
            res = await client.call_tool("call_tool", {"name": "echoTarget", "profile_id": "abc123", "limit": 9})
            assert res.structured_content == {"profile_id": "abc123", "limit": 9}
            # Refused shape calls execute no real tool, so they write no row.
            await client.call_tool("call_tool", {"name": ["addToDenylist"]}, raise_on_error=False)
            # Exact direct call by hidden name also logs once.
            await client.call_tool("echoTarget", {"profile_id": "abc123"}, raise_on_error=True)
        # Lifespan closes writer handle.
        rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert [r["tool"] for r in rows] == ["echoTarget", "echoTarget"]
        first_args = json.loads(rows[0]["args"])
        assert first_args == {"profile_id": "abc123", "limit": 9}
        assert all(r["tool"] not in SYNTHETIC_TOOL_NAMES for r in rows)
