"""Sandbox process management for the Generative UI provider.

Owns the Deno/Pyodide worker lifecycle end to end: the sanitized environment,
the bounded V8 heap, the cold-start handshake, the request/response wire
framing, the bounded stdout reader that rejects oversized results during the
read, and the reap that terminates the worker. Nothing here subclasses
prefab-ui's ``PyodideSandbox``: an upstream rename of its private process or
teardown state cannot silently drop a guard, because this module does not
read any of it. The only upstream values used are the runner path constants,
which are data, not a class body.

SPDX-License-Identifier: MIT
"""

import asyncio
import atexit
import contextlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

import prefab_ui

from .constants import MAX_RESULT_BYTES
from .generative_validation import WirePayload, check_json_limits

PREFAB_SRC = Path(prefab_ui.__file__).resolve().parent
RUNNER_JS = PREFAB_SRC / "sandbox" / "runner.js"
DENO_LOCK = PREFAB_SRC / "sandbox" / "deno.lock"

logger = logging.getLogger(__name__)

MAX_SANDBOX_WRITE_BYTES = 64 * 1024 * 1024
EXECUTION_TIMEOUT = 10.0
SANDBOX_START_TIMEOUT = 60.0
SANDBOX_V8_HEAP_MB = 1024

# How long a terminated worker gets to exit on its own before the reap escalates
# to ``kill``. It is a reap, not a request budget: a worker that ignores
# ``terminate`` is killed rather than waited on further.
SANDBOX_REAP_TIMEOUT = 5.0

# The startup failure report carries at most this many stderr characters; past
# it the report keeps this many leading and trailing characters, so the first
# error line and the last one both survive and the middle of a traceback does
# not decide what a caller is told.
MAX_STARTUP_ERROR_CHARS = 2000
STARTUP_ERROR_EDGE_CHARS = 1000

WIRE_LINE_SLACK = 4096
MAX_WIRE_LINE_BYTES = MAX_RESULT_BYTES + WIRE_LINE_SLACK
_READ_CHUNK_SIZE = 65536

MAX_STARTUP_STDERR_BYTES = 4096
_DISCARDED_STDERR_LINE = b"\n"
_READY_SIGNAL_TEXT = "pyodide:ready"
_READY_SIGNAL = _READY_SIGNAL_TEXT.encode()

# Generated code can read this environment through Pyodide's full os module.
# Forward only explicit names: credential-bearing variables may have unmarked
# names (DB_DSN, SERVICE_ACCOUNT_JSON), and the DENO_ namespace itself contains
# credentials (DENO_AUTH_TOKENS, DENO_KV_ACCESS_TOKEN).
_SANDBOX_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
        "WINDIR",
        "USERPROFILE",
        "DENO_DIR",
        "DENO_NO_UPDATE_CHECK",
        "DENO_V8_FLAGS",
        "DENO_UNSTABLE_DETECT_CJS",
        # Private-CA hosts need these certificate settings to reach the CDN;
        # they do not carry key material.
        "DENO_CERT",
        "DENO_TLS_CA_STORE",
    }
)
_SANDBOX_ENV_PREFIXES = ("LC_",)


def _sandbox_env() -> dict[str, str]:
    """Allowlisted copy of the host environment for the Deno subprocess.

    Only variables the worker needs to start are forwarded; everything else —
    including every credential, whatever its name — stays on the host side of
    the boundary.
    """
    return {
        name: value
        for name, value in os.environ.items()
        if name in _SANDBOX_ENV_ALLOWLIST or name.startswith(_SANDBOX_ENV_PREFIXES)
    }


def _sandbox_startup_env(cache_dir: Path, scratch_dir: Path) -> dict[str, str]:
    """Environment for the Deno worker: sanitized, with a bounded V8 heap and per-call temp space."""
    env = _sandbox_env()
    env["DENO_V8_FLAGS"] = f"--max-old-space-size={SANDBOX_V8_HEAP_MB}"
    env["DENO_UNSTABLE_DETECT_CJS"] = "1"
    env["DENO_DIR"] = str(cache_dir)
    env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(scratch_dir)
    return env


_SANDBOX_DENO_DIR_PREFIX = "nextdns-mcp-sandbox-"
_SANDBOX_SCRATCH_PREFIX = "nextdns-mcp-sandbox-scratch-"
_SANDBOX_CACHE_READY_MARKER = ".populated"
_IS_POSIX = os.name == "posix"
_RLIMIT_LAUNCHER = (
    "import os, resource, sys; "
    "resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[1]), int(sys.argv[1]))); "
    "os.execvp(sys.argv[2], sys.argv[2:])"
)
_sandbox_deno_dir_lock = threading.Lock()
_sandbox_deno_dir_path: Path | None = None
_sandbox_deno_dir_cleanup_registered = False
_sandbox_cache_lock_loop: asyncio.AbstractEventLoop | None = None
_sandbox_cache_lock: asyncio.Lock | None = None


def _sandbox_deno_dir() -> Path:
    """Unpredictable private temp directory holding the shared read-only dependency cache.

    Created by ``tempfile.mkdtemp`` — ``O_CREAT | O_EXCL``, mode 0700 — so a
    symlink or another user's directory planted at a guessable name can never
    be adopted into the sandbox's grants. The path is canonical and cached for the
    process lifetime, so Deno's module cache and Pyodide's wheel cache are reused
    across worker starts. A throwaway bootstrap worker populates it once (under
    :func:`_sandbox_cache_populate_lock`); it is then sealed read-only before
    any user code runs, and only ``--allow-read`` names it, while ``--allow-write``
    names a per-execution scratch directory (:func:`_create_sandbox_scratch_dir`). It is removed at
    interpreter exit so restarts do not accumulate directories, and a directory
    removed mid-run is recreated and repopulated on the next start.
    """
    global _sandbox_deno_dir_path, _sandbox_deno_dir_cleanup_registered
    with _sandbox_deno_dir_lock:
        cached = _sandbox_deno_dir_path
        if cached is not None and cached.is_dir():
            return cached
        if not _sandbox_deno_dir_cleanup_registered:
            atexit.register(_drop_sandbox_deno_dir)
            _sandbox_deno_dir_cleanup_registered = True
        _sandbox_deno_dir_path = Path(tempfile.mkdtemp(prefix=_SANDBOX_DENO_DIR_PREFIX)).resolve()
        return _sandbox_deno_dir_path


