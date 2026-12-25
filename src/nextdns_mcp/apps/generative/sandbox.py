"""Hermetic disposable Deno/Pyodide sandbox with persistent cache and janitor (ADR 0002).

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import importlib.util
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
from collections import deque
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple, cast
from uuid import uuid4

from ...config import get_sandbox_cache_root, process_environ
from ...constants import MAX_RESULT_BYTES
from ...utils import await_uninterruptibly
from .validator import ValidatedPayload, check_json_limits

logger = logging.getLogger(__name__)

_HERE = Path(__file__).resolve().parent
RUNNER_JS = _HERE / "runner.js"
DENO_LOCK = _HERE / "deno.lock"

MAX_SANDBOX_WRITE_BYTES = 64 * 1024 * 1024
EXECUTION_TIMEOUT = 10.0
SANDBOX_START_TIMEOUT = 60.0
SANDBOX_V8_HEAP_MB = 1024
SANDBOX_REAP_TIMEOUT = 5.0
MAX_STARTUP_ERROR_CHARS = 2000
STARTUP_ERROR_EDGE_CHARS = 1000
WIRE_LINE_SLACK = 4096
MAX_WIRE_LINE_BYTES = MAX_RESULT_BYTES + WIRE_LINE_SLACK
_READ_CHUNK_SIZE = 65536
MAX_STARTUP_STDERR_BYTES = 4096
_DISCARDED_STDERR_LINE = b"\n"
_READY_SIGNAL_TEXT = "pyodide:ready"
_READY_SIGNAL = _READY_SIGNAL_TEXT.encode()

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
        "DENO_CERT",
        "DENO_TLS_CA_STORE",
    }
)
_SANDBOX_ENV_PREFIXES = ("LC_",)
_SANDBOX_DENO_DIR_PREFIX = "nextdns-mcp-sandbox-"
_SANDBOX_SCRATCH_PREFIX = "nextdns-mcp-sandbox-scratch-"
_SANDBOX_CACHE_READY_MARKER = ".populated"
# Deno's V8 bytecode cache (with its SQLite -wal/-shm pair) and the dependency/
# node analysis caches are keyed to the build CPU and the sealing kernel's page
# size: shipped across architectures they crash the emulated worker during V8/
# WASM startup and corrupt on 16K/64K-page hosts. Only the npm/, remote/, gen/
# trees and the content-addressed prefab bundle survive an architecture change.
_NONPORTABLE_CACHE_PREFIXES = ("v8_code_cache", "dep_analysis_cache", "node_analysis_cache")
_NONPORTABLE_CACHE_FILES = frozenset({"latest.txt"})
_IS_POSIX = os.name == "posix"
_RLIMIT_LAUNCHER = (
    "import os, resource, sys; "
    "resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[1]), int(sys.argv[1]))); "
    "os.execvp(sys.argv[2], sys.argv[2:])"
)

_sandbox_cache_lock_loop: asyncio.AbstractEventLoop | None = None
_sandbox_cache_lock: asyncio.Lock | None = None
_deno_binary_lock = threading.Lock()
_deno_binary_path: str | None = None


def prefab_source_dir() -> Path:
    """Locate the installed ``prefab_ui`` source tree via public import machinery."""
    spec = importlib.util.find_spec("prefab_ui")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("prefab_ui package source directory could not be located")
    return Path(next(iter(spec.submodule_search_locations))).resolve()


def lockfile_digest() -> str:
    """The Deno cache is named after this digest, so a dependency-set change
    orphans the old cache instead of reusing stale modules."""
    return hashlib.sha256(DENO_LOCK.read_bytes()).hexdigest()[:16]


@cache
def prefab_source_digest() -> str:
    """Return the 16-hex-char SHA-256 prefix of the installed ``prefab_ui`` .py tree.

    Content-addresses the bundle a fast-mount worker consumes so a cache sealed
    against one ``prefab_ui`` revision can never serve another revision's
    bytecode/source; the digest is process-stable because the installed package
    does not change while a server runs.
    """
    root = prefab_source_dir()
    hasher = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        hasher.update(path.relative_to(root).as_posix().encode())
        hasher.update(path.read_bytes())
    return hasher.hexdigest()[:16]


def _prefab_bundle_path(cache_dir: Path) -> Path:
    """The content-addressed ``prefab_ui`` bundle a populated cache serves to workers."""
    return cache_dir / f"prefab_ui-{prefab_source_digest()}.zip"


def _write_prefab_bundle(staging_dir: Path) -> Path:
    """Write the uncompressed ``prefab_ui`` source bundle consumed by single-read workers.

    One ``ZIP_STORED`` archive replaces the 100+ sequential per-file reads a
    worker otherwise performs at boot; the bootstrap writes it once into the
    private staging directory before the seal, so rendered workers read a single
    sealed file and never touch the source tree.
    """
    root = prefab_source_dir()
    bundle = _prefab_bundle_path(staging_dir)
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_STORED) as archive:
        for path in sorted(root.rglob("*.py")):
            archive.write(path, f"prefab_ui/{path.relative_to(root).as_posix()}")
    return bundle


def sandbox_cache_dir(root: Path | None = None) -> Path:
    """Return the deterministic content-addressed Deno/Pyodide cache path."""
    if root is None:
        configured = get_sandbox_cache_root()
        root = Path(configured) if configured is not None else Path.home() / ".cache" / "nextdns-mcp"
    return root / f"sandbox-{lockfile_digest()}"


def _cache_lock_path(cache_dir: Path) -> Path:
    """The cross-process bootstrap lock file, kept beside (never inside) the cache dir."""
    return cache_dir.parent / f".{cache_dir.name}.lock"


def _cache_staging_path(cache_dir: Path) -> Path:
    return cache_dir.parent / f".{cache_dir.name}.staging"


def _prune_nonportable_cache_entries(cache_dir: Path) -> None:
    """Drop the build-host-specific entries from a staged cache before sealing.

    The world-readable pre-baked cache ships to every architecture, so the seal
    removes the entries keyed to the build CPU: Deno's V8 bytecode cache
    (``v8_code_cache_v2`` plus its SQLite ``-wal``/``-shm`` pair) crashes an
    emulated worker on load, the dependency/node analysis SQLite caches corrupt
    across kernel page sizes, and ``latest.txt`` is host-local bookkeeping.
    Only regular files matching those names go; symlinks and directories (the
    ``npm/``, ``remote/``, ``gen/`` trees) are never touched.
    """
    for entry in cache_dir.iterdir():
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        name = entry.name
        if name in _NONPORTABLE_CACHE_FILES or name.startswith(_NONPORTABLE_CACHE_PREFIXES):
            entry.unlink()


def _sandbox_env() -> dict[str, str]:
    return {
        name: value
        for name, value in process_environ().items()
        if name in _SANDBOX_ENV_ALLOWLIST or name.startswith(_SANDBOX_ENV_PREFIXES)
    }


def _sandbox_startup_env(cache_dir: Path, scratch_dir: Path) -> dict[str, str]:
    env = _sandbox_env()
    env["DENO_V8_FLAGS"] = f"--max-old-space-size={SANDBOX_V8_HEAP_MB}"
    env["DENO_UNSTABLE_DETECT_CJS"] = "1"
    env["DENO_DIR"] = str(cache_dir)
    env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(scratch_dir)
    return env


def _cache_owner_uid() -> int | None:
    return os.geteuid() if _IS_POSIX else None


def _walk_no_follow(root: Path) -> list[Path]:
    """Return all descendants of ``root`` using ``os.walk(followlinks=False)`` and ``lstat``."""
    entries: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        base = Path(dirpath)
        entries.extend(base / name for name in filenames)
        entries.extend(base / name for name in dirnames)
    return entries


def _unseal_sandbox_cache(path: Path) -> None:
    """A sealed cache is read-only, so removal has to restore owner write
    permission on its directories first; symlinks and non-directories are never
    touched."""
    if not path.exists() and not path.is_symlink():
        return
    root_info = path.lstat()
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return
    path.chmod(0o700)
    for dirpath, dirnames, _filenames in os.walk(path, topdown=True, followlinks=False):
        base = Path(dirpath)
        kept: list[str] = []
        for name in dirnames:
            child = base / name
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                continue
            child.chmod(0o700)
            kept.append(name)
        dirnames[:] = kept


def _remove_sandbox_tree(path: Path) -> None:
    """Safely remove a non-symlink sandbox directory, unsealing read-only subdirectories first."""
    with contextlib.suppress(OSError):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return
        _unseal_sandbox_cache(path)
    shutil.rmtree(path, ignore_errors=True)


def _scratch_owner_pid_alive(name: str) -> bool:
    """Whether a scratch dir name embeds a pid whose owning process is still alive.

    ``os.kill(pid, 0)`` succeeding (or failing with ``PermissionError``) means
    the pid is alive and the directory must be kept. ``ProcessLookupError``
    confirms the owner is dead. A name without a usable positive pid is stale
    legacy debris (removed); an unrepresentable pid (``OverflowError``) is
    unverifiable and therefore kept.
    """
    digits = name.removeprefix(_SANDBOX_SCRATCH_PREFIX).partition("-")[0]
    try:
        pid = int(digits)
    except ValueError:
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True


def cleanup_orphan_sandbox_dirs(temp_root: Path | None = None) -> int:
    """Remove orphaned sandbox temp directories owned by this euid without following symlinks."""
    if not _IS_POSIX:
        return 0
    root = temp_root if temp_root is not None else Path(tempfile.gettempdir())
    if not root.is_dir():
        return 0
    my_uid = os.geteuid()
    removed = 0
    for entry in root.iterdir():
        name = entry.name
        if name.startswith(_SANDBOX_SCRATCH_PREFIX):
            # Scratch dirs embed their owner's pid: never remove a live one.
            if _scratch_owner_pid_alive(name):
                continue
        elif not name.startswith(_SANDBOX_DENO_DIR_PREFIX):
            continue
        try:
            info = entry.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != my_uid:
            continue
        _remove_sandbox_tree(entry)
        removed += 1
    return removed


def _sandbox_cache_is_populated(cache_dir: Path) -> bool:
    return (cache_dir / _SANDBOX_CACHE_READY_MARKER).is_file()


def _sandbox_cache_populate_lock() -> asyncio.Lock:
    global _sandbox_cache_lock_loop, _sandbox_cache_lock
    loop = asyncio.get_running_loop()
    if _sandbox_cache_lock is None or _sandbox_cache_lock_loop is not loop:
        _sandbox_cache_lock_loop = loop
        _sandbox_cache_lock = asyncio.Lock()
    return _sandbox_cache_lock


def _acquire_cache_bootstrap_lock(cache_dir: Path) -> int:
    """Open the cache's lock file and block until an exclusive flock is granted.

    Returns ``-1`` on non-POSIX hosts, where the in-process asyncio lock is the
    only concurrency control the sandbox has anyway. The descriptor stays open
    across the caller's async bootstrap so the OS lock spans populate and seal.
    """
    if not _IS_POSIX:
        return -1
    import fcntl

    _ensure_cache_root(cache_dir.parent)
    fd = os.open(str(_cache_lock_path(cache_dir)), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _release_cache_bootstrap_lock(fd: int) -> None:
    if fd < 0:
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _seal_would_reach_outside(info: os.stat_result) -> bool:
    # Deno links node_compat_bin/node to the Deno binary; chmod on a hardlink
    # or symlink would alter the binary outside the cache tree.
    return stat.S_ISLNK(info.st_mode) or (
        stat.S_ISREG(info.st_mode) and info.st_nlink > 1 and info.st_uid == _cache_owner_uid()
    )


def _seal_sandbox_cache_entry(entry: Path, dir_mode: int, file_mode: int) -> None:
    info = entry.lstat()
    if _seal_would_reach_outside(info):
        return
    try:
        entry.chmod(dir_mode if stat.S_ISDIR(info.st_mode) else file_mode)
    except PermissionError:
        if entry.stat().st_uid == _cache_owner_uid() or os.access(entry, os.W_OK):
            raise


def _seal_sandbox_cache(cache_dir: Path, *, world_readable: bool = False) -> None:
    """Seal populated cache read-only (``0o500``/``0o400`` host, ``0o555``/``0o444`` image)."""
    dir_mode = 0o555 if world_readable else 0o500
    file_mode = 0o444 if world_readable else 0o400
    for entry in _walk_no_follow(cache_dir):
        _seal_sandbox_cache_entry(entry, dir_mode, file_mode)
    marker = cache_dir / _SANDBOX_CACHE_READY_MARKER
    marker.write_text("populated\n", encoding="utf-8")
    marker.chmod(file_mode)
    cache_dir.chmod(dir_mode)


def _publish_sealed_cache(staging_dir: Path, cache_dir: Path) -> None:
    """Atomically rename the sealed staging directory into the final cache location.

    Refuses to displace a populated cache or a symlinked path: bootstrap
    re-checked ``.populated`` while holding the cross-process lock, so reaching
    either guard means something else wrote to the cache path meanwhile. An
    unpublished leftover (a crashed attempt or an empty directory) is removed
    first so the atomic rename can land.
    """
    if _sandbox_cache_is_populated(cache_dir):
        raise OSError(f"Sandbox cache at {cache_dir} is already populated")
    if cache_dir.is_symlink():
        raise OSError(f"Refusing to publish sandbox cache over a symlink: {cache_dir}")
    if cache_dir.exists():
        _remove_sandbox_tree(cache_dir)
    os.replace(staging_dir, cache_dir)


async def _reap_process_off_loop(process: subprocess.Popen[bytes]) -> None:
    reap_task = asyncio.create_task(asyncio.to_thread(_reap_process, process))
    try:
        await asyncio.shield(reap_task)
    except BaseException:
        await await_uninterruptibly(reap_task)
        raise


async def _discard_staged_cache(seal_task: asyncio.Task[None] | None, staging_dir: Path) -> None:
    """Wait out any in-flight seal, then remove ONLY the private staging directory.

    A failed bootstrap never unseals or unlinks the published cache: whatever a
    sibling process published under the cross-process lock stays intact.
    """

    async def _rollback() -> None:
        if seal_task is not None:
            await asyncio.gather(seal_task, return_exceptions=True)
        await asyncio.to_thread(_remove_sandbox_tree, staging_dir)

    rollback = asyncio.create_task(_rollback())
    await await_uninterruptibly(rollback)
    rollback.result()


def _create_sandbox_scratch_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix=f"{_SANDBOX_SCRATCH_PREFIX}{os.getpid()}-")).resolve()


def _deno_binary() -> str:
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
    if not _IS_POSIX:
        raise RuntimeError(
            "Generative UI sandbox requires a POSIX host to enforce the file-size write ceiling (RLIMIT_FSIZE)"
        )
    # A populated cache serves the content-addressed bundle through one sealed
    # read; a cache without it (stale or mid-migration) falls back to the
    # source tree walk and keeps ``prefab_src`` on the read allowlist.
    bundle = _prefab_bundle_path(cache_dir)
    if bundle.is_file():
        mount_arg = str(bundle)
        read_paths = f"{RUNNER_JS},{DENO_LOCK},{cache_dir},{scratch_dir}"
    else:
        prefab_src = prefab_source_dir()
        mount_arg = str(prefab_src)
        read_paths = f"{RUNNER_JS},{prefab_src},{DENO_LOCK},{cache_dir},{scratch_dir}"
    # -S -I skips site.py and PYTHON* environment processing in the rlimit
    # launcher before it execs Deno, shaving interpreter startup off every boot.
    launcher = [sys.executable, "-S", "-I", "-c", _RLIMIT_LAUNCHER, str(MAX_SANDBOX_WRITE_BYTES)]
    write_paths = f"{cache_dir},{scratch_dir}" if cache_writable else str(scratch_dir)
    net_flags = ["--allow-net=cdn.jsdelivr.net:443"] if cache_writable else ["--cached-only"]
    return [
        *launcher,
        deno,
        "run",
        "--no-config",
        f"--lock={DENO_LOCK}",
        "--frozen",
        "--unstable-detect-cjs",
        "--no-prompt",
        f"--allow-read={read_paths}",
        f"--allow-write={write_paths}",
        *net_flags,
        str(RUNNER_JS),
        mount_arg,
    ]


def _spawn_worker(cache_dir: Path, scratch_dir: Path, cache_writable: bool) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        _deno_command(cache_dir, scratch_dir, cache_writable=cache_writable),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_sandbox_startup_env(cache_dir, scratch_dir),
    )


def _spawn_deno(
    cache_dir: Path, scratch_dir: Path, *, cache_writable: bool = False
) -> asyncio.Future[subprocess.Popen[bytes]]:
    return asyncio.get_running_loop().run_in_executor(None, _spawn_worker, cache_dir, scratch_dir, cache_writable)


def _close_pipe(stream: Any) -> None:
    if stream is None:
        return
    with contextlib.suppress(OSError):
        stream.close()


def _reap_process(process: subprocess.Popen[bytes]) -> None:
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


async def _reap_cancelled_startup(starting: asyncio.Future[subprocess.Popen[bytes]]) -> None:
    while not starting.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(asyncio.shield(starting), return_exceptions=True)
    if starting.cancelled() or starting.exception() is not None:
        return
    await _reap_process_off_loop(starting.result())


def _startup_error(stderr_lines: list[str], *, returncode: int | None = None) -> SandboxFailure:
    """The worker's stderr tail, headed by its exit code when one is known.

    A worker that dies on a signal — ``-11`` (SIGSEGV) or ``-4`` (SIGILL) from
    a QEMU-emulated V8 startup, say — often writes no stderr at all, and the
    bare header would leave that crash indistinguishable from a hang.
    """
    err = "\n".join(stderr_lines)
    if len(err) > MAX_STARTUP_ERROR_CHARS:
        edge = STARTUP_ERROR_EDGE_CHARS
        err = f"{err[:edge]}\n...\n{err[-edge:]}"
    if returncode is None:
        return SandboxFailure(f"Pyodide sandbox failed to start:\n{err}")
    return SandboxFailure(f"Pyodide sandbox failed to start (exit code {returncode}):\n{err}")


def _diagnostic_lines(tail: bytes) -> list[str]:
    return tail.decode(errors="replace").splitlines()


class _ChunkedPipeReader:
    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self._pending = b""

    def next_piece(self) -> tuple[bytes, bool, bool]:
        if self._pending:
            chunk, self._pending = self._pending, b""
        else:
            read1 = getattr(self._raw, "read1", None)
            chunk = cast(bytes, self._raw.read(_READ_CHUNK_SIZE) if read1 is None else read1(_READ_CHUNK_SIZE))
        if not chunk:
            return b"", True, True
        newline = chunk.find(b"\n")
        if newline == -1:
            return chunk, False, False
        self._pending = chunk[newline + 1 :]
        return chunk[: newline + 1], True, False


class _BoundedStderr:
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
        if self.ready:
            return
        scanned = self._tail + chunk
        if _READY_SIGNAL in scanned:
            self.ready = True
        self._tail = scanned[-(len(_READY_SIGNAL) - 1) :]

    def _trim_retained(self) -> None:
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

    def _retain(self, piece: bytes) -> None:
        if not piece or self._limit <= 0:
            return
        kept = piece[-self._limit :]
        self._parts.append(kept)
        self._retained_bytes += len(kept)
        self._trim_retained()

    def _append_line_piece(self, line: bytearray, piece: bytes) -> None:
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
        if line:
            return bytes(line)
        if self.ready:
            return _READY_SIGNAL
        return b"" if eof else _DISCARDED_STDERR_LINE


async def _read_startup_line(proc_stderr: Any, process: subprocess.Popen[bytes]) -> str:
    """One startup line from the worker's bounded stderr, or the boot failure.

    The process rides along because an EOF without the ready signal means the
    worker died before Pyodide booted, and ``poll()`` is where a signal death
    (``-11``/``-4`` under QEMU emulation) becomes visible as an exit code.
    """
    loop = asyncio.get_running_loop()
    line = await loop.run_in_executor(None, proc_stderr.readline)
    if not line:
        raise _startup_error(_diagnostic_lines(getattr(proc_stderr, "diagnostics", b"")), returncode=process.poll())
    return str(line.decode(errors="replace").rstrip())


async def _await_ready(proc: subprocess.Popen[bytes]) -> None:
    if proc.stderr is None:
        raise SandboxFailure("Pyodide sandbox worker has no stderr pipe")
    bounded_stderr = _BoundedStderr(proc.stderr)
    while True:
        decoded = await _read_startup_line(bounded_stderr, proc)
        if bounded_stderr.ready or _READY_SIGNAL_TEXT in decoded:
            break


class ResultTooLarge(ValueError):
    """Raised when a worker stdout line exceeds the wire cap during reading."""


class _BoundedStdout:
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
    """Host or worker-infrastructure failure carrying operator diagnostics."""


class _WorkerGone(SandboxFailure):
    """The worker pipe died or produced a malformed answer."""


def _request_frame(request_id: str, code: str, data: ValidatedPayload | dict[str, Any] | None) -> bytes:
    if isinstance(data, ValidatedPayload):
        data_json = data.json_text if data.json_text is not None else "{}"
    else:
        data_json = json.dumps(data or {}, allow_nan=False)
    frame = '{"id": ' + json.dumps(request_id) + ', "code": ' + json.dumps(code) + ', "data": ' + data_json + "}"
    return (frame + "\n").encode("utf-8")


def _round_trip(stdin: Any, stdout: Any, frame: bytes) -> bytes:
    stdin.write(frame)
    stdin.flush()
    return bytes(stdout.readline())


class _Worker(NamedTuple):
    process: subprocess.Popen[bytes]
    stdout: _BoundedStdout


def _wrap_worker(process: subprocess.Popen[bytes], on_overflow: Callable[[], None]) -> _Worker:
    if process.stdin is None or process.stdout is None:
        raise _WorkerGone("Sandbox failed to start")
    return _Worker(process, _BoundedStdout(process.stdout, MAX_WIRE_LINE_BYTES, on_overflow))


def _ensure_cache_root(cache_dir: Path) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)


class DenoPyodideSandbox:
    """Single-use disposable Deno/Pyodide worker with persistent/pre-baked cache."""

    def __init__(self, *, cache_root: Path | None = None, world_readable_cache: bool = False) -> None:
        self._cache_root = cache_root
        self._world_readable_cache = world_readable_cache
        self._worker: _Worker | None = None
        self._starting_process: subprocess.Popen[bytes] | None = None
        self._lock = asyncio.Lock()
        self._state_lock = threading.Lock()
        self._closed = False
        self._scratch_dir: Path | None = None
        self._active_reaps = 0
        self._stopped_reap_done = threading.Event()
        self._stopped_reap_done.set()

    def _begin_reap_locked(self) -> None:
        self._active_reaps += 1
        self._stopped_reap_done.clear()

    def _end_reap_locked(self) -> None:
        self._active_reaps -= 1
        if self._active_reaps == 0:
            self._stopped_reap_done.set()

    def _end_reap(self) -> None:
        with self._state_lock:
            self._end_reap_locked()

    @property
    def closed(self) -> bool:
        with self._state_lock:
            return self._closed

    @property
    def reap_finished(self) -> bool:
        return self._stopped_reap_done.is_set()

    async def start(self) -> None:
        """Cold-start the worker outside the execution timeout."""
        async with self._lock:
            await self._ensure_worker()

    def has_live_worker(self) -> bool:
        with self._state_lock:
            worker = self._worker
        return worker is not None and worker.process.poll() is None

    def _take_shutdown_processes(self) -> tuple[list[subprocess.Popen[bytes]], Path | None, threading.Event]:
        with self._state_lock:
            self._closed = True
            worker, self._worker = self._worker, None
            starting_proc, self._starting_process = self._starting_process, None
            scratch_dir, self._scratch_dir = self._scratch_dir, None
            procs: list[subprocess.Popen[bytes]] = []
            if worker is not None:
                procs.append(worker.process)
            if starting_proc is not None and starting_proc not in procs:
                procs.append(starting_proc)
            if procs:
                self._begin_reap_locked()
            return procs, scratch_dir, self._stopped_reap_done

    def stop(self) -> None:
        """Terminate the worker and wait out any reaps still in flight before
        removing its scratch dir, so no live process can touch files being deleted."""
        procs, scratch_dir, stopped_reap_done = self._take_shutdown_processes()
        if procs:
            try:
                for process in procs:
                    _reap_process(process)
            finally:
                self._end_reap()
        elif not stopped_reap_done.is_set():
            stopped_reap_done.wait()
        if scratch_dir is not None:
            if not stopped_reap_done.is_set():
                stopped_reap_done.wait()
            _remove_sandbox_tree(scratch_dir)

    async def run(self, code: str, *, data: ValidatedPayload | dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute Prefab code in a single-use worker and return the raw wire dict."""
        async with self._lock:
            try:
                return await self._execute(code, data)
            except _WorkerGone as exc:
                raise SandboxFailure(str(exc)) from None
            finally:
                await asyncio.to_thread(self.stop)

    async def _execute(self, code: str, data: ValidatedPayload | dict[str, Any] | None) -> dict[str, Any]:
        request_id = uuid4().hex
        with self._state_lock:
            closed = self._closed
            published = self._worker
        if published is not None:
            if closed:
                raise _WorkerGone("Sandbox is shut down")
            worker = published
        else:
            worker = await self._ensure_worker()
        logger.info(
            "Generative UI sandbox running request %s (%d bytes of code)", request_id, len(code.encode("utf-8"))
        )
        return _decode_response(await self._exchange(worker, request_id, code, data), request_id)

    async def _ensure_worker(self) -> _Worker:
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
        data: ValidatedPayload | dict[str, Any] | None,
    ) -> bytes:
        stdin = worker.process.stdin
        if stdin is None:
            raise _WorkerGone("Sandbox failed to start")
        frame = _request_frame(request_id, code, data)
        try:
            return await asyncio.get_running_loop().run_in_executor(None, _round_trip, stdin, worker.stdout, frame)
        except OSError:
            raise _WorkerGone("Sandbox process died unexpectedly") from None

    def _prepare_scratch_dir(self) -> Path:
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
        with self._state_lock:
            scratch_dir, self._scratch_dir = self._scratch_dir, None
        if scratch_dir is not None:
            _remove_sandbox_tree(scratch_dir)

    async def _start(self) -> _Worker:
        preparing = asyncio.create_task(asyncio.to_thread(self._prepare_scratch_dir))
        try:
            try:
                scratch_dir = await asyncio.shield(preparing)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await await_uninterruptibly(preparing)
                raise
            return await self._start_with_cache(scratch_dir)
        except (Exception, asyncio.CancelledError):
            self._drop_scratch_dir()
            raise

    async def _start_with_cache(self, scratch_dir: Path) -> _Worker:
        cache_dir = sandbox_cache_dir(self._cache_root)
        async with _sandbox_cache_populate_lock():
            if not await asyncio.to_thread(_sandbox_cache_is_populated, cache_dir):
                await self._bootstrap_cache(cache_dir, scratch_dir)
        return await self._spawn_and_ready(cache_dir, scratch_dir)

    async def _bootstrap_cache(self, cache_dir: Path, scratch_dir: Path) -> None:
        """Cross-process serialize one bootstrap: OS lock, staged populate, atomic publish."""
        fd = await asyncio.to_thread(_acquire_cache_bootstrap_lock, cache_dir)
        try:
            # A sibling process may have published the cache while we waited on the lock.
            if await asyncio.to_thread(_sandbox_cache_is_populated, cache_dir):
                return
            await self._populate_staged_cache(cache_dir, scratch_dir)
        finally:
            await asyncio.to_thread(_release_cache_bootstrap_lock, fd)

    async def _populate_staged_cache(self, cache_dir: Path, scratch_dir: Path) -> None:
        """Build the cache in a private staging dir so a failed or partial
        populate is never visible at the cache path, then seal it and publish
        it with an atomic rename."""
        staging_dir = _cache_staging_path(cache_dir)
        seal_task: asyncio.Task[None] | None = None
        try:
            await asyncio.to_thread(_ensure_cache_root, staging_dir)
            # The bundle lands in staging before the bootstrap worker boots, so the
            # bootstrap itself mounts through the single-read fast path too.
            await asyncio.to_thread(_write_prefab_bundle, staging_dir)
            bootstrap = await self._spawn_and_ready(staging_dir, scratch_dir, cache_writable=True)
            await self._settle_bootstrap_teardown(bootstrap)
            if self._world_readable_cache:
                # The pre-baked image ships one cache to every architecture, so
                # the seal drops the build-CPU-keyed V8 bytecode and SQLite
                # WAL/SHM frames here: a $BUILDPLATFORM pre-bake then boots
                # cleanly inside a QEMU-emulated image instead of crashing on
                # cross-arch bytecode or mismatched page sizes. Host caches
                # keep their native entries — they never leave this machine.
                await asyncio.to_thread(_prune_nonportable_cache_entries, staging_dir)
            seal_task = asyncio.create_task(
                asyncio.to_thread(_seal_sandbox_cache, staging_dir, world_readable=self._world_readable_cache)
            )
            await asyncio.shield(seal_task)
            await asyncio.to_thread(_publish_sealed_cache, staging_dir, cache_dir)
        except BaseException:
            await _discard_staged_cache(seal_task, staging_dir)
            raise

    async def _settle_bootstrap_teardown(self, bootstrap: _Worker) -> None:
        with self._state_lock:
            owned = self._worker is bootstrap and not self._closed
            if owned:
                self._worker = None
                self._begin_reap_locked()
            stopped_reap_done = self._stopped_reap_done
        if not owned:
            if not stopped_reap_done.is_set():
                await await_uninterruptibly(asyncio.create_task(asyncio.to_thread(stopped_reap_done.wait)))
            raise _WorkerGone("Sandbox is shut down")
        try:
            await _reap_process_off_loop(bootstrap.process)
        finally:
            self._end_reap()

    def _track_starting_process(self, process: subprocess.Popen[bytes]) -> bool:
        with self._state_lock:
            if self._closed:
                return False
            self._starting_process = process
            self._end_reap_locked()
            return True

    async def _settle_process_reap(self, process: subprocess.Popen[bytes]) -> None:
        with self._state_lock:
            owned = self._starting_process is process
            if owned:
                self._starting_process = None
                self._begin_reap_locked()
            stopped_reap_done = self._stopped_reap_done
        if not owned:
            if not stopped_reap_done.is_set():
                await await_uninterruptibly(asyncio.create_task(asyncio.to_thread(stopped_reap_done.wait)))
            return
        try:
            await _reap_process_off_loop(process)
        finally:
            self._end_reap()

    async def _reap_cancelled_startup_tracked(self, starting: asyncio.Future[subprocess.Popen[bytes]]) -> None:
        try:
            await _reap_cancelled_startup(starting)
        except Exception:
            logger.warning("Failed to reap a cancelled sandbox startup", exc_info=True)
        finally:
            self._end_reap()

    def _submit_spawn(
        self, cache_dir: Path, scratch_dir: Path, *, cache_writable: bool = False
    ) -> asyncio.Future[subprocess.Popen[bytes]] | None:
        with self._state_lock:
            if self._closed:
                return None
            self._begin_reap_locked()
        try:
            return _spawn_deno(cache_dir, scratch_dir, cache_writable=cache_writable)
        except BaseException:
            self._end_reap()
            raise

    async def _await_pending_spawn(self, starting: asyncio.Future[subprocess.Popen[bytes]]) -> subprocess.Popen[bytes]:
        try:
            return await asyncio.shield(starting)
        except asyncio.CancelledError:
            await self._reap_cancelled_startup_tracked(starting)
            raise
        except BaseException:
            self._end_reap()
            raise

    async def _spawn_and_ready(self, cache_dir: Path, scratch_dir: Path, *, cache_writable: bool = False) -> _Worker:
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
        with self._state_lock:
            if self._closed:
                return False
            if self._starting_process is worker.process:
                self._starting_process = None
            self._worker = worker
            return True


