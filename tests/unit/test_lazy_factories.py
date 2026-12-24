"""Regression tests for the lazy factories and their explicit owners.

Issue #150: api_client and mcp_server were built at import time and
logging.basicConfig ran at import. These tests pin the lazy behavior:
importing the modules must not build the client or server, the owners must
create and cache their instances lazily, and no owner may be served a
process-global fallback (issue #642: the old module-global singletons were
hidden side channels between independent servers).
"""

import asyncio
import importlib
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from nextdns_mcp import clients as client_module
from nextdns_mcp import config, server
from nextdns_mcp.errors import ConfigurationError, StateOwnershipError


class _FakeBuildClient:
    def __init__(self) -> None:
        self.is_closed = False

    async def aclose(self) -> None:
        self.is_closed = True


class TestLazyApiClient:
    """The API client must be created lazily, not at import time."""

    def test_owner_caches_instance(self, monkeypatch, mock_api_key):
        """First call creates the client; subsequent calls return the same object."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        owner = client_module.ApiClientOwner()

        first = owner.get()
        second = owner.get()

        assert first is second

    def test_get_api_client_uses_the_published_owner(self, monkeypatch, mock_api_key):
        """The module factory serves the current owner's client."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        sentinel = object()
        monkeypatch.setattr(client_module, "create_nextdns_client", lambda: sentinel)

        with client_module.api_client_owned(client_module.ApiClientOwner()):
            assert client_module.get_api_client() is sentinel
            assert not hasattr(client_module, "api_client")

    def test_get_api_client_without_an_owner_raises(self):
        """No active owner is a loud error, never a silent process-global fallback."""
        with pytest.raises(StateOwnershipError):
            client_module.get_api_client()

    def test_module_getattr_unknown_name_raises(self):
        """Unknown attribute names still raise AttributeError."""
        with pytest.raises(AttributeError):
            _ = client_module.does_not_exist_xyz

    def test_api_key_read_at_creation_not_import(self, monkeypatch):
        """The API key is captured when the client is created, not at import."""
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        owner = client_module.ApiClientOwner()

        with pytest.raises(config.ConfigurationError):
            owner.get()

        monkeypatch.setenv("NEXTDNS_API_KEY", "late_key")
        keyed_client = client_module.ApiClientOwner().get()
        assert keyed_client.headers["X-Api-Key"] == "late_key"

    async def test_build_for_retired_generation_is_closed_and_caller_rebuilds(self, monkeypatch) -> None:
        """A build that lands after a close retires its generation closes its client; the caller rebuilds fresh."""
        made: list[_FakeBuildClient] = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking_build(func, *args):
            fake = _FakeBuildClient()
            made.append(fake)
            if len(made) == 1:
                started.set()
                await release.wait()
            return fake

        monkeypatch.setattr("nextdns_mcp.clients.asyncio.to_thread", blocking_build)

        owner = client_module.ApiClientOwner()
        build = asyncio.create_task(owner.get_async())
        await started.wait()
        close = asyncio.create_task(owner.aclose())
        await asyncio.sleep(0)
        release.set()

        client = await build
        await close
        assert made[0].is_closed, "the retiring generation's built client was not closed"
        assert client is not made[0], "the caller received a client from the retiring generation"
        assert not client.is_closed and owner._client is client
        await owner.aclose()
        assert all(b.is_closed for b in made)

    async def test_get_returns_a_warm_client_synchronously_without_tasks(self, monkeypatch) -> None:
        """A warm owner answers both sync get() and get_async() with zero pending build tasks."""
        builds = 0
        warm = _FakeBuildClient()

        def factory(*args):
            nonlocal builds
            builds += 1
            return warm

        monkeypatch.setattr(client_module, "create_nextdns_client", factory)
        owner = client_module.ApiClientOwner()

        assert owner.get() is warm
        assert builds == 1

        assert await owner.get_async() is warm
        assert not owner._pending_builds, "a warm get_async() registered a build task"
        assert owner.get() is warm, "a sync caller was refused although the owner already held a client"
        assert builds == 1, "the warm owner rebuilt for a getter that needed no client"

    async def test_a_close_scheduled_in_the_same_turn_drains_and_closes_retiring_builds(self, monkeypatch) -> None:
        """A build racing a close on the same turn never leaks its client and post-close callers rebuild."""
        made: list[_FakeBuildClient] = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking_build(func, *args):
            fake = _FakeBuildClient()
            made.append(fake)
            if len(made) == 1:
                started.set()
                await release.wait()
            return fake

        monkeypatch.setattr("nextdns_mcp.clients.asyncio.to_thread", blocking_build)

        owner = client_module.ApiClientOwner()
        getter = asyncio.create_task(owner.get_async())
        await started.wait()
        closer = asyncio.create_task(owner.aclose())
        await asyncio.sleep(0)
        release.set()

        final_client = await getter
        await closer
        assert made[0].is_closed, "the close returned without closing the retiring generation's client"
        assert final_client is made[1] and not final_client.is_closed
        await owner.aclose()
        assert all(b.is_closed for b in made), "a client survived owner teardown"

    async def test_a_failed_build_leaves_the_close_nothing_to_wait_on(self, monkeypatch) -> None:
        """A build that raised is awaited by the close, but its error stays the getter's."""
        boom = ConfigurationError("NEXTDNS_API_KEY_FILE is unreadable")

        async def failing_build(func, *args):
            raise boom

        monkeypatch.setattr("nextdns_mcp.clients.asyncio.to_thread", failing_build)

        owner = client_module.ApiClientOwner()
        getter = asyncio.create_task(owner.get_async())
        closer = asyncio.create_task(owner.aclose())

        with pytest.raises(ConfigurationError):
            await getter
        await closer
        assert owner._client is None

    async def test_a_cancelled_caller_leaves_the_build_owned_not_orphaned(self, monkeypatch) -> None:
        """Cancelling the caller cannot drop a client the worker thread still produces.

        The factory runs in a worker thread that cancellation cannot interrupt, so
        an inline await would abandon what that thread returns: the client lands in
        no slot, :meth:`aclose` sees an empty owner, and nothing ever closes it.
        """
        built = _FakeBuildClient()
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking_build(func, *args):
            started.set()
            await release.wait()
            return built

        monkeypatch.setattr("nextdns_mcp.clients.asyncio.to_thread", blocking_build)

        owner = client_module.ApiClientOwner()
        caller = asyncio.create_task(owner.get_async())
        await started.wait()
        caller.cancel()

        with pytest.raises(asyncio.CancelledError):
            await caller
        assert owner._client is None, "a cancelled caller stored a client nobody asked for"

        release.set()  # the worker thread finishes whether or not a caller survives
        for _ in range(20):
            await asyncio.sleep(0)
            if owner._client is not None:
                break

        assert owner._client is built, "the detached build's client was dropped, not owned"
        await owner.aclose()
        assert built.is_closed, "no close could reach the client the thread produced"

    async def test_off_loop_build_happens_once_under_concurrency(self, monkeypatch) -> None:
        """Concurrent first use builds one client, not one per caller."""

        class _FakeClient:
            async def aclose(self) -> None:
                pass

        fake = _FakeClient()
        builds = 0

        def counting_factory(*args):
            nonlocal builds
            builds += 1
            return fake

        monkeypatch.setattr(client_module, "create_nextdns_client", counting_factory)

        owner = client_module.ApiClientOwner()
        first, second = await asyncio.gather(owner.get_async(), owner.get_async())

        assert builds == 1, "the second caller rebuilt instead of waiting on the first build"
        assert first is second is fake

    async def test_get_refuses_while_an_async_build_is_in_flight(self, monkeypatch) -> None:
        """A sync get() mid-build is refused rather than building a second client."""
        built = _FakeBuildClient()
        sync_built = _FakeBuildClient()
        started = asyncio.Event()
        release = asyncio.Event()
        sync_builds: list[int] = []

        def factory(*args):
            sync_builds.append(1)
            return sync_built

        async def blocking_build(func, *args):
            started.set()
            await release.wait()
            return built

        monkeypatch.setattr(client_module, "create_nextdns_client", factory)
        monkeypatch.setattr("nextdns_mcp.clients.asyncio.to_thread", blocking_build)

        owner = client_module.ApiClientOwner()
        build = asyncio.create_task(owner.get_async())
        await started.wait()

        with pytest.raises(StateOwnershipError, match="get_async"):
            owner.get()

        release.set()
        assert await build is built
        assert owner._client is built, "the sync get() overwrote the slot mid-build"
        await owner.aclose()
        assert built.is_closed
        assert sync_builds == [], "the sync get() built a second client on the calling thread"
        assert not sync_built.is_closed  # never built, so never owed a close

    async def test_get_api_client_async_reads_key_file_off_the_loop_thread(self, monkeypatch, tmp_path: Path) -> None:
        """Async lazy creation keeps the synchronous NEXTDNS_API_KEY_FILE read off the loop."""
        import builtins
        import threading

        key_file = tmp_path / "api-key"
        key_file.write_text("lazy-file-key\n", encoding="utf-8")
        monkeypatch.setenv("NEXTDNS_API_KEY_FILE", str(key_file))

        real_open = builtins.open
        open_tids: list[int] = []

        def spy_open(*args, **kwargs):
            open_tids.append(threading.get_native_id())
            return real_open(*args, **kwargs)

        monkeypatch.setattr(builtins, "open", spy_open)

        with client_module.api_client_owned(client_module.ApiClientOwner()):
            built = await client_module.get_api_client_async()
            try:
                assert built.headers["X-Api-Key"] == "lazy-file-key"
            finally:
                await client_module.close_api_client()

        assert open_tids
        assert threading.get_native_id() not in open_tids

    def test_aclose_resets_the_owner_for_a_fresh_client(self, monkeypatch, mock_api_key):
        """Closing an owner releases its client; the next get builds a new one."""
        import asyncio

        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        owner = client_module.ApiClientOwner()
        first = owner.get()

        asyncio.run(owner.aclose())

        assert first.is_closed
        second = owner.get()
        assert second is not first
        assert not second.is_closed
        asyncio.run(owner.aclose())

    def test_two_owners_never_share_a_client(self, monkeypatch, mock_api_key):
        """Independent owners in one process hold independent clients (issue #642)."""
        import asyncio

        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        first_owner = client_module.ApiClientOwner()
        second_owner = client_module.ApiClientOwner()

        assert first_owner.get() is not second_owner.get()

        asyncio.run(first_owner.aclose())

        assert first_owner.get() is not second_owner.get()
        assert not second_owner.get().is_closed, "one owner's shutdown closed another owner's client"
        asyncio.run(first_owner.aclose())
        asyncio.run(second_owner.aclose())