def _unseal_sandbox_cache(path: Path) -> None:
    """Restore owner write permission on every directory in a sandbox tree."""
    if path.is_dir():
        path.chmod(0o755)
        for entry in path.rglob("*"):
            if entry.is_dir():
                entry.chmod(0o755)


def _remove_sandbox_tree(path: Path) -> None:
    """Remove a sandbox directory, unsealing read-only subdirectories first."""
    if path.is_dir():
        with contextlib.suppress(OSError):
            _unseal_sandbox_cache(path)
    shutil.rmtree(path, ignore_errors=True)


def _drop_sandbox_deno_dir() -> None:
    """Remove this process's sandbox cache directory; registered with ``atexit``."""
    path = _sandbox_deno_dir_path
    if path is not None:
        _remove_sandbox_tree(path)


def _sandbox_cache_is_populated(cache_dir: Path) -> bool:
    """True once a bootstrap worker finished populating this shared cache directory.

    A filesystem stat, so callers on the event loop run it off the loop (the
    spawn path does); the ready marker is written only by a completed seal.
    """
    return (cache_dir / _SANDBOX_CACHE_READY_MARKER).is_file()


def _sandbox_cache_populate_lock() -> asyncio.Lock:
    """Serialize the one-time cache bootstrap per event loop so cold starts never race."""
    global _sandbox_cache_lock_loop, _sandbox_cache_lock
    loop = asyncio.get_running_loop()
    if _sandbox_cache_lock is None or _sandbox_cache_lock_loop is not loop:
        _sandbox_cache_lock_loop = loop
        _sandbox_cache_lock = asyncio.Lock()
    return _sandbox_cache_lock


def _cache_owner_uid() -> int | None:
    """This process's uid, or ``None`` on a host with no uid concept.

    The module is imported on Windows and its cache seal runs there under test,
    where ``os.getuid`` does not exist. ``None`` compares unequal to every
    ``st_uid``, so both ownership checks read "not owned" on such a host.
    """
    return os.getuid() if _IS_POSIX else None


def _seal_would_reach_outside_the_cache(entry: Path, info: os.stat_result) -> bool:
    """True when chmod on this entry would rewrite an inode outside the cache tree.

    Deno 2.9 links ``$DENO_DIR/node_compat_bin/node`` to the Deno binary itself
    — a hardlink on one filesystem, a symlink across filesystems. Following
    either with ``chmod`` rewrites the binary's mode, stripping its execute bit
    whenever this user owns the inode. Directories are excluded from the link
    count test: a directory's link count always counts its own ``.``.
    """
    return entry.is_symlink() or (
        stat.S_ISREG(info.st_mode) and info.st_nlink > 1 and info.st_uid == _cache_owner_uid()
    )


def _unowned_entry_is_already_sealed(entry: Path) -> bool:
    """True when a ``chmod`` refusal is harmless because the target inode is unwritable.

    In the images the Deno binary is root-owned while the server runs as
    ``appuser``, so ``chmod`` raises ``EPERM`` on an entry that is already
    unwritable. Ownership is judged on the inode ``chmod`` would change, not
    the link's own. An entry this user cannot chmod but can still write would
    stay mutable, so the seal must fail closed instead of publishing it.
    """
    return entry.stat().st_uid != _cache_owner_uid() and not os.access(entry, os.W_OK)


def _seal_sandbox_cache_entry(entry: Path) -> None:
    """Seal one cache entry read-only, sparing an inode this process may not rewrite."""
    info = entry.lstat()
    if _seal_would_reach_outside_the_cache(entry, info):
        return
    try:
        entry.chmod(0o555 if entry.is_dir() else 0o444)
    except PermissionError:
        if not _unowned_entry_is_already_sealed(entry):
            raise


def _seal_sandbox_cache(cache_dir: Path) -> None:
    """Mark the populated dependency cache read-only so no later worker can mutate it.

    The ready marker is written after the child walk, and the root is sealed
    last so an interrupted seal is never mistaken for a populated cache.
    """
    for entry in cache_dir.rglob("*"):
        _seal_sandbox_cache_entry(entry)
    marker = cache_dir / _SANDBOX_CACHE_READY_MARKER
    marker.write_text("populated\n")
    marker.chmod(0o444)
    cache_dir.chmod(0o555)


def _invalidate_sandbox_cache(cache_dir: Path) -> None:
    """Drop a failed or cancelled seal's ready marker and restore directory write access."""
    marker = cache_dir / _SANDBOX_CACHE_READY_MARKER
    if marker.exists():
        marker.chmod(0o644)
    _unseal_sandbox_cache(cache_dir)
    marker.unlink(missing_ok=True)


