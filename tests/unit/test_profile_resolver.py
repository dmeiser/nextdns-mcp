"""Unit tests for the centralized profile resolver utility.

``resolve_profile_id`` is used by the three composite tools (``plotAnalytics``,
``dohLookup``, ``overviewDashboard``) and by ``SpecApiTool._run_delegated``
(``downloadLogs``); the remaining generated tools resolve the id as a path
placeholder in ``spec_tools`` instead, and a missing one is refused there
before any request. Every call site is registered below, because each decides
whether a call is made at all.

SPDX-License-Identifier: MIT
"""

import os
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from nextdns_mcp import clients as client_module
from nextdns_mcp import utils as utils_module
from nextdns_mcp.apps.dashboard import overviewDashboard
from nextdns_mcp.apps.plots import plotAnalytics
from nextdns_mcp.errors import ErrorCode
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.spec import tools as spec_tools
from nextdns_mcp.tools.doh import dohLookup
from nextdns_mcp.utils import resolve_default_profile, resolve_profile_id
from tests.unit._serving import serving


@pytest.fixture
def clean_env(monkeypatch):
    """Clean environment for each test."""
    for key in list(os.environ.keys()):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch.setenv


@pytest.fixture
def mock_api_client(monkeypatch, request):
    """Replace the module-level api_client with a mock."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "test-api-key")
    client = AsyncMock()
    monkeypatch.setattr(client_module, "create_nextdns_client", lambda: client)
    resources_cm = serving(ServerResources(api_client=client_module.ApiClientOwner()))
    resources_cm.__enter__()
    request.addfinalizer(lambda: resources_cm.__exit__(None, None, None))
    return client


_PROFILE_ID_SITES = [
    ("doh", lambda pid: dohLookup("example.com", pid, "A")),
    ("plot", lambda pid: plotAnalytics("status", profile_id=pid)),
    ("dashboard", lambda pid: overviewDashboard(profile_id=pid)),
]

_DELEGATED_PROFILE_ID_SITES = ["downloadLogs"]


class TestResolveProfileIdWithDefault:
    """Tests for resolve_profile_id with default fallback (allow_default=True)."""

    @pytest.mark.parametrize("profile_id", ["abc123", "ab12xyz0", "abc123def0"])
    def test_returns_explicit_valid_profile_string(self, profile_id):
        resolved, error = resolve_profile_id(profile_id)
        assert resolved == profile_id
        assert error is None

    def test_returns_explicit_valid_profile_int(self):
        resolved, error = resolve_profile_id(123456)
        assert resolved == "123456"
        assert error is None

    def test_falls_back_to_default_profile_when_none(self, clean_env):
        clean_env("NEXTDNS_DEFAULT_PROFILE", "def456")
        resolved, error = resolve_profile_id(None)
        assert resolved == "def456"
        assert error is None

    def test_falls_back_to_default_profile_when_empty_string(self, clean_env):
        clean_env("NEXTDNS_DEFAULT_PROFILE", "def456")
        resolved, error = resolve_profile_id("")
        assert resolved == "def456"
        assert error is None

    def test_falls_back_to_default_profile_when_whitespace_only(self, clean_env):
        """A whitespace-only string carries no id, so it selects the default like ``""`` does."""
        clean_env("NEXTDNS_DEFAULT_PROFILE", "def456")
        resolved, error = resolve_profile_id("   ")
        assert resolved == "def456"
        assert error is None

    def test_zero_profile_id_is_invalid_not_missing(self, clean_env):
        """profile_id=0 is falsy but present: it must surface as invalid, never select the default."""
        clean_env("NEXTDNS_DEFAULT_PROFILE", "def456")
        resolved, error = resolve_profile_id(0)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.INVALID_PROFILE_ID
        assert error["error"] == "Invalid profile_id format: 0"

    def test_zero_profile_id_is_invalid_even_without_default(self, clean_env):
        resolved, error = resolve_profile_id(0)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.INVALID_PROFILE_ID

    def test_returns_missing_error_when_no_profile_and_no_default(self, clean_env):
        resolved, error = resolve_profile_id(None)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert "No profile_id provided and NEXTDNS_DEFAULT_PROFILE not set" in error["error"]
        assert "Provide profile_id parameter" in error.get("hint", "")

    def test_returns_missing_error_when_empty_string_and_no_default(self, clean_env):
        resolved, error = resolve_profile_id("")
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert "No profile_id provided and NEXTDNS_DEFAULT_PROFILE not set" in error["error"]

    @pytest.mark.parametrize(
        "invalid_id",
        [
            "abc/def",
            "AbC123",
            "ABCDEF",
            "abc",
            "a" * 40,
            "abc_def",
            "abc-def",
            "abc.def",
            "abc/../def",
            # ``$`` matched before a trailing newline, so an id with one validated
            # and then built a URL httpx refused to parse (issue #747).
            "abc123\n",
            "abcdefghijkl\n",
        ],
    )
    def test_rejects_invalid_explicit_profile_format(self, invalid_id):
        resolved, error = resolve_profile_id(invalid_id)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.INVALID_PROFILE_ID
        assert error["error"] == f"Invalid profile_id format: {invalid_id}"

    def test_rejects_invalid_default_profile_format(self, clean_env):
        clean_env("NEXTDNS_DEFAULT_PROFILE", "invalid_def")
        resolved, error = resolve_profile_id(None)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.INVALID_PROFILE_ID
        assert error["error"] == "Invalid profile_id format: invalid_def"


class TestResolveProfileIdMandatory:
    """Tests for resolve_profile_id without default fallback (allow_default=False)."""

    def test_accepts_valid_profile_string(self):
        resolved, error = resolve_profile_id("abc123", allow_default=False)
        assert resolved == "abc123"
        assert error is None

    def test_accepts_valid_profile_int(self):
        resolved, error = resolve_profile_id(123456, allow_default=False)
        assert resolved == "123456"
        assert error is None

    def test_reports_none_as_missing_even_if_default_profile_is_configured(self, clean_env):
        clean_env("NEXTDNS_DEFAULT_PROFILE", "def456")
        resolved, error = resolve_profile_id(None, allow_default=False)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert error["error"] == (
            "profile_id is required for this tool; NEXTDNS_DEFAULT_PROFILE is not used by this operation"
        )

    def test_reports_empty_string_as_missing_even_if_default_profile_is_configured(self, clean_env):
        clean_env("NEXTDNS_DEFAULT_PROFILE", "def456")
        resolved, error = resolve_profile_id("", allow_default=False)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT

    @pytest.mark.parametrize("falsy_id", [0, False], ids=["zero", "false"])
    def test_reports_falsy_non_blank_values_as_invalid_even_if_default_profile_is_configured(self, falsy_id, clean_env):
        clean_env("NEXTDNS_DEFAULT_PROFILE", "def456")
        resolved, error = resolve_profile_id(falsy_id, allow_default=False)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.INVALID_PROFILE_ID
        assert error["error"] == f"Invalid profile_id format: {falsy_id}"

    @pytest.mark.parametrize("blank_id", ["   ", "\t\n"], ids=["spaces", "tabs-and-newline"])
    def test_reports_whitespace_only_as_missing_even_if_default_profile_is_configured(self, blank_id, clean_env):
        clean_env("NEXTDNS_DEFAULT_PROFILE", "def456")
        resolved, error = resolve_profile_id(blank_id, allow_default=False)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert error["error"] == (
            "profile_id is required for this tool; NEXTDNS_DEFAULT_PROFILE is not used by this operation"
        )

    @pytest.mark.parametrize(
        "invalid_id",
        [
            "abc/def",
            "AbC123",
            "ABCDEF",
            "abc",
            "a" * 40,
            "abc_def",
            "abc-def",
            "abc.def",
            "abc/../def",
        ],
    )
    def test_rejects_invalid_profile_format_when_mandatory(self, invalid_id):
        resolved, error = resolve_profile_id(invalid_id, allow_default=False)
        assert resolved is None
        assert error is not None
        assert error["code"] == ErrorCode.INVALID_PROFILE_ID
        assert error["error"] == f"Invalid profile_id format: {invalid_id}"


class TestResolveDefaultProfile:
    """The shared fail-closed wrapper the three composite tools resolve through.

    ``resolve_default_profile`` answers ``(id, None)`` or ``(None, error)`` and
    fills in ``internal_error`` when the resolver itself answers neither, so no
    composite tool needs its own ``if pid is None`` guard again - a per-tool
    ``assert`` would be stripped by ``python -O`` into a ``/profiles/None/...`` URL.
    """

    def test_resolves_with_default_fallback(self, clean_env):
        clean_env("NEXTDNS_DEFAULT_PROFILE", "abc123")
        assert resolve_default_profile(None) == ("abc123", None)

    def test_missing_profile_stays_missing(self, clean_env):
        resolved = resolve_default_profile(None)
        assert resolved[0] is None
        assert resolved[1] is not None
        assert resolved[1]["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT

    def test_malformed_profile_stays_invalid(self):
        resolved = resolve_default_profile("nope!")
        assert resolved[0] is None
        assert resolved[1] is not None
        assert resolved[1]["code"] == ErrorCode.INVALID_PROFILE_ID

    def test_resolver_answering_neither_is_internal_error(self, monkeypatch):
        monkeypatch.setattr(utils_module, "resolve_profile_id", lambda *a, **kw: (None, None))
        resolved = resolve_default_profile("any")
        assert resolved[0] is None
        assert resolved[1] is not None
        assert resolved[1]["code"] == ErrorCode.INTERNAL_ERROR


class TestProfileIdCallSites:
    """Every ``resolve_profile_id`` call site must distinguish absent from malformed.

    An omitted ``profile_id`` is an absent argument (``missing_required_argument``), not
    a malformed one: the resolver must never quote a value the caller never sent
    back at the LLM driving the tool. And neither answer may be reached by way of
    a request — a call with no id it could authorize must stop at the resolver.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "call", [site[1] for site in _PROFILE_ID_SITES], ids=[site[0] for site in _PROFILE_ID_SITES]
    )
    @pytest.mark.parametrize("omitted", [None, ""], ids=["none", "blank"])
    async def test_omitted_profile_id_reports_missing(self, call, omitted, mock_api_client):
        result = await call(omitted)
        payload = result.structured_content if hasattr(result, "structured_content") else result
        assert payload["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert mock_api_client.request.await_count == 0, "the call reached the network without a profile id"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "call",
        [site[1] for site in _PROFILE_ID_SITES],
        ids=[site[0] for site in _PROFILE_ID_SITES],
    )
    async def test_malformed_profile_id_reports_invalid(self, call, mock_api_client):
        result = await call("nope!")
        payload = result.structured_content if hasattr(result, "structured_content") else result
        assert payload["code"] == ErrorCode.INVALID_PROFILE_ID
        assert payload["error"] == "Invalid profile_id format: nope!"
        assert mock_api_client.request.await_count == 0, "the malformed id was sent upstream anyway"