def _frame_answers(response: Any, request_id: str) -> bool:
    return (
        isinstance(response, dict)
        and bool(response.get("id") == request_id)
        and (isinstance(response.get("result"), dict) or isinstance(response.get("error"), str))
    )


def _decode_response(line: bytes, request_id: str) -> dict[str, Any]:
    if not line:
        raise _WorkerGone("Sandbox process died unexpectedly")
    try:
        response = json.loads(line)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise _WorkerGone("Invalid sandbox response") from exc
    try:
        check_json_limits(response)
    except ValueError as exc:
        raise _WorkerGone("Invalid sandbox response") from exc
    if not _frame_answers(response, request_id):
        raise _WorkerGone("Invalid sandbox response")
    error = response.get("error")
    if isinstance(error, str):
        raise RuntimeError(error)
    result: dict[str, Any] = response["result"]
    return result


async def prebake_cache(cache_root: Path) -> Path:
    """Populate and seal a world-readable content-addressed cache for container builds."""
    cache_dir = sandbox_cache_dir(cache_root)
    if _sandbox_cache_is_populated(cache_dir):
        return cache_dir
    sandbox = DenoPyodideSandbox(cache_root=cache_root, world_readable_cache=True)
    try:
        await sandbox.start()
    finally:
        sandbox.stop()
    return cache_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the NextDNS Deno/Pyodide sandbox cache.")
    parser.add_argument("--prebake", type=Path, required=True, help="Target cache root directory to populate and seal.")
    args = parser.parse_args(argv)
    cache_dir = asyncio.run(prebake_cache(args.prebake))
    print(f"Pre-baked sandbox cache at {cache_dir}")
    return 0


if __name__ == "__main__":
    # CLI entry point for Docker image builds; the unit tests exercise this block
    # in-process via runpy with a pre-populated cache.
    raise SystemExit(main())