async def _await_uninterruptible(task: "asyncio.Task[Any]") -> None:
    """Wait for a started task to finish even if the caller is cancelled repeatedly."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    await task


async def _reap_process_off_loop(process: subprocess.Popen[bytes]) -> None:
    """Reap a worker off the event loop; once started, wait for exit even if cancelled."""
    reap_task = asyncio.create_task(asyncio.to_thread(_reap_process, process))
    try:
        await asyncio.shield(reap_task)
    except BaseException:
        # A cancelled to_thread leaves its OS thread running (or unstarted in a
        # busy executor); never release the cache lock while the worker lives.
        await _await_uninterruptible(reap_task)
        raise


async def _invalidate_cache_after_seal(seal_task: "asyncio.Task[None] | None", cache_dir: Path) -> None:
    """Wait for any in-flight seal thread to settle, then drop cache readiness uninterruptibly."""

    async def _rollback() -> None:
        if seal_task is not None:
            await asyncio.gather(seal_task, return_exceptions=True)
        await asyncio.to_thread(_invalidate_sandbox_cache, cache_dir)

    await _await_uninterruptible(asyncio.create_task(_rollback()))


def _create_sandbox_scratch_dir() -> Path:
    """Fresh private temp directory that is one worker's only writable path.

    Created by ``tempfile.mkdtemp`` (``O_CREAT | O_EXCL``, mode 0700) and
    canonicalized so a planted symlink can never be adopted into the
    ``--allow-write`` grant (dmeiser/nextdns-mcp#593). Removed when the worker
    stops or fails to start, so nothing written by one call survives into the next.
    """
    return Path(tempfile.mkdtemp(prefix=_SANDBOX_SCRATCH_PREFIX)).resolve()


_deno_binary_lock = threading.Lock()
_deno_binary_path: str | None = None


def _deno_binary() -> str:
    """Path to the Deno executable, searched for once per process.

    ``shutil.which`` stats every ``PATH`` entry until it finds a match, and a
    worker is spawned per render (the worker is discarded after every execution),
    so an uncached lookup repeats that walk on every render. Only a successful
    lookup is cached: a host that installs Deno later is found on its next call.
    """
    global _deno_binary_path
    with _deno_binary_lock:
        resolved = _deno_binary_path
        if resolved is None:
            resolved = shutil.which("deno")
            if resolved is None:
                raise RuntimeError("Deno is required for the Prefab sandbox. Install it from https://deno.land")
            _deno_binary_path = resolved
        return resolved


def _deno_command(cache_dir: Path, scratch_dir: Path, *, cache_writable: bool = False) -> list[str]:
    deno = _deno_binary()
    # These flags are the filesystem boundary for generated code: reads are
    # confined to Prefab assets and the shared dependency cache, and writes are
    # confined to the per-execution scratch directory (dmeiser/nextdns-mcp#593).
    # Only a throwaway bootstrap worker may write the cache, before the runner
    # revokes permissions (dmeiser/nextdns-mcp#958). RLIMIT_FSIZE caps every file
    # the worker writes; setting it via exec avoids preexec_fn in a threaded
    # server. Hosts without POSIX resource limits are refused rather than run
    # uncapped.
    if not _IS_POSIX:
        raise RuntimeError(
            "Generative UI sandbox requires a POSIX host to enforce the file-size write ceiling (RLIMIT_FSIZE)"
        )
    write_paths = f"{cache_dir},{scratch_dir}" if cache_writable else str(scratch_dir)
    launcher = [sys.executable, "-c", _RLIMIT_LAUNCHER, str(MAX_SANDBOX_WRITE_BYTES)]
    return [
        *launcher,
        deno,
        "run",
        "--no-config",
        f"--lock={DENO_LOCK}",
        "--frozen",
        "--unstable-detect-cjs",
        "--no-prompt",
        f"--allow-read={RUNNER_JS},{PREFAB_SRC},{DENO_LOCK},{cache_dir},{scratch_dir}",
        f"--allow-write={write_paths}",
        "--allow-net=cdn.jsdelivr.net:443",
        str(RUNNER_JS),
        str(PREFAB_SRC),
    ]


def _spawn_worker(cache_dir: Path, scratch_dir: Path, cache_writable: bool) -> subprocess.Popen[bytes]:
    """Build the worker environment and launch the process — every syscall here, off the loop.

    The environment copy and the ``PATH`` walk behind the Deno lookup belong to
    the spawn itself, so they are assembled here rather than by the event-loop
    caller that hands the spawn over (:func:`_spawn_deno`).
    """
    return subprocess.Popen(
        _deno_command(cache_dir, scratch_dir, cache_writable=cache_writable),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_sandbox_startup_env(cache_dir, scratch_dir),
    )


def _spawn_deno(
    cache_dir: Path, scratch_dir: Path, *, cache_writable: bool = False
) -> "asyncio.Future[subprocess.Popen[bytes]]":
    """Hand worker startup to the running loop's executor; nothing blocking runs on the loop."""
    return asyncio.get_running_loop().run_in_executor(None, _spawn_worker, cache_dir, scratch_dir, cache_writable)


def _close_pipe(stream: Any) -> None:
    """Close one pipe, ignoring an already-broken descriptor so the rest still close."""
    if stream is None:
        return
    with contextlib.suppress(OSError):
        stream.close()


def _reap_process(process: subprocess.Popen[bytes]) -> None:
    """Terminate the worker, escalate to kill if it ignores that, and close its pipes.

    Blocking: waits up to ``SANDBOX_REAP_TIMEOUT`` for the worker to exit
    without draining its pipes into host memory — buffering a dead worker's
    unread stdout/stderr here would defeat the wire cap on teardown — then
    escalates to ``kill`` and waits unbounded on the killed process. Event-loop
    callers must offload it to a worker thread (``asyncio.to_thread`` /
    ``run_in_executor``); the call sites below do.
    """
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=SANDBOX_REAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        logger.warning("Generative UI sandbox worker ignored terminate for %.0fs; it was killed", SANDBOX_REAP_TIMEOUT)
        process.kill()
        process.wait()
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            _close_pipe(stream)


async def _reap_cancelled_startup(starting: "asyncio.Future[subprocess.Popen[bytes]]") -> None:
    """Wait out a cancelled spawn, then reap the worker it produced, if any.

    Cancelling the start cannot cancel ``Popen`` itself: the spawn runs in an
    executor thread, so the child either still appears or the spawn fails. The
    caller keeps ownership until the child is reaped, which is what lets a
    provider's teardown finish only after every subprocess it started is gone
    (issue #996): a reap scheduled as a detached done-callback would run after
    the provider had already returned from shutdown.
    """
    while not starting.done():
        try:
            await asyncio.gather(asyncio.shield(starting), return_exceptions=True)
        except asyncio.CancelledError:
            # Re-shield and keep waiting: the caller's cancellation must not
            # abandon a child that still lives in the executor thread.
            continue
    if starting.cancelled() or starting.exception() is not None:
        # A cancelled or failed spawn produced no process, so there is nothing
        # to reap; the caller re-raises the cancellation that reached the start.
        return
    await _reap_process_off_loop(starting.result())


def _startup_error(stderr_lines: list[str]) -> "SandboxFailure":
    err = "\n".join(stderr_lines)
    if len(err) > MAX_STARTUP_ERROR_CHARS:
        edge = STARTUP_ERROR_EDGE_CHARS
        err = f"{err[:edge]}\n...\n{err[-edge:]}"
    return SandboxFailure(f"Pyodide sandbox failed to start:\n{err}")


def _diagnostic_lines(tail: bytes) -> list[str]:
    return tail.decode(errors="replace").splitlines()


class _ChunkedPipeReader:
    """Chunked pipe reader that splits reads at newlines and buffers the remainder.

    ``read1`` returns as soon as any bytes are available; ``read(n)`` would
    block trying to fill the whole chunk and stall short responses or boot logs.
    Streams without ``read1`` fall back to ``read``.
    """

    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self._pending = b""

    def next_piece(self) -> tuple[bytes, bool, bool]:
        """Return ``(piece, line_complete, eof)`` for the next line or partial-line chunk."""
        if self._pending:
            chunk, self._pending = self._pending, b""
        else:
            read1 = getattr(self._raw, "read1", None)
            chunk = self._raw.read(_READ_CHUNK_SIZE) if read1 is None else read1(_READ_CHUNK_SIZE)
        if not chunk:
            return b"", True, True
        newline = chunk.find(b"\n")
        if newline == -1:
            return chunk, False, False
        self._pending = chunk[newline + 1 :]
        return chunk[: newline + 1], True, False


class _BoundedStderr:
    """File-like reader that retains a rolling ``limit``-byte stderr tail.

    Unlike ``readline`` on the raw pipe, this reads in chunks and keeps only the
    newest ``limit`` startup bytes, while still draining each line to its
    newline. Readiness is detected independently of retention, and a noisy early
    boot log cannot evict a later fatal diagnostic from the failure report.
    """

    def __init__(self, raw: Any, limit: int = MAX_STARTUP_STDERR_BYTES) -> None:
        self._reader = _ChunkedPipeReader(raw)
        self._limit = limit
        self._tail = b""
        self._parts: deque[bytes] = deque()
        self._retained_bytes = 0
        self.ready = False

    @property
    def diagnostics(self) -> bytes:
        return b"".join(self._parts)

    def _observe(self, chunk: bytes) -> None:
        """Record the readiness signal, including one split across chunks."""
        if self.ready:
            return
        scanned = self._tail + chunk
        if _READY_SIGNAL in scanned:
            self.ready = True
        self._tail = scanned[-(len(_READY_SIGNAL) - 1) :]

    def _trim_retained(self) -> None:
        """Drop the oldest bytes until the rolling retention is within budget."""
        excess = self._retained_bytes - self._limit
        while excess > 0:
            first = self._parts[0]
            drop = min(excess, len(first))
            if drop == len(first):
                self._parts.popleft()
            else:
                self._parts[0] = first[drop:]
            self._retained_bytes -= drop
            excess -= drop

    def _retain(self, piece: bytes) -> bytes:
        if not piece or self._limit <= 0:
            return b""
        kept = piece[-self._limit :]
        self._parts.append(kept)
        self._retained_bytes += len(kept)
        self._trim_retained()
        return kept

    def _diagnostic_line(self, line: bytes, eof: bool) -> bytes:
        if line:
            return line
        # A zero-byte retention budget must still distinguish a completed
        # diagnostic from the pipe reaching EOF.
        if self.ready:
            return _READY_SIGNAL
        if not eof:
            return _DISCARDED_STDERR_LINE
        return b""

    def _append_line_piece(self, line: bytearray, piece: bytes) -> None:
        """Append bytes to the current line while retaining only its newest tail."""
        if not piece or self._limit <= 0:
            return
        line += piece
        if len(line) > self._limit:
            del line[: len(line) - self._limit]

    def readline(self) -> bytes:
        line = bytearray()
        eof = False
        while True:
            piece, complete, eof = self._reader.next_piece()
            self._observe(piece)
            self._retain(piece)
            self._append_line_piece(line, piece)
            if complete:
                break
        return self._diagnostic_line(bytes(line), eof)


async def _read_startup_line(proc_stderr: Any) -> str:
    """Read one startup stderr line, raising if the worker stopped signalling before readiness.

    An empty read from a pipe is EOF, not a quiet moment: it means every write end of
    the worker's stderr is closed, so the ``pyodide:ready`` signal can never arrive —
    whether the worker died or is still alive with that pipe closed. Returning the
    empty line instead would leave ``_await_ready`` submitting reads forever, one
    executor future per spin, until the caller's cold-start timeout cancelled it.
    """
    loop = asyncio.get_running_loop()
    line = await loop.run_in_executor(None, proc_stderr.readline)
    if not line:
        diagnostics = getattr(proc_stderr, "diagnostics", b"")
        raise _startup_error(_diagnostic_lines(diagnostics))
    # A byte cap can end in the middle of a multi-byte character; keep the
    # diagnostics instead of failing startup on a decode error.
    return str(line.decode(errors="replace").rstrip())


async def _await_ready(proc: subprocess.Popen[bytes]) -> None:
    """Drain the worker's stderr until it signals readiness, as upstream does.

    Raises once stderr reaches EOF: the readiness signal can no longer arrive, so
    there is nothing left to wait for and ``_start`` reclaims the worker.
    """
    if proc.stderr is None:
        raise SandboxFailure("Pyodide sandbox worker has no stderr pipe")
    bounded_stderr = _BoundedStderr(proc.stderr)
    while True:
        decoded = await _read_startup_line(bounded_stderr)
        if bounded_stderr.ready or _READY_SIGNAL_TEXT in decoded:
            break


class ResultTooLarge(ValueError):
    """The worker's answer line exceeded the wire cap while it was being read.

    A ``ValueError`` subclass so existing handlers keep catching it, but a
    distinct type so the tool layer can answer ``response_too_large`` rather
    than lumping the guard in with the generated code's own failures.
    """


class _BoundedStdout:
    """File-like bounding each stdout line to ``limit`` bytes during the read.

    The worker's answer line is read with no cap otherwise, so a runaway
    generated view buffers unboundedly in the host before the result size
    check can run. This wrapper reads in chunks, preserves any bytes past the
    newline for the next response, and raises ``ValueError`` the moment a line
    exceeds ``limit`` — before JSON decode and ``PrefabApp.from_json``
    allocation. ``on_overflow`` stops the sandbox so the next call starts a
    fresh worker (a partially consumed line would otherwise misalign the wire
    protocol).
    """

    def __init__(self, raw: Any, limit: int, on_overflow: Callable[[], None]) -> None:
        self._reader = _ChunkedPipeReader(raw)
        self._limit = limit
        self._on_overflow = on_overflow

    def readline(self) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while total <= self._limit:
            piece, complete, _eof = self._reader.next_piece()
            if not piece:
                break
            chunks.append(piece)
            total += len(piece)
            if complete:
                break
        if total > self._limit:
            logger.warning(
                "Generative UI sandbox answer exceeded the %d byte wire cap; the worker was discarded", self._limit
            )
            self._on_overflow()
            raise ResultTooLarge(f"result exceeds maximum size of {MAX_RESULT_BYTES} bytes")
        return b"".join(chunks)


class SandboxFailure(RuntimeError):
    """Host or worker-infrastructure failure carrying operator diagnostics.

    A ``RuntimeError`` subclass so existing handlers and
    ``prefab_ui.generative.execute`` keep catching and wrapping it unchanged
    (ADR 0008), while ``generative._run_guarded`` can log the full detail
    server-side and return a static client-facing message instead of exposing
    host paths or Deno stderr (issue #1246).
    """


class _WorkerGone(SandboxFailure):
    """The worker is unusable — a pipe died, it answered with nothing, or its answer was malformed.

    ``DenoPyodideSandbox.run`` reports it to the caller as
    :class:`SandboxFailure` (a ``RuntimeError`` subclass), the failure type
    ``prefab_ui.generative.execute`` turns into the tool's ``ValueError``, and
    discards the worker.
    """


def _request_frame(request_id: str, code: str, data: dict[str, Any] | None) -> bytes:
    """Serialize one request frame, serializing the payload at most once.

    A payload the size guard already serialized arrives as a :class:`WirePayload`
    and its text is spliced in. The literal key order and separators reproduce
    what ``json.dumps`` emits for the whole frame, so the worker is handed a
    byte-identical request; only the second pass over ``data`` is gone.
    """
    # allow_nan=False: a Python float('nan') would serialize as the literal NaN and
    # the worker's JSON.parse would fail on a frame the server already accepted.
    data_json = data.json_text if isinstance(data, WirePayload) else json.dumps(data or {}, allow_nan=False)
    frame = '{"id": ' + json.dumps(request_id) + ', "code": ' + json.dumps(code) + ', "data": ' + data_json + "}"
    return (frame + "\n").encode("utf-8")


def _round_trip(stdin: Any, stdout: Any, frame: bytes) -> bytes:
    """Write one request frame and read the worker's answer line (blocking I/O, off the loop).

    Runs in the default executor: ``stdin.write``/``flush`` can block past the
    64 KiB pipe buffer, and ``stdout.readline`` blocks until the worker answers.
    """
    stdin.write(frame)
    stdin.flush()
    return bytes(stdout.readline())


class _Worker(NamedTuple):
    """A live worker process paired with its bounded stdout reader.

    Held by composition so the raw ``process.stdout`` pipe is never overwritten
    with a file-like wrapper that would have to impersonate ``Popen``'s pipe.
    """

    process: subprocess.Popen[bytes]
    stdout: _BoundedStdout


def _wrap_worker(process: subprocess.Popen[bytes], on_overflow: Callable[[], None]) -> _Worker:
    """Pair a spawned process with its bounded stdout reader, rejecting unopened pipes."""
    if process.stdin is None or process.stdout is None:
        raise _WorkerGone("Sandbox failed to start")
    return _Worker(process, _BoundedStdout(process.stdout, MAX_WIRE_LINE_BYTES, on_overflow))


class DenoPyodideSandbox:
    """A Deno/Pyodide worker this class owns outright: sanitized env, bounded heap, disposable interpreter.

    prefab-ui's ``PyodideSandbox`` copies ``os.environ`` verbatim into the Deno
    subprocess (exposing ``NEXTDNS_API_KEY`` to generated code), grants the
    worker a 4 GiB V8 heap, keeps one warm interpreter whose imported modules
    are shared across calls (so code from one ``generate_prefab_ui`` call can
    poison later ones), and reads stdout with no cap. Rather than subclass it
    and reach into its process, teardown and startup internals to fix each of
    those, this class owns the whole lifecycle itself: spawn, readiness
    handshake, request/response framing, bounded reads, and reaping. The only
    upstream values it uses are the runner paths in :func:`_deno_command`.
    """

    def __init__(self) -> None:
        self._worker: _Worker | None = None
        self._starting_process: subprocess.Popen[bytes] | None = None
        self._lock = asyncio.Lock()
        # stop() runs in worker threads, including the stdout overflow callback,
        # so this threading lock guards the process slot and closed flag. An
        # asyncio.Lock cannot protect those callers; an unguarded swap raced
        # shutdown with cold start (issue #746).
        self._state_lock = threading.Lock()
        self._closed = False
        self._scratch_dir: Path | None = None
        # Signalled whenever no stop()- or async-startup/bootstrap-owned reap
        # is in flight, so stop() and losing cold starts wait for every owned
        # child process to exit before returning.
        self._active_reaps = 0
        self._stopped_reap_done = threading.Event()
        self._stopped_reap_done.set()

    def _begin_reap_locked(self) -> None:
        """Mark one reap as in flight. Caller must hold ``_state_lock``."""
        self._active_reaps += 1
        self._stopped_reap_done.clear()

    def _end_reap_locked(self) -> None:
        """Mark one reap finished. Caller must hold ``_state_lock``."""
        self._active_reaps -= 1
        if self._active_reaps == 0:
            self._stopped_reap_done.set()

    def _end_reap(self) -> None:
        """Mark one reap finished; signal ``_stopped_reap_done`` when none remain."""
        with self._state_lock:
            self._end_reap_locked()

    @property
    def closed(self) -> bool:
        """Whether this sandbox has been stopped and cannot start another worker."""
        with self._state_lock:
            return self._closed

    @property
    def reap_finished(self) -> bool:
        """Whether no ``stop()``-owned reap is still in flight.

        ``closed`` alone cannot tell a finished teardown from one whose blocking
        reap is still running in another thread, and a caller that skips
        ``stop()`` in that state returns over a live subprocess. Callers that
        want to skip a redundant reap need both: closed *and* reaped.
        """
        return self._stopped_reap_done.is_set()

    async def start(self) -> None:
        """Cold-start the worker, outside the user-code execution timeout."""
        async with self._lock:
            await self._ensure_worker()

    def has_live_worker(self) -> bool:
        """True when a worker this sandbox started is still running.

        A queued pre-started worker can die while it waits, and the caller must
        re-start it on the cold-start budget instead of discovering the death
        inside the execution budget (issue #996).
        """
        with self._state_lock:
            worker = self._worker
        return worker is not None and worker.process.poll() is None

    @staticmethod
    def _shutdown_processes(
        worker: _Worker | None, starting_proc: subprocess.Popen[bytes] | None
    ) -> list[subprocess.Popen[bytes]]:
        """Collect the distinct processes shutdown must reap."""
        procs: list[subprocess.Popen[bytes]] = []
        if worker is not None:
            procs.append(worker.process)
        if starting_proc is not None and starting_proc not in procs:
            procs.append(starting_proc)
        return procs

    def _take_shutdown_processes(self) -> tuple[list[subprocess.Popen[bytes]], Path | None, threading.Event]:
        """Claim any live or cold-starting processes and scratch dir under ``_state_lock``."""
        with self._state_lock:
            self._closed = True
            worker, self._worker = self._worker, None
            starting_proc, self._starting_process = self._starting_process, None
            scratch_dir, self._scratch_dir = self._scratch_dir, None
            procs = self._shutdown_processes(worker, starting_proc)
            if procs:
                self._begin_reap_locked()
            return procs, scratch_dir, self._stopped_reap_done

    def stop(self) -> None:
        """Discard the worker, remove its scratch directory, and close this sandbox.

        The slots are taken under ``_state_lock`` so a concurrent cold start
        cannot publish a worker behind the shutdown, and the reaping and scratch
        removal happen outside the lock because reaping blocks for up to 5s.
        Calling ``stop()`` twice is safe: the second call finds nothing left to
        take, and once the first stop's reap has finished it is a cheap no-op.
        A call that arrives *while a stop() or async startup/bootstrap reap is
        still running* waits for it on ``_stopped_reap_done`` instead of
        returning over a live subprocess (issue #996, #1247): the render's
        finally-block and the provider's teardown sweep overlap exactly there.
        """
        procs, scratch_dir, stopped_reap_done = self._take_shutdown_processes()
        if procs:
            try:
                for process in procs:
                    _reap_process(process)
            finally:
                self._end_reap()
        elif not stopped_reap_done.is_set():
            # A concurrent stop or async startup/bootstrap reap is still in
            # flight in another thread. Returning now would let teardown finish
            # over a still-living worker.
            stopped_reap_done.wait()
        if scratch_dir is not None:
            self._remove_scratch_after_reaps(scratch_dir, stopped_reap_done)

    @staticmethod
    def _remove_scratch_after_reaps(scratch_dir: Path, stopped_reap_done: threading.Event) -> None:
        """Remove the scratch tree only after every tracked reap has finished.

        An async-owned reap may still be running over a child that can write
        into this tree during its shutdown grace; deleting under it races
        that child.
        """
        if not stopped_reap_done.is_set():
            stopped_reap_done.wait()
        _remove_sandbox_tree(scratch_dir)

    async def run(self, code: str, *, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute Prefab code and return the wire protocol dict.

        The worker is discarded whichever way the execution ends — an answer, a
        crashed worker, or a cancellation — which is what keeps one generated
        view from poisoning the next (issue #541). Cancellation is re-raised
        unchanged so ``asyncio.wait_for`` still reports it as a timeout.
        """
        async with self._lock:
            try:
                return await self._execute(code, data)
            except _WorkerGone as exc:
                raise SandboxFailure(str(exc)) from None
            finally:
                await asyncio.to_thread(self.stop)

    async def _execute(self, code: str, data: dict[str, Any] | None) -> dict[str, Any]:
        request_id = uuid4().hex
        # Snapshot the slot and the closed flag together under ``_state_lock``
        # (every writer holds it): a concurrent stop() swaps both, so reading
        # them apart could dispatch a worker the shutdown already closed.
        with self._state_lock:
            closed = self._closed
            published = self._worker
        if published is not None:
            if closed:
                raise _WorkerGone("Sandbox is shut down")
            # Dispatch the worker the provider already started, taken once.
            # Re-polling it here (or calling _ensure_worker again) leaves a
            # window in which a death is discovered inside EXECUTION_TIMEOUT and
            # answered with a replacement boot that budget cannot afford; a
            # worker that exits is reported by the exchange's own dead-worker
            # path instead (#996).
            worker = published
        else:
            # Never started: the request-path contract still cold-starts here,
            # and a sandbox the provider already stopped refuses rather than
            # spawning a worker nothing will reap.
            worker = await self._ensure_worker()
        # Only a live worker means a dispatched execution: a sandbox that was
        # already shut down must not leave an execution record behind.
        logger.info(
            "Generative UI sandbox running request %s (%d bytes of code)", request_id, len(code.encode("utf-8"))
        )
        return _decode_response(await self._exchange(worker, request_id, code, data), request_id)

    async def _ensure_worker(self) -> _Worker:
        """Return a live worker, cold-starting one when none is running.

        Raises once this sandbox has been stopped: a sandbox is disposable by
        design, and a render that arrives after teardown must not spawn a
        worker nothing will ever reap.
        """
        worker = self._worker
        if worker is not None and worker.process.poll() is None:
            return worker
        if self._closed:
            raise _WorkerGone("Sandbox is shut down")
        return await self._start()

    async def _exchange(
        self,
        worker: _Worker,
        request_id: str,
        code: str,
        data: dict[str, Any] | None,
    ) -> bytes:
        """Write one request frame and read the worker's answer line off bounded stdout."""
        stdin = worker.process.stdin
        if stdin is None:
            raise _WorkerGone("Sandbox failed to start")
        frame = _request_frame(request_id, code, data)
        try:
            return await asyncio.get_running_loop().run_in_executor(None, _round_trip, stdin, worker.stdout, frame)
        except OSError:
            raise _WorkerGone("Sandbox process died unexpectedly") from None

    def _prepare_scratch_dir(self) -> Path:
        """Create and own a fresh writable scratch directory, unless already shut down."""
        with self._state_lock:
            if self._closed:
                raise _WorkerGone("Sandbox is shut down")
            previous = self._scratch_dir
            scratch_dir = _create_sandbox_scratch_dir()
            self._scratch_dir = scratch_dir
        if previous is not None:
            _remove_sandbox_tree(previous)
        return scratch_dir

    def _drop_scratch_dir(self) -> None:
        """Remove this sandbox's writable scratch directory if it still owns one."""
        with self._state_lock:
            scratch_dir, self._scratch_dir = self._scratch_dir, None
        if scratch_dir is not None:
            _remove_sandbox_tree(scratch_dir)

    async def _start(self) -> _Worker:
        """Spawn the worker with a sanitized environment, a bounded heap, and a bounded stdout.

        The scratch directory is prepared in a worker thread: it takes the
        ``threading.Lock`` guarding the process slot, creates a private temp
        directory, canonicalizes it, and removes the previous worker's tree, and
        none of that may run on the event loop. A cancellation landing during that
        prep waits for the thread to finish, so the directory it creates is still
        owned and removed instead of leaked, and it stays the reported failure: a
        prep error arriving after the cancellation must not replace it, or a
        cold-start timeout reaches the caller as an internal error.
        """
        preparing = asyncio.create_task(asyncio.to_thread(self._prepare_scratch_dir))
        try:
            try:
                scratch_dir = await asyncio.shield(preparing)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await _await_uninterruptible(preparing)
                raise
            return await self._start_with_cache(scratch_dir)
        except (Exception, asyncio.CancelledError):
            self._drop_scratch_dir()
            raise

    async def _start_with_cache(self, scratch_dir: Path) -> _Worker:
        """Ensure the shared cache is read-only, then start a scratch-only execution worker.

        The populate lock is held through the readiness check and any
        bootstrap/seal/rollback so a concurrent start never trusts a marker
        written before the first start's seal and teardown finished.
        """
        cache_dir = await asyncio.to_thread(_sandbox_deno_dir)
        async with _sandbox_cache_populate_lock():
            if not await asyncio.to_thread(_sandbox_cache_is_populated, cache_dir):
                await self._populate_and_seal_cache(cache_dir, scratch_dir)
        return await self._spawn_and_ready(cache_dir, scratch_dir)

    async def _populate_and_seal_cache(self, cache_dir: Path, scratch_dir: Path) -> None:
        """Populate the cache in a throwaway worker, reap it, and publish the sealed cache last."""
        bootstrap = await self._spawn_and_ready(cache_dir, scratch_dir, cache_writable=True)
        seal_task: asyncio.Task[None] | None = None
        try:
            await self._settle_bootstrap_teardown(bootstrap)
            seal_task = asyncio.create_task(asyncio.to_thread(_seal_sandbox_cache, cache_dir))
            await asyncio.shield(seal_task)
        except BaseException:
            await _invalidate_cache_after_seal(seal_task, cache_dir)
            raise

    async def _settle_bootstrap_teardown(self, bootstrap: _Worker) -> None:
        """Wait for the bootstrap worker to exit, whether startup or a concurrent stop() owns the reap.

        Ownership is re-validated under ``_state_lock`` here, not snapshotted
        by the caller: a ``stop()`` that lands between the bootstrap publish
        and this settle has already claimed the worker slot and begun its
        reap, so this path must wait for that reap rather than reap the same
        process a second time concurrently.
        """
        with self._state_lock:
            owned = self._worker is bootstrap and not self._closed
            if owned:
                self._worker = None
                self._begin_reap_locked()
            stopped_reap_done = self._stopped_reap_done
        if not owned:
            if not stopped_reap_done.is_set():
                await _await_uninterruptible(asyncio.create_task(asyncio.to_thread(stopped_reap_done.wait)))
            raise _WorkerGone("Sandbox is shut down")
        try:
            await _reap_process_off_loop(bootstrap.process)
        finally:
            self._end_reap()

    def _track_starting_process(self, process: subprocess.Popen[bytes]) -> bool:
        """Publish a freshly spawned process for ``stop()``. Caller has already begun its pending-spawn reap.

        On the open path the pending-spawn reap is released in the same lock
        hold that publishes ``_starting_process``, so a ``stop()`` either
        lands before publication (and the caller reaps under the pending
        reap) or after it (and takes the published process itself) — never
        in between, over empty slots.
        """
        with self._state_lock:
            if self._closed:
                return False
            self._starting_process = process
            self._end_reap_locked()
            return True

    async def _settle_process_reap(self, process: subprocess.Popen[bytes]) -> None:
        """Reap ``process`` if async startup still owns it, or wait for ``stop()``'s reap."""
        with self._state_lock:
            owned = self._starting_process is process
            if owned:
                self._starting_process = None
                self._begin_reap_locked()
            stopped_reap_done = self._stopped_reap_done
        if not owned:
            if not stopped_reap_done.is_set():
                await _await_uninterruptible(asyncio.create_task(asyncio.to_thread(stopped_reap_done.wait)))
            return
        try:
            await _reap_process_off_loop(process)
        finally:
            self._end_reap()

    async def _reap_cancelled_startup_tracked(self, starting: "asyncio.Future[subprocess.Popen[bytes]]") -> None:
        """Reap a cancelled spawn under the caller's pending-spawn reap, released here."""
        try:
            await _reap_cancelled_startup(starting)
        except Exception:
            logger.warning("Failed to reap a cancelled sandbox startup", exc_info=True)
        finally:
            self._end_reap()

    def _submit_spawn(
        self, cache_dir: Path, scratch_dir: Path, *, cache_writable: bool = False
    ) -> "asyncio.Future[subprocess.Popen[bytes]] | None":
        """Begin a pending-spawn reap and submit the executor spawn, unless already shut down.

        The ``_closed`` gate and the reap begin happen in the same
        ``_state_lock`` hold, and the spawn is submitted only after that
        gate passes — so once ``stop()`` has claimed the slots no new spawn
        or reap can start behind its back (e.g. a cold start that was
        waiting on the cache-populate lock while shutdown removed the
        scratch tree). Returns ``None`` when shut down; nothing was spawned.
        """
        with self._state_lock:
            if self._closed:
                return None
            self._begin_reap_locked()
        try:
            return _spawn_deno(cache_dir, scratch_dir, cache_writable=cache_writable)
        except BaseException:
            self._end_reap()
            raise

    async def _await_pending_spawn(
        self, starting: "asyncio.Future[subprocess.Popen[bytes]]"
    ) -> subprocess.Popen[bytes]:
        """Await the executor spawn under the pending-spawn reap from ``_submit_spawn``.

        ``stop()`` during the pending spawn must wait instead of returning
        over a child that does not exist yet. Every exit settles the begin
        exactly once: cancelled startup reaps under it, a failed spawn
        releases it, and on resolve the caller hands it to
        ``_track_starting_process`` (released on publish, or settled by the
        caller's closed-path reap).
        """
        try:
            return await asyncio.shield(starting)
        except asyncio.CancelledError:
            # Popen may still be running in its executor thread; reclaim it and
            # hold ownership until that reap is done before surfacing the cancel.
            # The reap's own failure is logged, not allowed to replace the
            # cancellation that reached this start (#996).
            await self._reap_cancelled_startup_tracked(starting)
            raise
        except BaseException:
            # A failed spawn produced no process; release the pending reap.
            self._end_reap()
            raise

    async def _spawn_and_ready(self, cache_dir: Path, scratch_dir: Path, *, cache_writable: bool = False) -> _Worker:
        """Launch Deno against the per-call scratch directory and wait for readiness."""
        starting = self._submit_spawn(cache_dir, scratch_dir, cache_writable=cache_writable)
        if starting is None:
            raise _WorkerGone("Sandbox is shut down")
        process = await self._await_pending_spawn(starting)
        if not self._track_starting_process(process):
            try:
                await _reap_process_off_loop(process)
            finally:
                self._end_reap()
            raise _WorkerGone("Sandbox is shut down")
        try:
            await _await_ready(process)
            worker = _wrap_worker(process, self.stop)
        except (Exception, asyncio.CancelledError):
            await self._settle_process_reap(process)
            raise
        if not self._register_worker(worker):
            await self._settle_process_reap(process)
            raise _WorkerGone("Sandbox is shut down")
        return worker

    def _register_worker(self, worker: _Worker) -> bool:
        """Publish a cold-started worker, unless this sandbox was stopped while it booted."""
        with self._state_lock:
            if self._closed:
                return False
            if self._starting_process is worker.process:
                self._starting_process = None
            self._worker = worker
            return True


def _frame_answers(response: Any, request_id: str) -> bool:
    """True when the frame answers our request with a result object or an error string."""
    if not isinstance(response, dict) or response.get("id") != request_id:
        return False
    return isinstance(response.get("result"), dict) or isinstance(response.get("error"), str)


def _check_response_depth(response: Any) -> None:
    """Refuse an answer frame nested past ``MAX_JSON_DEPTH``.

    The walk is the one the input guards use, so the worker's answer frame is
    bounded by the same depth the request frame was accepted at.
    """
    try:
        check_json_limits(response)
    except ValueError as exc:
        raise _WorkerGone("Invalid sandbox response") from exc


def _decode_response(line: bytes, request_id: str) -> dict[str, Any]:
    """Parse one answer frame off the wire and return its result half."""
    if not line:
        raise _WorkerGone("Sandbox process died unexpectedly")
    try:
        response = json.loads(line)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise _WorkerGone("Invalid sandbox response") from exc
    _check_response_depth(response)
    if not _frame_answers(response, request_id):
        raise _WorkerGone("Invalid sandbox response")
    error = response.get("error")
    if isinstance(error, str):
        # The worker's error text is surfaced for execute() to map.
        raise RuntimeError(error)
    result: dict[str, Any] = response["result"]
    return result
