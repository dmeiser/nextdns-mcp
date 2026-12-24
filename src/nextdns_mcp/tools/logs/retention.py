"""Per-server download retention: the registry, eviction, and temp-file removal.

Successful downloads this server lifespan has handed out are registered here.
The CSV must outlive the tool call - the caller reads the file at the returned
path after the call returns - so it cannot be removed when the call ends.
Registration is what bounds total disk use: the owning server's lifespan
removes everything in its registry at shutdown, so successful downloads no
longer accumulate on disk for the life of the container.

Ownership is PER SERVER, not per process. The registry a download registers
with is the one the current server lifespan owns (the ``download_registry``
context var, set by ``nextdns_mcp.resources.server_lifespan``, or the
resources of the FastMCP server serving this request); there is no
process-global fallback, so a download outside any owner fails fast (see
``MissingDownloadRegistryError``). The registries used to be one
process-global set that EVERY server's lifespan emptied, so one embedded
server deleted another live server's tracked CSVs mid-read.
Insertion-ordered, so the oldest entry is always first: that order is the
eviction order (see ``DownloadRegistry.note``).

Stdlib only; nothing here knows about HTTP.

SPDX-License-Identifier: MIT
"""

import asyncio
import contextlib
import contextvars
import logging
import os
import threading
from collections.abc import AsyncGenerator, Callable, Generator

from ...config import publish_owner, resolve_owner
from ...errors import StateOwnershipError

logger = logging.getLogger(__name__)

# Per-server download bounds. MAX_IN_FLIGHT_DOWNLOAD_BYTES covers only bytes
# reserved by streams currently holding a slot; a completed CSV keeps its disk
# until evicted or reclaimed, so one server can hold up to
# MAX_RETAINED_DOWNLOADS x NEXTDNS_DOWNLOAD_MAX_BYTES of retained CSVs on top
# of this in-flight budget. Both limits are code-level; neither has an env hook.
# With no explicit ``max_in_flight_bytes`` the aggregate floor also rises to the
# largest per-download cap the registry has admitted (see ``effective_budget``);
# an explicit ``max_in_flight_bytes`` wins unconditionally, so a single download
# can then be budget-rejected below its own per-download cap.
MAX_CONCURRENT_DOWNLOADS = 4
MAX_IN_FLIGHT_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
# A reclaim whose unlink failed parks its path (and its ``nextdns_logs_*``
# directory) until a retry removes it. Charging those bytes bounds the disk,
# but not the count: a download that fails before its first chunk is reserved
# parks a path with nothing charged, so an unremovable temp area could grow a
# directory per attempt forever. Admission stops once this many paths are
# stranded, which caps outstanding temp paths at one per slot plus this many.
MAX_UNRECLAIMED_DOWNLOADS = MAX_CONCURRENT_DOWNLOADS


