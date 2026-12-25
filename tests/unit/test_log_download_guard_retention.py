"""Successful-download registration, retention, and cancellation settling.

This part pins the lifecycle around a finished CSV: registration bounded by
the retention cap, eviction of the oldest downloads, offloaded filesystem
calls that must survive cancellation, and cleanup that never masks a
cancellation already in flight. The download itself is pinned in
``test_log_download_guard_download.py``; the registry failure edges and the
retention-cap commit rules live in ``test_log_download_guard_registry.py``.

SPDX-License-Identifier: MIT
"""

import asyncio
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Self

import pytest

from nextdns_mcp.clients import AccessDeniedError
from nextdns_mcp.errors import ErrorCode
from nextdns_mcp.resources import ServerResources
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
from tests.unit._serving import serving

_REAL_OPEN_PRIVATE = stream._open_private
_WRITE_START_SECONDS = 5.0
_RELEASE_SECONDS = 10.0


class TestSuccessfulDownloadLifecycle:
    """Registration bounds disk use and never forgets a failed deletion."""

    def _register(self, tmp_path: Path, tag: str) -> str:
        path = tmp_path / tag / "download.csv"
        path.parent.mkdir(parents=True)
        path.write_text("csv")
        logs_module.note_successful_download(str(path), True)
        return str(path)

    def test_retention_is_bounded_by_evicting_the_oldest_download(self, tmp_path):
        """A long-lived server must not keep every CSV it ever handed out."""
        with bound_registry() as registry:
            cap = logs_module.MAX_RETAINED_DOWNLOADS
            paths = [self._register(tmp_path, f"dl{i}") for i in range(cap + 2)]
            assert not (tmp_path / "dl0" / "download.csv").exists()
            assert not (tmp_path / "dl1" / "download.csv").exists()
            for tag in range(2, cap + 2):
                assert (tmp_path / f"dl{tag}" / "download.csv").exists()
            assert len(registry) == cap
            assert all(path in registry for path in paths[2:])
            logs_module.cleanup_successful_downloads()
            assert len(registry) == 0

    async def test_a_cancellation_while_the_commit_is_pending_reclaims_the_csv(
        self, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        """Cancelled while the commit is still running: the abort wins, no trace stays.

        Registration has settled (the CSV is in flight), then the download is
        cancelled while ``commit`` is queued behind its worker thread. Settling
        the commit must observe the abort, so the finally cleanup reclaims the
        CSV and the registry holds nothing at all - never a retained entry
        pointing at a file the reclaim is about to delete.
        """
        entered = threading.Event()
        release = threading.Event()

        real_commit = retention.commit_download

        def gated_commit(path: str, abort: Any = None) -> bool:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            # The real commit, so the registry's own state is what the asserts
            # read: it sees the abort the cancellation set and refuses the path.
            return real_commit(path, abort)

        monkeypatch.setattr(retention, "commit_download", gated_commit)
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
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
            assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS), "the commit never started"
            assert created, "the streamed download created no temp directory"
            assert os.path.exists(os.path.join(created[0], "download.csv")), "the finished CSV is missing"
            download.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(download, _WRITE_START_SECONDS)

            download_csv = os.path.join(created[0], "download.csv")
            assert download_csv not in registry._paths, "an aborted commit left a retained entry"
            assert not os.path.exists(created[0]), "the aborted commit must still reclaim CSV and directory"
            assert len(registry) == 0, "nothing may stay registered for shutdown reclaim"

    async def test_a_cancellation_after_the_commit_landed_reclaims_the_csv_and_slot(
        self, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        """Cancelled while the commit is still running, and the worker already landed it.

        The cancelled caller never receives ``file_path``, so keeping the
        committed entry would orphan the CSV and consume a retention slot.
        Settling the commit must leave ``commits`` empty so the finally cleanup
        forgets the path from the registry and reclaims the CSV and directory.
        """
        entered = threading.Event()
        release = threading.Event()

        real_commit = retention.commit_download

        def gated_commit(path: str, abort: Any = None) -> bool:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            # The worker reached the real commit before the cancellation could
            # abort it: the path moves into the retained set for real.
            return real_commit(path, None)

        monkeypatch.setattr(retention, "commit_download", gated_commit)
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
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
            assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS), "the commit never started"
            assert created, "the streamed download created no temp directory"
            download_csv = os.path.join(created[0], "download.csv")
            assert os.path.exists(download_csv), "the finished CSV is missing"
            download.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(download, _WRITE_START_SECONDS)

            assert not os.path.exists(download_csv), "a post-commit cancellation leaked its CSV"
            assert not os.path.exists(created[0]), "a post-commit cancellation leaked its temp directory"
            assert download_csv not in registry._paths, "a post-commit cancellation kept a retention slot"
            assert download_csv not in registry._in_flight, "a post-commit cancellation kept an in-flight entry"
            assert len(registry) == 0

    def test_a_failed_deletion_stays_registered_for_a_later_retry(self, tmp_path, caplog):
        """The old cleanup popped each path BEFORE unlinking: one OSError and the
        CSV leaked forever with no record it had ever existed. A failed removal
        must keep the path registered so a later cleanup can retry it."""
        with bound_registry() as registry:
            blocker = tmp_path / "blocker"
            blocker.mkdir()
            blocked = str(blocker)
            logs_module.note_successful_download(blocked, True)
            gone = self._register(tmp_path, "gone")

            with caplog.at_level("WARNING"):
                logs_module.cleanup_successful_downloads()

            assert "Failed to remove temp log file" in caplog.text
            assert blocked in registry
            assert gone not in registry

    def test_registration_without_a_lifespan_fails_fast_and_records_nothing(self, tmp_path):
        """Outside a lifespan there is no owner that could ever reclaim the
        CSV, so registration is refused with an explicit error before the path
        is recorded - not silently kept in a process-global registry."""
        path = tmp_path / "orphan" / "download.csv"
        path.parent.mkdir(parents=True)
        path.write_text("csv")
        with pytest.raises(logs_module.MissingDownloadRegistryError):
            logs_module.note_successful_download(str(path), True)
        assert path.exists(), "the refused registration touched the path it refused to record"

    def test_a_failed_download_is_never_registered(self, tmp_path):
        """``downloaded=False`` records nothing and needs no owning lifespan."""
        path = tmp_path / "nope" / "download.csv"
        assert logs_module.note_successful_download(str(path), False) is None

    def test_registration_goes_to_the_owning_registry(self, tmp_path):
        """The owning registry is explicit: a standalone session binds one on its resources."""
        registry = logs_module.DownloadRegistry()
        with serving(ServerResources(downloads=registry)):
            path = self._register(tmp_path, "owned")
            assert path in registry
            assert logs_module.current_download_registry() is registry

    def test_a_never_written_path_is_removed_without_a_trace(self, tmp_path):
        """FileNotFoundError means there is nothing to remove and nothing to report."""
        missing = str(tmp_path / "nope" / "download.csv")
        assert logs_module.remove_temp_file(missing) is True

    def test_a_shared_parent_directory_survives_removal(self, tmp_path):
        """The mkdtemp parent is removed only when empty; a parent another file
        still lives in must not be rmdir'd (or its removal failure reported)."""
        parent = tmp_path / "shared"
        parent.mkdir()
        registered = parent / "download.csv"
        registered.write_text("csv")
        (parent / "other").write_text("still here")
        assert logs_module.remove_temp_file(str(registered)) is True
        assert not registered.exists()
        assert parent.exists(), "a parent another file lives in must survive"

    def test_an_unevictable_oldest_download_does_not_block_evicting_excess(self, tmp_path):
        """When the oldest registered path cannot be unlinked, keep it tracked
        and continue evicting removable excess entries up to MAX_RETAINED_DOWNLOADS."""
        with bound_registry() as registry:
            blocker = tmp_path / "blocker"
            blocker.mkdir()
            logs_module.note_successful_download(str(blocker), True)
            # 1 blocker + (cap + 1) removable files => 2 excess entries to evict.
            paths = [self._register(tmp_path, f"dl{i}") for i in range(logs_module.MAX_RETAINED_DOWNLOADS + 1)]
            assert str(blocker) in registry, "the failed eviction must stay registered"
            assert len(registry) == logs_module.MAX_RETAINED_DOWNLOADS
            assert paths[0] not in registry and not Path(paths[0]).exists()
            assert paths[1] not in registry and not Path(paths[1]).exists()
            assert all(path in registry and Path(path).exists() for path in paths[2:])

    def test_the_sweep_never_evicts_the_path_that_triggered_it(self, tmp_path):
        """With every older entry stuck, the sweep must stop at the newest path
        instead of unlinking the CSV its own caller is about to hand out."""
        with bound_registry() as registry:
            cap = logs_module.MAX_RETAINED_DOWNLOADS
            for i in range(cap):
                blocker = tmp_path / f"blocker{i}"
                blocker.mkdir()
                logs_module.note_successful_download(str(blocker), True)
            assert len(registry) == cap
            newest = self._register(tmp_path, "newest")
            assert Path(newest).exists(), "the triggering sweep deleted the CSV it must hand out"
            assert newest in registry, "the triggering sweep popped the CSV it must hand out"
            # No longer the newest, the next download's sweep may evict it.
            following = self._register(tmp_path, "following")
            assert not Path(newest).exists()
            assert Path(following).exists() and following in registry
            assert len(registry) == cap + 1

    def test_all_unevictable_entries_stop_after_one_pass(self, tmp_path):
        """When every retained path fails removal, the sweep visits each once and returns."""
        with bound_registry() as registry:
            cap = logs_module.MAX_RETAINED_DOWNLOADS
            blockers = []
            for i in range(cap + 2):
                blocker = tmp_path / f"blocker{i}"
                blocker.mkdir()
                logs_module.note_successful_download(str(blocker), True)
                blockers.append(str(blocker))
            assert len(registry) == cap + 2
            assert all(blocker in registry for blocker in blockers)


