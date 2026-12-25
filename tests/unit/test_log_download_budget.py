"""Per-server concurrency and aggregate in-flight disk budget for ``downloadLogs`` (WORK-442)."""

import asyncio
import contextlib
import os
import socket
import tempfile
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Self, cast

import httpx
import pytest

from nextdns_mcp import clients as client_module
from nextdns_mcp.errors import ErrorCode
from nextdns_mcp.resources import ServerResources
from nextdns_mcp.tools import logs as logs_module
from nextdns_mcp.tools.logs import redirects, retention
from tests.unit._serving import serving

API_URL = "https://api.nextdns.io/profiles/abc123/logs/download"
SIGNED_URL = "https://storage.example/file.csv?Signature=deadbeef"
PUBLIC_IP = "93.184.216.34"


class _Gate:
    """Parks a streaming response body until the test releases it."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def wait(self) -> None:
        self.entered.set()
        await self.release.wait()


class _Tracker:
    """Records the peak number of response bodies being streamed at once."""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0

    @asynccontextmanager
    async def stream(self) -> AsyncGenerator[None, None]:
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            yield
        finally:
            self.active -= 1


class _Response:
    """Minimal streaming response for the direct and unauthenticated redirect clients."""

    def __init__(
        self,
        url: str,
        *,
        chunks: list[bytes] | None = None,
        location: str | None = None,
        gate: _Gate | None = None,
        mid_gate: _Gate | None = None,
        tracker: _Tracker | None = None,
    ) -> None:
        self.request = httpx.Request("GET", url)
        self.headers = httpx.Headers({"location": location} if location else {"content-type": "text/csv"})
        self.status_code = 302 if location else 200
        self.is_stream_consumed = False
        self._chunks = chunks or []
        self._gate = gate
        self._mid_gate = mid_gate
        self._tracker = tracker

    @property
    def has_redirect_location(self) -> bool:
        return self.status_code == 302

    @property
    def is_error(self) -> bool:
        return False

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        if self._tracker is None:
            async for chunk in self._body():
                yield chunk
            return
        async with self._tracker.stream():
            async for chunk in self._body():
                yield chunk

    async def aiter_raw(self) -> AsyncIterator[bytes]:
        async for chunk in self.aiter_bytes():
            yield chunk

    async def _body(self) -> AsyncIterator[bytes]:
        if self._gate is not None:
            await self._gate.wait()
        for index, chunk in enumerate(self._chunks):
            if index == 1 and self._mid_gate is not None:
                await self._mid_gate.wait()
            yield chunk
        self.is_stream_consumed = True

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class _FakeClient:
    """Serves scripted responses in order for both authenticated and redirect fetches."""

    def __init__(self, responses: list[_Response]) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []
        self.cookies = httpx.Cookies()

    def stream(self, method: str, url: str, **kwargs: Any) -> _Response:
        self.calls.append(url)
        if not self.responses:
            raise AssertionError(f"no scripted response left for {method} {url}")
        return self.responses.pop(0)

    async def aclose(self) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_getaddrinfo(host: str, port: Any, **kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture
def install_owners(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("NEXTDNS_API_KEY", "sk-test")
    monkeypatch.setenv("NEXTDNS_READABLE_PROFILES", "ALL")

    @contextmanager
    def _install(
        registry: retention.DownloadRegistry,
        api_responses: list[_Response],
        redirect_responses: list[_Response] | None = None,
    ) -> Generator[_FakeClient, None, None]:
        redirect_client = _FakeClient(redirect_responses or [])
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: redirect_client)
        with serving(
            ServerResources(
                api_client=client_module.ApiClientOwner(),
                downloads=registry,
                redirect_client_owner=redirects.RedirectClientOwner(),
            )
        ):
            api_client = _FakeClient(api_responses)
            api_owner = client_module.current_api_client_owner()
            api_owner._client = api_client  # type: ignore[assignment]
            yield api_client

    return _install


async def test_direct_downloads_are_bounded_by_the_per_server_semaphore(install_owners: Any) -> None:
    registry = logs_module.DownloadRegistry(max_concurrent=2)
    tracker = _Tracker()
    gates = [_Gate() for _ in range(5)]
    responses = [
        _Response(API_URL, chunks=[b"host,reason\na.com,blocked\n"], gate=gate, tracker=tracker) for gate in gates
    ]
    paths_before = set(os.listdir(tempfile.gettempdir()))

    with install_owners(registry, responses):
        tasks = [asyncio.create_task(logs_module.download_logs_to_tempfile("abc123")) for _ in gates]
        while tracker.active < 2:
            await asyncio.sleep(0)
        await asyncio.sleep(0.02)
        assert tracker.active == 2
        assert sum(gate.entered.is_set() for gate in gates) == 2

        # Finishing one active download admits exactly the next queued download.
        next(gate for gate in gates if gate.entered.is_set()).release.set()
        while sum(gate.entered.is_set() for gate in gates) < 3:
            await asyncio.sleep(0)
        await asyncio.sleep(0.02)
        assert tracker.active == 2
        assert sum(gate.entered.is_set() for gate in gates) == 3

        for gate in gates:
            gate.release.set()
        payloads = await asyncio.wait_for(asyncio.gather(*tasks), 1.0)

    assert tracker.peak == 2
    assert all(payload["row_count"] == 2 for payload in payloads)
    assert all(os.path.exists(payload["file_path"]) for payload in payloads)
    created = {os.path.dirname(payload["file_path"]) for payload in payloads}
    assert len(created) == 5 and not (created & paths_before)
    registry.cleanup()
    assert all(not os.path.exists(path) for path in created), "registry cleanup left a temp directory behind"


async def test_redirected_download_waits_for_a_slot_before_calling_upstream(install_owners: Any) -> None:
    registry = logs_module.DownloadRegistry(max_concurrent=1)
    direct_gate = _Gate()
    with install_owners(
        registry,
        [
            _Response(API_URL, chunks=[b"host,reason\na.com,blocked\n"], gate=direct_gate),
            _Response(API_URL, location=SIGNED_URL),
        ],
        [_Response(SIGNED_URL, chunks=[b"host,reason\nb.com,blocked\n"])],
    ):
        first = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.wait_for(direct_gate.entered.wait(), 1.0)
        second = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.sleep(0.02)
        # The queued download has not even sent its authenticated API request yet.
        api_client = cast(_FakeClient, client_module.current_api_client_owner()._client)
        assert len(api_client.calls) == 1

        direct_gate.release.set()
        first_payload, second_payload = await asyncio.wait_for(asyncio.gather(first, second), 1.0)

    assert first_payload["row_count"] == 2
    assert second_payload["row_count"] == 2
    registry.cleanup()


async def test_aggregate_in_flight_byte_budget_bounds_concurrent_streams(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = logs_module.DownloadRegistry(max_concurrent=4, max_in_flight_bytes=100)
    mid_gate = _Gate()
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
        made = real_mkdtemp(*args, **kwargs)
        created.append(made)
        return made

    monkeypatch.setattr("nextdns_mcp.tools.logs.tool.tempfile.mkdtemp", watch_mkdtemp)
    with install_owners(
        registry,
        [
            _Response(API_URL, chunks=[b"a" * 50, b"b" * 30], mid_gate=mid_gate),
            _Response(API_URL, chunks=[b"c" * 60]),
            _Response(API_URL, chunks=[b"d" * 50]),
        ],
    ):
        held = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.wait_for(mid_gate.entered.wait(), 1.0)
        assert registry._reserved_total == 50

        # 50 + 60 > 100: rejected before the over-budget chunk is written, and cleaned up.
        rejected = await logs_module.download_logs_to_tempfile("abc123")
        assert rejected["code"] == ErrorCode.DOWNLOAD_BUDGET_EXCEEDED
        assert "100-byte aggregate in-flight disk budget" in rejected["error"]
        assert registry._reserved_total == 50

        # 50 + 50 == 100: fits alongside the in-flight download.
        fitting = await logs_module.download_logs_to_tempfile("abc123")
        assert fitting["size"] == 50

        mid_gate.release.set()
        held_payload = await asyncio.wait_for(held, 1.0)
        assert held_payload["size"] == 80
        assert registry._reserved_total == 0

    assert os.path.exists(fitting["file_path"])
    assert os.path.exists(held_payload["file_path"])
    assert len(created) == 3
    registry.cleanup()
    assert all(not os.path.exists(path) for path in created)


async def test_same_download_chunks_replace_their_own_reservation(install_owners: Any) -> None:
    registry = logs_module.DownloadRegistry(max_concurrent=2, max_in_flight_bytes=100)
    with install_owners(registry, [_Response(API_URL, chunks=[b"a" * 60, b"b" * 30])]):
        payload = await logs_module.download_logs_to_tempfile("abc123")
    assert payload["size"] == 90
    assert registry._reserved_total == 0
    registry.cleanup()


async def test_failed_and_cancelled_downloads_release_their_reservation(install_owners: Any) -> None:
    registry = logs_module.DownloadRegistry(max_concurrent=1, max_in_flight_bytes=100)

    class _FailingResponse(_Response):
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            yield b"a" * 80
            raise httpx.ReadError("connection dropped", request=self.request)

    gate = _Gate()
    with install_owners(
        registry,
        [
            _FailingResponse(API_URL),
            _Response(API_URL, chunks=[b"a" * 90], gate=gate),
            _Response(API_URL, chunks=[b"a" * 90]),
        ],
    ):
        failed = await logs_module.download_logs_to_tempfile("abc123")
        assert failed["code"] == ErrorCode.HTTP_ERROR
        assert registry._reserved_total == 0

        cancelled = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.wait_for(gate.entered.wait(), 1.0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert registry._reserved_total == 0

        after = await logs_module.download_logs_to_tempfile("abc123")
        assert after["size"] == 90
    registry.cleanup()


async def test_cancelling_a_queued_download_leaves_no_directory_and_frees_no_capacity(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = logs_module.DownloadRegistry(max_concurrent=1)
    active_gate = _Gate()
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
        made = real_mkdtemp(*args, **kwargs)
        created.append(made)
        return made

    monkeypatch.setattr("nextdns_mcp.tools.logs.tool.tempfile.mkdtemp", watch_mkdtemp)
    with install_owners(
        registry,
        [
            _Response(API_URL, chunks=[b"host,reason\na.com,blocked\n"], gate=active_gate),
            _Response(API_URL, chunks=[b"host,reason\nb.com,blocked\n"]),
            _Response(API_URL, chunks=[b"host,reason\nc.com,blocked\n"]),
        ],
    ):
        active = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.wait_for(active_gate.entered.wait(), 1.0)
        queued = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.sleep(0.1)
        assert len(created) == 1, "queued request must not allocate a temp directory"
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert len(created) == 1, "cancellation must not leak a temp directory"

        active_gate.release.set()
        active_payload = await asyncio.wait_for(active, 1.0)
        after_payload = await logs_module.download_logs_to_tempfile("abc123")
    assert active_payload["row_count"] == 2
    assert after_payload["row_count"] == 2
    registry.cleanup()


async def test_separate_servers_do_not_share_slots_or_byte_budget() -> None:
    first_registry = retention.DownloadRegistry()
    second_registry = retention.DownloadRegistry()
    first = ServerResources(downloads=first_registry)
    second = ServerResources(downloads=second_registry)
    try:
        assert first_registry._slot_semaphore() is not second_registry._slot_semaphore()
        default_budget = first_registry.effective_budget()
        assert default_budget == retention.MAX_IN_FLIGHT_DOWNLOAD_BYTES
        first_registry.reserve_bytes("/a.csv", default_budget)
        with pytest.raises(retention.DownloadBudgetExceededError):
            first_registry.reserve_bytes("/b.csv", 1)
        second_registry.reserve_bytes("/b.csv", default_budget)
        second_registry.release_bytes("/b.csv")
        second_registry.release_bytes("/never-reserved.csv")
    finally:
        first_registry.release_bytes("/a.csv")
        await first.aclose()
        await second.aclose()


async def test_default_aggregate_budget_honours_a_configured_cap_above_two_gib(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lone download whose per-download cap exceeds the default floor can still finish."""
    wide = logs_module.DownloadRegistry()
    wide.note_download_cap(3 * 1024**3)
    assert wide.effective_budget() == 3 * 1024**3
    narrow = logs_module.DownloadRegistry()
    narrow.note_download_cap(1024**3)
    assert narrow.effective_budget() == 2 * 1024**3
    registry = logs_module.DownloadRegistry()
    monkeypatch.setattr(retention, "MAX_IN_FLIGHT_DOWNLOAD_BYTES", 100)
    monkeypatch.setenv("NEXTDNS_DOWNLOAD_MAX_BYTES", "150")
    assert registry.effective_budget() == 100

    with install_owners(registry, [_Response(API_URL, chunks=[b"a" * 90, b"b" * 30])]):
        payload = await logs_module.download_logs_to_tempfile("abc123")
    assert payload["size"] == 120
    assert registry._reserved_total == 0
    registry.cleanup()

    mid_gate = _Gate()
    with install_owners(
        registry,
        [
            _Response(API_URL, chunks=[b"a" * 100, b"b" * 30], mid_gate=mid_gate),
            _Response(API_URL, chunks=[b"c" * 60]),
        ],
    ):
        held = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.wait_for(mid_gate.entered.wait(), 1.0)
        # Each stream fits under the 150-byte per-download cap, but 100 + 60 > 150 aggregate.
        over = await logs_module.download_logs_to_tempfile("abc123")
        assert over["code"] == ErrorCode.DOWNLOAD_BUDGET_EXCEEDED
        assert "150-byte aggregate in-flight disk budget" in over["error"]
        mid_gate.release.set()
        assert (await asyncio.wait_for(held, 1.0))["size"] == 130
    registry.cleanup()