class TestDelegatedProfileIdCallSite:
    """``SpecApiTool._run_delegated`` (``downloadLogs``) fails closed on every resolver outcome.

    An omitted id on a delegated operation reports ``missing_required_argument``
    (the generated endpoint's required-parameter contract), so it is registered
    separately from ``_PROFILE_ID_SITES``. A resolver that answers ``(None, None)``
    must never reach the guarded downloader as the literal string ``"None"``.
    """

    @pytest.fixture
    def download_handler(self) -> AsyncMock:
        return AsyncMock(return_value={"ok": True})

    @pytest.fixture
    def download_tool(self, download_handler) -> spec_tools.SpecApiTool:
        routes = {cast(str, route.operation_id): route for route in spec_tools.spec_routes()}
        return spec_tools.SpecApiTool(routes["downloadLogs"], delegated_handler=download_handler)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("site", _DELEGATED_PROFILE_ID_SITES)
    @pytest.mark.parametrize("omitted", [None, ""], ids=["none", "blank"])
    async def test_omitted_profile_id_reports_missing_required_argument(
        self, site, omitted, download_tool, download_handler
    ):
        result = await download_tool.run({} if omitted is None else {"profile_id": omitted})
        assert result.is_error is True
        assert result.structured_content["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        download_handler.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("site", _DELEGATED_PROFILE_ID_SITES)
    async def test_malformed_profile_id_reports_invalid(self, site, download_tool, download_handler):
        result = await download_tool.run({"profile_id": "nope!"})
        assert result.is_error is True
        assert result.structured_content["code"] == ErrorCode.INVALID_PROFILE_ID
        download_handler.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("site", _DELEGATED_PROFILE_ID_SITES)
    async def test_integer_profile_id_is_coerced_to_str(
        self, site: str, download_tool: Any, download_handler: Any
    ) -> None:
        result = await download_tool.run({"profile_id": 123456})
        assert result.is_error is False
        download_handler.assert_awaited_once_with("123456")

    @pytest.mark.asyncio
    async def test_a_non_string_profile_id_is_refused_by_the_compiled_schema(
        self, download_tool: Any, download_handler: Any
    ) -> None:
        """The shape guard only judges strings; other types reach the schema validator.

        An object whose ``__str__`` is a valid id slips past the malformed-id
        guard (which only inspects ``str`` values) and past normalization (which
        coerces only ints), so the delegated route validates the surviving
        arguments against the published schema before the handoff: the schema's
        ``type: string`` refuses the object, and the guarded downloader is never
        called with a stringified value the schema would have rejected.
        """

        class _Stringifiable:
            def __str__(self) -> str:
                return "abc123"

        result = await download_tool.run({"profile_id": _Stringifiable()})
        assert result.is_error is True
        assert result.structured_content["code"] == ErrorCode.INVALID_ARGUMENT
        assert "profile_id" in result.structured_content["error"]
        download_handler.assert_not_awaited()


class TestGeneratedToolProfileGuard:
    """A generated tool refuses an absent profile id before any request is made.

    It does not call ``resolve_profile_id``: the id is a path template
    placeholder, and an unfilled one would be sent upstream as the literal
    ``/profiles/{profile_id}/...`` — a URL the access-control layer cannot
    authorize, because there is no profile id in it to check. So the generator
    reports the missing argument itself, naming the endpoint it cannot build.
    """

    @pytest.fixture
    def recorder(self, monkeypatch) -> list[dict[str, Any]]:
        """Stand in for the HTTP layer so the guard's "no request" claim is observable.

        The list it returns is what the endpoint received: an empty list after a
        call means the tool refused before it built a request.
        """
        seen: list[dict[str, Any]] = []

        async def fake_payload(method: str, url: str, params=None, json_body=None):
            seen.append({"method": method, "url": url})
            return {"data": []}

        monkeypatch.setattr(spec_tools, "api_request_payload", fake_payload)
        return seen

    @pytest.fixture
    def routes(self) -> dict[str, Any]:
        return {cast(str, route.operation_id): route for route in spec_tools.spec_routes()}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation_id", ["getDenylist", "clearLogs", "getAnalyticsDomains"])
    async def test_a_blank_profile_id_is_refused_without_a_request(self, operation_id, routes, recorder):
        payload = (await spec_tools.SpecApiTool(routes[operation_id]).run({"profile_id": ""})).structured_content
        assert payload["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert "profile_id" in payload["error"]
        assert recorder == [], "the unfilled path placeholder was sent upstream"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation_id", ["getDenylist", "clearLogs"])
    async def test_a_whitespace_only_profile_id_is_refused_as_missing(self, operation_id, routes, recorder):
        """Blank is not the only shape that means "no id".

        A whitespace id is not a value to reject as unsafe - it is an id the
        caller never filled in, and "this endpoint needs profile_id" is the
        actionable thing to say about it (the old contract called it invalid,
        which sent the caller hunting for a malformed id it never typed).
        Nothing is substituted into the path and nothing is sent either way.
        """
        payload = (await spec_tools.SpecApiTool(routes[operation_id]).run({"profile_id": "   "})).structured_content
        assert payload["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert recorder == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation_id", ["getDenylist", "clearLogs"])
    async def test_an_omitted_profile_id_is_refused_too(self, operation_id, routes, recorder):
        payload = (await spec_tools.SpecApiTool(routes[operation_id]).run({})).structured_content
        assert payload["code"] == ErrorCode.MISSING_REQUIRED_ARGUMENT
        assert recorder == []

    @pytest.mark.asyncio
    async def test_a_filled_profile_id_builds_the_endpoint(self, routes, recorder):
        """The guard has to leave a good call alone, or it would be a blanket refusal."""
        result = await spec_tools.SpecApiTool(routes["getDenylist"]).run({"profile_id": "abc123"})
        assert result.structured_content == {"data": []}
        assert recorder == [{"method": "GET", "url": "/profiles/abc123/denylist"}]
