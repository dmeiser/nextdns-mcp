"""Tests for StripExtraFieldsMiddleware."""

import gc
import json
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import mcp.types
import pytest
from fastmcp import Client
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools import ToolResult

from nextdns_mcp import relaxation, spec_tools
from nextdns_mcp.relaxation import StripExtraFieldsMiddleware
from nextdns_mcp.server import build_mcp_server
from tests.conftest import _FakeServer


def _call_context(
    name: str, arguments: dict[str, Any] | None, *, fastmcp_context: Any = None
) -> MiddlewareContext[mcp.types.CallToolRequestParams]:
    """A real middleware context, so the argument copy behaves as it does in a server."""
    return MiddlewareContext(
        message=mcp.types.CallToolRequestParams(name=name, arguments=arguments),
        fastmcp_context=fastmcp_context,
    )


def _downstream_arguments(call_next: AsyncMock) -> dict[str, Any] | None:
    """The arguments the next link in the chain actually received."""
    return call_next.call_args.args[0].message.arguments


class TestStripExtraFieldsMiddleware:
    """Tests for the StripExtraFieldsMiddleware class."""

    @pytest.fixture
    def middleware(self):
        """Create middleware instance."""
        return StripExtraFieldsMiddleware()

    @pytest.fixture
    def mock_tool(self):
        """Create a mock tool with defined parameters."""
        tool = MagicMock()
        tool.parameters = {
            "properties": {
                "domain": {"type": "string"},
                "record_type": {"type": "string"},
            }
        }
        return tool

    @pytest.fixture
    def mock_context(self, mock_tool):
        """Create a mock middleware context."""
        fastmcp_context = MagicMock()
        fastmcp_context.fastmcp.get_tool = AsyncMock(return_value=mock_tool)
        fastmcp_context.fastmcp.list_tools = AsyncMock(return_value=[])
        return _call_context(
            "testTool",
            {
                "domain": "example.com",
                "record_type": "A",
                "extra_field": "should_be_stripped",
                "unknown": "also_stripped",
            },
            fastmcp_context=fastmcp_context,
        )

    @pytest.mark.asyncio
    async def test_strips_unknown_fields(self, middleware, mock_context):
        """The next link sees the filtered arguments; the original call is untouched."""
        call_next = AsyncMock(return_value=MagicMock())
        original = dict(mock_context.message.arguments or {})

        await middleware.on_call_tool(mock_context, call_next)

        assert _downstream_arguments(call_next) == {
            "domain": "example.com",
            "record_type": "A",
        }
        assert mock_context.message.arguments == original
        call_next.assert_called_once()
        assert call_next.call_args.args[0] is not mock_context

    @pytest.mark.asyncio
    async def test_preserves_known_fields(self, middleware, mock_context):
        """Test that known fields are preserved."""
        mock_context.message.arguments = {
            "domain": "test.com",
            "record_type": "AAAA",
        }
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(mock_context, call_next)

        assert _downstream_arguments(call_next) == {
            "domain": "test.com",
            "record_type": "AAAA",
        }

    @pytest.mark.asyncio
    async def test_handles_no_arguments(self, middleware, mock_context):
        """Test handling when arguments is None or empty."""
        mock_context.message.arguments = None
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(mock_context, call_next)

        call_next.assert_called_once_with(mock_context)

    @pytest.mark.asyncio
    async def test_handles_empty_arguments(self, middleware, mock_context):
        """Test handling when arguments is empty dict."""
        mock_context.message.arguments = {}
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(mock_context, call_next)

        call_next.assert_called_once_with(mock_context)
        assert mock_context.message.arguments == {}

    @pytest.mark.asyncio
    async def test_handles_no_fastmcp_context(self, middleware):
        """Test handling when fastmcp_context is None."""
        context = _call_context("testTool", {"domain": "test.com", "extra": "field"})
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(context, call_next)

        assert context.message.arguments == {"domain": "test.com", "extra": "field"}
        call_next.assert_called_once_with(context)

    @pytest.mark.asyncio
    async def test_handles_tool_not_found(self, middleware, mock_context):
        """Test pass-through when get_tool returns None (tool not found)."""
        mock_context.fastmcp_context.fastmcp.get_tool = AsyncMock(return_value=None)
        mock_context.message.arguments = {"domain": "test.com", "extra": "field"}
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(mock_context, call_next)

        assert _downstream_arguments(call_next) == {"domain": "test.com", "extra": "field"}
        assert mock_context.message.arguments == {"domain": "test.com", "extra": "field"}
        call_next.assert_called_once()

    @pytest.mark.asyncio
    async def test_reports_ignored_arguments_on_the_result(self, middleware, mock_context):
        """A stripped argument must be named in the result, not vanish silently.

        The relaxation is deliberate — AI clients send extra fields — but silence
        is what let a model send a field the tool never declared, get a plain
        success back, and believe its change had been attempted. The call still
        succeeds; the result has to say which arguments were not applied.
        """
        from fastmcp.tools import ToolResult

        result = ToolResult(structured_content={"success": True})
        call_next = AsyncMock(return_value=result)

        out = await middleware.on_call_tool(mock_context, call_next)

        assert out.structured_content["ignored_arguments"] == ["extra_field", "unknown"]
        assert "not applied" in out.structured_content["hint"]

    @pytest.mark.asyncio
    async def test_no_annotation_when_nothing_was_stripped(self, middleware, mock_tool):
        from fastmcp.tools import ToolResult

        context = _call_context(
            "testTool",
            {"domain": "example.com", "record_type": "A"},
            fastmcp_context=MagicMock(),
        )
        context.fastmcp_context.fastmcp.get_tool = AsyncMock(return_value=mock_tool)
        call_next = AsyncMock(return_value=ToolResult(structured_content={"success": True}))

        out = await middleware.on_call_tool(context, call_next)

        assert out.structured_content == {"success": True}

    @pytest.mark.asyncio
    async def test_fails_closed_when_schema_fetch_fails(self, middleware, mock_context, caplog):
        """Test that a schema-fetch failure aborts the call instead of passing args through."""
        mock_context.fastmcp_context.fastmcp.get_tool = AsyncMock(side_effect=Exception("schema fetch failed"))
        mock_context.message.arguments = {"domain": "test.com", "extra": "field"}
        call_next = AsyncMock(return_value=MagicMock())

        with pytest.raises(ToolError, match="failed closed"):
            await middleware.on_call_tool(mock_context, call_next)

        call_next.assert_not_called()
        assert mock_context.message.arguments == {"domain": "test.com", "extra": "field"}

        assert any(record.levelno >= 40 for record in caplog.records)
        assert "schema fetch failed" in caplog.text

    @pytest.mark.asyncio
    async def test_a_result_with_no_note_carrier_still_succeeds(self, middleware, mock_context):
        """A dropped argument is reported best-effort: an unannotatable result cannot fail the call.

        A tool answer with no structured dict and no ``content`` list has nowhere to put the
        note. Losing the note is recoverable; replacing the tool's answer with an error is not.
        """
        call_next = AsyncMock(return_value={"ok": True})

        original = dict(mock_context.message.arguments)

        result = await middleware.on_call_tool(mock_context, call_next)

        assert result == {"ok": True}
        assert mock_context.message.arguments == original
        call_next.assert_called_once()
        assert call_next.call_args.args[0] is not mock_context
        assert _downstream_arguments(call_next) == {"domain": "example.com", "record_type": "A"}

    @pytest.mark.asyncio
    async def test_not_found_error_passes_through_unwrapped(self, middleware, mock_context):
        """Test that NotFoundError (unknown tool) is re-raised, not wrapped as ToolError."""
        mock_context.fastmcp_context.fastmcp.get_tool = AsyncMock(side_effect=NotFoundError("Unknown tool: nope"))
        mock_context.message.arguments = {"domain": "test.com"}
        call_next = AsyncMock(return_value=MagicMock())

        with pytest.raises(NotFoundError, match="Unknown tool"):
            await middleware.on_call_tool(mock_context, call_next)

        call_next.assert_not_called()

    @pytest.mark.asyncio
    async def test_logs_error_on_schema_fetch_failure(self, middleware, mock_context):
        """Test that schema-fetch failures are logged at error level, not warning."""
        mock_context.fastmcp_context.fastmcp.get_tool = AsyncMock(side_effect=RuntimeError("boom"))
        mock_context.message.arguments = {"domain": "test.com", "extra": "field"}
        call_next = AsyncMock(return_value=MagicMock())

        with patch("nextdns_mcp.relaxation.logger") as mock_logger, pytest.raises(ToolError):
            await middleware.on_call_tool(mock_context, call_next)

        mock_logger.exception.assert_called_once()
        call = mock_logger.exception.call_args
        # The tool name is an escaped format argument now, not part of the
        # format string: assert what the handler would render (issue #767).
        rendered = call.args[0] % call.args[1:]
        assert "testTool" in rendered
        mock_logger.warning.assert_not_called()

    @pytest.mark.asyncio
    async def test_logs_stripped_fields(self, middleware, mock_context):
        """Test that stripped fields are logged at debug level."""
        call_next = AsyncMock(return_value=MagicMock())

        with patch("nextdns_mcp.relaxation.logger"):
            await middleware.on_call_tool(mock_context, call_next)

            call_next.assert_called_once()
            assert _downstream_arguments(call_next) == {
                "domain": "example.com",
                "record_type": "A",
            }
            assert len(mock_context.message.arguments or {}) == 4

    def test_get_schema_property_types_handles_various_schemas(self, middleware):
        """Test extraction of schema types from property schemas."""
        assert middleware._get_schema_property_types({"type": "boolean"}) == {"boolean"}
        assert middleware._get_schema_property_types({"type": ["boolean", "null"]}) == {
            "boolean",
            "null",
        }
        assert middleware._get_schema_property_types({"anyOf": [{"type": "integer"}, {"type": "null"}]}) == {
            "integer",
            "null",
        }
        assert middleware._get_schema_property_types({"oneOf": [{"type": ["number", "null"]}]}) == {"number", "null"}
        assert middleware._get_schema_property_types("not-a-dict") == set()
        assert middleware._get_schema_property_types({}) == set()

    def test_get_schema_property_types_tolerates_malformed_subschemas(self, middleware):
        """Malformed ``anyOf``/``oneOf`` entries contribute no types instead of raising.

        A subschema that is not an object, or whose ``type`` is neither a string
        nor a list, carries no coercible type, so it is skipped rather than
        crashing the middleware on a schema it does not recognize.
        """
        assert middleware._get_schema_property_types({"anyOf": ["string", {"type": "boolean"}]}) == {"boolean"}
        assert middleware._get_schema_property_types({"oneOf": [{"const": "x"}, {"type": ["number", "null"]}]}) == {
            "number",
            "null",
        }
        assert middleware._get_schema_property_types({"anyOf": [{"type": None}, {"type": {"name": "string"}}]}) == set()

    def test_coerce_string_value_respects_schema(self, middleware):
        """Test that string coercion only happens for expected schema types."""
        assert middleware._coerce_string_value("true", {"boolean"}) is True
        assert middleware._coerce_string_value("42", {"integer"}) == 42
        assert middleware._coerce_string_value("3.14", {"number"}) == 3.14
        assert middleware._coerce_string_value("315244", {"string"}) == "315244"
        assert middleware._coerce_string_value("true", {"string"}) == "true"
        assert middleware._coerce_string_value("42", {"string"}) == "42"
        # Superscript digits and fractions raise in int()/float(); coercion must leave them unchanged.
        assert middleware._coerce_string_value("²", {"integer"}) == "²"
        assert middleware._coerce_string_value("³", {"integer"}) == "³"
        assert middleware._coerce_string_value("¹", {"integer"}) == "¹"
        assert middleware._coerce_string_value("⁴", {"integer"}) == "⁴"
        assert middleware._coerce_string_value("-²", {"integer"}) == "-²"
        assert middleware._coerce_string_value("1²", {"integer"}) == "1²"
        assert middleware._coerce_string_value("½", {"integer"}) == "½"
        assert middleware._coerce_string_value("¼", {"integer"}) == "¼"
        assert middleware._coerce_string_value("²", {"number"}) == "²"
        assert middleware._coerce_string_value("1.²", {"number"}) == "1.²"
        assert middleware._coerce_string_value("-1.²", {"number"}) == "-1.²"

    def test_coerce_value_schema_aware_for_lists(self, middleware):
        """Test array items are coerced when items schema is provided."""
        result = middleware._coerce_value(["true", "false"], {"type": "array", "items": {"type": "boolean"}})
        assert result == [True, False]

    def test_coerce_value_schema_aware_for_nullable_lists(self, middleware):
        """Items declared inside anyOf/oneOf array subschemas are coerced."""
        nullable_bool = {"anyOf": [{"type": "array", "items": {"type": "boolean"}}, {"type": "null"}]}
        assert middleware._coerce_value(["true", "false"], nullable_bool) == [True, False]
        nullable_int = {"oneOf": [{"type": "null"}, {"type": "array", "items": {"type": "integer"}}]}
        assert middleware._coerce_value(["1", "2"], nullable_int) == [1, 2]

    def test_coerce_value_recurses_opaque_containers_without_a_schema(self, middleware):
        """Nested dict/list values get no schema context, so their strings stay strings.

        Only the declared top-level property has a schema to coerce against; anything
        inside an opaque object is identifier-like until a schema says otherwise.
        """
        assert middleware._coerce_value({"a": "true", "b": "2"}) == {"a": "true", "b": "2"}
        assert middleware._coerce_value(["1", "2.2"]) == ["1", "2.2"]
        assert middleware._coerce_value(["1", "2.2"], {"type": "array", "items": {"type": "number"}}) == [1, 2.2]

    def test_coerce_value_without_a_schema_reuses_the_input_object(self, middleware):
        """No schema means nothing to coerce: the caller's container comes back as it went in.

        The schema-less path used to rebuild every nested dict and list, allocating deep copies
        of containers the caller already held while no value ever changed. Identity is the
        assertion here: an equal-but-rebuilt answer passes the equality checks above and fails
        this one, and line coverage cannot see the difference because the path is still taken.
        """
        value = {"entries": [{"id": "007", "enabled": "true"}]}

        coerced = middleware._coerce_value(value, None)

        assert coerced is value
        assert coerced["entries"][0]["id"] == "007"
        assert coerced["entries"][0]["enabled"] == "true"

        assert middleware._coerce_value(["7"], {"type": "array", "items": {"type": "integer"}}) == [7]

    def test_coerce_list_with_no_changed_element_reuses_the_input_list(self, middleware):
        """An already-typed array comes back as the caller's own list.

        Tracking change during coercion is what lets the call path skip its
        copy for an unchanged array body: identity, not equality, is the
        assertion - an equal-but-rebuilt list would still force the copy.
        """
        body = ["a.example", "b.example"]

        coerced = middleware._coerce_value(body, {"type": "array", "items": {"type": "string"}})

        assert coerced is body

    def test_coerce_list_value_legacy_wrapper_coerces_items(self, middleware):
        """The pre-tracking ``_coerce_list_value`` entry point keeps its contract."""
        assert middleware._coerce_list_value(["1", "2"], {"type": "array", "items": {"type": "integer"}}) == [1, 2]
        assert middleware._coerce_list_value(["a"], {"type": "array", "items": {"type": "string"}}) == ["a"]
        assert middleware._coerce_list_value(["1"], None) == ["1"]

    @pytest.mark.asyncio
    async def test_prepare_arguments_unknown_tool_returns_arguments_untouched(self, middleware):
        """``_prepare_arguments`` keeps its two-tuple shape on the unknown-tool path.

        With no resolvable tool there is nothing to strip or coerce against, so
        the arguments come back as they arrived and the dropped list is empty;
        FastMCP downstream owns the unknown-tool error.
        """
        server = _FakeServer(get_tool=AsyncMock(return_value=None))

        prepared, ignored = await middleware._prepare_arguments(server, "noSuchTool", {"domain": "example.com"})

        assert prepared == {"domain": "example.com"}
        assert ignored == []

    def test_coerce_list_with_a_changed_element_returns_a_new_list(self, middleware):
        """One coerced element rebuilds the list; the caller's list keeps its values."""
        body = ["1", "2"]

        coerced = middleware._coerce_value(body, {"type": "array", "items": {"type": "integer"}})

        assert coerced == [1, 2]
        assert coerced is not body
        assert body == ["1", "2"]

    @pytest.mark.asyncio
    async def test_unchanged_call_reaches_downstream_on_the_original_context(self, middleware, mock_tool, mock_context):
        """Nothing stripped or coerced: no model_copy/context.copy is allocated.

        The downstream link must receive the very context the middleware was
        handed - identity, since an equal copy would prove nothing was saved.
        """
        mock_tool.parameters = {
            "properties": {
                "domain": {"type": "string"},
                "body": {"type": "array", "items": {"type": "string"}},
            }
        }
        body = ["a.example", "b.example"]
        mock_context.message.arguments = {"domain": "example.com", "body": body}
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(mock_context, call_next)

        assert call_next.call_args.args[0] is mock_context
        assert _downstream_arguments(call_next)["body"] is body

    @pytest.mark.asyncio
    async def test_call_with_a_coerced_list_element_still_goes_downstream_on_a_copy(
        self, middleware, mock_tool, mock_context
    ):
        """A changed element keeps copy-on-write: downstream sees coerced args on a copy.

        The incoming message keeps the caller's original values, exactly as
        the stripped-fields path already behaved.
        """
        mock_tool.parameters = {
            "properties": {"body": {"type": "array", "items": {"type": "integer"}}},
        }
        mock_context.message.arguments = {"body": ["1", "2"]}
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(mock_context, call_next)

        assert call_next.call_args.args[0] is not mock_context
        assert _downstream_arguments(call_next) == {"body": [1, 2]}
        assert mock_context.message.arguments == {"body": ["1", "2"]}

    @pytest.mark.asyncio
    async def test_coercion_debug_line_follows_whether_anything_changed(
        self, middleware, mock_tool, mock_context, caplog: pytest.LogCaptureFixture
    ):
        """DEBUG names the coercion only when a value actually changed."""
        mock_tool.parameters = {"properties": {"enabled": {"type": "boolean"}}}
        call_next = AsyncMock(return_value=MagicMock())

        mock_context.message.arguments = {"enabled": True}
        with caplog.at_level(logging.DEBUG, logger="nextdns_mcp.relaxation"):
            await middleware.on_call_tool(mock_context, call_next)
        assert not any("Coerced types in arguments" in record.getMessage() for record in caplog.records)

        caplog.clear()
        mock_context.message.arguments = {"enabled": "true"}
        with caplog.at_level(logging.DEBUG, logger="nextdns_mcp.relaxation"):
            await middleware.on_call_tool(mock_context, call_next)
        assert any("Coerced types in arguments" in record.getMessage() for record in caplog.records)

    def test_coerce_value_passes_a_non_string_scalar_through_untouched(self, middleware):
        """A value already at its wire type is not re-parsed on the way to the tool."""
        assert middleware._coerce_value(10) == 10

    def test_coerce_value_boolean_false_follows_its_schema(self, middleware):
        """``"false"`` must land as ``False``, not the truthy non-empty string."""
        assert middleware._coerce_value("false", {"type": "boolean"}) is False

    @pytest.mark.asyncio
    async def test_string_typed_leading_zero_identifier_reaches_the_tool_as_a_string(
        self, middleware, mock_tool, mock_context
    ):
        """``{"password": "0012"}`` was the live corruption (string -> int 12) (issue #273).

        ``0012`` is integer-shaped, so only the declared ``string`` schema keeps it a
        string; the assertion is on the arguments the tool actually receives.
        """
        mock_tool.parameters = {"properties": {"password": {"type": "string"}}}
        mock_context.message.arguments = {"password": "0012"}
        call_next = AsyncMock(side_effect=lambda context: context.message.arguments)

        result = await middleware.on_call_tool(mock_context, call_next)

        assert result == {"password": "0012"}
        assert isinstance(result["password"], str)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("raw_value", "schema_type", "expected"),
        [
            ("²", "integer", "²"),
            ("³", "integer", "³"),
            ("¹", "integer", "¹"),
            ("⁴", "integer", "⁴"),
            ("-²", "integer", "-²"),
            ("1²", "integer", "1²"),
            ("½", "integer", "½"),
            ("¼", "integer", "¼"),
            ("²", "number", "²"),
            ("1.²", "number", "1.²"),
            ("-1.²", "number", "-1.²"),
            ("42", "integer", 42),
            ("-42", "integer", -42),
            ("3.14", "number", 3.14),
        ],
    )
    async def test_unicode_digits_through_middleware_path(self, middleware, raw_value, schema_type, expected):
        """Test Unicode digit strings do not crash int/float parsing through on_call_tool."""
        tool = MagicMock()
        tool.parameters = {
            "properties": {
                "val": {"type": schema_type},
            }
        }
        fastmcp_context = MagicMock()
        fastmcp_context.fastmcp.get_tool = AsyncMock(return_value=tool)
        context = _call_context("testTool", {"val": raw_value}, fastmcp_context=fastmcp_context)
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(context, call_next)

        call_next.assert_called_once()
        assert _downstream_arguments(call_next)["val"] == expected
        assert context.message.arguments["val"] == raw_value

    @pytest.mark.asyncio
    async def test_unicode_digits_multi_field_through_middleware_path(self, middleware):
        """Test multi-field arguments with Unicode digits through on_call_tool."""
        tool = MagicMock()
        tool.parameters = {
            "properties": {
                "integer_field": {"type": "integer"},
                "number_field": {"type": "number"},
                "valid_int": {"type": "integer"},
                "valid_num": {"type": "number"},
                "string_field": {"type": "string"},
                "list_field": {"type": "array", "items": {"type": "integer"}},
                "nested_obj": {"type": "object"},
            }
        }
        fastmcp_context = MagicMock()
        fastmcp_context.fastmcp.get_tool = AsyncMock(return_value=tool)
        original = {
            "integer_field": "²",
            "number_field": "1.²",
            "valid_int": "42",
            "valid_num": "3.14",
            "string_field": "³",
            "list_field": ["²", "42", "³"],
            "nested_obj": {"power": "²"},
        }
        context = _call_context("testNumericTool", original, fastmcp_context=fastmcp_context)
        call_next = AsyncMock(return_value=MagicMock())

        await middleware.on_call_tool(context, call_next)

        call_next.assert_called_once()
        assert _downstream_arguments(call_next) == {
            "integer_field": "²",
            "number_field": "1.²",
            "valid_int": 42,
            "valid_num": 3.14,
            "string_field": "³",
            "list_field": ["²", 42, "³"],
            "nested_obj": {"power": "²"},
        }
        assert context.message.arguments == original

    def test_coerce_string_value_float_value_error_fallback(self, middleware, monkeypatch):
        """The guarded cast is where a parse failure can still land.

        ``is_integer_shaped`` runs ``int()`` itself, so the int path cannot
        disagree with its own cast; the float shape check is a shape test, and
        a value that passes the shape but fails ``float()`` must come back
        unchanged rather than raise out of the coercion layer.
        """
        monkeypatch.setattr("nextdns_mcp.relaxation.is_float_shaped", lambda _s: True)
        assert middleware._coerce_string_value("not a float", {"number"}) == "not a float"