_REAL_OPEN_PRIVATE = stream._open_private
_WRITE_START_SECONDS = 5.0
_RELEASE_SECONDS = 10.0


class TestFilesystemCallsLeaveTheLoop:
    """Creating, opening and reclaiming a CSV must not hold the event loop (issue #791).

    The writes were already offloaded; the surrounding lifecycle calls were not.
    Each probe records the thread that made the call: on the base behaviour the
    recorded thread is the loop's own, and every other request waits behind it.
    """

    async def test_the_temp_directory_and_csv_are_created_off_the_loop(
        self, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        loop_thread = threading.get_ident()
        calls: list[tuple[str, bool]] = []
        real_mkdtemp = tempfile.mkdtemp
        real_open = os.open

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            if kwargs.get("prefix") == "nextdns_logs_":
                calls.append(("mkdtemp", threading.get_ident() == loop_thread))
            return real_mkdtemp(*args, **kwargs)

        def watch_open(path: Any, *args: Any, **kwargs: Any) -> int:
            if str(path).endswith("download.csv"):
                calls.append(("open", threading.get_ident() == loop_thread))
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        monkeypatch.setattr(retention.os, "open", watch_open)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)]),
            downloads=logs_module.DownloadRegistry(),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            payload = await logs_module.download_logs_to_tempfile("abc123")

        assert {name for name, _ in calls} == {"mkdtemp", "open"}
        assert not any(on_loop for _, on_loop in calls), calls
        assert payload["size"] == len("host,reason\na.com,blocked\n")

    async def test_a_failed_download_is_unlinked_off_the_loop(self, owned_registry, monkeypatch, owned_fake_api_client):
        loop_thread = threading.get_ident()
        removed: list[bool] = []
        real_unlink = os.unlink
        real_rmdir = os.rmdir

        def watch_unlink(path: Any) -> None:
            if str(path).endswith("download.csv"):
                removed.append(threading.get_ident() == loop_thread)
            return real_unlink(path)

        def watch_rmdir(path: Any) -> None:
            if "nextdns_logs_" in str(path):
                removed.append(threading.get_ident() == loop_thread)
            return real_rmdir(path)

        monkeypatch.setattr(retention.os, "unlink", watch_unlink)
        monkeypatch.setattr(retention.os, "rmdir", watch_rmdir)

        class Denied:
            def stream(self, method, url, **kwargs):
                raise AccessDeniedError(
                    "Read access denied for profile: abc123",
                    code=ErrorCode.READ_ACCESS_DENIED,
                    profile_id="abc123",
                )

        with owned_fake_api_client(Denied()):
            payload = await logs_module.download_logs_to_tempfile("abc123")

        assert payload["code"] == ErrorCode.READ_ACCESS_DENIED
        assert len(removed) == 2, "both the CSV and its parent must be reclaimed"
        assert not any(removed), removed

    async def test_registration_including_eviction_runs_off_the_loop(
        self, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        loop_thread = threading.get_ident()
        notes: list[bool] = []

        class RecordingRegistry(logs_module.DownloadRegistry):
            def note(self, path: str, downloaded: bool, *, evict: bool = True) -> None:
                notes.append(threading.get_ident() == loop_thread)
                super().note(path, downloaded, evict=evict)

            def commit(self, path: str, abort: threading.Event | None = None) -> bool:
                notes.append(threading.get_ident() == loop_thread)
                return super().commit(path, abort)

        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)]),
            downloads=RecordingRegistry(),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            payload = await logs_module.download_logs_to_tempfile("abc123")

        assert notes == [False, False], "registration and its committed eviction must both run on a worker"
        assert payload["row_count"] == 2

    async def test_shutdown_reclaim_runs_off_the_loop(self, monkeypatch):
        from nextdns_mcp import resources as lifespan_module

        loop_thread = threading.get_ident()
        threads: list[bool] = []

        class RecordingRegistry(logs_module.DownloadRegistry):
            def cleanup(self) -> None:
                threads.append(threading.get_ident() == loop_thread)
                super().cleanup()

        class _Server:
            pass

        server = _Server()
        resources = lifespan_module.ServerResources(
            doh_client_owner=doh_module.DohClientOwner(),
            downloads=logs_module.DownloadRegistry(),
            redirect_client_owner=logs_module.RedirectClientOwner(),
        )
        resources.downloads = RecordingRegistry()
        lifespan_module.register_server_resources(server, resources)
        async with lifespan_module.server_lifespan(server):
            pass
        assert threads == [False], "shutdown reclaim must run on a worker"
        await resources.aclose()
        assert threads == [False, False], "the resources-close path must offload too"

    async def test_the_reported_size_never_stats_the_file(self, tmp_path, monkeypatch):
        def refuse_stat(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("payload size must come from the bytes written, not a second fs call")

        monkeypatch.setattr(os.path, "getsize", refuse_stat)
        chunks = ["a.com,blocked\n", "bb.com,blocked\n"]
        path = str(tmp_path / "download.csv")
        payload = await logs_module.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=chunks), path)
        assert payload["size"] == sum(len(chunk) for chunk in chunks)
        assert payload["size"] == os.stat(path).st_size