def remove_temp_file(path: str) -> bool:
    """Best-effort removal of a download temp file AND its mkdtemp parent.

    Returns True when the file is gone (or never existed) and False when the
    unlink failed. A failed unlink is logged, never raised, so it cannot mask
    the download's own error; the caller that tracks the path (the download
    registry) keeps a False path registered so a later cleanup can retry, and
    a failed download parks the same way via ``note_failed_reclaim`` instead of
    dropping the flag on the floor.
    Parent-directory removal is attempted on every exit and its errors are
    tolerated: another download may be writing in the same parent, and that is
    not worth replacing the download's own error with an unrelated one about a
    directory.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        removed = True
    except OSError:
        logger.warning("Failed to remove temp log file: %s", path)
        removed = False
    else:
        removed = True
    with contextlib.suppress(OSError):
        os.rmdir(os.path.dirname(path))
    return removed


class MissingDownloadRegistryError(StateOwnershipError):
    """A download has no owning server lifespan to register with.

    Registration is what bounds the CSV's lifetime: the owning lifespan
    reclaims it at shutdown and evicts past ``MAX_RETAINED_DOWNLOADS``. Without
    an owner neither reclaim point exists, so the download is refused rather
    than left on disk for the life of the process.
    """


class DownloadBudgetExceededError(RuntimeError):
    """Raised when concurrent in-flight downloads would exceed the aggregate byte budget."""


class DownloadRegistry:
    """Owns the successful downloadLogs CSVs for one explicit lifetime.

    One server lifespan owns one registry; a standalone session owns one via
    :func:`downloads_owned`. Insertion-ordered, so the oldest entry is always
    first: that order is the eviction order.
    """

    def __init__(
        self,
        max_concurrent: int = MAX_CONCURRENT_DOWNLOADS,
        max_in_flight_bytes: int | None = None,
    ) -> None:
        # Fail at construction: a zero slot count builds a semaphore that never
        # admits anyone (so ``downloadLogs`` hangs, with no acquire timeout to
        # save it), and a negative one only raises lazily from deep inside a
        # download, where the typed-error mapping cannot tell it from a defect.
        if max_concurrent < 1:
            raise ValueError(f"max_concurrent must be at least 1, got {max_concurrent}")
        if max_in_flight_bytes is not None and max_in_flight_bytes < 0:
            raise ValueError(f"max_in_flight_bytes must be None or non-negative, got {max_in_flight_bytes}")
        self.max_in_flight_bytes = max_in_flight_bytes
        self._max_concurrent = max_concurrent
        # The largest per-download cap this registry has ever admitted. The
        # aggregate floor rises to it so the biggest download it lets run can
        # finish; it is the registry's number, not each call's, so concurrent
        # streams with different caps are charged against one budget.
        self._max_download_cap = 0
        # ``asyncio.Semaphore`` binds to a loop on its first blocking acquire,
        # so it cannot outlive one; it is (re)built per running loop below.
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._reserved_bytes: dict[str, int] = {}
        self._reserved_total = 0
        self._paths: dict[str, None] = {}
        # Reclaims whose unlink failed: the path belongs to no set a sweep
        # visits, so it waits here with its bytes still charged until a retry
        # removes it. Guarded by ``_bytes_lock`` (it exists to hold a
        # reservation), never by ``_lock`` (whose holders unlink large CSVs).
        self._failed_reclaims: dict[str, None] = {}
        # In-flight paths do not count toward retention: cancelling one must
        # not evict a CSV already returned to another caller.
        self._in_flight: dict[str, None] = {}
        # Registration and reclaim run on worker threads. Keep register/evict
        # under one lock so concurrent mutation cannot raise "dictionary
        # changed size during iteration" after a download already succeeded.
        self._lock = threading.Lock()
        # Byte accounting runs on the event loop once per streamed chunk. Keep
        # it off ``self._lock``: its holders unlink multi-hundred-MB CSVs while
        # holding it, which would stall the loop in the streaming hot path.
        self._bytes_lock = threading.Lock()

    def effective_budget(self) -> int:
        """The one in-flight byte budget every stream of this registry is charged against.

        An explicit ``max_in_flight_bytes`` wins unconditionally. Otherwise the
        floor is the constant, raised to the largest per-download cap admitted
        so far, so the biggest download this registry allows can still finish.
        """
        if self.max_in_flight_bytes is not None:
            return self.max_in_flight_bytes
        return max(MAX_IN_FLIGHT_DOWNLOAD_BYTES, self._max_download_cap)

    def note_download_cap(self, per_download_cap: int) -> None:
        """Record the per-download cap of a download about to hold a slot."""
        with self._bytes_lock:
            self._max_download_cap = max(self._max_download_cap, per_download_cap)

    def _slot_semaphore(self) -> asyncio.Semaphore:
        """The slot semaphore of the running loop, built on first use.

        A registry can outlive an event loop: an embedded server restarted in
        one process, or one ``downloads_owned`` block spanning several
        ``asyncio.run`` sessions. A semaphore's first contended acquire binds
        it to that loop and any other loop's acquire then raises, so rebuild
        when the loop changed. Downloads already inside a slot keep releasing
        the semaphore they entered on their own loop.
        """
        loop = asyncio.get_running_loop()
        with self._bytes_lock:
            if self._semaphore is None or self._semaphore_loop is not loop:
                self._semaphore = asyncio.Semaphore(self._max_concurrent)
                self._semaphore_loop = loop
            return self._semaphore

    @contextlib.asynccontextmanager
    async def download_slot(
        self, per_download_cap: int = 0
    ) -> AsyncGenerator[Callable[[str], Callable[[int], None]], None]:
        """Hold one per-server concurrency slot; bytes are reserved per path.

        The slot is acquired before any temp directory exists, so a queued
        request holds no filesystem entry. Byte reservation (and its release)
        is driven by the caller, which releases only after a failed download's
        partial CSV has been reclaimed - keeping partial bytes charged when
        reclaim fails.
        """
        self.note_download_cap(per_download_cap)
        async with self._slot_semaphore():
            with self._bytes_lock:
                stranded = bool(self._failed_reclaims)
            if stranded:
                # A reclaim that failed its unlink kept its bytes charged, so
                # admitting a stream is where that capacity has to come back -
                # checked after the acquire, because the slot holder this call
                # queued behind can park one while this call waits. The unlinks
                # run on a worker thread: they are the same multi-hundred-MB
                # removals every other reclaim point defers to the pool for.
                await asyncio.to_thread(self.retry_failed_reclaims)
            with self._bytes_lock:
                unreclaimed = len(self._failed_reclaims)
            if unreclaimed >= MAX_UNRECLAIMED_DOWNLOADS:
                # The retries are not clearing anything, so the temp area is
                # unhealthy: allocating another directory would trade a bounded
                # leak for an unbounded one, and grow the backlog every retry
                # has to walk. Fail typed, before any directory exists.
                raise DownloadBudgetExceededError(
                    f"{unreclaimed} log download temp paths could not be removed; refusing another "
                    f"download until the {MAX_UNRECLAIMED_DOWNLOADS}-path unreclaimed limit clears"
                )

            def bind(path: str) -> Callable[[int], None]:
                return lambda total_bytes: self.reserve_bytes(path, total_bytes)

            yield bind

    def reserve_bytes(self, path: str, total_bytes: int) -> None:
        """Reserve ``total_bytes`` cumulative bytes for ``path``, or fail closed over the budget."""
        limit = self.effective_budget()
        with self._bytes_lock:
            previous = self._reserved_bytes.get(path, 0)
            if self._reserved_total - previous + total_bytes > limit:
                raise DownloadBudgetExceededError(
                    f"Log download would exceed the {limit}-byte aggregate in-flight disk budget"
                )
            self._reserved_bytes[path] = total_bytes
            self._reserved_total += total_bytes - previous

    def note_failed_reclaim(self, path: str) -> None:
        """Park a partial CSV whose unlink failed, keeping its bytes charged.

        A failed download is registered in neither ``_paths`` nor ``_in_flight``,
        so no other sweep would ever see the file again: without this the budget
        shrinks a little on every transient unlink failure until nothing can
        download, and the partial CSV is orphaned for the process lifetime.
        """
        with self._bytes_lock:
            self._failed_reclaims[path] = None

    def retry_failed_reclaims(self) -> None:
        """Retry every parked failed reclaim, releasing the bytes each one frees.

        Called at slot acquisition (where the charged bytes actually cost
        something) and by ``cleanup``. The unlink runs outside the lock, like
        every other removal here, so a slow disk cannot block the ledger.
        """
        with self._bytes_lock:
            paths = list(self._failed_reclaims)
        for path in paths:
            if not remove_temp_file(path):
                continue
            with self._bytes_lock:
                self._failed_reclaims.pop(path, None)
            self.release_bytes(path)

    def release_bytes(self, path: str) -> None:
        """Release an in-flight download's byte reservation."""
        with self._bytes_lock:
            self._reserved_total -= self._reserved_bytes.pop(path, 0)

    def note(self, path: str, downloaded: bool, *, evict: bool = True) -> None:
        """Register a fully-written CSV for reclaim; failures stay unregistered.

        Registration is insertion-ordered. By default, past
        ``MAX_RETAINED_DOWNLOADS`` the oldest CSV is evicted and unlinked, so
        disk use stays bounded. A download tool passes ``evict=False``: its
        handoff commits only after the shielded registration await settles,
        and evicting at registration time could delete an already returned CSV
        if a cancellation lands while that await is queued. ``evict_excess``
        (via ``_commit_download``) moves the path into the retained set and
        does the eviction at the committed handoff instead.
        """
        if not downloaded:
            return
        with self._lock:
            if evict:
                self._in_flight.pop(path, None)
                self._paths[path] = None
                self._evict_excess_locked(protected=path)
            else:
                self._in_flight[path] = None

    def commit(self, path: str, abort: threading.Event | None = None) -> bool:
        """Move an in-flight download into the retained set and evict overflow.

        Both steps share the registry lock: a cancel that forgets the path and
        a concurrent commit cannot interleave into a double eviction. A caller
        that was cancelled before the worker reached this point passes
        ``abort``; the check happens under the lock so the abort wins over
        eviction instead of racing it. Returns whether the commit landed.
        """
        with self._lock:
            if abort is not None and abort.is_set():
                return False
            if path not in self._in_flight:
                return False
            del self._in_flight[path]
            self._paths[path] = None
            self._evict_excess_locked(protected=path)
            return True

    def evict_excess(self) -> None:
        """Unlink the oldest retained CSVs past ``MAX_RETAINED_DOWNLOADS``.

        In-flight registrations are deliberately not counted: they have no
        caller yet, and a cancellation can remove them without any eviction.
        The unlink happens under the same lock as insertion so a concurrent
        registration cannot mutate ``_paths`` mid-sweep.
        """
        with self._lock:
            self._evict_excess_locked()

    def _evict_excess_locked(self, protected: str | None = None) -> None:
        for oldest in list(self._paths):
            if len(self._paths) <= MAX_RETAINED_DOWNLOADS or oldest == protected:
                break
            if not remove_temp_file(oldest):
                continue  # cannot evict this entry: keep it for shutdown reclaim and keep sweeping
            self._paths.pop(oldest, None)

    def cleanup(self) -> None:
        """Remove every committed temp file and its directory.

        Called once at the owning lifetime's end (server shutdown, or the end
        of a ``downloads_owned`` block). A downloadLogs CSV can be hundreds of
        MB; without this the file outlived the process that created it. Best
        effort and idempotent: a second call has nothing registered and does
        nothing. Paths still in flight are left alone: their download owns the
        CSV until it hands the payload back or reclaims it after cancellation,
        so unlinking here could return a ``file_path`` to a deleted file.
        """
        with self._lock:
            for path in list(self._paths):
                if remove_temp_file(path):
                    self._paths.pop(path, None)
        # Outside the registration lock: ``retry_failed_reclaims`` takes the
        # byte lock, and ``threading.Lock`` is not reentrant.
        self.retry_failed_reclaims()

    def forget(self, path: str) -> None:
        """Drop a registration whose download was cancelled before handoff.

        The download is still the path's owner until its payload is returned.
        If a cancellation landed while registration was running, settling it
        and removing the path here keeps the registry from claiming a CSV the
        caller is about to delete.
        """
        with self._lock:
            self._paths.pop(path, None)
            self._in_flight.pop(path, None)

    def __contains__(self, path: object) -> bool:
        with self._lock:
            return path in self._paths or path in self._in_flight

    def __len__(self) -> int:
        with self._lock:
            return len(self._paths) + len(self._in_flight)