class TestIgnoredArgumentOwnerHint:
    """The ignored-arguments hint names the tool that declares the dropped keys.

    A generic 'check the parameter list' let a model that sent updateSettings
    the keys of updateSecuritySettings report a wrong-endpoint success (live,
    target-model run). The hint has to name the owning tool when exactly one
    tool declares each dropped argument.
    """

    def test_single_owner_is_named(self):
        from nextdns_mcp.relaxation import _owner_hint

        index = {
            "googleSafeBrowsing": ("updateSecuritySettings",),
            "threatIntelligenceFeeds": ("updateSecuritySettings",),
        }
        hint = _owner_hint(["googleSafeBrowsing", "threatIntelligenceFeeds"], "updateSettings", index)
        assert "not parameters" in hint
        assert "updateSecuritySettings" in hint
        assert "call it with them" in hint

    def test_multiple_owners_are_split(self):
        from nextdns_mcp.relaxation import _owner_hint

        index = {"googleSafeBrowsing": ("updateSecuritySettings",), "allowAffiliate": ("updatePrivacySettings",)}
        hint = _owner_hint(["googleSafeBrowsing", "allowAffiliate"], "updateSettings", index)
        assert "updateSecuritySettings" in hint
        assert "updatePrivacySettings" in hint
        assert "each named tool" in hint

    def test_unowned_arguments_note_alongside_an_owner(self):
        from nextdns_mcp.relaxation import _owner_hint

        index = {"googleSafeBrowsing": ("updateSecuritySettings",)}
        hint = _owner_hint(["googleSafeBrowsing", "extra_field"], "updateSettings", index)
        assert "updateSecuritySettings" in hint
        assert "extra_field" in hint
        assert "dropped too" in hint

    def test_generic_hint_when_nothing_has_an_owner(self):
        from nextdns_mcp.relaxation import _owner_hint

        hint = _owner_hint(["extra_field", "unknown"], "updateSettings", {})
        assert "check the tool's parameter list" in hint

    def test_a_dropped_window_argument_names_the_time_alias(self):
        """``from``/``to`` belong to many series tools; the UI tool spells them ``_time``."""
        from nextdns_mcp.relaxation import _owner_hint

        index = {
            "from": ("getAnalyticsDevicesSeries", "getAnalyticsStatusSeries"),
            "to": ("getAnalyticsDevicesSeries", "getAnalyticsStatusSeries"),
        }
        own = ("metric", "profile_id", "from_time", "to_time", "interval")
        hint = _owner_hint(["from", "to"], "plotAnalytics", index, own)
        assert "from_time" in hint
        assert "to_time" in hint
        assert "check the tool's parameter list" not in hint

    def test_an_alias_alongside_an_owned_argument(self):
        """The alias note and the owner note coexist in one hint."""
        from nextdns_mcp.relaxation import _owner_hint

        index = {
            "from": ("getAnalyticsDevicesSeries", "getAnalyticsStatusSeries"),
            "privacy": ("updatePrivacySettings",),
        }
        own = ("metric", "from_time", "to_time")
        hint = _owner_hint(["from", "privacy"], "plotAnalytics", index, own)
        assert "from_time" in hint
        assert "updatePrivacySettings" in hint

    def test_an_alias_with_no_own_time_parameter_stays_generic(self):
        """A tool with no ``from_time`` of its own gets the owner-index answer, not an alias."""
        from nextdns_mcp.relaxation import _owner_hint

        index = {"from": ("getAnalyticsDevicesSeries", "getAnalyticsStatusSeries")}
        hint = _owner_hint(["from"], "dohLookup", index, ("domain", "profile_id"))
        assert "from_time" not in hint
        assert "check the tool's parameter list" in hint

    def test_a_dropped_name_the_tool_declares_outright_is_its_own(self):
        """A duplicate sent beside ``name`` while ``arguments`` carries it is never another tool's."""
        from nextdns_mcp.relaxation import _owner_hint

        index = {"to_time": ("plotAnalytics", "overviewDashboard")}
        hint = _owner_hint(["to_time"], "plotAnalytics", index, ("metric", "profile_id", "to_time"))
        assert "overviewDashboard" not in hint
        assert "to_time is this tool's own parameter" in hint
        assert "not parameters of this tool" not in hint
        assert "send it inside the `arguments` object (the nested copy wins)" in hint
        assert "the value inside the `arguments` object was used" not in hint
        assert "check the tool's parameter list" not in hint

    def test_a_duplicate_alongside_an_unknown_argument_keeps_a_truthful_base(self):
        """A mixed drop never claims a declared parameter is not this tool's."""
        from nextdns_mcp.relaxation import _owner_hint

        hint = _owner_hint(["to_time", "extra_outer"], "plotAnalytics", {}, ("metric", "to_time"))
        assert "not parameters of this tool" not in hint
        assert "to_time is this tool's own parameter" in hint
        assert "check the tool's parameter list" in hint


