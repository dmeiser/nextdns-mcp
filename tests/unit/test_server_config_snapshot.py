"""Regression tests for the per-server immutable configuration snapshot.

The three oracle probes from the card are covered here directly: two embedded
servers keep their own settings after the process environment changes, one
generative-UI decision governs one build, and startup validation rejects an
unsupported tool-search mode.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, ClassVar, Self, cast

import httpx
import pytest
from fastmcp import FastMCP

from nextdns_mcp import catalog, config
from nextdns_mcp import clients as client_module
from nextdns_mcp import resources as resources_module
from nextdns_mcp import server as server_module
from nextdns_mcp.apps.generative import provider as generative
from nextdns_mcp.call_log import CallLogMiddleware, call_log_path
from nextdns_mcp.config import ServerConfig
from nextdns_mcp.resources import ServerResources, server_lifespan, server_resources
from nextdns_mcp.server import build_mcp_server
from nextdns_mcp.server_factory import create_mcp_server
from nextdns_mcp.tools import doh
from nextdns_mcp.tools.logs import redirects
from nextdns_mcp.tools.logs import stream as stream_module
from nextdns_mcp.utils import resolve_profile_id
from tests.unit._serving import serving


class _FakeResponse:
    """A streaming response shaped the way ``write_stream_to_tempfile`` reads one."""

    def __init__(self, url: str, *, chunks: list[bytes]) -> None:
        self.request = httpx.Request("GET", url)
        self.status_code = 200
        self.headers = httpx.Headers({"content-type": "text/csv"})
        self._chunks = chunks
        self._consumed = False

    @property
    def has_redirect_location(self) -> bool:
        return False

    @property
    def is_error(self) -> bool:
        return False

    @property
    def is_stream_consumed(self) -> bool:
        return self._consumed

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        self._consumed = True

    async def aiter_raw(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        self._consumed = True

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class _RecordingRedirectClient:
    """The unauthenticated redirect client, recording what timeout it used."""

    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = responses
        self.cookies: dict[str, str] = {}
        self.construct_timeouts: list[Any] = []
        self.request_timeouts: list[Any] = []

    def stream(self, method: str, url: Any, **kwargs: Any) -> _FakeResponse:
        self.request_timeouts.append(kwargs.get("timeout"))
        return self.responses.pop(0)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        return None


def test_snapshot_keeps_each_servers_default_profile(monkeypatch) -> None:
    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "aaa111")
    server_a = build_mcp_server()
    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "bbb222")
    server_b = build_mcp_server()

    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "ccc333")
    assert resolve_profile_id()[0] == "ccc333"

    resources_a = server_resources(server_a)
    resources_b = server_resources(server_b)
    assert resources_a.config.default_profile == "aaa111"
    assert resources_b.config.default_profile == "bbb222"

    monkeypatch.setattr(config, "request_resources", lambda: resources_a)
    assert resolve_profile_id()[0] == "aaa111"

    monkeypatch.setattr(config, "request_resources", lambda: resources_b)
    assert resolve_profile_id()[0] == "bbb222"


def test_snapshot_freezes_values_and_reads_secret_file_from_snapshot(monkeypatch, tmp_path) -> None:
    key_file = tmp_path / "api-key"
    key_file.write_text("secret-file-key\n", encoding="utf-8")
    monkeypatch.setenv("NEXTDNS_API_BASE", "https://one.example/")
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "7.5")
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "40")
    monkeypatch.setenv("NEXTDNS_REQUEST_MAX_BYTES", "2048")
    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "aaa111")
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")

    snapshot = ServerConfig.from_env()

    monkeypatch.delenv("NEXTDNS_API_BASE")
    monkeypatch.delenv("NEXTDNS_API_KEY_FILE")
    monkeypatch.setenv("NEXTDNS_API_KEY", "process-key")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "99")
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "1")
    monkeypatch.setenv("NEXTDNS_REQUEST_MAX_BYTES", "1024")
    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "bbb222")
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "off")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "bm25")

    assert snapshot.api_base == "https://one.example"
    assert snapshot.api_key == "secret-file-key"
    assert snapshot.http_timeout == 7.5
    assert snapshot.download_max_bytes == 40
    assert snapshot.download_escape_formulas is False
    assert snapshot.request_max_bytes == 2048
    assert snapshot.default_profile == "aaa111"
    assert snapshot.generative_ui_enabled is True
    assert snapshot.tool_search_mode == "off"


def test_snapshot_can_carry_the_builds_generative_decision(monkeypatch) -> None:
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "off")
    snapshot = ServerConfig.from_env(generative_ui_enabled=True)
    assert snapshot.generative_ui_enabled is True


def test_snapshot_freezes_read_only_and_call_log_path(monkeypatch, tmp_path) -> None:
    first_log = tmp_path / "first.jsonl"
    second_log = tmp_path / "second.jsonl"
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "on")
    monkeypatch.setenv("NEXTDNS_CALL_LOG", str(first_log))

    snapshot = ServerConfig.from_env()

    monkeypatch.setenv("NEXTDNS_READ_ONLY", "off")
    monkeypatch.setenv("NEXTDNS_CALL_LOG", str(second_log))

    assert snapshot.read_only is True
    assert snapshot.call_log_path == str(first_log)
    assert config.is_read_only() is False
    assert call_log_path() == str(second_log)


def test_generative_ui_setting_is_evaluated_once_per_build(monkeypatch) -> None:
    reads = 0

    def counted() -> bool:
        nonlocal reads
        reads += 1
        return True

    read_only_reads = 0

    def counted_read_only(environ: Any = None) -> bool:
        nonlocal read_only_reads
        read_only_reads += 1
        return False

    providers: list[Any] = []
    monkeypatch.setattr(server_module, "is_generative_ui_enabled", counted)
    monkeypatch.setattr(config, "is_read_only", counted_read_only)
    monkeypatch.setattr(
        server_module,
        "register_generative_ui_provider",
        lambda mcp, enabled, read_only, **_kw: providers.append((mcp, enabled, read_only)),
    )

    mcp = build_mcp_server()

    assert reads == 1
    assert read_only_reads == 1
    assert providers == [(mcp, True, False)]
    assert catalog.enabled_generative_ui_tool_names(True) == catalog.generative_ui_tool_names()


@asynccontextmanager
async def fastmcp_request_ctx_binding(ctx: Any):
    from fastmcp.server.dependencies import fastmcp_request_ctx

    token = fastmcp_request_ctx.set(ctx)
    try:
        yield
    finally:
        fastmcp_request_ctx.reset(token)


def _call_log_paths(mcp: FastMCP) -> list[str]:
    return [mw._path for mw in mcp.middleware if isinstance(mw, CallLogMiddleware)]


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_read_only", [True, False])
async def test_build_mcp_server_uses_snapshot_read_only_and_call_log_after_env_mutation(
    monkeypatch, tmp_path, snapshot_read_only: bool
) -> None:
    snapshot_log = tmp_path / "snapshot.jsonl"
    ambient_log = tmp_path / "ambient.jsonl"
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "on" if snapshot_read_only else "off")
    monkeypatch.setenv("NEXTDNS_CALL_LOG", str(snapshot_log))

    snapshot = ServerConfig.from_env()

    monkeypatch.setenv("NEXTDNS_READ_ONLY", "off" if snapshot_read_only else "on")
    monkeypatch.setenv("NEXTDNS_CALL_LOG", str(ambient_log))

    mcp = build_mcp_server(config=snapshot)
    names = {tool.name for tool in await mcp.list_tools()}

    assert ("generate_prefab_ui" in names) is (not snapshot_read_only)
    assert "search_prefab_components" in names
    assert _call_log_paths(mcp) == [str(snapshot_log)]
    assert config.load_profile_access_control().read_only is (not snapshot_read_only)


@pytest.mark.parametrize("snapshot_path", ["", "configured"])
def test_create_mcp_server_uses_snapshot_call_log_path_after_env_mutation(
    monkeypatch, tmp_path, snapshot_path: str
) -> None:
    configured_log = tmp_path / "configured.jsonl"
    ambient_log = tmp_path / "ambient.jsonl"
    expected = str(configured_log) if snapshot_path else ""
    if snapshot_path:
        monkeypatch.setenv("NEXTDNS_CALL_LOG", str(configured_log))
    else:
        monkeypatch.delenv("NEXTDNS_CALL_LOG", raising=False)

    snapshot = ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_CALL_LOG", str(ambient_log))

    mcp = create_mcp_server(config=snapshot)

    assert _call_log_paths(mcp) == ([expected] if expected else [])


def test_snapshot_read_only_typo_raises_at_snapshot_creation(monkeypatch) -> None:
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "not-a-bool")
    with pytest.raises(config.ConfigurationError, match="Invalid NEXTDNS_READ_ONLY"):
        ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "on")
    assert config.is_read_only() is True


def test_snapshot_rejects_a_generative_ui_typo_at_creation(monkeypatch) -> None:
    """The generative-UI decision is validated where it is snapshotted, not mid-build."""
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "maybe")
    with pytest.raises(config.ConfigurationError, match="Invalid NEXTDNS_GENERATIVE_UI"):
        ServerConfig.from_env()


def test_snapshot_rejects_an_unknown_tool_search_mode_at_creation(monkeypatch) -> None:
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "hybrid")
    with pytest.raises(config.ConfigurationError, match="Invalid NEXTDNS_TOOL_SEARCH"):
        ServerConfig.from_env()


def test_snapshot_rejects_an_escape_formulas_typo_at_creation(monkeypatch) -> None:
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", "sure")
    with pytest.raises(config.ConfigurationError, match="Invalid NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS"):
        ServerConfig.from_env()


@pytest.mark.parametrize(
    "name",
    [
        "NEXTDNS_REQUEST_MAX_BYTES",
        "NEXTDNS_DOWNLOAD_MAX_BYTES",
        "NEXTDNS_REST_MAX_RESPONSE_BYTES",
        "NEXTDNS_DOH_MAX_RESPONSE_BYTES",
    ],
)
def test_snapshot_rejects_a_bad_byte_cap_at_creation(monkeypatch, name) -> None:
    """A byte cap that is not a positive integer fails at construction, not mid-request."""
    monkeypatch.setenv(name, "10mb")
    with pytest.raises(config.ConfigurationError, match=f"Invalid {name}"):
        ServerConfig.from_env()


def test_per_request_acl_reads_remain_dynamic_after_snapshot(monkeypatch) -> None:
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "off")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    snapshot = ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "on")

    assert snapshot.read_only is False
    assert config.load_profile_access_control().can_write("abc123") is False
    assert config.can_write_profile("abc123") is False


def test_generative_ui_enabled_names_include_provider_tools_when_env_on(monkeypatch) -> None:
    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
    names = set(server_module.published_tool_names())
    assert "generate_prefab_ui" in names
    assert "search_prefab_components" in names


def test_catalog_provider_registration_falls_back_to_environment(monkeypatch) -> None:
    registered: list[Any] = []

    def add_provider(self: FastMCP, provider: Any, *, namespace: str = "") -> None:
        registered.append(provider)

    class DummyProvider:
        def __init__(self, *, include_generate_tool: bool = True, **_kw: Any) -> None:
            self.include_generate_tool = include_generate_tool

    monkeypatch.setattr(generative, "PrefabGenerativeUI", DummyProvider)
    off_server = FastMCP(name="off")
    on_server = FastMCP(name="on")
    monkeypatch.setattr(FastMCP, "add_provider", add_provider)

    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "off")
    catalog.register_generative_ui_provider(off_server)
    assert registered == []

    monkeypatch.setenv("NEXTDNS_GENERATIVE_UI", "on")
    catalog.register_generative_ui_provider(on_server)
    assert len(registered) == 1
    assert isinstance(registered[0], DummyProvider)
    assert registered[0].include_generate_tool is True


def test_validate_configuration_rejects_unsupported_tool_search_mode(monkeypatch, mock_api_key: str) -> None:
    monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "semantic")

    with pytest.raises(config.ConfigurationError, match="NEXTDNS_TOOL_SEARCH"):
        config.validate_configuration()


def test_build_mcp_server_accepts_a_prepared_snapshot(monkeypatch) -> None:
    def fail_if_called() -> bool:
        raise AssertionError("a passed configuration snapshot already carries the generative-UI decision")

    monkeypatch.setattr(server_module, "is_generative_ui_enabled", fail_if_called)
    snapshot = ServerConfig.from_env()
    mcp = build_mcp_server(config=snapshot)

    assert server_resources(mcp).config is snapshot


def test_served_request_config_comes_from_request_channel(monkeypatch) -> None:
    from fastmcp.server.dependencies import fastmcp_request_ctx

    served = ServerConfig.from_env()
    resources = ServerResources(config=served)

    class RequestCtx:
        lifespan_context: ClassVar[dict[str, Any]] = {resources_module.RESOURCES_LIFESPAN_KEY: resources}

    bound = fastmcp_request_ctx.set(RequestCtx())  # type: ignore[arg-type]
    try:
        assert resources_module.current_server_config() is served
    finally:
        fastmcp_request_ctx.reset(bound)


async def test_current_server_config_is_none_inside_lifespan_without_request() -> None:
    mcp = build_mcp_server(ServerConfig.from_env())
    async with server_lifespan(mcp) as yielded:
        assert yielded[resources_module.RESOURCES_LIFESPAN_KEY] is server_resources(mcp)
        assert resources_module.current_server_config() is None


def test_current_server_config_is_none_outside_a_server() -> None:
    assert resources_module.current_server_config() is None


async def test_nested_lifespan_host_serves_each_servers_snapshot(monkeypatch) -> None:
    """Two lifespans in one task must not make both servers use the last-entered snapshot."""
    from fastmcp import Client

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        body = {"meta": {"series": {"times": ["2026-11-27T00:00:00Z"]}}, "data": [{"queries": [1]}]}
        return httpx.Response(200, json=body, request=request)

    def recording_client(config: ServerConfig | None = None) -> client_module.AccessControlledClient:
        return client_module.AccessControlledClient(
            base_url="https://api.nextdns.io",
            headers={"X-Api-Key": "dummy-key-0001"},
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            configured_base="https://api.nextdns.io",
        )

    monkeypatch.setenv("NEXTDNS_API_KEY", "dummy-key-0001")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
    monkeypatch.setattr(client_module, "create_nextdns_client", recording_client)

    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "aaa111")
    server_a = build_mcp_server()
    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "bbb222")
    server_b = build_mcp_server()
    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "ccc333")

    async with server_lifespan(server_a), server_lifespan(server_b):
        async with Client(server_a) as client_a:
            await client_a.call_tool("plotAnalytics", {"metric": "status"}, raise_on_error=False)
        async with Client(server_b) as client_b:
            await client_b.call_tool("plotAnalytics", {"metric": "status"}, raise_on_error=False)

    assert any("/profiles/aaa111/" in url for url in seen)
    assert any("/profiles/bbb222/" in url for url in seen)


def test_client_owner_uses_the_snapshot_that_created_it(monkeypatch, mock_api_key: str) -> None:
    monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "11")
    snapshot = ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_API_KEY", "process-key")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "22")

    owners: list[ServerConfig] = []

    def fake_create_nextdns_client(config_snapshot: ServerConfig | None = None) -> object:
        assert config_snapshot is not None
        owners.append(config_snapshot)
        return object()

    monkeypatch.setattr(client_module, "create_nextdns_client", fake_create_nextdns_client)
    with serving(ServerResources(api_client=client_module.ApiClientOwner(config=snapshot))):
        assert client_module.get_api_client() is not None
    assert owners == [snapshot]


def test_authenticated_client_kwargs_use_snapshot(monkeypatch, mock_api_key: str) -> None:
    monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
    monkeypatch.setenv("NEXTDNS_API_BASE", "https://snapshot.example/")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "13")
    snapshot = ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_API_KEY", "process-key")
    monkeypatch.setenv("NEXTDNS_API_BASE", "https://process.example/")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "14")

    kwargs = client_module._authenticated_client_kwargs(snapshot)

    assert kwargs["base_url"] == "https://snapshot.example"
    assert kwargs["configured_base"] == "https://snapshot.example"
    assert kwargs["headers"]["X-Api-Key"] == mock_api_key
    assert kwargs["timeout"] == 13.0


async def test_doh_owner_uses_snapshot_timeout(monkeypatch) -> None:
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "7.5")
    snapshot = ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "99")

    owner = doh.DohClientOwner(config=snapshot)
    doh_client = owner.get()
    try:
        assert doh_client.timeout.connect == 7.5
    finally:
        await owner.aclose()


async def test_probe_owner_uses_snapshot_after_environment_mutation(monkeypatch) -> None:
    """Two servers' readiness probes keep their own key, base URL, and timeout (issue #962)."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "first-key")
    monkeypatch.setenv("NEXTDNS_API_BASE", "https://first.example/")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "7.5")
    server_a = create_mcp_server()

    monkeypatch.setenv("NEXTDNS_API_KEY", "second-key")
    monkeypatch.setenv("NEXTDNS_API_BASE", "https://second.example/")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "12.5")
    server_b = create_mcp_server()

    monkeypatch.setenv("NEXTDNS_API_KEY", "ambient-key")
    monkeypatch.setenv("NEXTDNS_API_BASE", "https://ambient.example/")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "99")

    resources_a = server_resources(server_a)
    resources_b = server_resources(server_b)
    standalone = client_module.ProbeClientOwner()
    try:
        assert resources_a.api_client.get().headers["X-Api-Key"] == "first-key"
        assert resources_b.api_client.get().headers["X-Api-Key"] == "second-key"

        probe_a = resources_a.probe_client.get()
        probe_b = resources_b.probe_client.get()
        assert probe_a.headers["X-Api-Key"] == "first-key"
        assert probe_a.base_url == httpx.URL("https://first.example")
        assert probe_a._client.timeout == httpx.Timeout(7.5)
        assert probe_b.headers["X-Api-Key"] == "second-key"
        assert probe_b.base_url == httpx.URL("https://second.example")
        assert probe_b._client.timeout == httpx.Timeout(12.5)

        ambient_probe = standalone.get()
        assert ambient_probe.headers["X-Api-Key"] == "ambient-key"
        assert ambient_probe.base_url == httpx.URL("https://ambient.example")
        assert ambient_probe._client.timeout == httpx.Timeout(99.0)
    finally:
        await resources_a.aclose()
        await resources_b.aclose()
        await standalone.aclose()