class TestLazyMcpServer:
    """The MCP server must be created lazily, not at import time."""

    def test_get_mcp_server_caches_instance(self, monkeypatch, mock_api_key):
        """First call builds the server; subsequent calls return the same object."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)

        with server.mcp_server_owned(server.McpServerOwner()):
            first = server.get_mcp_server()
            second = server.get_mcp_server()

        assert first is second
        assert first is not None
        assert hasattr(first, "run")

    def test_explicit_server_owner_accessors(self, monkeypatch, mock_api_key):
        """get_mcp_server() serves the explicitly published owner's server."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)

        with server.mcp_server_owned(server.McpServerOwner()):
            assert server.get_mcp_server() is server.get_mcp_server()

    def test_server_module_has_no_api_client_attribute(self):
        assert not hasattr(server, "api_client")
        assert not hasattr(server, "__getattr__")

    def test_get_mcp_server_without_an_owner_raises(self, monkeypatch):
        """No active owner is a loud error; configure() is what publishes one."""
        token = server.mcp_server_owner.set(None)
        try:
            with pytest.raises(StateOwnershipError):
                server.get_mcp_server()
        finally:
            server.mcp_server_owner.reset(token)

    def test_configure_publishes_the_owner(self, monkeypatch, mock_api_key):
        """configure() publishes an owner, so get_mcp_server() serves its server."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        token = server.mcp_server_owner.set(None)
        try:
            built = server.configure()
            assert built is server.get_mcp_server()
            assert server.configure() is built, "repeated configure() calls serve the same server"
        finally:
            server.mcp_server_owner.reset(token)

    def test_two_owners_build_independent_servers(self, monkeypatch, mock_api_key):
        """Independent owners in one process hold independent servers (issue #642)."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        assert server.McpServerOwner().get() is not server.McpServerOwner().get()

    def test_module_getattr_unknown_name_raises(self):
        """Unknown attribute names still raise AttributeError."""
        with pytest.raises(AttributeError):
            _ = server.does_not_exist_xyz


class TestCompatibilityAttributeIntrospection:
    """hasattr()/getattr(default) on the compat shims stay ordinary probes (issue #1049)."""

    @pytest.fixture(autouse=True)
    def _no_active_owner(self):
        client_token = client_module.api_client_owner.set(None)
        server_token = server.mcp_server_owner.set(None)
        try:
            yield
        finally:
            server.mcp_server_owner.reset(server_token)
            client_module.api_client_owner.reset(client_token)

    @pytest.mark.parametrize(
        ("module", "attribute"),
        [
            (client_module, "api_client"),
            (server, "api_client"),
            (server, "mcp_server"),
            (server, "mcp"),
        ],
    )
    def test_hasattr_is_false_without_an_owner(self, module, attribute):
        assert not hasattr(module, attribute)

    @pytest.mark.parametrize(
        ("module", "attribute"),
        [
            (client_module, "api_client"),
            (server, "api_client"),
            (server, "mcp_server"),
            (server, "mcp"),
        ],
    )
    def test_getattr_returns_the_default_without_an_owner(self, module, attribute):
        sentinel = object()
        assert getattr(module, attribute, sentinel) is sentinel

    def test_absent_owner_probe_constructs_nothing(self, monkeypatch):
        """Neither the API client nor the MCP server is built to answer a probe."""

        def forbidden(*args, **kwargs):
            raise AssertionError("introspection constructed owned state")

        monkeypatch.setattr(client_module, "create_nextdns_client", forbidden)
        monkeypatch.setattr(server, "build_mcp_server", forbidden)

        assert not hasattr(client_module, "api_client")
        assert getattr(server, "mcp_server", None) is None
        assert getattr(server, "mcp", None) is None
        assert getattr(server, "api_client", None) is None

    def test_direct_read_of_shim_names_raises_attribute_error(self):
        """Deleted singleton shim names raise plain AttributeError without constructing state."""
        assert not hasattr(client_module, "__getattr__")
        for module, name in (
            (client_module, "api_client"),
            (server, "mcp_server"),
            (server, "mcp"),
            (server, "api_client"),
        ):
            with pytest.raises(AttributeError):
                _ = getattr(module, name)

    def test_explicit_accessor_keeps_its_plain_ownership_error(self):
        """get_api_client() and get_mcp_server() are not attribute probes."""
        with pytest.raises(StateOwnershipError) as client_excinfo:
            client_module.get_api_client()
        assert not isinstance(client_excinfo.value, AttributeError)

        with pytest.raises(StateOwnershipError) as server_excinfo:
            server.get_mcp_server()
        assert not isinstance(server_excinfo.value, AttributeError)


class TestImportHasNoSideEffects:
    """A fresh import of the modules must not construct the singletons (issue #150)."""

    def test_reimport_does_not_construct_singletons(self, monkeypatch, request):
        """Re-importing with constructors instrumented must not invoke them."""
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)

        constructions: list[str] = []

        def record_client_init(*args: object, **kwargs: object) -> None:
            constructions.append("httpx.AsyncClient")

        monkeypatch.setattr(httpx.AsyncClient, "__init__", record_client_init)

        original_server = importlib.import_module("nextdns_mcp.server")
        original_client = importlib.import_module("nextdns_mcp.clients")
        sys.modules.pop("nextdns_mcp.server", None)
        sys.modules.pop("nextdns_mcp.clients", None)

        def restore_modules() -> None:
            sys.modules["nextdns_mcp.server"] = original_server
            sys.modules["nextdns_mcp.clients"] = original_client

        request.addfinalizer(restore_modules)

        fresh_server = importlib.import_module("nextdns_mcp.server")
        fresh_client = importlib.import_module("nextdns_mcp.clients")

        assert constructions == []
        assert fresh_client.api_client_owner.get() is None
        assert fresh_server.mcp_server_owner.get() is None