class TestOwnPropertyNames:
    """The alias lookup reads the called tool's cached schema; an unknown tool has none."""

    async def test_an_unknown_tool_has_no_own_parameters(self):
        from fastmcp import FastMCP

        mw = StripExtraFieldsMiddleware()
        assert await mw._own_property_names(FastMCP("bare"), "no-such-tool") == ()

    async def test_a_known_tool_returns_its_declared_names(self):
        from fastmcp import FastMCP
        from fastmcp.tools import Tool

        async def echo(domain: str, enabled: bool = True) -> str:
            return domain

        server = FastMCP("bare")
        server.add_tool(Tool.from_function(echo))
        mw = StripExtraFieldsMiddleware()
        assert await mw._own_property_names(server, "echo") == ("domain", "enabled")


class TestOwnerIndexIsTheRegisteredCatalog:
    """The owner index comes from the server's registered tools, not the spec.

    The composite operations (plotAnalytics, dohLookup) declare arguments too
    and live outside the spec surface; a spec-derived index would blame the
    wrong owner - or none - for an argument they own. The disclosure
    transform's synthetic entries are excluded: nobody should be told a name
    is "a parameter of call_tool".
    """

    @staticmethod
    def _server_with(tools: list) -> SimpleNamespace:
        by_name = {t.name: t for t in tools}
        server = _FakeServer()
        server.get_tool = AsyncMock(side_effect=lambda name: by_name.get(name))
        return server

    @staticmethod
    def _tool(name: str, props: list[str]) -> SimpleNamespace:
        return SimpleNamespace(name=name, parameters={"properties": {p: {} for p in props}})

    @pytest.mark.asyncio
    async def test_composite_tools_own_their_arguments(self):
        from nextdns_mcp.relaxation import _catalog_argument_index

        tools = [self._tool("plotAnalytics", ["metric", "profile_id"]), self._tool("getProfile", ["profile_id"])]
        server = self._server_with(tools)
        index = await _catalog_argument_index(server, [t.name for t in tools])
        assert index["metric"] == ("plotAnalytics",)
        assert set(index["profile_id"]) == {"plotAnalytics", "getProfile"}

    @pytest.mark.asyncio
    async def test_synthetic_entries_are_excluded(self):
        from nextdns_mcp.constants import SYNTHETIC_TOOL_NAMES
        from nextdns_mcp.relaxation import _catalog_argument_index

        tools = [self._tool(name, ["name", "arguments"]) for name in sorted(SYNTHETIC_TOOL_NAMES)]
        tools.append(self._tool("getProfile", ["profile_id"]))
        index = await _catalog_argument_index(self._server_with(tools), [t.name for t in tools])
        assert all(name not in index for name in SYNTHETIC_TOOL_NAMES)
        assert index == {"profile_id": ("getProfile",)}

    @pytest.mark.asyncio
    async def test_the_index_is_built_once_per_server_not_per_call(self):
        tools = [self._tool("getProfile", ["profile_id"])]
        mw = StripExtraFieldsMiddleware(tool_names=[t.name for t in tools])
        server = self._server_with(tools)
        first = await mw._owner_index(server)
        second = await mw._owner_index(server)
        assert first is second
        assert server.get_tool.await_count == 1

    @pytest.mark.asyncio
    async def test_a_second_server_does_not_read_the_firsts_cache(self):
        tools_a = [self._tool("plotAnalytics", ["metric"])]
        tools_b = [self._tool("getProfile", ["profile_id"])]
        mw = StripExtraFieldsMiddleware(tool_names=[t.name for t in tools_a + tools_b])
        server_a = self._server_with(tools_a)
        server_b = self._server_with(tools_b)
        index_a = await mw._owner_index(server_a)
        index_b = await mw._owner_index(server_b)
        assert "metric" in index_a and "metric" not in index_b
        assert server_b.get_tool.await_count == 2, "every name re-probed on the new server"

    @pytest.mark.asyncio
    async def test_tool_schemas_are_memoized_after_the_first_fetch(self):
        mw = StripExtraFieldsMiddleware()
        tool = self._tool("getProfile", ["profile_id"])
        server = _FakeServer()
        server.get_tool = AsyncMock(return_value=tool)
        first = await mw._tool_parameters(server, "getProfile")
        second = await mw._tool_parameters(server, "getProfile")
        assert first is second
        server.get_tool.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unknown_tools_are_not_cached_as_misses(self):
        """A tool registered after a miss must not be shadowed by it."""
        mw = StripExtraFieldsMiddleware()
        tool = self._tool("lateTool", ["x"])
        responses = iter([None, tool])
        server = _FakeServer()
        server.get_tool = AsyncMock(side_effect=lambda name: next(responses))
        assert await mw._tool_parameters(server, "lateTool") is None
        assert await mw._tool_parameters(server, "lateTool") == tool.parameters

    @pytest.mark.asyncio
    async def test_a_recycled_object_address_does_not_leak_a_dead_servers_cache(self):
        """id() is reused after GC; a new server must not read the dead server's caches.

        Warm both caches through one middleware with a server whose ``probe``
        tool declares ``first_field``, release that server, then re-run the same
        middleware against a second server (whose ``probe`` declares
        ``second_field``) whose ``id()`` reports the freed address — the
        reuse-after-GC condition from the issue, pinned deterministically.
        Both lookups must answer from the second server's catalog; at the old
        ``id(server)`` keying both lookups returned ``first_field``.
        """
        mw = StripExtraFieldsMiddleware(tool_names=["probe"])

        server_a = self._server_with([self._tool("probe", ["first_field"])])
        assert (await mw._tool_parameters(server_a, "probe"))["properties"] == {"first_field": {}}
        assert "first_field" in await mw._owner_index(server_a)
        address = id(server_a)
        del server_a

        gc.collect()
        server_b = self._server_with([self._tool("probe", ["second_field"])])
        with patch("builtins.id", return_value=address):
            schema_b = await mw._tool_parameters(server_b, "probe")
            index_b = await mw._owner_index(server_b)

        assert schema_b["properties"] == {"second_field": {}}
        assert "second_field" in index_b
        assert "first_field" not in index_b

    @pytest.mark.asyncio
    async def test_dead_server_entries_are_collected_from_the_caches(self):
        """A cached catalog must not outlive the server it belongs to."""
        mw = StripExtraFieldsMiddleware(tool_names=["probe"])
        server = self._server_with([self._tool("probe", ["profile_id"])])
        await mw._tool_parameters(server, "probe")
        await mw._owner_index(server)
        assert len(mw._schema_cache) == 1
        assert len(mw._owner_cache) == 1

        del server

        gc.collect()
        assert len(mw._schema_cache) == 0
        assert len(mw._owner_cache) == 0


