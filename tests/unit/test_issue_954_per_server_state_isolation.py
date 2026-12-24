"""Two servers entered in one task must not share credentials or state (issue #954).

Before this fix ``server_lifespan()`` published all five per-server owners into
the same context variables the explicit ``*_owned()`` overrides use, and
``resolve_owner()`` consulted those vars before the served request. A host that
entered two server lifespans in one task - a nested ``async with`` or a
Starlette ``combined_lifespan`` mounting two ``http_app()`` instances - left
the second server's owners ambient, so requests served by the first server
resolved the second server's ``X-Api-Key``, clients, and registry.

These tests pin the fixed precedence: (1) an explicit ``*_owned()`` override,
(2) the resources of the server serving the request, (3) the one ambient
``ServerResources`` published by the current task's lifespan.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, ClassVar, Self

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.dependencies import fastmcp_request_ctx
from starlette.applications import Starlette

from nextdns_mcp import client as client_module
from nextdns_mcp import server as server_module
from nextdns_mcp import state
from nextdns_mcp.config import ServerConfig
from nextdns_mcp.errors import StateOwnershipError
from nextdns_mcp.lifespan import ServerResources, server_lifespan
from nextdns_mcp.tools import doh as doh_module
from nextdns_mcp.tools.logs import redirects
from nextdns_mcp.tools.logs.retention import current_download_registry, download_registry

MCP_PATH = "/mcp"


def _snapshot(monkeypatch: pytest.MonkeyPatch, **values: str) -> ServerConfig:
    for name, value in values.items():
        monkeypatch.setenv(f"NEXTDNS_{name}", value)
    return ServerConfig.from_env()


def _analytics_response() -> dict[str, Any]:
    return {"meta": {"series": {"times": ["2026-11-27T00:00:00Z"]}}, "data": [{"queries": [1]}]}


def _recording_transport(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[[ServerConfig | None], client_module.AccessControlledClient]:
    def create(config: ServerConfig | None = None) -> client_module.AccessControlledClient:
        return client_module.AccessControlledClient(
            base_url="https://api.nextdns.io",
            headers={"X-Api-Key": (config.api_key or "unset") if config is not None else "unset"},
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            configured_base="https://api.nextdns.io",
        )

    return create


async def test_combined_asgi_lifespan_serves_each_servers_own_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two ``http_app()`` lifespans combined in one host task keep their own credentials."""
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_WRITABLE_PROFILES", "ALL")
    monkeypatch.setenv("NEXTDNS_TOOL_SEARCH", "off")
    monkeypatch.setenv("NEXTDNS_API_KEY", "key-aaaa-0001")
    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "aaa111")
    snapshot_a = ServerConfig.from_env()
    monkeypatch.setenv("NEXTDNS_API_KEY", "key-bbbb-0002")
    monkeypatch.setenv("NEXTDNS_DEFAULT_PROFILE", "bbb222")
    snapshot_b = ServerConfig.from_env()

    server_a = server_module.build_mcp_server(config=snapshot_a)
    server_b = server_module.build_mcp_server(config=snapshot_b)
    seen: list[tuple[str | None, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers.get("x-api-key"), str(request.url)))
        return httpx.Response(200, json=_analytics_response(), request=request)

    monkeypatch.setattr(client_module, "create_nextdns_client", _recording_transport(handler))

    app_a = server_a.http_app(path=MCP_PATH)
    app_b = server_b.http_app(path=MCP_PATH)

    def asgi_client_factory(app: Starlette) -> Any:
        def create(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=kwargs.get("headers") or {},
            )

        return create

    async with AsyncExitStack() as stack:
        # The combined-lifespan host shape: both ASGI apps' lifespans run in one task.
        await stack.enter_async_context(app_a.router.lifespan_context(app_a))
        await stack.enter_async_context(app_b.router.lifespan_context(app_b))
        transport_a = StreamableHttpTransport("http://testserver/mcp", httpx_client_factory=asgi_client_factory(app_a))
        transport_b = StreamableHttpTransport("http://testserver/mcp", httpx_client_factory=asgi_client_factory(app_b))
        async with Client(transport_a) as client_a:
            await client_a.call_tool("plotAnalytics", {"metric": "status"}, raise_on_error=False)
        async with Client(transport_b) as client_b:
            await client_b.call_tool("plotAnalytics", {"metric": "status"}, raise_on_error=False)

    profiles = {
        profile: {key for key, url in seen if f"/profiles/{profile}/" in url} for profile in ("aaa111", "bbb222")
    }
    assert profiles == {"aaa111": {"key-aaaa-0001"}, "bbb222": {"key-bbbb-0002"}}


async def test_explicit_owned_override_wins_over_the_serving_request_and_ambient() -> None:
    """Precedence 1: an explicit ``*_owned()`` owner is never overridden by a lifespan."""
    served = ServerResources()
    sibling = ServerResources()
    standalone_config = ServerConfig.from_env()
    standalone_api = client_module.ApiClientOwner(config=standalone_config)
    standalone_redirect = redirects.RedirectClientOwner(config=standalone_config)

    class BoundRequest:
        lifespan_context: ClassVar[dict[str, Any]] = {state.RESOURCES_LIFESPAN_KEY: served}

    token = state.ambient_resources.set(sibling)
    bound = fastmcp_request_ctx.set(BoundRequest())  # type: ignore[arg-type]
    try:
        with (
            client_module.api_client_owned(standalone_api),
            redirects.redirect_client_owned(standalone_redirect),
        ):
            assert client_module.current_api_client_owner() is standalone_api
            assert redirects.current_redirect_client_owner() is standalone_redirect
        assert client_module.current_api_client_owner() is served.api_client
    finally:
        fastmcp_request_ctx.reset(bound)
        state.ambient_resources.reset(token)