async def test_probe_owner_rereads_key_file_from_snapshot_on_rebuild(monkeypatch, tmp_path) -> None:
    """A probe rebuild re-reads the frozen key-file path, not the ambient environment (issue #962)."""
    key_file = tmp_path / "api-key"
    key_file.write_text("first-file-key\n", encoding="utf-8")
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("NEXTDNS_API_BASE", "https://snapshot.example/")
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "8")
    resources = ServerResources()

    try:
        first = resources.probe_client.get()
        assert first.headers["X-Api-Key"] == "first-file-key"

        monkeypatch.setenv("NEXTDNS_API_KEY", "ambient-key")
        monkeypatch.setenv("NEXTDNS_API_BASE", "https://ambient.example/")
        monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "99")
        key_file.write_text("rotated-file-key\n", encoding="utf-8")

        await resources.probe_client.aclose()
        assert first.is_closed

        rebuilt = resources.probe_client.get()
        assert rebuilt is not first
        assert rebuilt.headers["X-Api-Key"] == "rotated-file-key"
        assert rebuilt.base_url == httpx.URL("https://snapshot.example")
        assert rebuilt._client.timeout == httpx.Timeout(8.0)
    finally:
        await resources.aclose()


async def test_log_download_path_uses_snapshot_timeout_and_cap(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "7.5")
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "10")
    snapshot = ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "99")
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "1")

    mcp = create_mcp_server(config=snapshot)
    redirect = _RecordingRedirectClient([_FakeResponse("https://storage.example/file.csv", chunks=[b"a,b,c\n"])])

    def fake_async_client(*args: Any, **kwargs: Any) -> _RecordingRedirectClient:
        redirect.construct_timeouts.append(kwargs.get("timeout"))
        return redirect

    monkeypatch.setattr(httpx, "AsyncClient", fake_async_client)

    resources = server_resources(mcp)

    class _RequestCtx:
        lifespan_context: ClassVar[dict[str, Any]] = {resources_module.RESOURCES_LIFESPAN_KEY: resources}

    async with server_lifespan(mcp), fastmcp_request_ctx_binding(_RequestCtx()):
        # The request channel carries the server's own resources, whose
        # redirect owner was built from this snapshot - no override needed.
        payload = await redirects._follow_redirects_to_tempfile(
            httpx.URL("https://storage.example/file.csv"), str(tmp_path / "download.csv")
        )
        assert payload["size"] == 6
        assert redirect.construct_timeouts == [7.5]
        assert redirect.request_timeouts == [7.5]

        large = await stream_module.write_stream_to_tempfile(
            cast(httpx.Response, _FakeResponse("https://api.nextdns.io/file.csv", chunks=[b"abcdefghij"])),
            str(tmp_path / "large.csv"),
        )
        assert large["size"] == 10

    with pytest.raises(stream_module.DownloadTooLargeError):
        await stream_module.write_stream_to_tempfile(
            cast(httpx.Response, _FakeResponse("https://api.nextdns.io/file.csv", chunks=[b"abcdefghij"])),
            str(tmp_path / "outside.csv"),
        )