class TestIgnoredArgumentsNeverClobberTheToolHint:
    """The tool's own hint answers what was applied; the annotation is appended.

    A payload carrying the profile-id shape hint or a 404 diagnosis is the
    tool's answer to the call the server did make; overwriting it with the
    dropped-arguments note would delete the more important information. Both
    survive: the hint merges, and the full owner text stays under
    ``ignored_arguments_hint``.
    """

    def test_an_existing_hint_survives_the_merge(self):
        from nextdns_mcp.relaxation import _report_ignored_arguments

        result = ToolResult(structured_content={"data": [], "hint": "the profile id is 6 to 10 characters"})
        _report_ignored_arguments(result, ["privacy"], "privacy are parameters of updatePrivacySettings")
        structured = result.structured_content
        assert structured["ignored_arguments"] == ["privacy"]
        assert structured["ignored_arguments_hint"].startswith("privacy are parameters")
        assert (
            structured["hint"]
            == "the profile id is 6 to 10 characters | privacy are parameters of updatePrivacySettings"
        )

    def test_no_prior_hint_uses_the_annotation_alone(self):
        from nextdns_mcp.relaxation import _report_ignored_arguments

        result = ToolResult(structured_content={"data": []})
        _report_ignored_arguments(result, ["x"], "the note")
        assert result.structured_content["hint"] == "the note"


