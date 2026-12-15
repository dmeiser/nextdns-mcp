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

from nextdns_mcp import client as client_module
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
            assert client_module.api_client is sentinel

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

    async def test_build_does_not_survive_a_close_that_lands_mid_build(self, monkeypatch) -> None:
        """A shutdown during an off-loop build closes what that build produced."""

        class _FakeClient:
            def __init__(self) -> None:
                self.is_closed = False

            async def aclose(self) -> None:
                self.is_closed = True

        built = _FakeClient()
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking_build(func, *args):
            started.set()
            await release.wait()
            return built

        monkeypatch.setattr("nextdns_mcp.state.asyncio.to_thread", blocking_build)

        owner = client_module.ApiClientOwner()
        build = asyncio.create_task(owner.get_async())
        await started.wait()
        close = asyncio.create_task(owner.aclose())
        await asyncio.sleep(0)
        release.set()

        assert await build is built
        await close
        assert built.is_closed, "the owner stored a client its close had already passed"
        assert owner._client is None

    async def test_get_returns_a_warm_client_while_a_getter_is_alive(self, monkeypatch) -> None:
        """The sync fence refuses a competing build, never a read of a client already held.

        Every async getter registers a task for at least a couple of loop turns, so a
        fence that reads only that set would refuse a sync caller on an owner that
        already has a client - a call that cannot race anything and needs no build.
        """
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

        getter = asyncio.create_task(owner.get_async())
        await asyncio.sleep(0)  # the getter has registered its build task and yielded
        assert owner._pending_builds, "the getter never registered, so the window is not exercised"

        assert owner.get() is warm, "a sync caller was refused although the owner already held a client"
        assert builds == 1, "the warm owner rebuilt for a getter that needed no client"

        await getter
        assert owner._client is warm

    async def test_a_close_scheduled_in_the_same_turn_waits_for_the_build(self, monkeypatch) -> None:
        """A getter and a close queued in one turn cannot leave a client outliving shutdown.

        The build task is created and registered before the getter yields, so the
        close sees a pending build and waits for it. Without that registration the
        close detaches an empty slot and returns while the factory is still queued,
        and the build then stores an open client on an owner that is already closed -
        a client no later shutdown will ever reach.
        """
        built = _FakeBuildClient()
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking_build(func, *args):
            started.set()
            await release.wait()
            return built

        monkeypatch.setattr("nextdns_mcp.state.asyncio.to_thread", blocking_build)

        owner = client_module.ApiClientOwner()
        getter = asyncio.create_task(owner.get_async())
        closer = asyncio.create_task(owner.aclose())

        await started.wait()
        release.set()

        assert await getter is built
        await closer
        assert built.is_closed, "the close returned before the build stored its client"
        assert owner._client is None

    async def test_a_failed_build_leaves_the_close_nothing_to_wait_on(self, monkeypatch) -> None:
        """A build that raised is awaited by the close, but its error stays the getter's."""
        boom = ConfigurationError("NEXTDNS_API_KEY_FILE is unreadable")

        async def failing_build(func, *args):
            raise boom

        monkeypatch.setattr("nextdns_mcp.state.asyncio.to_thread", failing_build)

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

        monkeypatch.setattr("nextdns_mcp.state.asyncio.to_thread", blocking_build)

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
        monkeypatch.setattr("nextdns_mcp.state.asyncio.to_thread", blocking_build)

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

    def test_module_getattr_exposes_mcp_server(self, monkeypatch, mock_api_key):
        """The backward-compatible mcp_server and mcp attributes are served lazily."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)

        with server.mcp_server_owned(server.McpServerOwner()):
            assert server.mcp_server is server.get_mcp_server()
            assert server.mcp is server.get_mcp_server()

    def test_module_getattr_exposes_api_client(self, monkeypatch, mock_api_key):
        """server.api_client resolves to the same instance as the client factory."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        sentinel = object()
        monkeypatch.setattr(client_module, "create_nextdns_client", lambda: sentinel)

        with (
            client_module.api_client_owned(client_module.ApiClientOwner()),
            server.mcp_server_owned(server.McpServerOwner()),
        ):
            assert server.api_client is sentinel
            assert client_module.get_api_client() is sentinel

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

    def test_direct_read_still_raises_a_state_ownership_error(self):
        """The probe answer stays an ownership failure for a plain attribute read."""
        with pytest.raises(StateOwnershipError) as excinfo:
            _ = client_module.api_client
        assert isinstance(excinfo.value, AttributeError)
        assert "api_client_owned" in str(excinfo.value)

        with pytest.raises(StateOwnershipError) as server_excinfo:
            _ = server.mcp_server
        assert isinstance(server_excinfo.value, AttributeError)
        assert "server.configure()" in str(server_excinfo.value)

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
        original_client = importlib.import_module("nextdns_mcp.client")
        sys.modules.pop("nextdns_mcp.server", None)
        sys.modules.pop("nextdns_mcp.client", None)

        def restore_modules() -> None:
            sys.modules["nextdns_mcp.server"] = original_server
            sys.modules["nextdns_mcp.client"] = original_client

        request.addfinalizer(restore_modules)

        fresh_server = importlib.import_module("nextdns_mcp.server")
        fresh_client = importlib.import_module("nextdns_mcp.client")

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
    """_run_server wires validation to a typed exception and then runs."""

    def test_run_server_raises_without_api_key(self, monkeypatch):
        """Missing API key raises MissingApiKeyError before the server runs."""
        monkeypatch.delenv("NEXTDNS_API_KEY", raising=False)
        monkeypatch.delenv("NEXTDNS_API_KEY_FILE", raising=False)

        with pytest.raises(config.MissingApiKeyError):
            server._run_server()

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
            server._run_server()

        mock_configure.assert_called_once()
        mock_validate.assert_called_once()
        assert ran == [{}]

    def test_run_server_raises_on_invalid_timeout(self, monkeypatch, mock_api_key):
        """Invalid NEXTDNS_HTTP_TIMEOUT raises ConfigurationError when running server."""
        monkeypatch.setenv("NEXTDNS_API_KEY", mock_api_key)
        monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "invalid-timeout")

        with pytest.raises(config.ConfigurationError) as exc_info:
            server._run_server()

        assert "NEXTDNS_HTTP_TIMEOUT" in str(exc_info.value)
        assert "'invalid-timeout'" in str(exc_info.value)