@pytest.mark.parametrize("max_concurrent", [0, -1])
def test_a_slot_count_below_one_is_rejected_at_construction(max_concurrent: int) -> None:
    """A slot count of zero would admit nobody forever; say so where it is set."""
    with pytest.raises(ValueError, match="max_concurrent"):
        logs_module.DownloadRegistry(max_concurrent=max_concurrent)


def test_a_negative_byte_budget_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError, match="max_in_flight_bytes"):
        logs_module.DownloadRegistry(max_in_flight_bytes=-1)


def test_the_byte_budget_is_the_registrys_not_the_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    """One number per registry: a narrower cap never lowers the floor mid-flight.

    The floor is the constant, raised to the largest per-download cap the
    registry has admitted; every concurrent stream is charged against it, so
    the aggregate has one documented limit instead of one per call.
    """
    monkeypatch.setattr(retention, "MAX_IN_FLIGHT_DOWNLOAD_BYTES", 100)
    registry = logs_module.DownloadRegistry()
    assert registry.effective_budget() == 100
    registry.note_download_cap(150)
    assert registry.effective_budget() == 150
    registry.note_download_cap(50)
    assert registry.effective_budget() == 150
    registry.reserve_bytes("/a.csv", 150)
    with pytest.raises(retention.DownloadBudgetExceededError):
        registry.reserve_bytes("/b.csv", 1)
    registry.release_bytes("/a.csv")
    assert registry._reserved_total == 0


