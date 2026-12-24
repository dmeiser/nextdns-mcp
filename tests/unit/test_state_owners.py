"""The five process-global singletons now have explicit owners (issue #642).

Every piece of mutable state the server used to keep in a module-global
singleton - the API client, the MCP server, the DoH client, the readiness
cache, and the standalone download registry - belongs to an explicit owner
that is published into the current context (by a server lifespan, or by a
standalone caller). These tests pin the contract:

- no read or write path falls back to process-global storage: with no owner
  active, the module-level accessors raise ``StateOwnershipError``;
- two independent owners in one process each use their own state, including
  when one owner shuts down.
"""

import os

import pytest
from fastmcp import Client, FastMCP

from nextdns_mcp import clients as client_module
from nextdns_mcp import clients as clients_module
from nextdns_mcp import resources as state_module
from nextdns_mcp import server as server_module
from nextdns_mcp.clients import current_api_client_owner
from nextdns_mcp.errors import StateOwnershipError
from nextdns_mcp.resources import ServerResources, server_resources
from nextdns_mcp.server_factory import create_mcp_server
from nextdns_mcp.tools import doh as doh_module
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.doh import current_doh_client_owner
from nextdns_mcp.tools.logs import current_download_registry
from nextdns_mcp.tools.logs import redirects as logs_redirects
from nextdns_mcp.tools.logs import retention as logs_retention


class TestRequestResourcesResolution:
    """The FastMCP request channel resolves the serving server's resources."""

    def test_no_request_in_flight_resolves_to_none(self):
        assert state_module.request_resources() is None

    def test_a_non_dict_lifespan_context_resolves_to_none(self):
        """A request bound without this package's lifespan yields no resources."""
        from fastmcp.server.dependencies import fastmcp_request_ctx

        class _BoundRequest:
            lifespan_context = None

        token = fastmcp_request_ctx.set(_BoundRequest())  # type: ignore[arg-type]
        try:
            assert state_module.request_resources() is None
        finally:
            fastmcp_request_ctx.reset(token)

    def test_a_bound_lifespan_context_resolves_the_resources(self):
        resources = ServerResources()
        from fastmcp.server.dependencies import fastmcp_request_ctx

        class _BoundRequest:
            def __init__(self, lifespan_context):
                self.lifespan_context = lifespan_context

        bound = fastmcp_request_ctx.set(_BoundRequest({state_module.RESOURCES_LIFESPAN_KEY: resources}))  # type: ignore[arg-type]
        try:
            assert state_module.request_resources() is resources
        finally:
            fastmcp_request_ctx.reset(bound)

    def test_the_active_context_takes_precedence_over_the_request_channel(self, monkeypatch):
        """A mounted child's active Context wins over the parent's request lifespan."""
        from fastmcp.server.dependencies import fastmcp_request_ctx

        own, parent = ServerResources(), ServerResources()

        class _Holder:
            def __init__(self, lifespan_context):
                self.lifespan_context = lifespan_context

        context = _Holder({state_module.RESOURCES_LIFESPAN_KEY: own})
        request = _Holder({state_module.RESOURCES_LIFESPAN_KEY: parent})

        monkeypatch.setattr("fastmcp.server.dependencies.get_context", lambda: context)
        token = fastmcp_request_ctx.set(request)  # type: ignore[arg-type]
        try:
            assert state_module.request_resources() is own
        finally:
            fastmcp_request_ctx.reset(token)

    def test_an_active_context_without_resources_falls_back_to_the_request_channel(self, monkeypatch):
        """A Context from another server must not hide a bound owner's resources."""
        from fastmcp.server.dependencies import fastmcp_request_ctx

        resources = ServerResources()

        class _Holder:
            def __init__(self, lifespan_context):
                self.lifespan_context = lifespan_context

        context = _Holder({})
        request = _Holder({state_module.RESOURCES_LIFESPAN_KEY: resources})

        monkeypatch.setattr("fastmcp.server.dependencies.get_context", lambda: context)
        token = fastmcp_request_ctx.set(request)  # type: ignore[arg-type]
        try:
            assert state_module.request_resources() is resources
        finally:
            fastmcp_request_ctx.reset(token)

    def test_the_registry_resolver_uses_the_request_channel(self):
        """A served request registers downloads with its own server's registry."""
        resources = ServerResources()
        from fastmcp.server.dependencies import fastmcp_request_ctx

        class _BoundRequest:
            def __init__(self, lifespan_context):
                self.lifespan_context = lifespan_context

        bound = fastmcp_request_ctx.set(_BoundRequest({state_module.RESOURCES_LIFESPAN_KEY: resources}))  # type: ignore[arg-type]
        try:
            assert logs_module.current_download_registry() is resources.downloads
        finally:
            fastmcp_request_ctx.reset(bound)

    def test_the_redirect_client_resolver_uses_the_request_channel(self):
        """A served request downloads through its own server's redirect client."""
        resources = ServerResources()
        from fastmcp.server.dependencies import fastmcp_request_ctx

        class _BoundRequest:
            def __init__(self, lifespan_context):
                self.lifespan_context = lifespan_context

        token = logs_redirects._redirect_client_owner.set(None)
        bound = fastmcp_request_ctx.set(_BoundRequest({state_module.RESOURCES_LIFESPAN_KEY: resources}))  # type: ignore[arg-type]
        try:
            assert logs_module.current_redirect_client_owner() is resources.redirect_client
        finally:
            fastmcp_request_ctx.reset(bound)
            logs_redirects._redirect_client_owner.reset(token)

    def test_server_resources_rejects_an_instance_without_them(self):
        class _Bare:
            pass

        with pytest.raises(RuntimeError):
            server_resources(_Bare())  # type: ignore[arg-type]