class TestIgnoredArgumentsMerge:
    """Under disclosure both passes report; neither pass erases the other."""

    def test_an_inner_report_survives_the_outer_pass(self):
        result = ToolResult(
            structured_content={"data": [], "ignored_arguments": ["from"], "ignored_arguments_hint": "inner hint"}
        )
        relaxation._report_ignored_arguments(result, ["query"], "outer hint")
        assert result.structured_content["ignored_arguments"] == ["from", "query"]
        assert "inner hint" in result.structured_content["ignored_arguments_hint"]
        assert "outer hint" in result.structured_content["ignored_arguments_hint"]

    def test_a_duplicate_report_adds_nothing(self):
        result = ToolResult(structured_content={"data": [], "ignored_arguments": ["x"], "ignored_arguments_hint": "h"})
        relaxation._report_ignored_arguments(result, ["x"], "h")
        assert result.structured_content["ignored_arguments"] == ["x"]

    def test_a_content_only_result_gets_a_visible_note(self):
        """An image result has no structured dict: the drop is said in the content."""
        result = ToolResult(content=[mcp.types.ImageContent(type="image", data="AA", mimeType="image/png")])
        relaxation._report_ignored_arguments(result, ["from"], "from_time is this tool's name for it")
        note = result.content[-1]
        assert note.type == "text" and "from" in note.text

    def test_a_prefab_result_gets_a_content_note_and_an_untouched_payload(self):
        """A Prefab UI result carries its note in the content: the wire document keeps its keys.

        The ``$prefab`` document is the renderer's contract, not this server's
        response shape: adding ``ignored_arguments``/``hint`` to it would be
        read by the renderer as document content. The drop is still reported -
        in the content, beside the tool's own summary.
        """
        result = ToolResult(
            content=[mcp.types.TextContent(type="text", text="Summary")],
            structured_content={"$prefab": {"version": "0.3"}, "view": {}},
        )
        relaxation._report_ignored_arguments(result, ["from"], "from_time is this tool's name for it")
        assert len(result.content) == 2
        assert "from" in result.content[-1].text
        assert result.structured_content == {"$prefab": {"version": "0.3"}, "view": {}}