download_registry: contextvars.ContextVar[DownloadRegistry | None] = contextvars.ContextVar(
    "nextdns_download_registry", default=None
)

# Compatibility alias for package callers; lifespan uses the public name
# (issue #783).
_download_registry = download_registry

MAX_RETAINED_DOWNLOADS = 8


def current_download_registry() -> DownloadRegistry:
    """The registry downloads register with now.

    Resolution order: a registry published with :func:`downloads_owned`, then
    the resources of the FastMCP server serving this request, then the
    resources of the server lifespan this task runs in.

    Raises:
        MissingDownloadRegistryError: When no registry owner is active.
            Server code runs inside a server lifespan, which publishes one;
            standalone callers must wrap the work in ``downloads_owned()``.
            Nothing would ever reclaim a CSV registered without an owner, so
            the caller is told instead of the path joining an unowned
            registry.
    """
    return resolve_owner(
        download_registry,
        lambda resources: resources.downloads,
        lambda: MissingDownloadRegistryError(
            "No server lifespan owns this call: the downloaded CSV has no registry to be "
            "reclaimed from. Server code runs inside a server lifespan, which publishes one; "
            "standalone callers must wrap the work in `downloads_owned()`."
        ),
    )


@contextlib.contextmanager
def downloads_owned(registry: DownloadRegistry | None = None) -> Generator[DownloadRegistry, None, None]:
    """Publish a download registry owner for the block (a standalone session).

    Yields the registry so the caller can inspect it; cleanup stays the
    caller's explicit decision via ``registry.cleanup()``.
    """
    owner = registry if registry is not None else DownloadRegistry()
    with publish_owner(download_registry, owner) as published:
        yield published


