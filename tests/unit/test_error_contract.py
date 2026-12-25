"""Regression tests for the standardized structured error contract.

Every tool failure must surface as a dict of the form ``{"error": <str>, "code":
<str>, ...}`` - a stable, machine-readable shape LLM callers can predict and
branch on. These tests assert the contract holds across tools and across failure
classes (validation, access control, unsupported input, and HTTP/network errors).

The vehicle is a generated tool: :func:`spec_call` builds the :class:`SpecApiTool`
the server registers for one ``operationId`` and returns what a caller would
receive. That is what makes these contract tests rather than per-tool tests - the
contract has to hold for a tool nobody hand-wrote, so it is asserted against the
generator's own path through the access-controlled client.

SPDX-License-Identifier: MIT
"""

import json
from collections.abc import Callable, Iterator
from datetime import UTC
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastmcp.tools.base import ToolResult

from nextdns_mcp import clients as client_module
from nextdns_mcp import errors as errors_package
from nextdns_mcp import server
from nextdns_mcp.apps import tool_base as tool_base_module
from nextdns_mcp.apps.dashboard import callbacks as callbacks_mod
from nextdns_mcp.apps.plots import plotAnalytics
from nextdns_mcp.apps.tool_base import TypedArgumentTool
from nextdns_mcp.errors import (
    MAX_RESPONSE_BODY_CHARS,
    TRUNCATION_MARKER,
    ErrorCode,
    error_payload,
    http_error_payload,
    upstream_error_codes,
)
from nextdns_mcp.errors.body import MAX_BODY_DEPTH, MAX_BODY_ITEMS, MAX_BODY_KEYS
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.spec import tools as spec_tools
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.doh import dohLookup
from nextdns_mcp.transport import is_error_payload
from tests.unit._serving import serving


async def _unused_doh_lookup(**kwargs: Any) -> dict[str, Any]:
    """Stand-in DoH lookup for building the domainLookup tool; never called here."""
    return {}


@pytest.fixture
def mock_api_client(monkeypatch):
    """Install a mock client as the serving owner's lazy build.

    The autouse ``owned_server_resources`` fixture binds an owner that builds
    lazily, so patching the build factory here is enough: the first resolve
    in the test body builds this mock, and the test asserts against it.
    """
    client = AsyncMock()
    monkeypatch.setattr(client_module, "create_nextdns_client", lambda: client)
    return client


class _ResponseCM:
    """Minimal async context manager yielding a canned streaming response."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    async def __aenter__(self) -> httpx.Response:
        return self._response

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def spec_call() -> Callable[..., Any]:
    """Run one generated tool and return its payload, as a caller sees it."""
    routes = {route.operation_id: route for route in spec_tools.spec_routes()}

    async def _call(operation_id: str, **arguments: Any) -> Any:
        result = await spec_tools.SpecApiTool(
            routes[operation_id], delegated_handler=server._DELEGATED_HANDLERS.get(operation_id)
        ).run(arguments)
        return result.structured_content

    return _call


@pytest.fixture(autouse=True)
def owned_server_resources() -> Iterator[None]:
    """Bind serving resources: an API-client owner and a download registry.

    The client state and the download registry are owned on the serving
    server's ``ServerResources`` now (issue #642), so every test here needs
    them bound. Most tests install the mock client owner via
    ``mock_api_client``; the ACL-denial tests drive the transport directly
    and build a real (never served) client from the test environment, since
    denials fire before any network request. A download with no owning
    registry is refused before it streams, so the tool-level download
    contract test needs one bound to reach its failure mode.
    """
    with serving(ServerResources(api_client=client_module.ApiClientOwner(), downloads=logs_module.DownloadRegistry())):
        yield


@pytest.fixture(autouse=True)
def open_profile_access(monkeypatch):
    """Allow all profile read/write access unless a test narrows it."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-api-key")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")


def _assert_error_contract(result: Any) -> None:
    """Assert a failure has the standardized structured shape."""
    if isinstance(result, ToolResult):
        assert result.is_error
        result = result.structured_content
    assert isinstance(result, dict)
    assert "error" in result
    assert isinstance(result["error"], str) and result["error"]
    assert "code" in result
    assert isinstance(result["code"], str) and result["code"]


def _http_error(status_code: int) -> httpx.HTTPError:
    exc = cast(httpx.HTTPStatusError, httpx.HTTPError("boom"))
    exc.response = MagicMock(
        status_code=status_code,
        text=f"server said {status_code}",
        content=f"server said {status_code}".encode(),
    )
    return exc