class TestOffloadedCallsSurviveCancellation:
    """An offloaded filesystem call whose await is cancelled must still be undone.

    A worker thread cannot be cancelled, so the syscall lands after the caller
    is already unwinding. Each probe parks the worker, cancels the awaiting
    task, and checks what the abandoned result became: a directory nobody
    reclaims, an open handle left to the collector, or a registry mutated from
    two threads at once.
    """

    async def test_a_cancelled_temp_directory_creation_is_reclaimed(self, owned_registry, monkeypatch):
        """The directory mkdtemp created after the cancel has no owner yet, so the creating call reclaims it."""
        created: list[str] = []
        entered = threading.Event()
        release = threading.Event()
        real_mkdtemp = tempfile.mkdtemp

        def slow_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            entered.set()
            release.wait(_RELEASE_SECONDS)
            return made

        monkeypatch.setattr(tool.tempfile, "mkdtemp", slow_mkdtemp)
        download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS), (
            "the download never reached the temp-directory call"
        )
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download

        assert created, "no temp directory was created, so the reclaim claim is unproven"
        assert not os.path.exists(created[0]), f"the cancelled download left {created[0]} behind"

    async def test_an_abandoned_creation_that_never_landed_reclaims_nothing(self):
        """A creation cancelled before it ran made no directory: there is nothing to hand back."""
        never: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        never.cancel()
        await tool._reclaim_abandoned_temp_dir(never)

    async def test_an_abandoned_creation_that_landed_is_handed_back(self, tmp_path):
        """The creation task holds the only reference to the directory, so waiting for it makes the reclaim exact."""
        made = tmp_path / "nextdns_logs_abandoned"
        made.mkdir()
        done: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        done.set_result(str(made))
        await tool._reclaim_abandoned_temp_dir(done)
        assert not made.exists()

    async def test_a_cancelled_file_open_closes_the_handle(self, tmp_path, monkeypatch):
        """A handle the caller never bound is a handle no exit path can close; the opening call closes it."""
        path = str(tmp_path / "download.csv")
        entered = threading.Event()
        release = threading.Event()
        closed: list[bool] = []

        class _ParkingOpen:
            """Stands in for ``stream._open_private`` and parks inside the opening worker thread."""

            def __init__(self) -> None:
                self._file: Any = None

            def __call__(self, path: str) -> Self:
                self._file = _REAL_OPEN_PRIVATE(path)
                entered.set()
                release.wait(_RELEASE_SECONDS)
                return self

            def write(self, raw: bytes) -> int:
                return self._file.write(raw)

            def close(self) -> None:
                closed.append(True)
                self._file.close()

        sink = _ParkingOpen()
        monkeypatch.setattr(stream, "_open_private", sink)
        download = asyncio.create_task(
            stream.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=["a.com,blocked\n"]), path)
        )
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS), "the download never reached the open"
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download

        assert closed, "the abandoned handle was left to the garbage collector instead of being closed"

    async def test_an_abandoned_open_that_never_landed_closes_nothing(self):
        never: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        never.cancel()
        await stream._close_abandoned_handle(never)

    def test_registration_and_eviction_hold_the_registry_lock(self, tmp_path, monkeypatch):
        """Every registry mutation, including the eviction unlink, happens inside one lock."""
        monkeypatch.setattr(retention, "MAX_RETAINED_DOWNLOADS", 1)
        with bound_registry() as registry:
            observed: list[bool] = []
            real_remove = retention.remove_temp_file

            def watch(path: str) -> bool:
                observed.append(registry._lock.locked())
                return real_remove(path)

            monkeypatch.setattr(retention, "remove_temp_file", watch)
            for index in range(logs_module.MAX_RETAINED_DOWNLOADS + 1):
                csv = tmp_path / f"dl{index}.csv"
                csv.write_text("csv")
                logs_module.note_successful_download(str(csv), True)
            registry.cleanup()

        assert observed, "no eviction or reclaim ran, so the locking claim is unproven"
        assert all(observed), "a registry mutation happened outside the lock"

    def test_a_concurrent_registration_waits_for_the_eviction_sweep(self, tmp_path, monkeypatch):
        """The register-then-evict step is one step: a second note cannot mutate the dict mid-sweep.

        The probe calls ``note`` from another thread while the eviction unlink
        is running. Held under the lock, that call waits and lands; unlocked, it
        mutates ``_paths`` inside the sweep's own iteration, which is the
        ``RuntimeError: dictionary changed size during iteration`` that escapes
        a download which had already finished writing.
        """
        monkeypatch.setattr(retention, "MAX_RETAINED_DOWNLOADS", 1)
        second = tmp_path / "second.csv"
        probed: set[int] = set()
        waited: list[bool] = []
        finished: list[bool] = []
        others: list[threading.Thread] = []

        def _register_second() -> None:
            registry.note(str(second), True)
            finished.append(True)

        def probing_remove(path: str) -> bool:
            if probed:
                return True
            probed.add(1)
            other = threading.Thread(target=_register_second, name="second-note")
            other.start()
            other.join(0.3)
            waited.append(other.is_alive())
            others.append(other)
            return True

        monkeypatch.setattr(retention, "remove_temp_file", probing_remove)
        with bound_registry() as registry:
            first = tmp_path / "first.csv"
            logs_module.note_successful_download(str(first), True)
            logs_module.note_successful_download(str(tmp_path / "evicted.csv"), True)

        for other in others:
            other.join(_RELEASE_SECONDS)
        assert waited == [True], "a second registration mutated the registry while the sweep was iterating it"
        assert finished == [True], "the waiting registration never landed"
        assert str(second) in registry

    async def test_a_registration_failure_reclaims_the_written_csv(
        self, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        """A registry that did not take the path must not leave the CSV unregistered and unreclaimable."""

        def refuse_note(path: str, downloaded: bool) -> None:
            raise RuntimeError("dictionary changed size during iteration")

        created: list[str] = []
        real_mkdtemp = tempfile.mkdtemp

        def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            return made

        monkeypatch.setattr(retention, "note_successful_download", refuse_note)
        monkeypatch.setattr(tool.tempfile, "mkdtemp", watch_mkdtemp)
        signed = "https://storage.example/file.csv?Signature=deadbeef"
        with owned_fake_api_client(
            _FakeClient([_FakeResponse("https://api.nextdns.io/profiles/abc123/logs/download", location=signed)]),
            downloads=logs_module.DownloadRegistry(),
        ):
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            payload = await logs_module.download_logs_to_tempfile("abc123")

        assert payload["code"] == ErrorCode.INTERNAL_ERROR
        assert "could not be handed out" in payload["error"]
        assert created and not os.path.exists(created[0]), (
            "a rejected download must not leave an unregistered CSV behind"
        )


class TestCancelledRegistrationKeepsOwnership:
    """The download owns a finished CSV until it is handed back, cancellation included."""

    async def test_a_cancellation_while_registration_is_pending_reclaims_everything(
        self, monkeypatch, unauthenticated, owned_fake_api_client
    ):
        """A cancel before the registry call runs must leave no CSV, no directory and no registry entry.

        Registration is a separate task from the download. Cancelling the
        download while that task is still pending must not strand the file in
        the gap between ``downloaded = True`` and the caller receiving the
        payload: the cleanup settles the registration, undoes it, and then
        removes what the download made.
        """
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
            unauthenticated([_FakeResponse(signed, chunks=["host,reason\na.com,blocked\n"])])
            download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
            await asyncio.wait_for(started.wait(), _WRITE_START_SECONDS)
            assert created and os.path.exists(os.path.join(created[0], "download.csv")), (
                "the download finished writing before registration was cancelled"
            )
            download.cancel()
            gate.set_result(None)
            with pytest.raises(asyncio.CancelledError):
                await download

            assert created and not os.path.exists(created[0]), "the cancelled download left its CSV behind"
            assert len(registry) == 0, "a deleted CSV stayed registered for shutdown reclaim"

    async def test_a_second_cancellation_during_reclaim_still_leaves_nothing(self, owned_registry, monkeypatch):
        """A second cancel during the directory reclaim cannot strand an abandoned temp directory."""
        created: list[str] = []
        entered_mkdtemp = threading.Event()
        release_mkdtemp = threading.Event()
        entered_removal = threading.Event()
        release_removal = threading.Event()
        real_mkdtemp = tempfile.mkdtemp
        real_removal = retention.remove_temp_file

        def slow_mkdtemp(*args: Any, **kwargs: Any) -> str:
            made = real_mkdtemp(*args, **kwargs)
            created.append(made)
            entered_mkdtemp.set()
            release_mkdtemp.wait(_RELEASE_SECONDS)
            return made

        def slow_removal(path: str) -> None:
            entered_removal.set()
            release_removal.wait(_RELEASE_SECONDS)
            real_removal(path)

        monkeypatch.setattr(tool.tempfile, "mkdtemp", slow_mkdtemp)
        monkeypatch.setattr(retention, "remove_temp_file", slow_removal)
        download = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        assert await asyncio.to_thread(entered_mkdtemp.wait, _WRITE_START_SECONDS)
        download.cancel()
        release_mkdtemp.set()
        assert await asyncio.to_thread(entered_removal.wait, _WRITE_START_SECONDS)
        download.cancel()
        release_removal.set()
        with pytest.raises(asyncio.CancelledError):
            await download

        assert created and not os.path.exists(created[0]), "the second cancellation stranded the temp directory"


class TestSettlingThroughCancellation:
    """Review findings: cleanup finishes before a cancellation is propagated."""

    async def test_shutdown_reclaim_survives_a_cancellation(self, tmp_path, monkeypatch):
        from nextdns_mcp import resources as lifespan_module

        registry = logs_module.DownloadRegistry()
        csv = tmp_path / "download.csv"
        csv.write_text("a.com,blocked\n")
        registry.note(str(csv), True)
        entered = threading.Event()
        release = threading.Event()
        real_cleanup = registry.cleanup

        def slow_cleanup() -> None:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            real_cleanup()

        monkeypatch.setattr(registry, "cleanup", slow_cleanup)
        absorbed: list[bool] = []
        closing = asyncio.create_task(lifespan_module._cleanup_downloads(registry, absorbed))
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        await closing
        assert absorbed == [True], "the shutdown cancellation was not reported to the stack owner"
        assert not csv.exists(), "a cancelled shutdown abandoned the CSV reclaim worker"
        assert len(registry) == 0

    async def test_a_second_cancellation_still_closes_an_abandoned_handle(self, tmp_path, monkeypatch):
        path = str(tmp_path / "download.csv")
        entered = threading.Event()
        release = threading.Event()
        closed: list[bool] = []

        class _ParkingOpen:
            def __init__(self) -> None:
                self._file: Any = None

            def __call__(self, path: str) -> Self:
                self._file = _REAL_OPEN_PRIVATE(path)
                entered.set()
                release.wait(_RELEASE_SECONDS)
                return self

            def write(self, raw: bytes) -> int:
                return self._file.write(raw)

            def close(self) -> None:
                closed.append(True)
                self._file.close()

        sink = _ParkingOpen()
        monkeypatch.setattr(stream, "_open_private", sink)
        download = asyncio.create_task(
            stream.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=["a.com,blocked\n"]), path)
        )
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        download.cancel()
        loop = asyncio.get_running_loop()
        for _ in range(3):  # level-based cancellation re-raises at every await
            loop.call_soon(download.cancel)
        loop.call_soon(release.set)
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

    async def test_close_offloaded_survives_a_level_triggered_cancellation(self):
        from nextdns_mcp.tools.logs import stream

        closing = threading.Event()
        release = threading.Event()
        closed: list[bool] = []

        def parked_close() -> None:
            closing.set()
            release.wait(_RELEASE_SECONDS)
            closed.append(True)

        closing_task = asyncio.create_task(stream._close_offloaded(parked_close))
        assert await asyncio.to_thread(closing.wait, _WRITE_START_SECONDS)
        closing_task.cancel()
        await asyncio.sleep(0.01)
        loop = asyncio.get_running_loop()
        for _ in range(3):  # a level-based source fires again at every await
            loop.call_soon(closing_task.cancel)
        await asyncio.sleep(0.05)
        assert not closing_task.done(), "the caller returned before the offloaded close finished"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing_task
        assert closed, "a repeated cancellation skipped the offloaded close"

    async def test_a_failing_offloaded_close_does_not_mask_the_cancellation(self):
        from nextdns_mcp.tools.logs import stream

        closing = threading.Event()
        release = threading.Event()

        def failing_close() -> None:
            closing.set()
            release.wait(_RELEASE_SECONDS)
            raise OSError("close failed")

        closing_task = asyncio.create_task(stream._close_offloaded(failing_close))
        assert await asyncio.to_thread(closing.wait, _WRITE_START_SECONDS)
        closing_task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing_task

    async def test_a_failing_offloaded_close_without_cancellation_raises(self):
        from nextdns_mcp.tools.logs import stream

        def failing_close() -> None:
            raise OSError("close failed")

        with pytest.raises(OSError, match="close failed"):
            await stream._close_offloaded(failing_close)

    async def test_a_failing_close_does_not_mask_the_cancellation(self, tmp_path, monkeypatch):
        path = str(tmp_path / "download.csv")
        entered = threading.Event()
        release = threading.Event()

        class _ParkingOpen:
            def __init__(self) -> None:
                self._file: Any = None

            def __call__(self, path: str) -> Self:
                self._file = _REAL_OPEN_PRIVATE(path)
                entered.set()
                release.wait(_RELEASE_SECONDS)
                return self

            def write(self, raw: bytes) -> int:
                return self._file.write(raw)

            def close(self) -> None:
                raise OSError("close failed")

        monkeypatch.setattr(stream, "_open_private", _ParkingOpen())
        download = asyncio.create_task(
            stream.write_stream_to_tempfile(_FakeResponse("https://x/file.csv", chunks=["a.com,blocked\n"]), path)
        )
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download

    async def test_a_cancellation_inside_cleanup_is_re_raised(self, tmp_path, monkeypatch):
        csv = tmp_path / "download.csv"
        csv.write_text("partial")
        path = str(csv)
        entered = threading.Event()
        release = threading.Event()
        real_removal = retention.remove_temp_file

        def slow_removal(target: str) -> bool:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            return real_removal(target)

        monkeypatch.setattr(retention, "remove_temp_file", slow_removal)
        cleaning = asyncio.create_task(tool._finish_abandoned_download(str(path), None))
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        cleaning.cancel()
        release.set()
        unlinked, cancelled_absorbed = await cleaning
        assert cancelled_absorbed, "the absorbed cancellation was not reported"
        assert unlinked, "the file was not removed"
        assert not csv.exists(), "the absorbed cancellation prevented the file removal"

    async def test_a_cancellation_during_release_releases_no_bytes_until_reclaim_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The slot's bytes free only once the cancelled reclaim actually left disk.

        ``_release_after_cleanup`` sits between the reclaim and the byte ledger:
        a cancellation absorbed mid-removal must not release the reservation
        while the partial CSV is still there, and must still surface as
        ``CancelledError`` so the awaiting task sees its own cancellation.
        """
        parent = tmp_path / "logs"
        parent.mkdir()
        csv = parent / "download.csv"
        csv.write_text("partial")
        path = str(csv)
        entered = threading.Event()
        release = threading.Event()
        real_removal = retention.remove_temp_file

        def slow_removal(target: str) -> bool:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            return real_removal(target)

        released: list[str] = []
        gone_at_release: list[bool] = []

        class _Ledger(retention.DownloadRegistry):
            """A real registry that records what the cleanup did to the ledger.

            ``_release_after_cleanup`` is typed against ``DownloadRegistry``, so
            the double is one: the recording overrides stand in for the two
            ledger methods the helper may call, and the inherited state lets the
            asserts read the reservation itself rather than a parallel list.
            """

            def release_bytes(self, target: str) -> None:
                released.append(target)
                gone_at_release.append(not os.path.exists(target))

            def note_failed_reclaim(self, target: str) -> None:
                raise AssertionError(f"a completed reclaim parked its bytes: {target}")

        monkeypatch.setattr(retention, "remove_temp_file", slow_removal)
        settling = asyncio.create_task(tool._release_after_cleanup(path, [], [], _Ledger()))
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        settling.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await settling
        assert not csv.exists(), "the cancelled reclaim left the partial CSV behind"
        assert released == [path], "the reservation was never released after a successful reclaim"
        assert gone_at_release == [True], "bytes were released while the partial CSV was still on disk"

    async def test_a_failing_registry_undo_still_reclaims_the_csv(self, tmp_path, monkeypatch):
        csv = tmp_path / "download.csv"
        csv.write_text("partial")
        path = str(csv)

        def refuse_forget(target: str) -> None:
            raise RuntimeError("registry unavailable")

        monkeypatch.setattr(retention, "forget_download", refuse_forget)
        registration: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()
        registration.set_result(None)
        with pytest.raises(RuntimeError, match="registry unavailable"):
            await tool._finish_abandoned_download(path, registration)
        assert not csv.exists(), "a failing unregister skipped the CSV reclaim"
        assert not tmp_path.exists(), "a failing unregister skipped the temp directory reclaim"


class TestCleanupNeverMasksCancellation:
    """Follow-up review: a failing worker or later close must not hide cancellation."""

    async def test_shutdown_cancellation_survives_a_later_close_failure(self, tmp_path, monkeypatch, caplog):
        from nextdns_mcp import resources as lifespan_module

        resources = lifespan_module.ServerResources(
            doh_client_owner=doh_module.DohClientOwner(),
            downloads=logs_module.DownloadRegistry(),
            redirect_client_owner=logs_module.RedirectClientOwner(),
        )
        csv = tmp_path / "download.csv"
        csv.write_text("a.com,blocked\n")
        resources.downloads.note(str(csv), True)
        entered = threading.Event()
        release = threading.Event()
        real_cleanup = resources.downloads.cleanup
        closed: list[str] = []

        def slow_cleanup() -> None:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            real_cleanup()

        async def good_close() -> None:
            closed.append("ok")

        async def bad_close() -> None:
            closed.append("bad")
            raise RuntimeError("close failed")

        monkeypatch.setattr(resources.downloads, "cleanup", slow_cleanup)
        monkeypatch.setattr(resources.api_client, "aclose", good_close)
        monkeypatch.setattr(resources.probe_client, "aclose", good_close)
        monkeypatch.setattr(resources.doh_client, "aclose", good_close)
        monkeypatch.setattr(resources.redirect_client, "aclose", bad_close)
        closing = asyncio.create_task(resources.aclose())
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert not csv.exists(), "the cancelled shutdown left the CSV behind"
        assert len(closed) == 4, "a later close failure skipped the remaining closes"
        assert "Releasing server resources failed during shutdown" in caplog.text, (
            "the close failure masked by the cancellation was never logged"
        )

    async def test_a_failing_cleanup_worker_still_surfaces_the_cancellation(self, monkeypatch, caplog):
        from nextdns_mcp import resources as lifespan_module

        resources = lifespan_module.ServerResources(
            doh_client_owner=doh_module.DohClientOwner(),
            downloads=logs_module.DownloadRegistry(),
            redirect_client_owner=logs_module.RedirectClientOwner(),
        )
        entered = threading.Event()
        release = threading.Event()

        def broken_cleanup() -> None:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            raise RuntimeError("cleanup failed")

        monkeypatch.setattr(resources.downloads, "cleanup", broken_cleanup)
        closing = asyncio.create_task(resources.aclose())
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        closing.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert "Releasing server resources failed during shutdown" in caplog.text, (
            "the worker failure masked by the cancellation was never logged"
        )

    async def test_a_failed_open_does_not_mask_the_cancellation(self, tmp_path, monkeypatch):
        entered = threading.Event()
        release = threading.Event()

        class _FailingOpen:
            def __call__(self, path: str) -> Any:
                _REAL_OPEN_PRIVATE(path).close()
                entered.set()
                release.wait(_RELEASE_SECONDS)
                raise OSError("open failed")

        monkeypatch.setattr(stream, "_open_private", _FailingOpen())
        download = asyncio.create_task(
            tool._create_download_path_and_write("https://x/file.csv", str(tmp_path / "out.csv"))
            if hasattr(tool, "_create_download_path_and_write")
            else stream.write_stream_to_tempfile(
                _FakeResponse("https://x/file.csv", chunks=[]), str(tmp_path / "out.csv")
            )
        )
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        download.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await download

    async def test_a_failed_mkdtemp_does_not_mask_the_cancellation(self, monkeypatch):
        entered = threading.Event()
        release = threading.Event()

        def failing_mkdtemp(*args: Any, **kwargs: Any) -> str:
            entered.set()
            release.wait(_RELEASE_SECONDS)
            raise OSError("mkdtemp failed")

        monkeypatch.setattr(tool.tempfile, "mkdtemp", failing_mkdtemp)
        creating = asyncio.create_task(tool._create_download_path())
        assert await asyncio.to_thread(entered.wait, _WRITE_START_SECONDS)
        creating.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await creating

    async def test_a_failed_download_does_not_schedule_an_unneeded_unregister(self, owned_registry, monkeypatch):
        async def too_large(profile_id: str, path: str, account_bytes: Any = None) -> None:
            raise stream.DownloadTooLargeError("too large")

        monkeypatch.setattr(tool.redirects, "stream_download_to_path", too_large)
        calls: list[str] = []
        real_forget = retention.forget_download

        def watch_forget(path: str) -> None:
            calls.append(path)
            real_forget(path)

        monkeypatch.setattr(retention, "forget_download", watch_forget)
        payload = await tool.download_logs_to_tempfile("abc123")
        assert payload["code"] == ErrorCode.DOWNLOAD_TOO_LARGE
        assert not calls, f"a failed download paid for an unregister of a path it never registered: {calls}"

    def test_settle_task_is_reexported_from_the_package_surface(self):
        assert logs_module.settle_task is stream.settle_task