async def test_an_invalid_lazy_read_maps_to_the_typed_error(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad ``NEXTDNS_HTTP_TIMEOUT`` still maps to the typed payload.

    The bound server's config snapshot validates every eager var at
    construction, so a bad byte cap can never reach a request - the server
    refuses to start instead. The HTTP timeout stays lazy: a redirect owner
    built without a snapshot reads the process environment mid-request, and
    the ConfigurationError still owes the internal_error payload. The read
    fails before any stream is accounted, so the budget stays untouched and
    the temp directory the slot allocated is reclaimed.
    """
    registry = logs_module.DownloadRegistry()
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
        made = real_mkdtemp(*args, **kwargs)
        created.append(made)
        return made

    monkeypatch.setenv("NEXTDNS_HTTP_TIMEOUT", "not-a-number")
    monkeypatch.setattr(tempfile, "mkdtemp", watch_mkdtemp)
    with install_owners(
        registry,
        [_Response(API_URL, location=SIGNED_URL)],
        [_Response(SIGNED_URL, chunks=[b"host,reason\nb.com,blocked\n"])],
    ):
        payload = await logs_module.download_logs_to_tempfile("abc123")
    assert payload["code"] == ErrorCode.INTERNAL_ERROR
    assert "Unexpected error while downloading logs" in payload["error"]
    assert registry._reserved_total == 0
    assert created and not os.path.exists(created[0]), "the failed download left its temp directory behind"


def test_partial_budget_reservation_fails_closed_without_mutating_total() -> None:
    registry = logs_module.DownloadRegistry(max_in_flight_bytes=100)
    registry.reserve_bytes("/one.csv", 60)
    with pytest.raises(retention.DownloadBudgetExceededError):
        registry.reserve_bytes("/two.csv", 50)
    assert registry._reserved_total == 60
    registry.release_bytes("/one.csv")
    assert registry._reserved_total == 0


async def test_cancelling_slot_acquisition_removes_the_created_directory(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A download cancelled while queued on the slot must still remove its temp dir.

    The reclaim ``finally`` lives inside the slot body, so cancellation during
    semaphore acquisition is guarded by an outer settle. Proven by parking the
    task on the semaphore (waiters non-empty) before cancelling.
    """
    registry = logs_module.DownloadRegistry(max_concurrent=1)
    active_gate = _Gate()
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
        made = real_mkdtemp(*args, **kwargs)
        created.append(made)
        return made

    monkeypatch.setattr("nextdns_mcp.tools.logs.tool.tempfile.mkdtemp", watch_mkdtemp)
    with install_owners(
        registry,
        [
            _Response(API_URL, chunks=[b"host,reason\na.com,blocked\n"], gate=active_gate),
            _Response(API_URL, chunks=[b"host,reason\nb.com,blocked\n"]),
        ],
    ):
        active = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.wait_for(active_gate.entered.wait(), 1.0)
        queued = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.sleep(0.2)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert len(created) == 1, "queued request must not allocate a temp directory"
        active_gate.release.set()
        assert (await asyncio.wait_for(active, 2.0))["row_count"] == 2
    registry.cleanup()


def test_registry_slots_rebind_to_a_new_event_loop() -> None:
    """A contended acquire must queue, not raise, when the loop changed since binding.

    ``asyncio.Semaphore`` binds on its first blocking acquire; a registry can
    outlive a loop (embedded server restart, one bound registry spanning
    several ``asyncio.run`` sessions).
    """
    registry = logs_module.DownloadRegistry(max_concurrent=1)

    async def contended(held: str, queued_path: str) -> None:
        async def queued() -> None:
            async with registry.download_slot():
                pass

        async with registry.download_slot():
            waiter = asyncio.create_task(queued())
            await asyncio.sleep(0.01)
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter

    asyncio.run(contended("/held1.csv", "/queued1.csv"))

    async def second_loop_parks() -> bool:
        async def queued() -> None:
            async with registry.download_slot():
                pass

        async with registry.download_slot():
            waiter = asyncio.create_task(queued())
            await asyncio.sleep(0.01)
            parked = bool(registry._slot_semaphore()._waiters) and not waiter.done()
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter
            return parked

    assert asyncio.run(second_loop_parks()), "contended acquire on a new loop did not queue"


async def test_failed_reclaim_keeps_bytes_charged(install_owners: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed unlink leaves the partial CSV's bytes accounted for.

    The failed path is parked with the registry rather than dropped: a later
    cleanup retries the unlink once the disk cooperates, and the reservation
    comes back with it.
    """
    registry = logs_module.DownloadRegistry(max_concurrent=1, max_in_flight_bytes=100)
    real_remove = retention.remove_temp_file
    unlinks_succeed = [False]

    def flaky_remove(path: str) -> bool:
        return real_remove(path) if unlinks_succeed[0] else False

    monkeypatch.setattr(retention, "remove_temp_file", flaky_remove)
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
        made = real_mkdtemp(*args, **kwargs)
        created.append(made)
        return made

    monkeypatch.setattr("nextdns_mcp.tools.logs.tool.tempfile.mkdtemp", watch_mkdtemp)

    class _FailingResponse(_Response):
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            yield b"a" * 80
            raise httpx.ReadError("connection dropped", request=self.request)

    with install_owners(registry, [_FailingResponse(API_URL)]):
        failed = await logs_module.download_logs_to_tempfile("abc123")
        assert failed["code"] == ErrorCode.HTTP_ERROR
        assert registry._reserved_total == 80, "failed reclaim must keep bytes charged"

    # A later stream cannot spend that capacity while the partial file remains.
    with install_owners(registry, [_Response(API_URL, chunks=[b"b" * 30])]):
        rejected = await logs_module.download_logs_to_tempfile("abc123")
        assert rejected["code"] == ErrorCode.DOWNLOAD_BUDGET_EXCEEDED

    unlinks_succeed[0] = True
    registry.cleanup()
    assert registry._reserved_total == 0, "the retried reclaim never gave the reservation back"
    assert created and not os.path.exists(created[0]), "the retried reclaim left the partial CSV behind"


async def test_a_later_slot_retries_a_failed_reclaim_and_frees_the_budget(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Capacity stranded by a failed reclaim comes back at the next slot.

    Without the retry, every transient unlink failure would shrink the budget
    for the process lifetime until nothing could download. The retry runs at
    slot acquisition - the moment the stranded bytes start costing admission.
    """
    registry = logs_module.DownloadRegistry(max_concurrent=1, max_in_flight_bytes=100)
    real_remove = retention.remove_temp_file
    unlinks_succeed = [False]

    def flaky_remove(path: str) -> bool:
        return real_remove(path) if unlinks_succeed[0] else False

    monkeypatch.setattr(retention, "remove_temp_file", flaky_remove)

    class _FailingResponse(_Response):
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            yield b"a" * 80
            raise httpx.ReadError("connection dropped", request=self.request)

    with install_owners(registry, [_FailingResponse(API_URL)]):
        failed = await logs_module.download_logs_to_tempfile("abc123")
        assert failed["code"] == ErrorCode.HTTP_ERROR
        assert registry._reserved_total == 80

    unlinks_succeed[0] = True
    with install_owners(registry, [_Response(API_URL, chunks=[b"b" * 30])]):
        following = await logs_module.download_logs_to_tempfile("abc123")
        assert following["size"] == 30
    assert registry._reserved_total == 0
    registry.cleanup()


async def test_a_queued_stream_recovers_bytes_parked_while_it_waited(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry has to run after the slot is won, not only before it is asked for.

    A waiter that queued while no reclaim was stranded would otherwise be
    admitted against capacity the previous slot holder parked seconds earlier -
    a terminal ``download_budget_exceeded`` for a download that only queued
    behind a transient unlink failure.
    """
    registry = logs_module.DownloadRegistry(max_concurrent=1, max_in_flight_bytes=100)
    real_remove = retention.remove_temp_file
    removals = 0

    def first_unlink_fails(path: str) -> bool:
        nonlocal removals
        removals += 1
        return real_remove(path) if removals > 1 else False

    monkeypatch.setattr(retention, "remove_temp_file", first_unlink_fails)

    class _FailingResponse(_Response):
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            yield b"a" * 80
            if self._mid_gate is not None:
                await self._mid_gate.wait()
            raise httpx.ReadError("connection dropped", request=self.request)

    hold_slot = _Gate()
    with install_owners(
        registry,
        [_FailingResponse(API_URL, mid_gate=hold_slot), _Response(API_URL, chunks=[b"b" * 30])],
    ):
        holder = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.wait_for(hold_slot.entered.wait(), 1.0)
        assert registry._reserved_total == 80
        # Queued now, while nothing is stranded: the retry has to be re-checked
        # at admission, after the holder parks its failed reclaim.
        waiter = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
        await asyncio.sleep(0.05)
        assert not waiter.done(), "the waiter skipped the slot queue"
        hold_slot.release.set()
        assert (await asyncio.wait_for(holder, 2.0))["code"] == ErrorCode.HTTP_ERROR
        assert (await asyncio.wait_for(waiter, 2.0))["size"] == 30
    assert registry._reserved_total == 0
    assert removals >= 2, "the parked unlink was never retried"
    registry.cleanup()


async def test_unremovable_temp_paths_stop_admitting_new_directories(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero-byte parked paths are still directories: the count needs a ceiling.

    A download that fails before its first chunk is reserved parks a path with
    nothing charged, so the byte budget never notices it. With the temp area
    unremovable, every attempt would add a directory and lengthen the backlog
    each retry walks. Admission refuses typed once the limit is reached, before
    allocating another one, and clears as soon as deletion works again.
    """
    registry = logs_module.DownloadRegistry(max_concurrent=1)
    real_remove = retention.remove_temp_file
    monkeypatch.setattr(retention, "remove_temp_file", lambda path: False)
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def watch_mkdtemp(*args: Any, **kwargs: Any) -> str:
        made = real_mkdtemp(*args, **kwargs)
        created.append(made)
        return made

    monkeypatch.setattr("nextdns_mcp.tools.logs.tool.tempfile.mkdtemp", watch_mkdtemp)

    class _EmptyFailure(_Response):
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            raise httpx.ReadError("connection dropped before the first byte", request=self.request)
            yield b""

    limit = retention.MAX_UNRECLAIMED_DOWNLOADS
    attempts = limit + 2
    with install_owners(registry, [_EmptyFailure(API_URL) for _ in range(attempts)]):
        codes = [(await logs_module.download_logs_to_tempfile("abc123"))["code"] for _ in range(attempts)]

    assert codes[:limit] == [ErrorCode.HTTP_ERROR] * limit
    assert set(codes[limit:]) == {ErrorCode.DOWNLOAD_BUDGET_EXCEEDED}
    assert len(created) == limit, "a new temp directory was allocated past the unreclaimed-path limit"
    assert len(registry._failed_reclaims) == limit

    # Recovery: once deletion works the backlog drains and the tool serves again.
    monkeypatch.setattr(retention, "remove_temp_file", real_remove)
    with install_owners(registry, [_Response(API_URL, chunks=[b"host,reason\na.com,blocked\n"])]):
        recovered = await logs_module.download_logs_to_tempfile("abc123")
    assert recovered["row_count"] == 2
    assert registry._failed_reclaims == {}, "the stranded paths were never retried away"
    assert len(created) == limit + 1, "recovery allocated more than its own directory"
    assert all(not os.path.exists(path) for path in created[:limit]), "a stranded directory survived recovery"
    registry.cleanup()


def test_byte_accounting_never_waits_on_the_registration_lock() -> None:
    """The per-chunk ledger runs on the event loop and must not contend on ``_lock``.

    ``_lock`` holders unlink multi-hundred-MB CSVs on worker threads; a chunk
    reservation that shared it would stall the loop for the unlink. Proven by
    holding ``_lock`` for the whole call and requiring accounting to finish.
    """
    registry = logs_module.DownloadRegistry(max_in_flight_bytes=100)
    finished = threading.Event()

    def account() -> None:
        registry.reserve_bytes("/one.csv", 60)
        registry.release_bytes("/one.csv")
        finished.set()

    registry._lock.acquire()
    try:
        threading.Thread(target=account).start()
        assert finished.wait(1.0), "byte accounting blocked on the registration lock"
    finally:
        registry._lock.release()
    assert registry._reserved_total == 0


async def test_slot_frees_only_after_a_failed_download_leaves_disk(
    install_owners: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued download cannot start while a failed stream's partial CSV is still on disk."""
    registry = logs_module.DownloadRegistry(max_concurrent=1, max_in_flight_bytes=200)

    class _FailingResponse(_Response):
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            yield b"a" * 150
            raise httpx.ReadError("connection dropped", request=self.request)

    remove_started = threading.Event()
    hold_removal = threading.Event()
    real_remove = retention.remove_temp_file

    def gated_remove(path: str) -> bool:
        remove_started.set()
        hold_removal.wait(5.0)
        return real_remove(path)

    monkeypatch.setattr(retention, "remove_temp_file", gated_remove)
    try:
        with install_owners(registry, [_FailingResponse(API_URL), _Response(API_URL, chunks=[b"b" * 150])]):
            failed = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
            assert await asyncio.wait_for(asyncio.to_thread(remove_started.wait, 2.0), 3.0), "reclaim never started"
            reserved_during_reclaim = registry._reserved_total
            queued = asyncio.create_task(logs_module.download_logs_to_tempfile("abc123"))
            await asyncio.sleep(0.05)
            assert not queued.done(), "queued download started while a partial CSV was still on disk"
            hold_removal.set()
            assert (await asyncio.wait_for(failed, 2.0))["code"] == ErrorCode.HTTP_ERROR
            assert (await asyncio.wait_for(queued, 2.0))["size"] == 150
        assert reserved_during_reclaim == 150
        assert registry._reserved_total == 0
    finally:
        monkeypatch.setattr(retention, "remove_temp_file", real_remove)
        hold_removal.set()
    registry.cleanup()