class TestIgnoredArgumentsWireContentParity:
    """Mutating structured_content must also update the JSON text block on the wire.

    FastMCP serializes ``structured_content`` into ``content`` once in
    ``ToolResult.__init__``; clients that read text content instead of
    ``structuredContent`` would otherwise miss every relaxation annotation.
    """

    def test_wire_content_carries_the_annotation_and_preserves_meta_and_errors(self):
        result = ToolResult(
            structured_content={"data": [], "hint": "the profile id is 6 to 10 characters"},
            meta={"request_id": "req-1"},
            is_error=True,
        )
        relaxation._report_ignored_arguments(result, ["privacy"], "privacy are parameters of updatePrivacySettings")

        wire = result.to_mcp_result()
        assert wire.is_error is True
        assert wire.meta == {"request_id": "req-1"}
        assert wire.structured_content == result.structured_content
        assert json.loads(wire.content[0].text) == result.structured_content
        assert json.loads(wire.content[0].text)["hint"] == (
            "the profile id is 6 to 10 characters | privacy are parameters of updatePrivacySettings"
        )

    def test_wire_content_reflects_the_merged_owner_annotation(self):
        result = ToolResult(
            structured_content={
                "data": [],
                "ignored_arguments": ["privacy"],
                "ignored_arguments_hint": "privacy: updatePrivacy",
            }
        )
        relaxation._report_ignored_arguments(
            result,
            ["privacy", "name"],
            "privacy, name: updatePrivacy",
            hint_for=lambda names: "owners(" + ",".join(names) + ")",
        )

        content, structured = result.to_mcp_result()
        assert structured == result.structured_content
        assert json.loads(content[0].text) == result.structured_content
        assert json.loads(content[0].text)["ignored_arguments"] == ["privacy", "name"]
        assert json.loads(content[0].text)["hint"] == "owners(privacy,name)"