async def test_served_request_resolves_its_own_owners_before_the_ambient_lifespan() -> None:
    """Precedence 2: the serving server's resources beat a sibling's ambient resources."""
    served = ServerResources()
    sibling = ServerResources()

    class BoundRequest:
        lifespan_context: ClassVar[dict[str, Any]] = {state.RESOURCES_LIFESPAN_KEY: served}

    # Clear the per-test fixture's explicit redirect override so the request channel resolves.
    redirect_token = redirects._redirect_client_owner.set(None)
    ambient_token = state.ambient_resources.set(sibling)
    bound = fastmcp_request_ctx.set(BoundRequest())  # type: ignore[arg-type]
    try:
        assert client_module.current_api_client_owner() is served.api_client
        assert doh_module.current_doh_client_owner() is served.doh_client
        assert current_download_registry() is served.downloads
        assert redirects.current_redirect_client_owner() is served.redirect_client
    finally:
        fastmcp_request_ctx.reset(bound)
        state.ambient_resources.reset(ambient_token)
        redirects._redirect_client_owner.reset(redirect_token)


async def test_same_task_caller_resolves_the_ambient_server_resources() -> None:
    """Precedence 3: callers running inside the lifespan's own task use its resources."""
    resources = ServerResources()
    redirect_token = redirects._redirect_client_owner.set(None)
    token = state.ambient_resources.set(resources)
    try:
        assert client_module.current_api_client_owner() is resources.api_client
        assert doh_module.current_doh_client_owner() is resources.doh_client
        assert current_download_registry() is resources.downloads
        assert redirects.current_redirect_client_owner() is resources.redirect_client
    finally:
        state.ambient_resources.reset(token)
        redirects._redirect_client_owner.reset(redirect_token)


async def test_server_lifespan_does_not_write_the_per_holder_override_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lifespan publishes one ambient owner, leaving explicit overrides untouched."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "dummy-key-0001")
    api_token = client_module.api_client_owner.set(None)
    doh_token = doh_module.doh_client_owner.set(None)
    registry_token = download_registry.set(None)
    redirect_token = redirects._redirect_client_owner.set(None)
    try:
        async with server_lifespan(server_module.build_mcp_server()) as yielded:
            resources = yielded[state.RESOURCES_LIFESPAN_KEY]
            assert state.ambient_resources.get() is resources
            assert client_module.api_client_owner.get() is None
            assert doh_module.doh_client_owner.get() is None
            assert download_registry.get() is None
            assert redirects._redirect_client_owner.get() is None
    finally:
        redirects._redirect_client_owner.reset(redirect_token)
        download_registry.reset(registry_token)
        doh_module.doh_client_owner.reset(doh_token)
        client_module.api_client_owner.reset(api_token)


class _FakeRedirectResponse:
    """A minimal streaming response for ``_follow_redirects_to_tempfile``."""

    def __init__(self, url: str) -> None:
        self.request = httpx.Request("GET", url)
        self.headers = httpx.Headers({"content-type": "text/csv"})
        self.has_redirect_location = False
        self.is_error = False
        self.is_stream_consumed = False

    def raise_for_status(self) -> None:
        return None

    async def aiter_raw(self) -> AsyncIterator[bytes]:
        yield b"a,b,c\n"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class _RecordingRedirectClient:
    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}
        self.request_timeouts: list[float] = []

    def stream(self, method: str, url: Any, **kwargs: Any) -> _FakeRedirectResponse:
        self.request_timeouts.append(kwargs["timeout"])
        return _FakeRedirectResponse(str(url))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def aclose(self) -> None:
        return None


@pytest.mark.parametrize(("owner_timeout", "expected"), [(7.5, 7.5), (None, 99.0)])
async def test_redirect_chain_timeout_comes_from_the_resolved_owner_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, owner_timeout: float | None, expected: float
) -> None:
    """A standalone ``RedirectClientOwner(config=snapshot)`` timeout reaches every hop."""
    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "99")
    owner_config = _snapshot(monkeypatch, HTTP_TIMEOUT=str(owner_timeout)) if owner_timeout is not None else None
    owner = redirects.RedirectClientOwner(config=owner_config)
    fake_client = _RecordingRedirectClient()
    client_timeouts: list[float] = []

    def fake_client_factory(*args: Any, **kwargs: Any) -> _RecordingRedirectClient:
        client_timeouts.append(kwargs["timeout"])
        return fake_client

    monkeypatch.setattr(httpx, "AsyncClient", fake_client_factory)
    try:
        with redirects.redirect_client_owned(owner):
            payload = await redirects._follow_redirects_to_tempfile(
                httpx.URL("https://storage.example/file.csv"), str(tmp_path / "download.csv")
            )
    finally:
        await owner.aclose()
    assert payload["size"] == 6
    assert client_timeouts == [expected]
    assert fake_client.request_timeouts == [expected]


def test_owner_accessors_without_any_publication_raise() -> None:
    """An unbound context still raises rather than falling back to process globals."""
    token = client_module.api_client_owner.set(None)
    try:
        with pytest.raises(StateOwnershipError):
            client_module.current_api_client_owner()
    finally:
        client_module.api_client_owner.reset(token)