class TestServerResourcesRegistry:
    """Server state is registered weakly, never hung off the FastMCP object."""

    def test_creation_leaves_the_server_object_alone(self, mock_api_key, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        server = create_mcp_server()
        assert "_nextdns_resources" not in vars(server)
        assert isinstance(server_resources(server), ServerResources)

    def test_a_collected_server_takes_its_resources_with_it(self, mock_api_key, monkeypatch):
        """The registry holds no strong reference, so a dead server's state is reclaimable."""
        import gc

        from nextdns_mcp import resources as lifespan_module

        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        server = create_mcp_server()
        resources = server_resources(server)
        assert lifespan_module._server_resources[server] is resources

        del server
        gc.collect()

        assert resources not in list(lifespan_module._server_resources.values())


class TestMountedServerResourceResolution:
    """A mounted NextDNS child resolves its own state, not the parent's (issue #752)."""

    @staticmethod
    def _server_with_probe() -> FastMCP:
        child = create_mcp_server()
        expected = server_resources(child)

        @child.tool(name="state_owner_probe")
        def probe() -> dict[str, bool]:
            return {
                "api": current_api_client_owner() is expected.api_client,
                "doh": current_doh_client_owner() is expected.doh_client,
                "downloads": current_download_registry() is expected.downloads,
            }

        return child

    async def test_a_mounted_child_resolves_all_three_owners(self, mock_api_key, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        parent = FastMCP("parent")
        parent.mount(self._server_with_probe())

        async with Client(parent) as client:
            await client.list_tools()
            result = await client.call_tool("state_owner_probe", {}, raise_on_error=False)

        assert not result.is_error, result.data
        assert result.data == {"api": True, "doh": True, "downloads": True}

    async def test_a_standalone_server_still_resolves_all_three_owners(self, mock_api_key, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)

        async with Client(self._server_with_probe()) as client:
            await client.list_tools()
            result = await client.call_tool("state_owner_probe", {}, raise_on_error=False)

        assert not result.is_error, result.data
        assert result.data == {"api": True, "doh": True, "downloads": True}


class TestNoProcessGlobalFallback:
    """Every accessor fails loudly when no owner is active."""

    def test_api_client_accessor(self):
        with pytest.raises(StateOwnershipError):
            client_module.get_api_client()

    def test_api_client_module_attribute(self):
        assert not hasattr(client_module, "api_client")

    def test_mcp_server_accessor(self):
        token = server_module.mcp_server_owner.set(None)
        try:
            with pytest.raises(StateOwnershipError):
                server_module.get_mcp_server()
        finally:
            server_module.mcp_server_owner.reset(token)

    def test_doh_client_accessor(self):
        token = doh_module.doh_client_owner.set(None)
        try:
            with pytest.raises(StateOwnershipError):
                doh_module.current_doh_client_owner()
        finally:
            doh_module.doh_client_owner.reset(token)

    def test_download_registry_accessor(self):
        token = logs_retention._download_registry.set(None)
        try:
            with pytest.raises(StateOwnershipError):
                logs_module.current_download_registry()
        finally:
            logs_retention._download_registry.reset(token)

    def test_missing_download_registry_error_is_a_state_ownership_error(self):
        assert issubclass(logs_module.MissingDownloadRegistryError, StateOwnershipError)

    def test_redirect_client_accessor(self):
        token = logs_redirects._redirect_client_owner.set(None)
        try:
            with pytest.raises(StateOwnershipError):
                logs_module.current_redirect_client_owner()
        finally:
            logs_redirects._redirect_client_owner.reset(token)


class TestDownloadRegistryOwnership:
    """Two registries in one process keep their own state."""

    def test_cleanup_reaches_only_the_owners_own_files(self, tmp_path):
        registry_a = logs_module.DownloadRegistry()
        registry_b = logs_module.DownloadRegistry()
        csv_a = str(tmp_path / "a.csv")
        csv_b = str(tmp_path / "b.csv")
        for path in (csv_a, csv_b):
            (tmp_path / os.path.basename(path)).write_text("csv")

        registry_a.note(csv_a, downloaded=True)
        registry_b.note(csv_b, downloaded=True)

        registry_a.cleanup()

        assert csv_a not in registry_a
        assert csv_b in registry_b, "one registry's cleanup claimed another registry's file"

    def test_note_skips_failures_and_bounds_retention(self, tmp_path, monkeypatch):
        registry = logs_module.DownloadRegistry()
        registry.note(str(tmp_path / "failed.csv"), downloaded=False)
        assert len(registry) == 0

        kept: list[str] = []
        for index in range(logs_module.MAX_RETAINED_DOWNLOADS + 2):
            path = str(tmp_path / f"{index}.csv")
            (tmp_path / f"{index}.csv").write_text("csv")
            registry.note(path, downloaded=True)
            kept.append(path)

        assert len(registry) == logs_module.MAX_RETAINED_DOWNLOADS
        assert kept[0] not in registry, "the oldest download should have been evicted"

    def test_cleanup_is_idempotent(self, tmp_path):
        registry = logs_module.DownloadRegistry()
        csv = str(tmp_path / "a.csv")
        (tmp_path / "a.csv").write_text("csv")
        registry.note(csv, downloaded=True)

        registry.cleanup()
        registry.cleanup()
        assert len(registry) == 0


class TestRedirectClientOwnership:
    """Two redirect owners in one process keep their own clients (issue #774)."""

    def test_a_published_owner_serves_the_current_context(self):
        owner = logs_module.RedirectClientOwner()
        with logs_module.redirect_client_owned(owner):
            assert logs_module.current_redirect_client_owner() is owner
        assert logs_module.current_redirect_client_owner() is not owner

    async def test_one_owners_shutdown_leaves_the_others_client_open(self):
        owners = [logs_module.RedirectClientOwner(), logs_module.RedirectClientOwner()]
        transports = [owner._get_transport() for owner in owners]
        assert transports[0] is not transports[1]

        await owners[0].aclose()

        assert owners[0]._transport is None
        assert owners[1]._transport is transports[1], "one owner's shutdown closed another owner's pool"
        async with owners[1].open_chain():
            assert owners[1]._transport is transports[1]
        await owners[1].aclose()


class TestDohClientOwnership:
    """Two DoH owners in one process keep their own clients."""

    async def test_one_owners_shutdown_leaves_the_others_client_open(self, monkeypatch):
        owners = [doh_module.DohClientOwner(), doh_module.DohClientOwner()]
        first, second = (owner.get() for owner in owners)
        assert first is not second

        await owners[0].aclose()

        assert first.is_closed
        assert not second.is_closed, "one owner's shutdown closed another owner's client"
        await owners[1].aclose()


class TestSharedClientOwnerLifecycle:
    """The three client-slot owners share one lazy-create and take-clear-close lifecycle (issue #1053)."""

    def test_client_slot_owners_inherit_the_shared_lifecycle(self):
        for owner_type in (client_module.ApiClientOwner, client_module.ProbeClientOwner, doh_module.DohClientOwner):
            assert issubclass(owner_type, clients_module.LazyAsyncClientOwner)

    async def test_aclose_clears_the_slot_and_a_second_close_is_a_noop(self, monkeypatch, mock_api_key):
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        owner = client_module.ApiClientOwner()
        first = owner.get()

        await owner.aclose()
        await owner.aclose()

        assert first.is_closed
        second = owner.get()
        assert second is not first
        assert not second.is_closed
        await owner.aclose()


class TestResolveHttpTimeout:
    """Snapshot-versus-environment timeout selection lives in one helper (issue #1053)."""

    def test_a_config_snapshot_wins_over_the_environment(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "9.0")
        assert clients_module.resolve_http_timeout(ServerResources().config) == ServerResources().config.http_timeout

    def test_a_standalone_owner_reads_the_environment(self, monkeypatch):
        monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "9.0")
        assert clients_module.resolve_http_timeout(None) == 9.0


class TestServerResources:
    """The lifespan's resources owner closes only what it owns."""

    async def test_aclose_releases_every_owned_state(self, mock_api_key, monkeypatch):
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        resources = ServerResources()

        with (
            client_module.api_client_owned(resources.api_client),
            doh_module.doh_client_owned(resources.doh_client),
        ):
            api_client = resources.api_client.get()
            doh_client = resources.doh_client.get()
            assert not api_client.is_closed
            assert not doh_client.is_closed

        await resources.aclose()

        assert api_client.is_closed
        assert doh_client.is_closed

    async def test_two_lifespans_use_independent_state(self, mock_api_key, monkeypatch):
        """Two servers in one process: one's shutdown cannot touch the other's state."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        resources_a = ServerResources()
        resources_b = ServerResources()

        with (
            client_module.api_client_owned(resources_a.api_client),
            doh_module.doh_client_owned(resources_a.doh_client),
        ):
            a_api_client = resources_a.api_client.get()
            with (
                client_module.api_client_owned(resources_b.api_client),
                doh_module.doh_client_owned(resources_b.doh_client),
            ):
                b_api_client = resources_b.api_client.get()
                assert a_api_client is not b_api_client
            await resources_b.aclose()
            assert b_api_client.is_closed
            assert not a_api_client.is_closed, "a sibling server's shutdown closed this server's client"

        await resources_a.aclose()
        assert a_api_client.is_closed


@pytest.mark.asyncio
async def test_cancelled_pending_build_does_not_abort_drain_and_close():
    """A cancelled retiring build task must not stop ``client.aclose()`` from running."""
    import asyncio

    from nextdns_mcp.clients import LazyAsyncClientOwner

    closed: list[object] = []

    class _FakeClient:
        async def aclose(self) -> None:
            closed.append(self)

    detached = _FakeClient()
    owner: LazyAsyncClientOwner[_FakeClient] = LazyAsyncClientOwner(lambda _cfg: _FakeClient())

    async def pending_build() -> _FakeClient:
        await asyncio.sleep(30)
        return _FakeClient()

    task = asyncio.create_task(pending_build())
    owner._build_generations[task] = 0
    task.cancel()
    from contextlib import suppress

    with suppress(asyncio.CancelledError):
        await task

    await owner._drain_and_close(detached, (task,))
    assert closed == [detached]