class TestOwnerIndexUnderDisclosure:
    """The owner hint works in the default BM25 mode, where list_tools is the pair."""

    async def test_a_dropped_argument_names_its_owner_under_bm25(self, monkeypatch):
        calls: list[dict] = []

        async def fake_request(method, url, params=None, json_body=None):
            calls.append({"method": method, "url": url})
            return {"data": []}

        monkeypatch.setattr(spec_tools, "api_request_payload", fake_request)
        server = build_mcp_server()
        async with Client(server) as client:
            found = await client.call_tool(
                "call_tool",
                {"name": "getLogs", "arguments": {"profile_id": "abc123", "metric": "status"}},
            )
        structured = found.structured_content or {}
        assert structured.get("ignored_arguments") == ["metric"]
        assert "plotAnalytics" in structured.get("ignored_arguments_hint", ""), structured


class TestCallToolAnnotationTarget:
    """Outer ``call_tool`` drops are annotated against the resolved target tool, not the wrapper."""

    @pytest.fixture(autouse=True)
    def _server_env(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")
        monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

    @pytest.fixture
    def plot_server(self, monkeypatch):
        """A real disclosed server whose plotAnalytics series fetch returns no rows."""

        async def fake_request(*args, **kwargs):
            return {"data": []}

        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", fake_request)
        return build_mcp_server()

    async def test_inner_aliases_survive_the_outer_rerender(self, plot_server):
        """An extra top-level key on call_tool must not erase plotAnalytics's inner alias hints."""
        async with Client(plot_server) as client:
            found = await client.call_tool(
                "call_tool",
                {
                    "name": "plotAnalytics",
                    "arguments": {
                        "profile_id": "abc123",
                        "metric": "status",
                        "from": "2026-01-01",
                        "to": "2026-01-02",
                    },
                    "extra_outer": 1,
                },
                raise_on_error=False,
            )
        structured = found.structured_content or {}
        assert structured.get("ignored_arguments") == ["from", "to", "extra_outer"]
        hint = structured.get("ignored_arguments_hint", "")
        assert "from is this tool's `from_time` parameter" in hint
        assert "to is this tool's `to_time` parameter" in hint
        assert "check the tool's parameter list" in hint
        assert json.loads(found.content[0].text)["ignored_arguments_hint"] == hint

    async def test_outer_aliases_beside_name_are_resolved_against_the_target(self, plot_server):
        """from/to beside name/arguments stay flat (plotAnalytics declares *_time) and name its alias."""
        async with Client(plot_server) as client:
            found = await client.call_tool(
                "call_tool",
                {
                    "name": "plotAnalytics",
                    "arguments": {"profile_id": "abc123", "metric": "status"},
                    "from": "2026-01-01",
                    "to": "2026-01-02",
                },
                raise_on_error=False,
            )
        structured = found.structured_content or {}
        assert structured.get("ignored_arguments") == ["from", "to"]
        hint = structured.get("ignored_arguments_hint", "")
        assert "from is this tool's `from_time` parameter" in hint
        assert "to is this tool's `to_time` parameter" in hint

    async def test_outer_owned_argument_names_its_owner(self, plot_server):
        """A top-level argument owned by another tool is attributed relative to the target tool."""
        async with Client(plot_server) as client:
            found = await client.call_tool(
                "call_tool",
                {
                    "name": "plotAnalytics",
                    "arguments": {"profile_id": "abc123", "metric": "status"},
                    "disguisedTrackers": True,
                },
                raise_on_error=False,
            )
        structured = found.structured_content or {}
        assert structured.get("ignored_arguments") == ["disguisedTrackers"]
        hint = structured.get("ignored_arguments_hint", "")
        assert "disguisedTrackers are parameters of updatePrivacySettings" in hint
        assert "from_time" not in hint

    async def test_outer_copy_of_a_target_parameter_keeps_the_nested_one(self, monkeypatch):
        """The same parameter at both wrapper levels: the nested value runs, no tool switch is named.

        ``_lift_flat_arguments`` leaves a flat key in place when ``arguments``
        already carries it, so the outer duplicate is dropped. Rendered against
        the target tool it must not be blamed on another tool declaring the
        same name.
        """
        sent: dict[str, object] = {}

        async def recording_request(method, url, params=None, **kwargs):
            sent["url"] = url
            sent["params"] = params
            return {"data": []}

        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", recording_request)
        async with Client(build_mcp_server()) as client:
            found = await client.call_tool(
                "call_tool",
                {
                    "name": "plotAnalytics",
                    "arguments": {
                        "profile_id": "abc123",
                        "metric": "status",
                        "from_time": "2026-01-01T00:00:00Z",
                        "to_time": "2026-01-02T00:00:00Z",
                    },
                    "to_time": "2026-01-03T00:00:00Z",
                },
                raise_on_error=False,
            )
        structured = found.structured_content or {}
        assert structured.get("ignored_arguments") == ["to_time"]
        assert sent["url"] == "/profiles/abc123/analytics/status;series"
        assert sent["params"]["to"] == "2026-01-02T00:00:00Z", "the nested value must win"
        hint = structured.get("ignored_arguments_hint", "")
        assert "overviewDashboard" not in hint, hint
        assert "to_time is this tool's own parameter" in hint
        assert "not parameters of this tool" not in hint
        assert "send it inside the `arguments` object (the nested copy wins)" in hint

    @pytest.mark.parametrize(
        "arguments",
        [
            None,
            {},
            {"name": [{"name": "plotAnalytics"}], "arguments": {}},
            {"name": "no-such-tool", "arguments": {}},
        ],
    )
    async def test_unresolvable_target_falls_back_to_call_tool(self, arguments):
        """Missing, non-string, or unknown target names keep the wrapper's own attribution."""
        plot = SimpleNamespace(name="plotAnalytics", parameters={"properties": {"from_time": {}}})
        server = _FakeServer()
        server.get_tool = AsyncMock(side_effect=lambda name: plot if name == "plotAnalytics" else None)
        context = _call_context("call_tool", arguments, fastmcp_context=SimpleNamespace(fastmcp=server))
        result = ToolResult(structured_content={"data": []})

        await StripExtraFieldsMiddleware(tool_names=["plotAnalytics"])._annotate_ignored(result, context, ["from"])

        hint = result.structured_content["ignored_arguments_hint"]
        assert "from_time" not in hint
        assert "check the tool's parameter list" in hint


class TestIgnoredArgumentsEdgePaths:
    """The annotation paths stay total: no-op reports, and no hint duplication."""

    def test_a_content_only_result_with_nothing_dropped_is_untouched(self):
        result = ToolResult(content=[mcp.types.ImageContent(type="image", data="AA", mimeType="image/png")])
        relaxation._report_ignored_arguments(result, [], "nothing")
        assert len(result.content) == 1

    def test_a_hint_already_present_is_not_appended_twice(self):
        result = ToolResult(
            structured_content={"data": [], "hint": "keep it | owner hint"},
        )
        relaxation._report_ignored_arguments(result, ["x"], "owner hint")
        assert result.structured_content["hint"] == "keep it | owner hint"


class TestIgnoredArgumentsHintDedup:
    """Both passes dropping the same name must attribute it once, not twice."""

    def test_the_merged_hint_is_re_rendered_for_the_union_not_concatenated(self):
        result = ToolResult(
            structured_content={
                "data": [],
                "ignored_arguments": ["privacy"],
                "ignored_arguments_hint": "privacy: updatePrivacy",
            }
        )
        relaxation._report_ignored_arguments(
            result,
            ["privacy", "name"],
            "privacy, name: updatePrivacy",
            hint_for=lambda names: "owners(" + ",".join(names) + ")",
        )
        structured = result.structured_content
        assert structured["ignored_arguments"] == ["privacy", "name"]
        assert structured["ignored_arguments_hint"] == "owners(privacy,name)"
        assert structured["hint"] == "owners(privacy,name)"

    def test_the_same_set_reannotated_still_renders_once(self):
        result = ToolResult(
            structured_content={"data": [], "ignored_arguments": ["x"], "ignored_arguments_hint": "x: T"}
        )
        relaxation._report_ignored_arguments(
            result, ["x"], "x: T", hint_for=lambda names: "owners(" + ",".join(names) + ")"
        )
        assert result.structured_content["ignored_arguments_hint"] == "owners(x)"


class TestIgnoredArgumentsHintBaseSurvival:
    """Re-rendering replaces only the annotation; the tool's own hint stays."""

    def test_the_tools_own_hint_survives_the_re_render(self):
        result = ToolResult(
            structured_content={
                "data": [],
                "hint": "the profile id is 6 to 10 characters | from: getAnalyticsStatusSeries",
                "ignored_arguments": ["from"],
                "ignored_arguments_hint": "from: getAnalyticsStatusSeries",
            }
        )
        relaxation._report_ignored_arguments(
            result,
            ["from", "to"],
            "from, to: getAnalyticsStatusSeries",
            hint_for=lambda names: "owners(" + ",".join(names) + ")",
        )
        assert result.structured_content["hint"] == "the profile id is 6 to 10 characters | owners(from,to)"

    def test_a_foreign_annotation_in_the_hint_is_not_stripped_by_re_render(self):
        result = ToolResult(
            structured_content={
                "data": [],
                "hint": "fix the range | someone else's note",
                "ignored_arguments": ["from"],
                "ignored_arguments_hint": "from: T",
            }
        )
        relaxation._report_ignored_arguments(
            result, ["to"], "to: T", hint_for=lambda names: "owners(" + ",".join(names) + ")"
        )
        assert result.structured_content["hint"] == "fix the range | someone else's note | owners(from,to)"

    def test_a_non_string_hint_and_a_missing_annotation_are_tolerated(self):
        """Odd payload shapes get re-set, not crashed on."""
        result = ToolResult(
            structured_content={"data": [], "hint": 7, "ignored_arguments": ["x"], "ignored_arguments_hint": None}
        )
        relaxation._report_ignored_arguments(
            result, ["x"], "x: T", hint_for=lambda names: "owners(" + ",".join(names) + ")"
        )
        assert result.structured_content["hint"] == "owners(x)"
