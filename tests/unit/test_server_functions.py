"""Tests for server.py helper functions and tools."""

import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from nextdns_mcp.clients import AccessDeniedError, create_nextdns_client
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.tools import doh as doh_module
from nextdns_mcp.tools.doh import (
    _build_doh_metadata,
    _normalize_and_validate_record_type,
    dohLookup,
)
from tests.unit._serving import serving


@pytest.fixture
def clean_env(monkeypatch):
    """Clean environment for each test."""
    for key in list(os.environ.keys()):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch.setenv


@pytest.fixture(autouse=True)
def allow_doh_read_access(monkeypatch, clean_env):
    """Allow all DoH lookups by opening the readable profile gate via the env.

    Depends on ``clean_env`` so the gate is opened after the environment is
    stripped, not before.
    """
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")


class _ResponseCM:
    """Minimal async context manager yielding a canned response."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    async def __aenter__(self) -> httpx.Response:
        return self._response

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture(autouse=True)
async def mock_doh_client(monkeypatch):
    """Install a mock persistent DoH client so no test hits the network.

    The persistent client lives behind an explicit owner (issues #149, #642):
    the fixture adopts the mock into one owner and binds it as the serving
    server's resources for the test.
    """
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_response = httpx.Response(
        200,
        request=httpx.Request("GET", "https://dns.nextdns.io/abc123/dns-query"),
        json={"Status": 0, "Answer": [{"data": "1.2.3.4"}]},
    )
    mock_client.stream = MagicMock(return_value=_ResponseCM(mock_response))
    with serving(ServerResources(doh_client_owner=doh_module.DohClientOwner(client=mock_client))):
        yield mock_client


class TestCreateNextDNSClient:
    """Tests for create_nextdns_client function."""

    def test_creates_client_with_api_key(self, clean_env):
        """Test creating client with API key set in static headers at initialization."""
        clean_env("NEXTDNS_API_KEY", "test-key")
        clean_env("NEXTDNS_HTTP_TIMEOUT", "30")

        client = create_nextdns_client()

        assert not isinstance(client, httpx.AsyncClient)  # composition, not inheritance (issue #639)
        assert "X-Api-Key" in client.headers
        assert client.base_url == "https://api.nextdns.io"

    def test_client_has_correct_headers(self, clean_env):
        """Test client has all required headers."""
        clean_env("NEXTDNS_API_KEY", "test-key")

        client = create_nextdns_client()

        assert client.headers["Accept"] == "application/json"
        assert client.headers["Content-Type"] == "application/json"


class TestAccessDeniedError:
    """Tests for the typed AccessDeniedError raised by the ACL layer (issue #178)."""

    def test_carries_reason_code_and_profile(self):
        """The exception carries the denial reason, typed code, and profile id."""
        error = AccessDeniedError("Write denied", code="write_access_denied", profile_id="abc123")

        assert str(error) == "Write denied"
        assert error.code == "write_access_denied"
        assert error.profile_id == "abc123"

    def test_default_code_and_profile(self):
        """The typed code defaults to access_denied and profile_id to empty."""
        error = AccessDeniedError("denied")

        assert error.code == "access_denied"
        assert error.profile_id == ""

    def test_is_plain_exception_not_httpx(self):
        """ACL denials are typed exceptions, not fake httpx responses."""
        import httpx

        assert not isinstance(AccessDeniedError("denied"), httpx.HTTPError)


class TestNormalizeAndValidateRecordType:
    """Tests for _normalize_and_validate_record_type function."""

    def test_validates_valid_types(self):
        """Test validates valid DNS record types."""
        valid_types = ["A", "AAAA", "CNAME", "MX", "TXT"]

        for record_type in valid_types:
            is_valid, normalized = _normalize_and_validate_record_type(record_type)
            assert is_valid is True
            assert normalized == record_type.upper()

    def test_validates_lowercase_types(self):
        """Test validates lowercase record types."""
        is_valid, normalized = _normalize_and_validate_record_type("a")
        assert is_valid is True
        assert normalized == "A"

    def test_rejects_invalid_types(self):
        """Test rejects invalid DNS record types."""
        is_valid, normalized = _normalize_and_validate_record_type("INVALID")
        assert is_valid is False
        assert normalized == "INVALID"


class TestBuildDohMetadata:
    """Tests for _build_doh_metadata function."""

    def test_builds_metadata_dict(self):
        """Test builds metadata dictionary."""
        doh_url = "https://dns.nextdns.io/abc123"
        metadata = _build_doh_metadata("abc123", "example.com", "A", doh_url, 0)

        assert isinstance(metadata, dict)
        assert metadata["profile_id"] == "abc123"
        assert metadata["query_domain"] == "example.com"
        assert metadata["query_type"] == "A"
        assert metadata["doh_endpoint"] == f"{doh_url}?name=example.com&type=A"
        assert metadata["status_description"] == "NOERROR - Success"

    def test_includes_doh_url(self):
        """Test includes DoH URL in metadata."""
        doh_url = "https://dns.nextdns.io/abc123"
        metadata = _build_doh_metadata("abc123", "example.com", "A", doh_url, None)

        assert "doh_endpoint" in metadata
        assert doh_url in metadata["doh_endpoint"]
        assert "status_description" not in metadata


class TestDohLookupImpl:
    """Tests for dohLookup function."""

    @pytest.mark.asyncio
    async def test_no_profile_returns_error(self, clean_env):
        """Test returns error when no profile_id and no default."""
        result = await dohLookup("example.com", None, "A")

        assert "error" in result
        assert "No profile_id provided" in result["error"]
        assert "hint" in result

    @pytest.mark.asyncio
    async def test_invalid_record_type_returns_error(self, clean_env):
        """Test returns error for invalid record type."""
        clean_env("NEXTDNS_DEFAULT_PROFILE", "abc123")

        result = await dohLookup("example.com", "abc123", "INVALID")

        assert "error" in result
        assert "Invalid record type: INVALID" in result["error"]

    @pytest.mark.asyncio
    async def test_successful_lookup(self, clean_env, mock_doh_client):
        """Test successful DNS lookup."""
        clean_env("NEXTDNS_HTTP_TIMEOUT", "30")

        result = await dohLookup("example.com", "abc123", "A")

        assert "Status" in result["data"]
        assert "_metadata" in result

    @pytest.mark.asyncio
    async def test_http_error_returns_error_dict(self, clean_env, mock_doh_client):
        """Test HTTP error returns error dict."""
        clean_env("NEXTDNS_HTTP_TIMEOUT", "30")

        mock_doh_client.stream = MagicMock(side_effect=httpx.HTTPError("Connection failed"))

        result = await dohLookup("example.com", "abc123", "A")

        assert "error" in result
        assert "HTTP error" in result["error"]


class TestServerEntrypoints:
    """The entrypoint contracts that keep ``server.py`` and the package
    ``__main__`` entrypoint at full statement and branch coverage inside the
    hermetic unit subset.

    The owner lifecycle (publish/reuse/absent), the ``run_server`` composition,
    the snapshot path of ``build_mcp_server``, and both module entrypoints —
    the re-exec hand-off and the in-process path — are exercised here with the
    process boundary stubbed, never with a real ``exec``: the guards run the
    real module code through ``runpy``, exactly as ``python -m`` would.
    """

    def test_delegated_download_logs_resolves_the_module_at_call_time(self, clean_env, monkeypatch):
        """The downloadLogs handler forwards to the guarded downloader, resolved on
        its module at call time so the boundary is stubbable without a real client."""
        from nextdns_mcp import server
        from nextdns_mcp.tools import logs as logs_module

        calls: list[str] = []

        def fake_download(profile_id: str) -> str:
            calls.append(profile_id)
            return f"downloaded:{profile_id}"

        monkeypatch.setattr(logs_module, "download_logs_to_tempfile", fake_download)

        assert server._delegate_download_logs("abc123") == "downloaded:abc123"
        assert calls == ["abc123"]

    def test_no_owner_is_a_loud_error(self, clean_env):
        """Without a published owner there is nothing to serve: fail loudly
        instead of building a stray server."""
        from nextdns_mcp import server
        from nextdns_mcp.errors import StateOwnershipError

        token = server.mcp_server_owner.set(None)
        try:
            with pytest.raises(StateOwnershipError):
                server.current_mcp_server_owner()
        finally:
            server.mcp_server_owner.reset(token)

    def test_configure_publishes_an_owner_and_builds_once(self, clean_env, monkeypatch):
        """The first configure() publishes this context's owner and builds the
        server on purpose; later calls serve that owner's same instance."""
        from nextdns_mcp import server

        built: list[str] = []

        def build() -> str:
            built.append("stand-in")
            return "stand-in-server"

        monkeypatch.setattr(server, "build_mcp_server", build)
        token = server.mcp_server_owner.set(None)
        try:
            first = server.configure()
            assert first == "stand-in-server"
            assert built == ["stand-in"]
            assert server.configure() == "stand-in-server"
            assert built == ["stand-in"], "the published owner serves the same server, not a rebuild"
        finally:
            server.mcp_server_owner.reset(token)

    def test_run_server_validates_then_runs(self, clean_env, monkeypatch):
        """run_server applies the logging setup, validates the configuration,
        and runs the shared server with the resolved run options."""
        from nextdns_mcp import server

        ran: list[dict[str, object]] = []

        class StandIn:
            def run(self, **kwargs: object) -> None:
                ran.append(kwargs)

        monkeypatch.setattr(server, "configure_logging", lambda: None)
        monkeypatch.setattr(server, "validate_configuration", lambda: None)
        monkeypatch.setattr(server, "build_mcp_server", lambda: StandIn())
        token = server.mcp_server_owner.set(None)
        try:
            server.run_server()
        finally:
            server.mcp_server_owner.reset(token)
        assert ran == [{}], "the stripped environment resolves to the stdio transport"

    def test_build_mcp_server_uses_the_supplied_snapshot(self, clean_env, monkeypatch):
        """A caller-supplied snapshot is used as-is; the environment is not read
        again behind the caller's back."""
        from nextdns_mcp import server
        from nextdns_mcp.config import ServerConfig

        snapshot = ServerConfig.from_env()

        def refuse_env_snapshot(**kwargs: object) -> ServerConfig:
            raise AssertionError("the supplied snapshot must not re-read the environment")

        monkeypatch.setattr(server.ServerConfig, "from_env", refuse_env_snapshot)
        built = server.build_mcp_server(snapshot)
        assert isinstance(built, server.FastMCP)

    def test_module_entrypoint_reexecs_when_not_shell_exported(self, clean_env, monkeypatch):
        """fastmcp was already imported before load_dotenv could run, so the
        module entrypoint hands off to the package entrypoint instead of
        serving with a stale settings object."""
        import sys

        import dotenv

        from nextdns_mcp import server

        monkeypatch.delenv("FASTMCP_CHECK_FOR_UPDATES", raising=False)
        monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)

        execs: list[tuple[str, list[str], dict[str, str]]] = []

        def fake_execvpe(program: str, args: list[str], env: dict[str, str]) -> None:
            execs.append((program, args, env))
            raise SystemExit(0)

        monkeypatch.setattr(server.os, "execvpe", fake_execvpe)
        monkeypatch.setattr(server, "run_server", lambda: pytest.fail("the re-exec path must not run in-process"))

        with pytest.raises(SystemExit):
            server._run_module_entrypoint()

        assert len(execs) == 1
        assert execs[0][0] == sys.executable
        assert execs[0][1][:3] == [sys.executable, "-m", "nextdns_mcp"]
        assert os.environ.get("FASTMCP_CHECK_FOR_UPDATES") == "off"

    def test_module_entrypoint_runs_in_process_when_shell_exported(self, clean_env, monkeypatch):
        """A shell-exported value already took effect when fastmcp was imported:
        the entrypoint runs the server in this process, no re-exec."""
        import dotenv

        from nextdns_mcp import server

        monkeypatch.setenv("FASTMCP_CHECK_FOR_UPDATES", "stable")
        monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)

        ran: list[bool] = []
        monkeypatch.setattr(server, "run_server", lambda: ran.append(True))

        server._run_module_entrypoint()

        assert ran == [True]
        assert os.environ.get("FASTMCP_CHECK_FOR_UPDATES") == "stable"

    def test_server_module_main_guard_runs_the_entrypoint(self, clean_env, monkeypatch):
        """``python -m nextdns_mcp.server`` reaches the module guard and hands
        off through the package entrypoint. The real module code runs through
        runpy with the exec boundary stubbed; the dropped module is restored by
        the autouse fixture, exactly as the config-import tests do."""
        import runpy
        import sys

        import dotenv

        from nextdns_mcp import server

        monkeypatch.delenv("FASTMCP_CHECK_FOR_UPDATES", raising=False)
        monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)

        def fake_execvpe(program: str, args: list[str], env: dict[str, str]) -> None:
            raise SystemExit(0)

        monkeypatch.setattr(server.os, "execvpe", fake_execvpe)
        sys.modules.pop("nextdns_mcp.server", None)

        with pytest.raises(SystemExit):
            runpy.run_module("nextdns_mcp.server", run_name="__main__")

    def test_package_main_loads_env_and_runs_the_server(self, clean_env, monkeypatch):
        """The package entrypoint loads the operator's .env, defaults the update
        check off, and runs the server. The server module is resolved through
        importlib (not the package attribute) because main() binds run_server
        from a fresh sys.modules import."""
        import importlib

        import nextdns_mcp.__main__ as entry

        server = importlib.import_module("nextdns_mcp.server")
        monkeypatch.delenv("FASTMCP_CHECK_FOR_UPDATES", raising=False)

        loaded: list[bool] = []
        monkeypatch.setattr(entry, "load_dotenv", lambda *args, **kwargs: loaded.append(True))
        ran: list[bool] = []
        monkeypatch.setattr(server, "run_server", lambda: ran.append(True))

        entry.main()

        assert loaded == [True]
        assert ran == [True]
        assert os.environ.get("FASTMCP_CHECK_FOR_UPDATES") == "off"

    def test_package_main_guard_runs_main(self, clean_env, monkeypatch):
        """``python -m nextdns_mcp`` reaches the package guard and runs main();
        runpy executes the real module code the way the interpreter does."""
        import importlib
        import runpy
        import sys

        import dotenv

        monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
        server = importlib.import_module("nextdns_mcp.server")

        ran: list[bool] = []
        monkeypatch.setattr(server, "run_server", lambda: ran.append(True))

        sys.modules.pop("nextdns_mcp.__main__", None)
        runpy.run_module("nextdns_mcp", run_name="__main__")

        assert ran == [True]
        assert os.environ.get("FASTMCP_CHECK_FOR_UPDATES") == "off"
