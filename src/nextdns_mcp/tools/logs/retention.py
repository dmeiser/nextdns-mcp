"""Per-server download retention: the registry, eviction, and temp-file removal.

Successful downloads this server lifespan has handed out are registered here.
The CSV must outlive the tool call - the caller reads the file at the returned
path after the call returns - so it cannot be removed when the call ends.
Registration is what bounds total disk use: the owning server's lifespan
removes everything in its registry at shutdown, so successful downloads no
longer accumulate on disk for the life of the container.

Ownership is PER SERVER, not per process. The registry a download registers
with is the one the current server lifespan owns (the ``download_registry``
context var, set by ``nextdns_mcp.lifespan.server_lifespan``, or the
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
from collections.abc import AsyncIterator, Callable, Iterator

from ...errors import StateOwnershipError
from ...state import publish_owner, resolve_owner

logger = logging.getLogger(__name__)

# Per-server download bounds. MAX_IN_FLIGHT_DOWNLOAD_BYTES covers only bytes
# reserved by streams currently holding a slot; a completed CSV keeps its disk
# until evicted or reclaimed, so one server can hold up to
# MAX_RETAINED_DOWNLOADS x NEXTDNS_DOWNLOAD_MAX_BYTES of retained CSVs on top
# of this in-flight budget. Both limits are code-level; neither has an env hook,
# and an explicit per-download cap above MAX_IN_FLIGHT_DOWNLOAD_BYTES raises
# the aggregate floor to that cap (see ``effective_budget``).
MAX_CONCURRENT_DOWNLOADS = 4
MAX_IN_FLIGHT_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024


def _remove_temp_file(path: str) -> bool:
    """Best-effort removal of a download temp file AND its mkdtemp parent.

    Returns True when the file is gone (or never existed) and False when the
    unlink failed. A failed unlink is logged, never raised, so it cannot mask
    the download's own error; the caller that tracks the path (the download
    registry) keeps a False path registered so a later cleanup can retry, and
    the failed-download path ignores the flag and cleans up fire-and-forget.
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
        logger.warning(f"Failed to remove temp log file: {path}")
        removed = False
    else:
        removed = True
    try:
        os.rmdir(os.path.dirname(path))
    except OSError:
        pass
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
        self.max_in_flight_bytes = max_in_flight_bytes
        self._max_concurrent = max_concurrent
        # ``asyncio.Semaphore`` binds to a loop on its first blocking acquire,
        # so it cannot outlive one; it is (re)built per running loop below.
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._reserved_bytes: dict[str, int] = {}
        self._reserved_total = 0
        self._paths: dict[str, None] = {}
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

    def effective_budget(self, per_download_cap: int = 0) -> int:
        """The in-flight byte budget: explicit ``max_in_flight_bytes``, or at least one per-download cap."""
        if self.max_in_flight_bytes is not None:
            return self.max_in_flight_bytes
        return max(MAX_IN_FLIGHT_DOWNLOAD_BYTES, per_download_cap)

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
    async def download_slot(self, per_download_cap: int = 0) -> AsyncIterator[Callable[[str], Callable[[int], None]]]:
        """Hold one per-server concurrency slot; bytes are reserved per path.

        The slot is acquired before any temp directory exists, so a queued
        request holds no filesystem entry. Byte reservation (and its release)
        is driven by the caller, which releases only after a failed download's
        partial CSV has been reclaimed — keeping partial bytes charged when
        reclaim fails.
        """
        budget = self.effective_budget(per_download_cap)
        async with self._slot_semaphore():

            def bind(path: str) -> Callable[[int], None]:
                return lambda total_bytes: self.reserve_bytes(path, total_bytes, budget)

            yield bind

    def reserve_bytes(self, path: str, total_bytes: int, budget: int | None = None) -> None:
        """Reserve ``total_bytes`` cumulative bytes for ``path``, or fail closed over the budget."""
        limit = self.effective_budget() if budget is None else budget
        with self._bytes_lock:
            previous = self._reserved_bytes.get(path, 0)
            if self._reserved_total - previous + total_bytes > limit:
                raise DownloadBudgetExceededError(
                    f"Log download would exceed the {limit}-byte aggregate in-flight disk budget"
                )
            self._reserved_bytes[path] = total_bytes
            self._reserved_total += total_bytes - previous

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
                self._evict_excess_locked()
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
            self._evict_excess_locked()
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

    def _evict_excess_locked(self) -> None:
        while len(self._paths) > MAX_RETAINED_DOWNLOADS:
            oldest = next(iter(self._paths))
            if not _remove_temp_file(oldest):
                break  # cannot evict: leave the overflow for shutdown reclaim rather than spin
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
                if _remove_temp_file(path):
                    self._paths.pop(path, None)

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
    owned = resolve_owner(
        download_registry,
        lambda resources: resources.downloads,
        lambda: MissingDownloadRegistryError(
            "No server lifespan owns this call: the downloaded CSV has no registry to be "
            "reclaimed from. Server code runs inside a server lifespan, which publishes one; "
            "standalone callers must wrap the work in `downloads_owned()`."
        ),
    )
    return owned


@contextlib.contextmanager
def downloads_owned(registry: DownloadRegistry | None = None) -> Iterator[DownloadRegistry]:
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


def _note_successful_download(path: str, downloaded: bool, *, evict: bool = True) -> None:
    """Register a fully-written CSV for lifespan reclaim; failures stay unregistered.

    Registration is insertion-ordered, and past ``MAX_RETAINED_DOWNLOADS`` the
    oldest CSV is evicted and unlinked, so disk use stays bounded across a
    long server lifetime even when shutdown (the other reclaim point) is far
    away or never comes (SIGKILL). The download tool defers that eviction to
    ``_commit_download`` so a cancelled registration cannot evict a CSV that
    was already handed to another caller.

    Raises:
        MissingDownloadRegistryError: when the download succeeded outside any
            server lifespan. The path is NOT recorded and the caller must
            remove the file - nothing would ever reclaim it.
    """
    if not downloaded:
        return
    current_download_registry().note(path, downloaded, evict=evict)


def _commit_download(path: str, abort: threading.Event | None = None) -> bool:
    """Commit a successful handoff by evicting the retained CSVs past the cap."""
    return current_download_registry().commit(path, abort)


def _forget_download(path: str) -> None:
    """Undo a registration when the download was cancelled before handoff.

    Resolves the owner the same way registration does, so a cancelled download
    cannot remove another server's entry (issue #642).
    """
    try:
        current_download_registry().forget(path)
    except MissingDownloadRegistryError:
        pass  # no owner means there is no registration to undo