class TestErrorPayloadShape:
    """The contract: a dict with a human message and a typed code."""

    def test_payload_has_error_and_code(self):
        payload = error_payload(ErrorCode.HTTP_ERROR, "HTTP error 500 in GET /x", status_code=500)
        assert payload["error"] == "HTTP error 500 in GET /x"
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 500

    def test_payload_codes_are_stable_strings(self):
        assert ErrorCode.INVALID_PROFILE_ID == "invalid_profile_id"
        assert ErrorCode.READ_ACCESS_DENIED == "read_access_denied"
        assert ErrorCode.WRITE_ACCESS_DENIED == "write_access_denied"
        assert ErrorCode.HTTP_ERROR == "http_error"
        assert ErrorCode.INTERNAL_ERROR == "internal_error"
        assert ErrorCode.INVALID_ENTRY_ID == "invalid_entry_id"
        assert ErrorCode.MISSING_REQUIRED_ARGUMENT == "missing_required_argument"

    def test_http_error_payload_surfaces_structured_json_body(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 403
        exc.response.json.return_value = {
            "error": "Read access denied for profile: abc123",
            "code": ErrorCode.READ_ACCESS_DENIED,
            "profile_id": "abc123",
        }
        payload = http_error_payload("msg", exc)
        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert payload["error"] == "Read access denied for profile: abc123"
        assert payload["status_code"] == 403

    def test_http_error_payload_non_json_body(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 500
        exc.response.json.side_effect = ValueError("not json")
        exc.response.text = "<html>500 Bad Gateway</html>"
        exc.response.content = b"<html>500 Bad Gateway</html>"
        payload = http_error_payload("msg", exc)
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 500
        assert payload["response_body"] == "<html>500 Bad Gateway</html>"
        assert payload["response_body_truncated"] is False

    def test_http_error_payload_bounds_oversized_structured_fields(self):
        # Issue #297: upstream documents are bounded before they enter the model's context.
        details = "d" * (100 * 1024)
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {"error": "Bad Request", "details": details}
        exc.response.text = '{"error": "Bad Request", "details": "' + details + '"}'
        payload = http_error_payload("msg", exc)
        assert payload["error"] == "Bad Request"
        assert payload["details"] == "d" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 400
        assert payload["response_body_truncated"] is True
        assert "response_body" not in payload

    def test_http_error_payload_bounds_oversized_typed_error_and_code_strings(self):
        # Issue #148 keeps the typed keys present for callers to branch on, but
        # their string values are bounded just like free-form fields so a huge
        # upstream ``error`` or ``code`` cannot flood the caller's context.
        big_error = "e" * (100 * 1024)
        big_code = "c" * (100 * 1024)
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {
            "error": big_error,
            "code": big_code,
            "details": "d" * (100 * 1024),
        }
        payload = http_error_payload("msg", exc)
        assert payload["error"] == "e" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER
        assert payload["code"] == "c" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER
        assert payload["details"] == "d" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_bounds_containers_under_typed_error_field(self):
        # A container under the typed ``error`` key must stay bounded at every depth.
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {
            "error": {"message": "z" * (100 * 1024), "code": "upstream_boom"},
        }
        payload = http_error_payload("msg", exc)
        assert payload["error"] == {
            "message": "z" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER,
            "code": "upstream_boom",
        }
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_bounds_nested_structured_values(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 429
        exc.response.json.return_value = {
            "error": "rate limit exceeded",
            "retryAfter": 10**9,
            "context": ["x" * (100 * 1024)],
            "meta": {"reason": "y" * (100 * 1024), "ok": True},
        }
        payload = http_error_payload("msg", exc)
        assert payload["error"] == "rate limit exceeded"
        assert payload["retryAfter"] == 10**9
        assert payload["context"] == ["x" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER]
        assert payload["meta"] == {"reason": "y" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER, "ok": True}
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_structured_error_container_is_never_stringified(self):
        # The structured-body guard decides on truthiness alone. Reading the field as
        # text first would traverse the whole container and allocate a string for it
        # before the depth, key, and item caps run - unbounded work for content the
        # bounder is about to cut anyway (WORK-519 review).
        class _ContainerThatRefusesToStr(list):
            def __str__(self) -> str:
                raise AssertionError("the structured-error guard must not stringify the error field")

        big = "x" * (100 * 1024)
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {"error": _ContainerThatRefusesToStr([big]), "code": "upstream_boom"}
        payload = http_error_payload("msg", exc)
        assert payload["error"] == [big[:MAX_RESPONSE_BODY_CHARS] + TRUNCATION_MARKER]
        assert payload["code"] == "upstream_boom"
        assert payload["status_code"] == 400
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_bounds_oversized_structured_field_key(self):
        # Issue #600: free-form keys reach the model just as values do, so they need the same bound.
        huge_key = "k" * (100 * 1024)
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {
            "error": "Bad Request",
            huge_key: "the field at fault",
            "detail": "quota exceeded",
        }
        payload = http_error_payload("msg", exc)
        bounded_key = "k" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER
        assert huge_key not in payload
        assert payload[bounded_key] == "the field at fault"
        assert payload["detail"] == "quota exceeded"
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_bounds_nested_dict_keys(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 429
        exc.response.json.return_value = {
            "error": "rate limit exceeded",
            "meta": {"k" * (100 * 1024): ["retry in 10s"], "ok": True},
        }
        payload = http_error_payload("msg", exc)
        assert payload["meta"] == {
            "k" * MAX_RESPONSE_BODY_CHARS + TRUNCATION_MARKER: ["retry in 10s"],
            "ok": True,
        }
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_truncated_keys_do_not_overwrite_each_other(self):
        # Truncated keys can collide; overwriting them would silently drop
        # fields from the upstream document.
        prefix = "p" * MAX_RESPONSE_BODY_CHARS
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {
            "error": "Bad Request",
            prefix + " one": "first",
            prefix + " two": "second",
            prefix + " three": "third",
        }
        payload = http_error_payload("msg", exc)
        cut_key = prefix + TRUNCATION_MARKER
        assert payload[cut_key] == "first"
        assert payload[f"{cut_key} [duplicate 2]"] == "second"
        assert payload[f"{cut_key} [duplicate 3]"] == "third"
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_non_string_keys_pass_through(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {"error": "Bad Request", 422: "the upstream status"}
        payload = http_error_payload("msg", exc)
        assert payload[422] == "the upstream status"
        assert "response_body_truncated" not in payload

    def test_http_error_payload_deeply_nested_document_is_bounded_not_a_crash(self):
        # Issue #753: deep nesting must not turn error handling itself into an
        # unhandled RecursionError.
        deep: dict[str, Any] = {"leaf": "value"}
        for _ in range(600):
            deep = {"nested": deep}
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {"error": "Bad Request", "context": deep}
        payload = http_error_payload("msg", exc)
        assert payload["error"] == "Bad Request"
        assert payload["response_body_truncated"] is True
        hops = 0
        node: Any = payload["context"]
        while isinstance(node, dict):
            node = node["nested"]
            hops += 1
        assert node is None
        assert hops == MAX_BODY_DEPTH

    def test_http_error_payload_oversized_list_is_capped_and_names_the_drop(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {"error": "Bad Request", "details": list(range(MAX_BODY_ITEMS + 5))}
        payload = http_error_payload("msg", exc)
        assert payload["details"] == [*range(MAX_BODY_ITEMS), {"_omitted_items": 5}]
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_wide_document_caps_free_form_keys_and_keeps_the_typed_ones(self):
        # The #753 key-count cap must not remove the typed fields callers
        # branch on (issue #148).
        wide = {f"field-{index}": index for index in range(MAX_BODY_KEYS + 10)}
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {"error": "Bad Request", **wide}
        payload = http_error_payload("msg", exc)
        assert payload["error"] == "Bad Request"
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 400
        kept = [key for key in payload if key.startswith("field-")]
        assert len(kept) == MAX_BODY_KEYS
        assert payload["response_body_truncated"] is True

    def test_http_error_payload_nested_small_document_is_complete(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 429
        exc.response.json.return_value = {
            "error": "rate limit exceeded",
            "context": ["quota exceeded", "retry in 10s"],
        }
        payload = http_error_payload("msg", exc)
        assert payload["context"] == ["quota exceeded", "retry in 10s"]
        assert "response_body_truncated" not in payload

    def test_http_error_payload_structured_small_document_is_complete(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 403
        exc.response.json.return_value = {
            "error": "Read access denied for profile: abc123",
            "code": ErrorCode.READ_ACCESS_DENIED,
            "profile_id": "abc123",
        }
        payload = http_error_payload("msg", exc)
        assert payload["error"] == "Read access denied for profile: abc123"
        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert payload["profile_id"] == "abc123"
        assert payload["status_code"] == 403
        assert "response_body" not in payload
        assert "response_body_truncated" not in payload

    def test_http_error_payload_truncates_oversized_body(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 502
        exc.response.json.side_effect = ValueError("not json")
        exc.response.text = "<html>" + ("x" * (1024 * 1024)) + "</html>"
        exc.response.content = b"<html>" + (b"x" * (1024 * 1024)) + b"</html>"
        payload = http_error_payload("msg", exc)
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["response_body_truncated"] is True
        assert payload["response_body"].startswith("<html>")
        assert payload["response_body"].endswith("... [truncated]")
        assert len(payload["response_body"]) <= MAX_RESPONSE_BODY_CHARS + len("... [truncated]")

    def test_http_error_payload_json_without_error_field(self):
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {"data": []}
        exc.response.text = ""
        exc.response.content = b""
        payload = http_error_payload("fallback message", exc)
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["error"] == "fallback message"
        assert "response_body" not in payload

    def test_http_error_payload_structured_error_with_data_key_is_still_an_error(self):
        # ADR 0010: is_error_payload requires "data" not in payload, so an
        # upstream "data" field on a structured error is renamed to
        # "upstream_data" rather than masking the failure as a success.
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock()
        exc.response.status_code = 400
        exc.response.json.return_value = {"error": "upstream failed", "data": {"partial": 1}}
        payload = http_error_payload("msg", exc)
        _assert_error_contract(payload)
        assert is_error_payload(payload) is True
        assert "data" not in payload
        assert payload["upstream_data"] == {"partial": 1}


class TestValidationErrorContract:
    """Validation failures return the structured shape (not an exception).

    On this surface the only validation a tool does locally is on the arguments it
    substitutes into the request path: those decide *which* endpoint is called, so a
    malformed one is refused here rather than sent upstream. Everything else is the
    API's answer, covered by the HTTP classes below.
    """

    @pytest.mark.asyncio
    async def test_profile_id_with_a_path_separator(self, spec_call):
        result = await spec_call("getAnalyticsStatus", profile_id="abc/def")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.INVALID_PROFILE_ID

    @pytest.mark.asyncio
    async def test_profile_id_with_parent_traversal(self, spec_call):
        result = await spec_call("getDenylist", profile_id="../abc123")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.INVALID_PROFILE_ID

    @pytest.mark.asyncio
    async def test_entry_id_with_a_query_separator(self, spec_call, mock_api_client):
        """An entry id is one path segment; a ``?`` would change the request's query."""
        result = await spec_call("deleteRewrite", profile_id="abc123", entry_id="x?id=1")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.INVALID_ENTRY_ID
        mock_api_client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_blank_path_argument_names_the_endpoint(self, spec_call, mock_api_client):
        result = await spec_call("getLogs", profile_id="")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert "GET /profiles/{profile_id}/logs" in result["error"]
        mock_api_client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_missing_entry_id_says_where_entry_ids_come_from(self, spec_call, mock_api_client):
        result = await spec_call("deleteRewrite", profile_id="abc123")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert "entry id" in result["hint"]
        mock_api_client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_delegated_download_still_needs_a_profile(self, spec_call, mock_api_client):
        """``downloadLogs`` is not a plain request, and still refuses a blank id."""
        result = await spec_call("downloadLogs", profile_id="")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        mock_api_client.stream.assert_not_called()


class TestUniformMissingArgumentCode:
    """An omitted required argument gets one code on every tool surface (ADR 0010 §3).

    The hand-written tool bases validate a call against the function signature
    before any request is built, so an empty call refuses as
    ``missing_required_argument`` - the same code the generated surface emits
    for an absent profile id - with a bounded message naming the missing
    argument. The message is rendered from the structured violations, never
    from the exception text, so pydantic's internal call-shape wrapper
    (``call[toolName]``) and its documentation URL never reach a caller.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("fn", "name"),
        [
            (dohLookup, "dohLookup"),
            (plotAnalytics, "plotAnalytics"),
            (callbacks_mod.make_domain_lookup(_unused_doh_lookup), "domainLookup"),
        ],
        ids=["dohLookup", "plotAnalytics", "domainLookup"],
    )
    async def test_an_empty_call_refuses_with_the_uniform_code(self, fn, name):
        tool = TypedArgumentTool.from_function(fn, name=name)
        result = await tool.run({})
        assert result.is_error is True
        payload = result.structured_content
        assert payload is not None
        assert payload["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert name in payload["error"]
        assert "call[" not in payload["error"]
        assert "pydantic.dev" not in payload["error"]

    @pytest.mark.asyncio
    async def test_seven_missing_violations_name_five_and_count_the_rest(self):
        """The bounded-violation contract holds on the tool-base surface too."""

        def needs_seven(a: int, b: int, c: int, d: int, e: int, f: int, g: int) -> dict[str, Any]:
            return {}

        tool = TypedArgumentTool.from_function(needs_seven, name="needsSeven")
        result = await tool.run({})
        assert result.is_error is True
        payload = result.structured_content
        assert payload is not None
        assert payload["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert "and 2 more" in payload["error"]
        assert "call[" not in payload["error"]
        assert "pydantic.dev" not in payload["error"]

    @pytest.mark.asyncio
    async def test_a_wrong_typed_argument_refuses_as_invalid_argument(self):
        """A present-but-unusable argument is invalid, not missing."""

        def needs_int(count: int) -> dict[str, Any]:
            return {}

        tool = TypedArgumentTool.from_function(needs_int, name="needsInt")
        result = await tool.run({"count": "not-an-int"})
        assert result.is_error is True
        payload = result.structured_content
        assert payload is not None
        assert payload["code"] == ErrorCode.INVALID_ARGUMENT
        assert "call[" not in payload["error"]
        assert "pydantic.dev" not in payload["error"]


class TestValidationRefusalInternals:
    """The refusal helpers degrade safely when the exception chain is unreadable.

    The real FastMCP failure chains a pydantic error behind its wrapper, but the
    helpers must not assume that shape: an exception with no structured
    violations anywhere reports no entries (so no wrapper text can leak), an
    ``errors`` method that predates the keyword arguments still renders, and an
    empty entry list falls back to the bare refusal sentence.
    """

    def test_an_exception_with_no_readable_violations_reports_no_entries(self):
        assert tool_base_module._pydantic_validation_entries(ValueError("boom")) == []

    def test_a_violation_reader_is_used_directly_when_the_exception_has_one(self):
        class _Readable(Exception):
            def errors(self, *, include_input: bool = False, include_url: bool = False):
                return [{"type": "missing_argument", "loc": ("domain",), "msg": "Missing required argument"}]

        entries = tool_base_module._pydantic_validation_entries(_Readable("x"))
        assert entries == [{"type": "missing_argument", "loc": ("domain",), "msg": "Missing required argument"}]

    def test_an_errors_method_without_keyword_arguments_still_renders(self):
        class _Legacy(Exception):
            def errors(self):
                return [{"type": "missing_argument", "loc": ("count",), "msg": "Missing required argument"}]

        entries = tool_base_module._pydantic_validation_entries(_Legacy("x"))
        refusal = tool_base_module._validation_refusal("needsInt", entries)
        assert refusal.is_error is True
        payload = refusal.structured_content
        assert payload is not None
        assert payload["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert "count: Missing required argument" in payload["error"]

    def test_an_empty_entry_list_falls_back_to_the_bare_refusal(self):
        refusal = tool_base_module._validation_refusal("demo", [])
        assert refusal.is_error is True
        payload = refusal.structured_content
        assert payload is not None
        assert payload["code"] == ErrorCode.INVALID_ARGUMENT
        assert payload["error"] == "demo arguments failed validation"


class TestAccessControlErrorContract:
    """ACL denials carry a typed code and preserve the denial reason."""

    @pytest.mark.asyncio
    async def test_read_denial_is_typed_with_reason(self, monkeypatch, spec_call):
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "xyz999")
        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "")
        result = await spec_call("getAnalyticsStatus", profile_id="abc123")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.READ_ACCESS_DENIED
        assert result["status_code"] == 403
        assert "Read access denied for profile: abc123" in result["error"]

    @pytest.mark.asyncio
    async def test_plot_read_denial_is_typed_with_reason(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "xyz999")
        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "")
        result = await plotAnalytics("status", "abc123")
        _assert_error_contract(result)
        payload = result.structured_content
        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert payload["status_code"] == 403
        assert "Read access denied for profile: abc123" in payload["error"]

    @pytest.mark.asyncio
    async def test_write_denial_is_typed_with_reason(self, monkeypatch, spec_call):
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "xyz999")
        result = await spec_call("addToDenylist", profile_id="abc123", id="x.com")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.WRITE_ACCESS_DENIED
        assert result["status_code"] == 403
        assert "Write access denied for profile: abc123" in result["error"]

    @pytest.mark.asyncio
    async def test_create_profile_refusal_keeps_its_existing_typed_payload(self, monkeypatch, spec_call):
        """The all-writable-protected refusal still answers with the original payload.

        The decision moved into ``AccessControlledClient``; the contract did not.
        The caller still gets ``invalid_argument`` / "no writable profile available"
        and not one request leaves the process. An upstream double counts any
        attempt to send it, because the ACL refusal fires before the network.
        """
        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "abc123")
        monkeypatch.setenv("NEXTDNS_PROTECTED_PROFILES", "abc123")
        with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock) as upstream:
            result = await spec_call("createProfile", name="new profile")
        _assert_error_contract(result)
        assert result == {"error": "no writable profile available", "code": "invalid_argument"}
        upstream.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upstream_403_is_http_error_not_acl_denial(self, mock_api_client, spec_call):
        """A genuine upstream 403 (raise_for_status) must NOT be mapped to an
        ACL denial: it keeps the existing http_error path (issue #178)."""
        mock_api_client.stream = MagicMock(side_effect=_http_error(403))
        result = await spec_call("getPrivacySettings", profile_id="abc123")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.HTTP_ERROR
        assert result["status_code"] == 403


class TestHttpErrorContract:
    """HTTP/network failures are structured and distinguishable by status_code."""

    @pytest.mark.asyncio
    async def test_get_tool_http_error_distinguishable(self, mock_api_client, spec_call):
        for status in (401, 403, 429, 500):
            mock_api_client.stream = MagicMock(side_effect=_http_error(status))
            result = await spec_call("getPrivacySettings", profile_id="abc123")
            _assert_error_contract(result)
            assert result["code"] == ErrorCode.HTTP_ERROR
            assert result["status_code"] == status

    @pytest.mark.asyncio
    async def test_analytics_endpoint_http_error(self, mock_api_client, spec_call):
        mock_api_client.stream = MagicMock(side_effect=_http_error(429))
        result = await spec_call("getAnalyticsStatus", profile_id="abc123", **{"from": "-1d"})
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.HTTP_ERROR
        assert result["status_code"] == 429

    @pytest.mark.asyncio
    async def test_logs_download_http_error(self, mock_api_client, spec_call):
        mock_api_client.stream = MagicMock(side_effect=_http_error(503))
        result = await spec_call("downloadLogs", profile_id="abc123")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.HTTP_ERROR
        assert result["status_code"] == 503
        assert "response_body" in result

    @pytest.mark.asyncio
    async def test_network_error_without_status(self, mock_api_client, spec_call):
        mock_api_client.stream = MagicMock(side_effect=httpx.ConnectError("network down"))
        result = await spec_call("getPrivacySettings", profile_id="abc123")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.HTTP_ERROR
        assert result["status_code"] is None
        assert "response_body" not in result

    @pytest.mark.asyncio
    async def test_unexpected_error_is_internal(self, mock_api_client, spec_call):
        mock_api_client.stream = MagicMock(side_effect=RuntimeError("boom"))
        result = await spec_call("getPrivacySettings", profile_id="abc123")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.INTERNAL_ERROR


class TestEmptyResponseContract:
    """An endpoint that answers with nothing still answers in the contract's shape."""

    @pytest.mark.asyncio
    async def test_a_204_answers_success_without_a_body(self, mock_api_client, spec_call):
        """``DELETE`` returns 204 with no body, and there is no JSON to hand back.

        Inventing ``{}`` would leave a caller unable to tell a deleted entry from an
        empty list, so the transport names the outcome.
        """
        response = httpx.Response(
            204, content=b"", request=httpx.Request("DELETE", "https://api.nextdns.io/rewrites/x")
        )
        mock_api_client.stream = MagicMock(return_value=_ResponseCM(response))
        result = await spec_call("deleteRewrite", profile_id="abc123", entry_id="example.com")
        assert result == {"success": True}


class TestPlotAndDohErrorContract:
    """plotAnalytics and dohLookup also honor the contract."""

    @pytest.mark.asyncio
    async def test_plot_unsupported_metric(self, monkeypatch):
        monkeypatch.delenv("NEXTDNS_DEFAULT_PROFILE", raising=False)
        result = await plotAnalytics("domains")
        _assert_error_contract(result)
        assert result.structured_content["code"] == ErrorCode.UNSUPPORTED_METRIC

    @pytest.mark.asyncio
    async def test_plot_invalid_interval(self, monkeypatch):
        monkeypatch.delenv("NEXTDNS_DEFAULT_PROFILE", raising=False)
        result = await plotAnalytics("status", interval=30)
        _assert_error_contract(result)
        assert result.structured_content["code"] == ErrorCode.INVALID_ARGUMENT

    @pytest.mark.asyncio
    async def test_plot_no_data(self, mock_api_client, monkeypatch):
        # The profile is named explicitly: the binding's config snapshot was
        # taken before this test ran, so the env default would not be seen.
        wrapped = AsyncMock(return_value={"meta": {"series": {"times": []}}, "data": []})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)
        result = await plotAnalytics("status", profile_id="abc123")
        _assert_error_contract(result)
        assert result.structured_content["code"] == ErrorCode.NO_DATA

    @pytest.mark.asyncio
    async def test_plot_http_error(self, mock_api_client, monkeypatch):
        wrapped = AsyncMock(return_value={"error": "boom", "code": ErrorCode.HTTP_ERROR, "status_code": 500})
        monkeypatch.setattr("nextdns_mcp.transport.api_request_payload", wrapped)
        result = await plotAnalytics("status", profile_id="abc123")
        _assert_error_contract(result)
        assert result.structured_content["code"] == ErrorCode.HTTP_ERROR
        assert result.structured_content["status_code"] == 500

    @pytest.mark.asyncio
    async def test_doh_unsupported_metric_style_codes(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "zzz999")
        monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "zzz999")
        result = await dohLookup("example.com", "abc123", "A")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.READ_ACCESS_DENIED


class TestUpstreamErrorDocument:
    """The NextDNS plural ``errors`` document is surfaced as typed values.

    Upstream reports failures as ``{"errors": [{"code": ...}]}``, and does so
    behind either a 4xx or (for some endpoints) a 2xx status. Callers need the
    upstream code as a value to branch on, and a 2xx error document must not be
    handed back as if it were a data payload.
    """

    def test_extracts_codes_in_order(self):
        assert upstream_error_codes({"errors": [{"code": "duplicate"}]}) == ["duplicate"]
        assert upstream_error_codes({"errors": [{"code": "format"}, {"code": "extraneous"}]}) == [
            "format",
            "extraneous",
        ]

    def test_ignores_non_error_documents(self):
        assert upstream_error_codes({"data": []}) == []
        assert upstream_error_codes({"errors": []}) == []
        assert upstream_error_codes({"errors": "nope"}) == []
        assert upstream_error_codes(None) == []

    def test_has_upstream_error_scans_past_the_diagnostic_cap(self):
        from nextdns_mcp.errors import has_upstream_error

        detail_only = {"errors": [{"detail": f"d{index}"} for index in range(25)]}
        coded_after_cap = {"errors": [*detail_only["errors"], {"code": "duplicate"}]}
        assert has_upstream_error(detail_only) is False
        assert has_upstream_error(coded_after_cap) is True
        assert has_upstream_error({"errors": []}) is False
        assert has_upstream_error({"errors": "nope"}) is False
        assert has_upstream_error(None) is False

    @pytest.mark.asyncio
    async def test_2xx_error_code_past_the_cap_is_not_returned_as_data(self, mock_api_client, spec_call):
        """Error detection must not stop at the 20-entry diagnostic output cap."""
        document = {"errors": [{"detail": f"d{index}"} for index in range(20)] + [{"code": "duplicate"}]}
        response = httpx.Response(
            200,
            content=json.dumps(document).encode(),
            request=httpx.Request("GET", "https://api.nextdns.io/profiles/abc123"),
        )
        mock_api_client.stream = MagicMock(return_value=_ResponseCM(response))

        result = await spec_call("getProfile", profile_id="abc123")

        _assert_error_contract(result)
        assert is_error_payload(result) is True
        assert result["code"] == ErrorCode.HTTP_ERROR
        assert result["status_code"] == 200

    def test_http_error_payload_surfaces_codes(self):
        exc = httpx.HTTPError("dup")
        body = '{"errors":[{"code":"duplicate"}]}'
        exc.response = MagicMock(status_code=400, text=body)
        exc.response.json.return_value = {"errors": [{"code": "duplicate"}]}
        payload = http_error_payload("boom", exc)
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["upstream_code"] == "duplicate"
        assert payload["upstream_codes"] == ["duplicate"]

    @pytest.mark.asyncio
    async def test_2xx_error_document_becomes_a_typed_error(self, mock_api_client, spec_call):
        """An upstream 2xx carrying an error document must not look like data."""
        response = httpx.Response(
            200,
            content=b'{"errors":[{"code":"notFound"}]}',
            request=httpx.Request("GET", "https://api.nextdns.io/profiles/abc123"),
        )
        mock_api_client.stream = MagicMock(return_value=_ResponseCM(response))
        result = await spec_call("getProfile", profile_id="abc123")
        _assert_error_contract(result)
        assert result["code"] == ErrorCode.HTTP_ERROR
        assert result["status_code"] == 200
        assert result["upstream_code"] == "notFound"

    @pytest.mark.asyncio
    async def test_4xx_error_document_with_data_key_is_flagged_as_error(self, mock_api_client):
        """A non-2xx error body carrying both ``error`` and ``data`` must return ``is_error=True``."""
        response = httpx.Response(
            400,
            json={"error": "upstream failed", "data": {"partial": 1}},
            request=httpx.Request("GET", "https://api.nextdns.io/profiles/abc123"),
        )
        mock_api_client.stream = MagicMock(return_value=_ResponseCM(response))
        tool = spec_tools.SpecApiTool({route.operation_id: route for route in spec_tools.spec_routes()}["getProfile"])
        result = await tool.run({"profile_id": "abc123"})
        assert result.is_error is True
        assert result.structured_content["error"] == "upstream failed"
        assert result.structured_content["upstream_data"] == {"partial": 1}
        assert "data" not in result.structured_content

    @pytest.mark.asyncio
    async def test_2xx_data_payload_still_passes_through(self, mock_api_client, spec_call):
        """Normalization is limited to error documents: real data is untouched."""
        response = httpx.Response(
            200, content=b'{"data": [{"id": "x.com"}]}', request=httpx.Request("GET", "https://api.nextdns.io/profiles")
        )
        mock_api_client.stream = MagicMock(return_value=_ResponseCM(response))
        result = await spec_call("listProfiles")
        assert result == {"data": [{"id": "x.com"}]}


class TestUnreadableAndOversizedBodies:
    """The failure reporter cannot become a second failure.

    Two real shapes broke the old ``response.text`` read: a streaming response
    whose body was never read raises ``httpx.ResponseNotRead`` (a RuntimeError)
    from ``.text``/``.json()`` - reproduced on a streaming 503, where the
    payload builder crashed instead of describing the failure - and a huge
    unparseable body was decoded whole just to slice 2 KB off it. Both are
    now total: the body reports as absent or bounded, never as a crash.
    """

    class _StreamNotRead:
        """Shaped like an httpx streaming response whose body was never read."""

        status_code = 503

        @property
        def content(self) -> bytes:
            raise RuntimeError("Attempted to access this property on a streaming response")

        @property
        def text(self) -> str:
            raise RuntimeError("Attempted to access this property on a streaming response")

        def json(self) -> object:
            raise RuntimeError("Attempted to access this property on a streaming response")

    def test_body_text_of_an_unread_stream_is_none_not_a_crash(self):
        from nextdns_mcp.errors import response_body_text

        assert response_body_text(self._StreamNotRead()) is None

    def test_error_payload_describes_a_streaming_failure_without_reading_it(self):
        import httpx

        from nextdns_mcp.errors import ErrorCode, http_error_payload

        exc = httpx.HTTPError("upstream 503 mid-stream")
        exc.response = self._StreamNotRead()  # type: ignore[attr-defined]
        payload = http_error_payload("download failed", exc)
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 503
        assert "response_body" not in payload

    def test_a_text_only_stub_is_read_as_is(self):
        from nextdns_mcp.errors import response_body_text

        stub = SimpleNamespace(text="plain text body")
        assert response_body_text(stub) == "plain text body"

    def test_a_text_only_stub_that_raises_is_none_not_a_crash(self):
        from nextdns_mcp.errors import response_body_text

        class _TextRaises:
            @property
            def text(self) -> str:
                raise RuntimeError("no body for you")

        assert response_body_text(_TextRaises()) is None

    def test_a_huge_multibyte_body_is_sliced_not_decoded_whole(self):
        from nextdns_mcp.errors import MAX_RESPONSE_BODY_CHARS, response_body_text

        body = ("データ" * 300_000).encode("utf-8")
        stub = SimpleNamespace(content=body)
        text = response_body_text(stub)
        assert text is not None
        assert text.startswith("データ")
        # The slice carries the multibyte margin, so the decode yields whole
        # codepoints well past the character cap it exists to serve.
        assert len(text) >= MAX_RESPONSE_BODY_CHARS


class TestPreParseErrorBodyGuard:
    """``http_error_payload`` inspects a bounded slice before ever calling ``response.json()``."""

    @staticmethod
    def _response_with_json_spy(status_code: int, content: bytes) -> MagicMock:
        response = MagicMock()
        response.status_code = status_code
        response.content = content
        response.headers = {}
        return response

    def test_html_error_page_is_never_json_decoded(self):
        body = b"<html>" + (b"x" * (1024 * 1024)) + b"</html>"
        response = self._response_with_json_spy(502, body)
        exc = httpx.HTTPError("bad gateway")
        exc.response = response

        payload = http_error_payload("fallback", exc)

        response.json.assert_not_called()
        assert payload["response_body_truncated"] is True
        assert payload["response_body"].startswith("<html>")
        assert len(payload["response_body"]) <= MAX_RESPONSE_BODY_CHARS + len(TRUNCATION_MARKER)

    def test_oversized_json_error_object_is_never_json_decoded(self):
        from nextdns_mcp.errors.http import MAX_ERROR_JSON_BYTES

        raw = json.dumps({"error": "e" * MAX_ERROR_JSON_BYTES}).encode()
        assert len(raw) > MAX_ERROR_JSON_BYTES
        response = self._response_with_json_spy(400, raw)
        exc = httpx.HTTPError("bad request")
        exc.response = response

        payload = http_error_payload("fallback", exc)

        response.json.assert_not_called()
        assert payload["response_body_truncated"] is True
        assert len(payload["response_body"]) <= MAX_RESPONSE_BODY_CHARS + len(TRUNCATION_MARKER)

    @pytest.mark.parametrize("prefix", [b"[1, 2, 3]", b"plain text", b"  \n<html>oops</html>"])
    def test_non_object_body_is_never_json_decoded(self, prefix: bytes):
        response = self._response_with_json_spy(400, prefix)
        exc = httpx.HTTPStatusError(
            "bad request",
            request=httpx.Request("GET", "https://api.nextdns.io/x"),
            response=cast(httpx.Response, response),
        )

        payload = http_error_payload("fallback", exc)

        response.json.assert_not_called()
        assert payload["code"] == ErrorCode.HTTP_ERROR

    def test_whitespace_padded_json_error_object_is_parsed(self):
        document = {"error": "Read access denied for profile: abc123", "code": ErrorCode.READ_ACCESS_DENIED}
        response = self._response_with_json_spy(403, b"  \n\t" + json.dumps(document).encode())
        response.json.return_value = document
        exc = httpx.HTTPError("forbidden")
        exc.response = response

        payload = http_error_payload("fallback", exc)

        response.json.assert_called_once()
        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert payload["status_code"] == 403

    def test_malformed_json_object_falls_back_to_bounded_prefix(self):
        response = self._response_with_json_spy(400, b'{"error": "unterminated')
        response.json.side_effect = ValueError("invalid json")
        exc = httpx.HTTPError("bad request")
        exc.response = response

        payload = http_error_payload("fallback", exc)

        response.json.assert_called_once()
        assert payload["response_body"] == '{"error": "unterminated'
        assert payload["response_body_truncated"] is False


class TestUpstreamAndPayloadBounds:
    """Upstream codes, summary sentences, and the final payload all stay bounded."""

    def test_upstream_codes_count_and_length_are_bounded(self):
        from nextdns_mcp.errors.upstream import MAX_UPSTREAM_CODE_CHARS, MAX_UPSTREAM_CODES

        document = {"errors": [{"code": f"c{index}-" + "x" * 5000} for index in range(MAX_UPSTREAM_CODES + 5)]}
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(status_code=400, content=b'{"errors": []}', json=MagicMock(return_value=document))

        payload = http_error_payload("HTTP error in GET /x", exc)

        assert len(payload["upstream_codes"]) == MAX_UPSTREAM_CODES
        for code in payload["upstream_codes"]:
            assert len(code) == MAX_UPSTREAM_CODE_CHARS + len(TRUNCATION_MARKER)
            assert code.endswith(TRUNCATION_MARKER)
        assert payload["upstream_code"] == payload["upstream_codes"][0]
        assert "x" * (MAX_UPSTREAM_CODE_CHARS + 1) not in payload["error"]

    def test_upstream_detail_and_parameter_sentences_are_bounded(self):
        from nextdns_mcp.errors.upstream import MAX_UPSTREAM_DETAIL_CHARS

        document = {
            "errors": [
                {"code": "enum", "detail": "d" * 5000, "source": {"parameter": "p" * 5000}},
                {"code": "type", "detail": "d" * 5000},
            ]
        }
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(status_code=400, content=b'{"errors": []}', json=MagicMock(return_value=document))

        payload = http_error_payload("HTTP error in GET /x", exc)

        capped = "d" * MAX_UPSTREAM_DETAIL_CHARS + TRUNCATION_MARKER
        assert (
            f"upstream: {capped} (parameter: {'p' * MAX_UPSTREAM_DETAIL_CHARS}{TRUNCATION_MARKER}); {capped}"
            in payload["error"]
        )
        assert len(payload["error"]) < 2000

    def test_wide_structured_document_is_capped_to_final_payload_budget(self):
        from nextdns_mcp.errors.body import MAX_ERROR_PAYLOAD_CHARS

        wide = {f"field-{index}": "v" * MAX_RESPONSE_BODY_CHARS for index in range(50)}
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(
            status_code=400, content=b'{"error": "bad"}', json=MagicMock(return_value={"error": "bad", **wide})
        )

        payload = http_error_payload("msg", exc)

        assert len(json.dumps(payload)) <= MAX_ERROR_PAYLOAD_CHARS
        assert payload["error"] == "bad"
        assert payload["code"] == ErrorCode.HTTP_ERROR
        assert payload["status_code"] == 400
        assert payload["response_body_truncated"] is True
        assert payload["omitted_fields"] > 0

    def test_final_payload_cap_reserves_room_for_truncation_metadata(self):
        from nextdns_mcp.errors.body import MAX_ERROR_PAYLOAD_CHARS, _payload_size

        # The fitter lands just under the cap before adding response_body_truncated
        # and omitted_fields; without reserving room for those keys it exceeds it.
        document = {
            "error": "\x00" * 2048,
            "code": "\x00" * 2048,
            "a": "\x00" * 1685,
            "b": "\x00" * 1685,
            "c": "\x00" * 100,
        }
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(status_code=400, content=b'{"error":"bad"}', json=MagicMock(return_value=document))

        payload = http_error_payload("msg", exc)

        assert payload["response_body_truncated"] is True
        assert "omitted_fields" in payload
        assert _payload_size(payload) <= MAX_ERROR_PAYLOAD_CHARS

    def test_final_payload_cap_bounds_json_escaped_essential_containers(self):
        from nextdns_mcp.errors.body import MAX_ERROR_PAYLOAD_CHARS, _payload_size

        # Control characters in both keys and values serialize sixfold (\uXXXX),
        # pushing the bounded essentials past the cap unless their serialized
        # size is checked and tightened.
        nested_error = {("\x00" * 511) + str(index): "\x00" * 512 for index in range(3)}
        document = {
            "error": nested_error,
            "code": "\x00" * 2048,
            "status_code": "\x00" * 2048,
            "upstream_code": "\x00" * 2048,
        }
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(status_code=400, content=b'{"error":{}}', json=MagicMock(return_value=document))

        payload = http_error_payload("msg", exc)

        assert payload["response_body_truncated"] is True
        assert all(key in payload for key in ("error", "code", "status_code", "upstream_code"))
        assert _payload_size(payload) <= MAX_ERROR_PAYLOAD_CHARS

    def test_final_payload_cap_counts_non_ascii_as_escaped(self):
        from nextdns_mcp.errors.body import MAX_ERROR_PAYLOAD_CHARS

        document = {"error": "\u00e9" * 1500, "code": "\u00e9" * 1500, **{f"f{i}": "\u00e9" * 1500 for i in range(5)}}
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(status_code=400, content=b'{"error":"bad"}', json=MagicMock(return_value=document))

        payload = http_error_payload("msg", exc)

        assert payload["response_body_truncated"] is True
        assert len(json.dumps(payload)) <= MAX_ERROR_PAYLOAD_CHARS

    def test_final_payload_cap_keeps_two_kb_error_when_essentials_fit(self):
        from nextdns_mcp.errors.body import MAX_ERROR_PAYLOAD_CHARS, _payload_size

        document = {
            "error": "e" * 1800,
            "code": "c" * 1800,
            **{f"f{i}": "v" * MAX_RESPONSE_BODY_CHARS for i in range(7)},
        }
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(status_code=400, content=b'{"error":"bad"}', json=MagicMock(return_value=document))

        payload = http_error_payload("msg", exc)

        assert _payload_size(payload) <= MAX_ERROR_PAYLOAD_CHARS
        assert payload["error"] == "e" * 1800
        assert payload["code"] == "c" * 1800
        assert payload["status_code"] == 400
        assert payload["omitted_fields"] > 0

    def test_final_payload_cap_bounds_non_bmp_nested_essentials(self):
        from nextdns_mcp.errors.body import MAX_ERROR_PAYLOAD_CHARS, _payload_size

        # Non-BMP keys escape to 12 ASCII characters each. Every essential is a
        # dict of four such keys whose values are themselves dicts, so the 512-
        # character pass keeps all four keys (over cap) and only the tight
        # per-value pass with a nested-key cap brings the result under it. At
        # the pre-fix head this document serialized to ~25,000 characters.
        emoji = "\U0001d400"
        nested = {(emoji * 480) + str(index): {"z": "v"} for index in range(4)}
        document = {
            "error": nested,
            "code": nested,
            "status_code": nested,
            "upstream_code": nested,
        }
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(status_code=400, content=b'{"error":{}}', json=MagicMock(return_value=document))

        payload = http_error_payload("msg", exc)

        assert all(key in payload for key in ("error", "code", "status_code", "upstream_code"))
        assert _payload_size(payload) <= MAX_ERROR_PAYLOAD_CHARS
        assert payload["response_body_truncated"] is True

    def test_final_payload_cap_bounds_wide_integer_essentials(self):
        from nextdns_mcp.errors.body import MAX_ERROR_PAYLOAD_CHARS, _payload_size

        # 4200-digit integers stay within Python's default 4300-digit limit
        # (no interpreter-wide state change); four of them serialize to
        # ~16,800 characters, past the cap unless the number bounder cuts them.
        huge = int("9" * 4200)
        document = {
            "error": huge,
            "code": huge,
            "status_code": huge,
            "upstream_code": huge,
        }
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(status_code=400, content=b'{"error":"bad"}', json=MagicMock(return_value=document))

        payload = http_error_payload("msg", exc)

        assert all(key in payload for key in ("error", "code", "status_code", "upstream_code"))
        assert _payload_size(payload) <= MAX_ERROR_PAYLOAD_CHARS
        assert payload["response_body_truncated"] is True

    def test_nested_container_under_typed_error_is_tightly_bounded_when_over_cap(self):
        from nextdns_mcp.errors.body import MAX_ERROR_PAYLOAD_CHARS

        # Every individual string fits MAX_RESPONSE_BODY_CHARS, so the field walk
        # keeps all 50 keys under ``error`` (~100 KiB) until the final payload cap.
        nested_error = {f"k{index}": "z" * MAX_RESPONSE_BODY_CHARS for index in range(50)}
        exc = httpx.HTTPError("boom")
        exc.response = MagicMock(
            status_code=400, content=b'{"error": {}}', json=MagicMock(return_value={"error": nested_error})
        )

        payload = http_error_payload("msg", exc)

        assert len(json.dumps(payload)) <= MAX_ERROR_PAYLOAD_CHARS
        assert payload["response_body_truncated"] is True
        assert "omitted_fields" not in payload


class TestRateLimitHeaders:
    """HTTP 429 Retry-After and X-RateLimit-* headers surface cleanly on payloads."""

    def test_structured_429_surfaces_numeric_retry_after_and_metadata(self):
        exc = httpx.HTTPError("429")
        exc.response = MagicMock(
            status_code=429,
            headers={
                "Retry-After": "12.5",
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "   ",
            },
        )
        exc.response.json.return_value = {"error": "Too many requests", "code": "http_error"}

        payload = http_error_payload("rate limited", exc)

        assert payload["status_code"] == 429
        assert payload["retry_after"] == 12.5
        assert payload["rate_limit_limit"] == "100"
        assert payload["rate_limit_remaining"] == "0"
        assert "rate_limit_reset" not in payload

    def test_generic_429_parses_http_date_and_clamps_past_dates(self):
        from datetime import datetime, timedelta
        from email.utils import format_datetime

        future_hdr = format_datetime(datetime.now(UTC) + timedelta(seconds=30))
        exc = httpx.HTTPError("rate limited")
        exc.response = SimpleNamespace(
            status_code=429,
            text="slow down",
            headers={"Retry-After": future_hdr, "X-RateLimit-Reset": "1700000000"},
            json=MagicMock(side_effect=ValueError("not json")),
        )

        payload = http_error_payload("HTTP error in PATCH /privacy", exc)
        assert 20.0 <= payload["retry_after"] <= 35.0
        assert payload["rate_limit_reset"] == "1700000000"

    def test_parse_retry_after_edge_cases(self):
        from nextdns_mcp.errors.rate_limit import _parse_retry_after

        assert _parse_retry_after(None) is None
        assert _parse_retry_after("") is None
        assert _parse_retry_after("   ") is None
        assert _parse_retry_after("-5") == 0.0
        assert _parse_retry_after("nan") is None
        assert _parse_retry_after("inf") is None
        assert _parse_retry_after("not-a-date") is None
        assert _parse_retry_after("Wed, 21 Oct 2015 07:28:00") == 0.0

    def test_non_429_and_missing_headers_do_not_attach_retry_after(self):
        exc_500 = httpx.HTTPError("500")
        exc_500.response = SimpleNamespace(
            status_code=500,
            text="oops",
            headers={"Retry-After": "10"},
            json=MagicMock(side_effect=ValueError),
        )
        assert "retry_after" not in http_error_payload("err", exc_500)

        exc_no_headers = httpx.HTTPError("429")
        exc_no_headers.response = SimpleNamespace(
            status_code=429,
            text="rate limited",
            json=MagicMock(side_effect=ValueError),
        )
        assert "retry_after" not in http_error_payload("err", exc_no_headers)

    def test_structured_429_with_spoofed_status_code_still_attaches_headers(self):
        exc = httpx.HTTPError("429")
        exc.response = MagicMock(
            status_code=429,
            headers={"Retry-After": "12", "X-RateLimit-Limit": "100"},
            json=MagicMock(return_value={"error": "Too many requests", "code": "http_error", "status_code": 200}),
        )

        payload = http_error_payload("rate limited", exc)

        assert payload["status_code"] == 429
        assert payload["upstream_status_code"] == 200
        assert payload["retry_after"] == 12.0
        assert payload["rate_limit_limit"] == "100"

    def test_structured_400_with_spoofed_429_does_not_attach_headers(self):
        exc = httpx.HTTPError("400")
        exc.response = MagicMock(
            status_code=400,
            headers={"Retry-After": "12", "X-RateLimit-Limit": "100"},
            json=MagicMock(return_value={"error": "Bad request", "code": "http_error", "status_code": 429}),
        )

        payload = http_error_payload("bad request", exc)

        assert payload["status_code"] == 400
        assert payload["upstream_status_code"] == 429
        assert "retry_after" not in payload
        assert "rate_limit_limit" not in payload

    @pytest.mark.parametrize("bad_code", ["", "   ", None, 404, ["bad"], {"nested": "x"}])
    def test_structured_error_replaces_blank_or_non_string_code(self, bad_code):
        exc = httpx.HTTPError("400")
        exc.response = MagicMock(
            status_code=400,
            headers={},
            json=MagicMock(return_value={"error": "Bad request", "code": bad_code}),
        )

        payload = http_error_payload("bad request", exc, fallback_code="validation_error")

        assert payload["code"] == "validation_error"
        assert payload["status_code"] == 400
        assert "upstream_status_code" not in payload

    def test_structured_error_preserves_matching_status_code_without_duplicate(self):
        exc = httpx.HTTPError("400")
        exc.response = MagicMock(
            status_code=400,
            headers={},
            json=MagicMock(return_value={"error": "Bad request", "code": "custom_code", "status_code": 400}),
        )

        payload = http_error_payload("bad request", exc, fallback_code="http_error")

        assert payload["code"] == "custom_code"
        assert payload["status_code"] == 400
        assert "upstream_status_code" not in payload

    def test_structured_error_with_none_status_code_preserves_upstream_status_code(self):
        exc = httpx.HTTPError("err")
        exc.response = SimpleNamespace(
            status_code=None,
            headers={},
            json=MagicMock(return_value={"error": "Bad request", "code": "custom_code", "status_code": 418}),
        )

        payload = http_error_payload("bad request", exc, fallback_code="http_error")

        assert payload["code"] == "custom_code"
        assert payload["status_code"] == 418
        assert "upstream_status_code" not in payload


class TestStructuredErrorBoundingIsPure:
    """``bound_structured_fields`` returns a bounded copy; the input keeps its contents."""

    def test_the_input_document_is_not_rewritten(self):
        from nextdns_mcp.errors.body import bound_structured_fields

        original = {
            "error": "upstream said no",
            "code": "http_error",
            "details": {"blob": "y" * (MAX_RESPONSE_BODY_CHARS + 500), "keep": "small"},
        }
        bounded, truncated = bound_structured_fields(original)

        assert truncated is True
        assert bounded is not original
        assert str(bounded["details"]["blob"]).endswith(TRUNCATION_MARKER)
        assert len(str(bounded["details"]["blob"])) <= MAX_RESPONSE_BODY_CHARS + len(TRUNCATION_MARKER)
        assert original["details"]["blob"] == "y" * (MAX_RESPONSE_BODY_CHARS + 500)
        assert original["details"]["keep"] == "small"

    def test_an_already_bounded_document_reports_no_cut(self):
        from nextdns_mcp.errors.body import bound_structured_fields

        original = {"error": "fine", "code": "http_error", "status_code": 400}
        bounded, truncated = bound_structured_fields(original)

        assert truncated is False
        assert bounded == original
        assert bounded is not original


PUBLISHED_SURFACE = (
    "BODY_SLICE_BYTES",
    "ErrorCode",
    "MAX_RESPONSE_BODY_CHARS",
    "NextDNSAuthError",
    "NextDNSError",
    "NextDNSRateLimitError",
    "NextDNSResponseTooLargeError",
    "NextDNSServerError",
    "TRUNCATION_MARKER",
    "cap_with_marker",
    "error_payload",
    "http_error_payload",
    "response_body_text",
    "upstream_error_codes",
    "upstream_error_details",
)

MODULE_INTERNAL_HELPERS = (
    "_BODY_BOUNDS",
    "_add_upstream_diagnosis",
    "_attach_error_body",
    "_attach_rate_limit_headers",
    "_attach_x_ratelimit_metadata",
    "_bound_structured_fields",
    "_bound_value",
    "_cap_with_marker",
    "_parse_http_date_delay",
    "_parse_retry_after",
    "_read_response_body_prefix",
    "_structured_error_payload",
    "_upstream_error_items",
    "_upstream_error_summary",
)


def test_errors_package_publishes_its_whole_surface() -> None:
    """Callers import these names from the package root, and the root publishes every one."""
    for name in PUBLISHED_SURFACE:
        assert hasattr(errors_package, name), f"{name} is no longer reachable from nextdns_mcp.errors"
        assert name in errors_package.__all__, f"{name} is not in the package root's __all__"


def test_errors_package_root_hides_module_internals() -> None:
    """Each parser's ``_``-prefixed helpers are named in the module that owns them.

    The root resolves only the published surface; a helper surfacing there
    again is a private name crossing a module boundary.
    """
    for name in MODULE_INTERNAL_HELPERS:
        assert not hasattr(errors_package, name), f"{name} is reachable from the package root again"