async def test_log_download_applies_the_snapshot_escape_formulas_setting(monkeypatch, tmp_path) -> None:
    """The serving server's snapshot selects the spreadsheet-safe export for a real download."""
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", "true")
    snapshot = ServerConfig.from_env()
    assert snapshot.download_escape_formulas is True
    # The live environment flips back: the snapshot, not the process, decides.
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_ESCAPE_FORMULAS", "off")

    mcp = create_mcp_server(config=snapshot)
    body = b'"domain","device"\n"=cmd|\' /C calc\'!A0","laptop"\n'
    redirect = _RecordingRedirectClient([_FakeResponse("https://storage.example/file.csv", chunks=[body])])

    def fake_async_client(*args: Any, **kwargs: Any) -> _RecordingRedirectClient:
        return redirect

    monkeypatch.setattr(httpx, "AsyncClient", fake_async_client)

    resources = server_resources(mcp)

    class _RequestCtx:
        lifespan_context: ClassVar[dict[str, Any]] = {resources_module.RESOURCES_LIFESPAN_KEY: resources}

    async with server_lifespan(mcp), fastmcp_request_ctx_binding(_RequestCtx()):
        # The request channel carries the server's own resources, whose
        # redirect owner was built from this snapshot - no override needed.
        payload = await redirects._follow_redirects_to_tempfile(
            httpx.URL("https://storage.example/file.csv"), str(tmp_path / "download.csv")
        )

    written = Path(payload["file_path"]).read_bytes()
    assert b"'=cmd|" in written, f"the opted-in snapshot left the export raw: {written!r}"