class TestConfigureLogging:
    """Root logging must be configurable without import-time side effects."""

    def test_configure_logging_calls_basic_config(self):
        """configure_logging configures root logging via basicConfig."""
        with patch("logging.basicConfig") as mock_basic_config:
            config.configure_logging()

        mock_basic_config.assert_called_once()
        assert mock_basic_config.call_args.kwargs["level"] == logging.INFO


class TestRunServer:
    """run_server wires validation to a typed exception and then runs."""

    def test_run_server_raises_without_api_key(self, monkeypatch):
        """Missing API key raises MissingApiKeyError before the server runs."""
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)

        with pytest.raises(config.MissingApiKeyError):
            server.run_server()

    def test_run_server_validates_then_runs(self, monkeypatch, mock_api_key):
        """With a valid key, configuration is validated and the server runs."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)

        ran = []

        def fake_run(**kwargs):
            ran.append(kwargs)

        with (
            patch.object(server, "configure_logging") as mock_configure,
            patch.object(server, "validate_configuration") as mock_validate,
            patch.object(server, "get_mcp_server") as mock_get_server,
        ):
            mock_get_server.return_value = SimpleNamespace(run=fake_run)
            server.run_server()

        mock_configure.assert_called_once()
        mock_validate.assert_called_once()
        assert ran == [{}]

    def test_run_server_raises_on_invalid_timeout(self, monkeypatch, mock_api_key):
        """Invalid NEXTDNS_HTTP_TIMEOUT raises ConfigurationError when running server."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "invalid-timeout")

        with pytest.raises(config.ConfigurationError) as exc_info:
            server.run_server()

        assert "NEXTDNS_HTTP_TIMEOUT" in str(exc_info.value)
        assert "'invalid-timeout'" in str(exc_info.value)
