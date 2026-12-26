"""Download-registry failure edges and retention-cap commit rules.

This part pins the registry itself: the error branches after failed
downloads skip registration, a queued registration never evicts a CSV
already handed out, and a cancelled handoff never commits an eviction on
its way out. The download lifecycle is pinned in
``test_log_download_guard_retention.py``; the tool surface in
``test_log_download_guard_download.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import os
import tempfile
import threading
from typing import Any, Self

import pytest

from nextdns_mcp.errors import ErrorCode
from nextdns_mcp.tools import doh as doh_module
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import retention, stream, tool
from tests.unit._log_download_guard_support import (
    FakeClient as _FakeClient,
)
from tests.unit._log_download_guard_support import (
    FakeResponse as _FakeResponse,
)
from tests.unit._log_download_guard_support import bound_registry
from tests.unit._log_download_guard_support import public_dns as _public_dns  # ruff: ignore[unused-import]  # autouse fake DNS for this module
from tests.unit.test_log_download_guard_retention import (
    _REAL_OPEN_PRIVATE,
    _RELEASE_SECONDS,
    _WRITE_START_SECONDS,
)


class TestRegistryFailureEdges:
    """The two registry error branches stay covered after failed downloads skip registration."""

    def test_forgetting_without_an_owner_is_a_no_op(self):
        retention.forget_download("/tmp/no-owner.csv")

    async def test_registering_an_unsuccessful_download_is_a_no_op(self):
        assert await tool._register_successful_download("/tmp/failed.csv", False) is None

    async def test_a_failing_registry_call_returns_a_rejection(self, monkeypatch):
        def explode(path: str, downloaded: bool) -> None:
            raise RuntimeError("registry down")

        monkeypatch.setattr(retention, "note_successful_download", explode)
        with bound_registry():
            rejection = await tool._register_successful_download("/tmp/download.csv", True)
        assert rejection is not None
        assert rejection["code"] == ErrorCode.INTERNAL_ERROR


class TestCancellationAtRetentionCap:
    """A queued registration must not evict a CSV that was already handed out."""

    async def test_a_cancelled_registration_preserves_every_returned_csv(
        self, tmp_path, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        original = tool._register_successful_download
        started = asyncio.Event()
        gate: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()

        async def gated_register(path: str, downloaded: bool) -> dict[str, Any] | None:
            started.set()
            await gate
            return await original(path, downloaded)

        monkeypatch.setattr(tool, "_register_successful_download", gated_register)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        registry = logs_module.DownloadRegistry()
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)]),
            downloads=registry,
        ):
            returned = []
            for index in range(retention.MAX_RETAINED_DOWNLOADS):
                csv = tmp_path / f"returned{index}.csv"
                csv.write_text("host,reason\na.com,blocked\n")
                registry.note(str(csv), True)
                returned.append(csv)
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS

            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
            await asyncio.wait_for(started.wait(), _WRITE_START_SECONDS)
            download.cancel()
            gate.set_result(None)
            with pytest.raises(asyncio.CancelledError):
                await download

            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS
            assert all(csv.exists() for csv in returned), "an abandoned registration evicted a returned CSV"
            assert created and not os.path.exists(created[0]), "the cancelled download left its own CSV behind"


class TestCancellationDuringCommit:
    """A cancellation delivered while the commit worker is parked aborts the handoff."""

    async def test_a_cancel_landing_in_eviction_keeps_the_committed_csv(
        self, tmp_path, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        entered = threading.Event()
        release = threading.Event()
        aborts: list[threading.Event] = []
        original_commit = retention.commit_download

        def parked_commit(path: str, abort: Any | None = None) -> bool:
            if abort is not None:
                aborts.append(abort)
            entered.set()
            release.wait(_RELEASE_SECONDS)
            if abort is None:
                original_commit(path)
                return True
            return original_commit(path, abort)

        monkeypatch.setattr(retention, "commit_download", parked_commit)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        registry = logs_module.DownloadRegistry()
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)]),
            downloads=registry,
        ):
            returned = []
            for index in range(retention.MAX_RETAINED_DOWNLOADS):
                csv = tmp_path / f"returned{index}.csv"
                csv.write_text("host,reason\na.com,blocked\n")
                registry.note(str(csv), True)
                returned.append(csv)

            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
            assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
            download.cancel()
            if aborts:
                assert await asyncio.to_thread(aborts[0].wait, _WRITE_START_SECONDS)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await download

            assert returned[0].exists(), "a cancelled handoff evicted an already returned CSV"
            assert created and not os.path.exists(os.path.join(created[0], "download.csv")), (
                "the cancelled download left its own CSV behind"
            )
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS


class TestFinalCleanupAwaits:
    """The last cleanup awaits must not be the ones that drop a cancellation or a handle."""

    async def test_an_interrupt_during_shutdown_is_logged_before_cancellation_wins(self, monkeypatch, caplog):
        from nextdns_mcp import resources as lifespan_module

        resources = lifespan_module.ServerResources(
            doh_client_owner=doh_module.DohClientOwner(),
            downloads=logs_module.DownloadRegistry(),
            redirect_client_owner=logs_module.RedirectClientOwner(),
        )
        entered = threading.Event()
        release = threading.Event()
        real_cleanup = resources.downloads.cleanup

        def slow_cleanup() -> None:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            real_cleanup()

        async def good_close() -> None:
            return None

        async def interrupt_close() -> None:
            raise KeyboardInterrupt("user stopped shutdown")

        monkeypatch.setattr(resources.downloads, "cleanup", slow_cleanup)
        monkeypatch.setattr(resources.api_client, "aclose", good_close)
        monkeypatch.setattr(resources.probe_client, "aclose", good_close)
        monkeypatch.setattr(resources.doh_client, "aclose", good_close)
        monkeypatch.setattr(resources.redirect_client, "aclose", interrupt_close)
        closing = asyncio.create_task(resources.aclose())
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert "Releasing server resources failed during shutdown" in caplog.text, (
            "a BaseException from a close callback was neither propagated nor logged"
        )

    async def test_a_second_cancellation_during_close_still_closes_the_handle(self, tmp_path, monkeypatch):
        opened = threading.Event()
        closing = threading.Event()
        release = threading.Event()
        closed: list[bool] = []

        class _ParkingOpen:
            def __init__(self) -> None:
                self._file: Any = None

            def __call__(self, path: str) -> Self:
                self._file = _REAL_OPEN_PRIVATE(path)
                opened.set()
                return self

            def write(self, raw: bytes) -> int:
                return self._file.write(raw)

            def close(self) -> None:
                closing.set()
                release.wait(_RELEASE_SECONDS)
                closed.append(True)
                self._file.close()

        monkeypatch.setattr(stream, "_open_private", _ParkingOpen())
        download = asyncio.create_task(
            stream.write_stream_to_tempfile(
                _FakeResponse("https://x/file.csv", chunks=["host,reason\na.com,blocked\n"]),
                str(tmp_path / "download.csv"),
            )
        )
        assert await asyncio.to_thread(opened.wait, _WRITE_START_SECONDS)
        download.cancel()
        assert await asyncio.to_thread(closing.wait, _WRITE_START_SECONDS)
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download
        assert closed, "a second cancellation skipped the abandoned handle's close"

    async def test_close_offloaded_awaits_close_before_reraising_cancellation(self):
        from nextdns_mcp.tools.logs import stream

        release = threading.Event()
        closed: list[bool] = []

        def parked_close() -> None:
            release.wait(_RELEASE_SECONDS)
            closed.append(True)

        closing_task = asyncio.create_task(stream._close_offloaded(parked_close))
        await asyncio.sleep(0.01)
        closing_task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing_task
        assert closed, "a cancellation skipped the abandoned handle's close"


class TestPlainShutdownCancellation:
    """A cancellation that reaches the stack directly is passed through, not logged as a failure."""

    async def test_a_cancellation_before_cleanup_is_not_treated_as_a_close_failure(self, monkeypatch, caplog):
        from nextdns_mcp import resources as lifespan_module

        resources = lifespan_module.ServerResources()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def parked_close() -> None:
            entered.set()
            await release.wait()

        monkeypatch.setattr(resources.api_client, "aclose", parked_close)
        closing = asyncio.create_task(resources.aclose())
        await asyncio.wait_for(entered.wait(), _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert "Releasing server resources failed during shutdown" not in caplog.text


class TestInFlightRegistrationsAreNotRetained:
    """Only committed handoffs count against the retention cap."""

    def test_an_in_flight_path_does_not_inflate_another_commits_eviction(self, tmp_path):
        with bound_registry() as registry:
            returned = []
            for index in range(retention.MAX_RETAINED_DOWNLOADS):
                csv = tmp_path / f"returned{index}.csv"
                csv.write_text("csv")
                registry.note(str(csv), True)
                returned.append(csv)

            in_flight = tmp_path / "in-flight.csv"
            in_flight.write_text("csv")
            registry.note(str(in_flight), True, evict=False)
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS + 1

            committed = tmp_path / "committed.csv"
            committed.write_text("csv")
            registry.note(str(committed), True, evict=False)
            retention.commit_download(str(committed))

            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS + 1
            assert not returned[0].exists(), "the committing download did not evict exactly one old CSV"
            assert all(csv.exists() for csv in returned[1:]), "an in-flight registration caused a second eviction"

            registry.forget(str(in_flight))
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS
            assert all(csv.exists() for csv in returned[1:])
            assert in_flight.exists(), "a cancelled in-flight path was evicted instead of reclaimed by its owner"


class TestRegistryEvictionEntryPoints:
    """The direct eviction entry points stay callable and idempotent."""

    def test_evicting_an_empty_registry_is_a_no_op(self):
        retention.DownloadRegistry().evict_excess()

    def test_committing_an_unknown_path_is_a_no_op(self):
        retention.DownloadRegistry().commit("/tmp/never-registered.csv")


class TestCleanupLeavesInFlightAlone:
    """Lifetime cleanup must not delete a CSV whose download still owns it."""

    def test_cleanup_only_reclaims_committed_paths(self, tmp_path):
        with bound_registry() as registry:
            committed = tmp_path / "committed.csv"
            committed.write_text("csv")
            registry.note(str(committed), True)

            in_flight = tmp_path / "in-flight.csv"
            in_flight.write_text("csv")
            registry.note(str(in_flight), True, evict=False)

            registry.cleanup()

            assert not committed.exists(), "cleanup skipped a committed CSV"
            assert in_flight.exists(), "cleanup deleted a CSV whose download had not handed it back"
            assert str(in_flight) in registry

            retention.commit_download(str(in_flight))
            assert in_flight.exists(), "a handoff committed after cleanup returned a deleted file"


class TestCancellationBeforeCommitStarts:
    """A cancelled handoff must not commit an eviction on its way out."""

    async def test_a_cancel_before_the_commit_worker_runs_preserves_every_returned_csv(
        self, tmp_path, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        entered = threading.Event()
        release = threading.Event()
        aborts: list[threading.Event] = []
        original_commit = retention.commit_download

        def parked_commit(path: str, abort: Any | None = None) -> bool:
            if abort is not None:
                aborts.append(abort)
            entered.set()
            release.wait(_RELEASE_SECONDS)
            if abort is None:
                original_commit(path)
                return True
            return original_commit(path, abort)

        monkeypatch.setattr(retention, "commit_download", parked_commit)
        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        registry = logs_module.DownloadRegistry()
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)]),
            downloads=registry,
        ):
            returned = []
            for index in range(retention.MAX_RETAINED_DOWNLOADS):
                csv = tmp_path / f"returned{index}.csv"
                csv.write_text("host,reason\na.com,blocked\n")
                registry.note(str(csv), True)
                returned.append(csv)

            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
            assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
            download.cancel()
            if aborts:
                assert await asyncio.to_thread(aborts[0].wait, _WRITE_START_SECONDS)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await download

            assert all(csv.exists() for csv in returned), "an aborted commit evicted an already returned CSV"
            assert len(registry) == retention.MAX_RETAINED_DOWNLOADS
            assert created and not os.path.exists(created[0]), "the cancelled download left its own CSV behind"
