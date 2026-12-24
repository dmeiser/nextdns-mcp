"""Unit tests for ``nextdns_mcp.spec.normalize`` and ``TypedArgumentTool`` contracts.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import json
from typing import Annotated, Any
from unittest.mock import patch

import mcp.types
import pytest
from fastmcp import Client
from fastmcp.tools.base import ToolResult
from pydantic import AliasChoices, Field

from nextdns_mcp.config import ServerConfig
from nextdns_mcp.errors import ErrorCode
from nextdns_mcp.server import build_mcp_server
from nextdns_mcp.spec import (
    SpecApiTool,
    append_content_note,
    normalize_arguments,
    spec_routes,
    with_ignored_arguments,
)
from nextdns_mcp.typed_error_tool import TypedArgumentTool


def _config(default_profile: str | None = None) -> ServerConfig:
    env = {"NEXTDNS_API_KEY": "test-key"}
    if default_profile is not None:
        env["NEXTDNS_DEFAULT_PROFILE"] = default_profile
    return ServerConfig(env, False)


class TestNormalizeArguments:
    """Pure argument normalization contract (ADR 0001 §5)."""

    def test_drops_unknown_top_level_keys_and_reports_hint(self) -> None:
        schema = {"type": "object", "properties": {"profile_id": {"type": "string"}, "from_time": {"type": "string"}}}
        norm = normalize_arguments(
            schema,
            {"profile_id": "abc123", "from": "-7d", "extra": 1, "from_time": "-1d"},
            tool_name="overviewDashboard",
        )
        assert norm.arguments == {"profile_id": "abc123", "from_time": "-1d"}
        assert norm.ignored == ("extra", "from")
        assert "from_time" in norm.ignored_hint
        assert "check the tool's parameter list" in norm.ignored_hint

    def test_reports_own_parameter_note_when_ignored_matches_own_param(self) -> None:
        schema = {"type": "object", "properties": {"domain": {"type": "string"}}}
        norm = normalize_arguments(schema, {"domain": "x.com"})
        assert norm.ignored == ()
        assert norm.ignored_hint == ""
        from nextdns_mcp.spec.normalize import ignored_arguments_hint

        hint = ignored_arguments_hint(["domain"], {"domain"})
        assert "inside the `arguments` object" in hint
        assert "are not parameters of this tool" not in hint

    @pytest.mark.parametrize(
        "raw",
        [{"from": "-7d", "from_time": None}, {"from_time": None, "from": "-7d"}],
    )
    def test_alias_resolution_is_key_order_independent(self, raw: dict[str, Any]) -> None:
        schema = {"type": "object", "properties": {"from_time": {"type": "string"}}}
        norm = normalize_arguments(schema, raw, aliases={"from": "from_time"})
        assert norm.arguments == {"from_time": "-7d"}
        assert norm.ignored == ()

    @pytest.mark.parametrize(
        "raw",
        [{"from": "-7d", "from_time": "-1d"}, {"from_time": "-1d", "from": "-7d"}],
    )
    def test_alias_resolution_keeps_non_null_canonical_in_either_order(self, raw: dict[str, Any]) -> None:
        schema = {"type": "object", "properties": {"from_time": {"type": "string"}}}
        dup = normalize_arguments(schema, raw, aliases={"from": "from_time"})
        assert dup.arguments == {"from_time": "-1d"}
        assert dup.ignored == ("from",)

    def test_alias_mapping_to_undeclared_target_is_reported_ignored(self) -> None:
        unmapped_target = normalize_arguments(
            {"type": "object", "properties": {"other": {"type": "string"}}},
            {"from": "-7d"},
            aliases={"from": "not_in_schema"},
        )
        assert unmapped_target.arguments == {}
        assert unmapped_target.ignored == ("from",)

    def test_resolves_aliases_without_ignoring_when_canonical_absent(self) -> None:
        schema = {"type": "object", "properties": {"from_time": {"type": "string"}, "to_time": {"type": "string"}}}
        norm = normalize_arguments(
            schema,
            {"from": "-7d", "to": "now"},
            aliases={"from": "from_time", "to": "to_time"},
        )
        assert norm.arguments == {"from_time": "-7d", "to_time": "now"}
        assert norm.ignored == ()

        dup = normalize_arguments(
            schema,
            {"from": "-7d", "from_time": "-1d", "bogus": 2},
            aliases={"from": "from_time", "to": "to_time"},
        )
        assert dup.arguments == {"from_time": "-1d"}
        assert dup.ignored == ("bogus", "from")

    def test_coerces_stringified_scalars_only_when_input_is_str(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "limit": {"type": "integer"},
                "score": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                "ratio": {"type": "number"},
                "when": {"anyOf": [{"type": "string"}, {"type": "number"}]},
                "flags": {"type": "array", "items": {"type": "boolean"}},
                "mixed": {"type": "array", "items": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
                "names": {"type": "array", "items": {"type": "string"}},
                "objs": {"type": "array", "items": {"type": "object"}},
                "nested": {"type": "object", "properties": {"flag": {"type": "boolean"}}},
                "raw": {"type": "string"},
                "untyped": {},
                "list_type": {"type": ["integer", "null"]},
                "nullable_arr": {"anyOf": [{"type": "array", "items": {"type": "integer"}}]},
                "bad_items": {"anyOf": ["not-a-dict", {"items": "not-a-dict"}]},
                "non_dict_sub": {"anyOf": ["not-a-dict", {"type": "boolean"}]},
            },
        }
        nested_dict = {"flag": "true"}
        raw_objs = [{"x": "1"}]
        norm = normalize_arguments(
            schema,
            {
                "enabled": "true",
                "limit": "42",
                "score": "3.14",
                "ratio": "3.14.15",
                "when": "-86400",
                "flags": ["true", "false", True],
                "mixed": ["7", "nope", None],
                "names": ["a", "b"],
                "objs": raw_objs,
                "nested": nested_dict,
                "raw": "123",
                "untyped": "true",
                "list_type": "5",
                "nullable_arr": ["9"],
                "bad_items": ["1"],
                "non_dict_sub": "false",
            },
        )
        assert norm.arguments["enabled"] is True
        assert norm.arguments["limit"] == 42
        assert norm.arguments["score"] == 3.14
        assert norm.arguments["ratio"] == "3.14.15"
        assert norm.arguments["when"] == "-86400"
        assert norm.arguments["flags"] == [True, False, True]
        assert norm.arguments["mixed"] == [7, "nope", None]
        assert norm.arguments["names"] == ["a", "b"]
        assert norm.arguments["objs"] is raw_objs
        assert norm.arguments["nested"] is nested_dict
        assert norm.arguments["raw"] == "123"
        assert norm.arguments["untyped"] == "true"
        assert norm.arguments["list_type"] == 5
        assert norm.arguments["nullable_arr"] == [9]
        assert norm.arguments["bad_items"] == ["1"]
        assert norm.arguments["non_dict_sub"] is False

    def test_coerces_float_value_error_returns_original(self) -> None:
        schema = {"type": "object", "properties": {"n": {"type": "number"}}}
        with patch("nextdns_mcp.spec.normalize.is_float_shaped", return_value=True):
            norm = normalize_arguments(schema, {"n": "not-a-float"})
        assert norm.arguments["n"] == "not-a-float"

    def test_does_not_coerce_bool_to_int(self) -> None:
        schema = {"type": "object", "properties": {"limit": {"type": "integer"}, "profile_id": {"type": "string"}}}
        norm = normalize_arguments(schema, {"limit": True, "profile_id": True})
        assert norm.arguments["limit"] is True
        assert norm.arguments["profile_id"] is True

    def test_coerces_int_profile_id_and_applies_default_uniformly(self) -> None:
        schema = {"type": "object", "properties": {"profile_id": {"type": "string"}}}
        cfg = _config(default_profile="def123")

        assert normalize_arguments(schema, {}, config=cfg).arguments["profile_id"] == "def123"
        assert normalize_arguments(schema, {"profile_id": "   "}, config=cfg).arguments["profile_id"] == "def123"
        assert normalize_arguments(schema, {"profile_id": None}, config=cfg).arguments["profile_id"] == "def123"
        assert normalize_arguments(schema, {"profile_id": "exp456"}, config=cfg).arguments["profile_id"] == "exp456"
        assert normalize_arguments(schema, {"profile_id": 123456}, config=cfg).arguments["profile_id"] == "123456"
        assert normalize_arguments(schema, {"profile_id": 0}, config=cfg).arguments["profile_id"] == "0"
        assert "profile_id" not in normalize_arguments(schema, {}, config=_config()).arguments

    def test_applies_query_normalizers_only_for_query_params(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "from": {"anyOf": [{"type": "string"}, {"type": "number"}]},
                "partials": {"type": "string"},
                "non_query": {"type": "string"},
            },
        }
        pmap = {
            "from": {"openapi_name": "from", "location": "query"},
            "partials": {"openapi_name": "partials", "location": "query"},
            "non_query": {"openapi_name": "from", "location": "body"},
        }
        norm = normalize_arguments(
            schema,
            {"from": -86400, "partials": False, "non_query": -3600},
            parameter_map=pmap,
        )
        assert norm.arguments["from"] == "-86400s"
        assert norm.arguments["partials"] == "none"
        assert norm.arguments["non_query"] == -3600


class TestWithIgnoredArguments:
    """Immutable ToolResult annotation without mutating input or clobbering content."""

    def test_noop_when_ignored_empty(self) -> None:
        orig = ToolResult(structured_content={"ok": True})
        assert with_ignored_arguments(orig, (), "") is orig

    def test_returns_fresh_result_and_preserves_summary_content(self) -> None:
        payload = {"data": [1, 2], "hint": "existing hint"}
        summary = [mcp.types.TextContent(type="text", text="Human summary")]
        orig = ToolResult(content=summary, structured_content=payload, is_error=False)

        updated = with_ignored_arguments(orig, ("foo", "bar"), "not a parameter")

        assert updated is not orig
        assert updated.structured_content is not payload
        assert "ignored_arguments" not in payload
        assert payload["hint"] == "existing hint"
        assert updated.structured_content is not None
        assert updated.structured_content["ignored_arguments"] == ["foo", "bar"]
        assert updated.structured_content["hint"] == "existing hint | not a parameter"
        assert updated.content == summary

    def test_merges_prior_ignored_arguments_and_hint(self) -> None:
        orig = ToolResult(
            structured_content={
                "data": [],
                "ignored_arguments": ["a"],
                "ignored_arguments_hint": "first hint",
                "hint": "first hint",
            }
        )
        updated = with_ignored_arguments(orig, ["a", "b"], "second hint")
        assert updated.structured_content is not None
        assert updated.structured_content["ignored_arguments"] == ["a", "b"]
        assert updated.structured_content["ignored_arguments_hint"] == "first hint | second hint"

    def test_prefab_and_non_dict_payloads_append_note_without_mutation(self) -> None:
        prefab = {"$prefab": {"version": "0.3"}, "view": {"type": "Text", "content": "hi"}}
        orig = ToolResult(
            content=[mcp.types.TextContent(type="text", text="Summary")],
            structured_content=prefab,
        )
        updated = with_ignored_arguments(orig, ["extra"], "dropped")
        assert updated is not orig
        assert "ignored_arguments" not in prefab
        assert len(orig.content) == 1
        assert len(updated.content) == 2
        note_block = updated.content[1]
        assert isinstance(note_block, mcp.types.TextContent)
        assert "extra" in note_block.text

    def test_append_content_note_swallows_non_list_content(self) -> None:
        class WeirdResult:
            content = None

        append_content_note(WeirdResult(), "note")

    def test_builds_content_when_original_had_no_content(self) -> None:
        orig = ToolResult(structured_content={"ok": True})
        orig.content = []
        updated = with_ignored_arguments(orig, ["x"], "dropped")
        assert updated.structured_content is not None
        assert updated.structured_content["ignored_arguments"] == ["x"]
        assert updated.structured_content["hint"] == "dropped"

    def test_auto_json_content_is_regenerated_with_ignored_arguments(self) -> None:
        orig = ToolResult(structured_content={"ok": True, "count": 2})
        assert orig.content, "ToolResult auto-generates JSON text content from structured_content"
        orig_block = orig.content[0]
        assert isinstance(orig_block, mcp.types.TextContent)

        updated = with_ignored_arguments(orig, ["extra"], "dropped hint")
        assert updated.content is not None and updated.content
        updated_block = updated.content[0]
        assert isinstance(updated_block, mcp.types.TextContent)
        assert updated_block.text != orig_block.text
        regenerated = json.loads(updated_block.text)
        assert regenerated == updated.structured_content
        assert regenerated["ignored_arguments"] == ["extra"]
        assert regenerated["hint"] == "dropped hint"
        assert orig.structured_content is not None and "ignored_arguments" not in orig.structured_content


class TestTypedArgumentToolAndCompositeContracts:
    """Published inputSchema bounds, window aliases, and uniform default profile."""

    @pytest.mark.asyncio
    async def test_typed_argument_tool_handles_aliases_defaults_and_ignored(self) -> None:
        async def sample(
            profile_id: str | None = None,
            from_time: Annotated[str | int, Field(validation_alias=AliasChoices("from_time", "from"))] = "-1d",
            to_time: Annotated[str | int, Field(validation_alias=AliasChoices("to_time", "to"))] = "now",
            limit: Annotated[int, Field(ge=1, le=50)] = 10,
        ) -> dict[str, Any]:
            return {"profile_id": profile_id, "from_time": from_time, "to_time": to_time, "limit": limit}

        tool = TypedArgumentTool.from_function(sample, name="sample")
        res = await tool.run({"profile_id": 123456, "from": "-7d", "to": "now", "limit": "5", "extra": 99})
        assert not res.is_error
        expected_hint = (
            "these arguments are not parameters of this tool and were not applied; "
            "check the tool's parameter list before assuming the change happened"
        )
        assert res.structured_content == {
            "profile_id": "123456",
            "from_time": "-7d",
            "to_time": "now",
            "limit": 5,
            "ignored_arguments": ["extra"],
            "ignored_arguments_hint": expected_hint,
            "hint": expected_hint,
        }

        bad = await tool.run({"limit": 999, "extra": 1})
        assert bad.is_error
        assert bad.structured_content is not None
        assert bad.structured_content["code"] == ErrorCode.INVALID_ARGUMENT
        assert bad.structured_content["ignored_arguments"] == ["extra"]

    @pytest.mark.asyncio
    async def test_published_input_schema_bounds_and_aliases(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
        monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
        server = build_mcp_server()
        async with Client(server) as client:
            tools = {t.name: t for t in await client.list_tools()}

        dash_props = tools["overviewDashboard"].input_schema["properties"]
        assert dash_props["limit"]["minimum"] == 1
        assert dash_props["limit"]["maximum"] == 500
        assert "from_time" in dash_props and "from" not in dash_props
        assert "to_time" in dash_props and "to" not in dash_props

        plot_props = tools["plotAnalytics"].input_schema["properties"]
        assert plot_props["interval"]["minimum"] == 60
        assert plot_props["interval"]["maximum"] == 86400
        assert "from_time" in plot_props and "from" not in plot_props
        assert "to_time" in plot_props and "to" not in plot_props

        search_props = tools["search_prefab_components"].input_schema["properties"]
        limit_branches = search_props["limit"]["anyOf"]
        int_branch = next(b for b in limit_branches if b.get("type") == "integer")
        assert int_branch["minimum"] == 1
        assert int_branch["maximum"] == 50

    @pytest.mark.asyncio
    async def test_composite_calls_accept_from_to_without_ignored_arguments(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        server = build_mcp_server()

        with patch("nextdns_mcp.tools.plots.fetch_analytics_payload") as mock_fetch:
            mock_fetch.return_value = ({"data": []}, None)
            async with Client(server) as client:
                res = await client.call_tool(
                    "plotAnalytics",
                    {"metric": "status", "from": "-2d", "to": "now", "interval": 3600},
                    raise_on_error=False,
                )
        assert res.structured_content is not None
        assert "ignored_arguments" not in res.structured_content
        assert mock_fetch.call_args is not None
        params = mock_fetch.call_args.kwargs.get("params") or mock_fetch.call_args.args[1]
        assert params["from"] == "-2d"
        assert params["to"] == "now"

    @pytest.mark.asyncio
    async def test_spec_tool_uses_default_profile_uniformly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NEXTDNS_API_KEY", "test-key")
        monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "abc123")
        seen: list[str] = []

        async def fake_transport(
            method: str,
            path: str,
            params: dict[str, Any] | None = None,
            json_body: Any = None,
            content: bytes | None = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            seen.append(path)
            return {"data": []}

        route = next(r for r in spec_routes() if r.operation_id == "getAllowlist")
        tool = SpecApiTool(route, transport=fake_transport)
        res = await tool.run({})
        assert not res.is_error
        assert seen == ["/profiles/abc123/allowlist"]

        res_explicit = await tool.run({"profile_id": "xyz789", "unknown_extra": 1})
        assert not res_explicit.is_error
        assert seen[-1] == "/profiles/xyz789/allowlist"
        assert res_explicit.structured_content is not None
        assert res_explicit.structured_content["ignored_arguments"] == ["unknown_extra"]

    def test_with_ignored_arguments_deduplicates_existing_hint(self) -> None:
        orig = ToolResult(structured_content={"ok": True, "hint": "same hint"})
        updated = with_ignored_arguments(orig, ["x"], "same hint")
        assert updated.structured_content is not None
        assert updated.structured_content["hint"] == "same hint"

    def test_malformed_profile_id_skips_non_profile_path_param(self) -> None:
        from types import SimpleNamespace

        from nextdns_mcp.spec.normalize import malformed_profile_id_payload

        route = SimpleNamespace(
            operation_id="getEntry",
            parameter_map={"entry_id": {"openapi_name": "entry_id", "location": "path"}},
        )
        assert malformed_profile_id_payload(route, {"entry_id": "abc"}) is None

    @pytest.mark.asyncio
    async def test_stream_response_capped_uses_pre_encoded_content_bytes(self) -> None:
        import httpx

        from nextdns_mcp.transport import stream_response_capped

        seen: list[tuple[bytes, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.content, request.headers.get("content-type")))
            return httpx.Response(200, json={"success": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await stream_response_capped(
                client,
                "PUT",
                "https://api.nextdns.io/profiles/abc123/denylist",
                content=b'[{"id":"a.com"}]',
                max_response_bytes=1024,
            )
            await stream_response_capped(
                client,
                "PUT",
                "https://api.nextdns.io/profiles/abc123/denylist",
                headers={"content-type": "application/vnd.test+json"},
                content=b'[{"id":"b.com"}]',
                max_response_bytes=1024,
            )
        assert seen == [
            (b'[{"id":"a.com"}]', "application/json"),
            (b'[{"id":"b.com"}]', "application/vnd.test+json"),
        ]