def cleanup_successful_downloads() -> None:
    """Remove every registered temp file and its directory.

    Called once at the owning server's shutdown. A downloadLogs CSV can be
    hundreds of MB; without this the file outlived the process that created
    it. Best effort and idempotent: a second call has nothing registered and
    does nothing. Because registration is per-lifespan, this reclaims only
    the calling server's own downloads, and raising outside an owner (see
    ``current_download_registry``) is a caller bug, not a fallback.
    """
    current_download_registry().cleanup()


def note_successful_download(path: str, downloaded: bool, *, evict: bool = True) -> None:
    """Register a fully-written CSV for lifespan reclaim; failures stay unregistered.

    Registration is insertion-ordered, and past ``MAX_RETAINED_DOWNLOADS`` the
    oldest CSV is evicted and unlinked, so disk use stays bounded across a
    long server lifetime even when shutdown (the other reclaim point) is far
    away or never comes (SIGKILL). The download tool defers that eviction to
    ``commit_download`` so a cancelled registration cannot evict a CSV that
    was already handed to another caller.

    Raises:
        MissingDownloadRegistryError: when the download succeeded outside any
            server lifespan. The path is NOT recorded and the caller must
            remove the file - nothing would ever reclaim it.
    """
    if not downloaded:
        return
    current_download_registry().note(path, downloaded, evict=evict)


def commit_download(path: str, abort: threading.Event | None = None) -> bool:
    """Commit a successful handoff by evicting the retained CSVs past the cap."""
    return current_download_registry().commit(path, abort)


def forget_download(path: str) -> None:
    """Undo a registration when the download was cancelled before handoff.

    Resolves the owner the same way registration does, so a cancelled download
    cannot remove another server's entry (issue #642).
    """
    with contextlib.suppress(MissingDownloadRegistryError):
        # no owner means there is no registration to undo
        current_download_registry().forget(path)
