"""Pin the sandbox as the trust boundary for generated UI: the worker may
only ever execute the sealed, content-addressed prefab bundle.

Cache sealing and atomic-publish guards, the orphan janitor, request
framing, and the spawn/reap lifecycle are exercised offline against fake
pipes and processes, so nothing here needs a real Deno binary or network."""

from __future__ import annotations

import asyncio
import io
import json
import os
import runpy
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from nextdns_mcp.apps.generative import sandbox as sb
from nextdns_mcp.apps.generative.validator import ValidatedPayload


class _FakePipe:
    def __init__(self, data: bytes, *, has_read1: bool = True, fail_write: bool = False) -> None:
        self._buf = io.BytesIO(data)
        self._has_read1 = has_read1
        self._fail_write = fail_write
        self.written = bytearray()
        self.closed = False

    def read1(self, n: int) -> bytes:
        if not self._has_read1:
            raise AttributeError("no read1")
        return self._buf.read(n)

    def read(self, n: int) -> bytes:
        return self._buf.read(n)

    def write(self, data: bytes) -> int:
        if self._fail_write:
            raise BrokenPipeError("dead")
        self.written.extend(data)
        return len(data)

    def flush(self) -> None:
        if self._fail_write:
            raise BrokenPipeError("dead")

    def close(self) -> None:
        self.closed = True


def _fake_popen(stdout_bytes: bytes = b"", stderr_bytes: bytes = b"pyodide:ready\n") -> MagicMock:
    proc = MagicMock(spec=subprocess.Popen)
    proc.stdin = _FakePipe(b"")
    proc.stdout = _FakePipe(stdout_bytes)
    proc.stderr = _FakePipe(stderr_bytes)
    proc.poll.return_value = None
    proc.wait.return_value = 0
    return proc


def test_prefab_source_dir_and_cache_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert (sb.prefab_source_dir() / "__init__.py").is_file()
    digest = sb.lockfile_digest()
    assert len(digest) == 16

    # Only the standard XDG_CACHE_HOME counts; the removed NEXTDNS_SANDBOX_CACHE_DIR
    # knob must no longer steer the cache root (ADR 0002 §2: no new env knobs).
    monkeypatch.setenv("NEXTDNS_SANDBOX_CACHE_DIR", str(tmp_path / "baked"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert sb.sandbox_cache_dir() == tmp_path / "xdg" / "nextdns-mcp" / f"sandbox-{digest}"

    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    assert sb.sandbox_cache_dir() == Path.home() / ".cache" / "nextdns-mcp" / f"sandbox-{digest}"

    # A blank XDG_CACHE_HOME is treated as unset.
    monkeypatch.setenv("XDG_CACHE_HOME", "   ")
    assert sb.sandbox_cache_dir() == Path.home() / ".cache" / "nextdns-mcp" / f"sandbox-{digest}"

    assert sb.sandbox_cache_dir(tmp_path / "explicit") == tmp_path / "explicit" / f"sandbox-{digest}"

    import importlib.util

    with patch.object(importlib.util, "find_spec", return_value=None), pytest.raises(RuntimeError):
        sb.prefab_source_dir()


def test_env_allowlist_and_deno_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NEXTDNS_API_KEY", "super-secret")
    monkeypatch.setenv("DB_DSN", "postgres://secret")
    monkeypatch.setenv("LC_CTYPE", "C.UTF-8")
    env = sb._sandbox_startup_env(tmp_path / "cache", tmp_path / "scratch")
    assert "NEXTDNS_API_KEY" not in env
    assert "DB_DSN" not in env
    assert env["LC_CTYPE"] == "C.UTF-8"
    assert env["DENO_V8_FLAGS"] == f"--max-old-space-size={sb.SANDBOX_V8_HEAP_MB}"
    assert env["DENO_DIR"] == str(tmp_path / "cache")
    assert env["TMPDIR"] == str(tmp_path / "scratch")

    monkeypatch.setattr(sb, "_deno_binary_path", "/usr/bin/deno")
    exec_cmd = sb._deno_command(tmp_path / "cache", tmp_path / "scratch", cache_writable=False)
    assert "--cached-only" in exec_cmd
    assert not any(arg.startswith("--allow-net") for arg in exec_cmd)
    assert f"--allow-write={tmp_path / 'scratch'}" in exec_cmd
    assert "--frozen" in exec_cmd
    assert "--no-config" in exec_cmd
    assert str(sb.RUNNER_JS) in exec_cmd
    # The rlimit launcher skips site.py and PYTHON* processing before exec'ing Deno.
    assert exec_cmd[:3] == [sys.executable, "-S", "-I"]
    # Without a bundle the worker mounts the source tree and reads it explicitly.
    assert exec_cmd[-1] == str(sb.prefab_source_dir())
    assert str(sb.prefab_source_dir()) in next(arg for arg in exec_cmd if arg.startswith("--allow-read="))

    boot_cmd = sb._deno_command(tmp_path / "cache", tmp_path / "scratch", cache_writable=True)
    assert "--allow-net=cdn.jsdelivr.net:443" in boot_cmd
    assert "--cached-only" not in boot_cmd
    assert f"--allow-write={tmp_path / 'cache'},{tmp_path / 'scratch'}" in boot_cmd

    monkeypatch.setattr(sb, "_IS_POSIX", False)
    with pytest.raises(RuntimeError, match="RLIMIT_FSIZE"):
        sb._deno_command(tmp_path / "cache", tmp_path / "scratch")
    assert sb._cache_owner_uid() is None


def test_prefab_bundle_is_content_addressed_and_stored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The bundle a fast-mount worker consumes is one ZIP_STORED archive keyed by
    the prefab_ui source content, so a sealed cache can never serve a stale tree."""
    monkeypatch.setattr(sb, "_deno_binary_path", "/usr/bin/deno")
    digest = sb.prefab_source_digest()
    assert len(digest) == 16
    assert sb.prefab_source_digest() == digest  # process-stable content address

    bundle = sb._write_prefab_bundle(tmp_path)
    assert bundle == sb._prefab_bundle_path(tmp_path)
    assert bundle.is_file()
    with zipfile.ZipFile(bundle) as archive:
        names = archive.namelist()
        assert "prefab_ui/__init__.py" in names
        assert len(names) == len(list(sb.prefab_source_dir().rglob("*.py")))
        assert all(info.compress_type == zipfile.ZIP_STORED for info in archive.infolist())

    # A populated cache serves the bundle through one sealed read; the source
    # tree leaves the read allowlist entirely.
    bundle_cmd = sb._deno_command(tmp_path, tmp_path / "scratch")
    assert bundle_cmd[-1] == str(bundle)
    assert not any(str(sb.prefab_source_dir()) in arg for arg in bundle_cmd)
    assert str(tmp_path) in next(arg for arg in bundle_cmd if arg.startswith("--allow-read="))

    # A cache without the bundle (stale or mid-migration) falls back to the walk.
    fallback_cmd = sb._deno_command(tmp_path / "missing", tmp_path / "scratch")
    assert fallback_cmd[-1] == str(sb.prefab_source_dir())


def test_deno_binary_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    monkeypatch.setattr(sb, "_deno_binary_path", None)
    with patch.object(shutil, "which", return_value="/opt/deno") as which:
        assert sb._deno_binary() == "/opt/deno"
        assert sb._deno_binary() == "/opt/deno"
        which.assert_called_once()

    monkeypatch.setattr(sb, "_deno_binary_path", None)
    with patch.object(shutil, "which", return_value=None), pytest.raises(RuntimeError, match="Deno is required"):
        sb._deno_binary()


def test_prune_nonportable_cache_entries_strips_build_host_artifacts(tmp_path: Path) -> None:
    """The pre-bake seal ships only the architecture-portable cache trees: the
    build CPU's V8 bytecode (with its SQLite WAL/SHM frames), the dependency/
    node analysis caches, and host-local ``latest.txt`` are dropped, while
    ``npm/``, ``remote/``, ``gen/``, the content-addressed prefab bundle, and
    symlinks survive untouched — including the symlink's target."""
    cache = tmp_path / "staging"
    cache.mkdir()
    (cache / "npm").mkdir()
    (cache / "npm" / "pkg.js").write_text("x", encoding="utf-8")
    (cache / "remote").mkdir()
    (cache / "gen").mkdir()
    bundle = cache / f"prefab_ui-{sb.prefab_source_digest()}.zip"
    bundle.write_bytes(b"PK\x03\x04")
    for name in (
        "v8_code_cache_v2",
        "v8_code_cache_v2-wal",
        "v8_code_cache_v2-shm",
        "dep_analysis_cache_v2",
        "node_analysis_cache_v2",
        "latest.txt",
    ):
        (cache / name).write_bytes(b"sqlite-ish")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    # A symlink wearing a non-portable name: the walk lstat()s it and skips it,
    # so neither the link nor its target is touched.
    (cache / "v8_code_cache_v2_link").symlink_to(victim)

    sb._prune_nonportable_cache_entries(cache)

    for name in (
        "v8_code_cache_v2",
        "v8_code_cache_v2-wal",
        "v8_code_cache_v2-shm",
        "dep_analysis_cache_v2",
        "node_analysis_cache_v2",
        "latest.txt",
    ):
        assert not (cache / name).exists(), name
    assert (cache / "npm").is_dir() and (cache / "npm" / "pkg.js").is_file()
    assert (cache / "remote").is_dir() and (cache / "gen").is_dir()
    assert bundle.is_file()
    assert (cache / "v8_code_cache_v2_link").is_symlink()
    assert victim.read_text(encoding="utf-8") == "keep"


@pytest.mark.asyncio
async def test_prebake_seals_arch_portable_cache_while_host_keeps_native(tmp_path: Path) -> None:
    """The container pre-bake (``world_readable_cache=True``) strips the
    build-CPU-keyed V8 bytecode and SQLite analysis entries before sealing, so
    one cache ships to every architecture without cross-arch bytecode crashes;
    a host bootstrap keeps its native entries because its cache never leaves
    the machine that built it."""

    def bootstrap_writes_native(cache_dir: Path, scratch_dir: Path, cache_writable: bool) -> MagicMock:
        if cache_writable:
            for name in ("v8_code_cache_v2", "v8_code_cache_v2-wal", "dep_analysis_cache_v2", "latest.txt"):
                (cache_dir / name).write_bytes(b"native")
        return _fake_popen()

    baked_root = tmp_path / "baked"
    with patch.object(sb, "_spawn_worker", side_effect=bootstrap_writes_native):
        baked = await sb.prebake_cache(baked_root)
    assert not (baked / "v8_code_cache_v2").exists()
    assert not (baked / "v8_code_cache_v2-wal").exists()
    assert not (baked / "dep_analysis_cache_v2").exists()
    assert not (baked / "latest.txt").exists()
    assert sb._prefab_bundle_path(baked).is_file()
    assert sb._sandbox_cache_is_populated(baked)

    host_root = tmp_path / "host"
    with patch.object(sb, "_spawn_worker", side_effect=bootstrap_writes_native):
        await sb.DenoPyodideSandbox(cache_root=host_root).start()
    host_cache = sb.sandbox_cache_dir(host_root)
    assert (host_cache / "v8_code_cache_v2").is_file()
    assert (host_cache / "latest.txt").is_file()


def test_cache_seal_unseal_and_symlink_safety(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir(mode=0o755)
    victim_file = victim / "keep.txt"
    victim_file.write_text("safe", encoding="utf-8")
    victim_file.chmod(0o644)

    cache = tmp_path / "cache"
    sub = cache / "sub"
    sub.mkdir(parents=True)
    regular = sub / "mod.js"
    regular.write_text("x", encoding="utf-8")
    hard_src = tmp_path / "hard_src"
    hard_src.write_text("bin", encoding="utf-8")
    os.link(hard_src, cache / "hardlink")
    (cache / "sym_dir").symlink_to(victim)
    (cache / "sym_file").symlink_to(victim_file)

    sb._seal_sandbox_cache(cache, world_readable=False)
    assert stat.S_IMODE(cache.lstat().st_mode) == 0o500
    assert stat.S_IMODE((cache / ".populated").lstat().st_mode) == 0o400
    assert stat.S_IMODE(sub.lstat().st_mode) == 0o500
    assert stat.S_IMODE(regular.lstat().st_mode) == 0o400
    assert stat.S_IMODE(victim.lstat().st_mode) == 0o755
    assert stat.S_IMODE(victim_file.lstat().st_mode) == 0o644
    assert sb._sandbox_cache_is_populated(cache) is True

    # Unseal restores owner write so the tree can be re-sealed (pre-bake flow).
    sb._unseal_sandbox_cache(cache)
    (cache / ".populated").unlink()
    assert sb._sandbox_cache_is_populated(cache) is False
    assert stat.S_IMODE(cache.lstat().st_mode) == 0o700

    # World-readable mode for container pre-bake.
    sb._seal_sandbox_cache(cache, world_readable=True)
    assert stat.S_IMODE(cache.lstat().st_mode) == 0o555
    assert stat.S_IMODE((cache / ".populated").lstat().st_mode) == 0o444

    sb._unseal_sandbox_cache(tmp_path / "does-not-exist")
    sb._unseal_sandbox_cache(cache / "sym_dir")
    sb._remove_sandbox_tree(cache / "sym_dir")
    assert victim.is_dir()
    sb._remove_sandbox_tree(cache)
    assert not cache.exists()


def test_seal_permission_error_branches(tmp_path: Path) -> None:
    target = tmp_path / "entry"
    target.write_text("x", encoding="utf-8")
    with patch.object(Path, "chmod", side_effect=PermissionError("denied")):
        with pytest.raises(PermissionError):
            sb._seal_sandbox_cache_entry(target, 0o500, 0o400)
        with (
            patch.object(sb, "_cache_owner_uid", return_value=999999),
            patch.object(os, "access", return_value=False),
        ):
            sb._seal_sandbox_cache_entry(target, 0o500, 0o400)


def test_janitor_cleans_orphans_without_following_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    victim = tmp_path / "victim_outside"
    victim.mkdir()
    sentinel = victim / "sentinel.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")

    scratch = tmp_path / "tmp"
    scratch.mkdir()
    # A scratch name without an embedded pid is stale legacy debris and goes.
    orphan_a = scratch / "nextdns-mcp-sandbox-scratch-abc"
    orphan_a.mkdir()
    (orphan_a / "f").write_text("x", encoding="utf-8")
    orphan_a.chmod(0o500)
    orphan_b = scratch / "nextdns-mcp-sandbox-legacy"
    orphan_b.mkdir()
    (scratch / "nextdns-mcp-sandbox-sym").symlink_to(victim)
    (scratch / "unrelated-dir").mkdir()
    (scratch / "nextdns-mcp-sandbox-file").write_text("x", encoding="utf-8")

    removed = sb.cleanup_orphan_sandbox_dirs(scratch)
    assert removed == 2
    assert not orphan_a.exists()
    assert not orphan_b.exists()
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"
    assert (scratch / "unrelated-dir").is_dir()

    assert sb.cleanup_orphan_sandbox_dirs(tmp_path / "missing") == 0
    monkeypatch.setattr(sb, "_IS_POSIX", False)
    assert sb.cleanup_orphan_sandbox_dirs(scratch) == 0


def test_janitor_keeps_live_and_unverifiable_scratch_owners(tmp_path: Path) -> None:
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    prefix = sb._SANDBOX_SCRATCH_PREFIX
    live = scratch / f"{prefix}{os.getpid()}-keepme"
    dead = scratch / f"{prefix}4242424242-keepme"
    foreign = scratch / f"{prefix}777777-keepme"
    unrepresentable = scratch / f"{prefix}{'9' * 30}-keepme"
    zero_pid = scratch / f"{prefix}0-keepme"
    legacy = scratch / "nextdns-mcp-sandbox-keepme"
    for directory in (live, dead, foreign, unrepresentable, zero_pid, legacy):
        directory.mkdir()

    real_kill = os.kill

    def fake_kill(pid: int, sig: int) -> None:
        if pid == 4242424242:
            raise ProcessLookupError("owner exited")
        if pid == 777777:
            raise PermissionError("not our process")
        real_kill(pid, sig)

    with patch.object(os, "kill", fake_kill):
        removed = sb.cleanup_orphan_sandbox_dirs(scratch)

    assert removed == 3
    assert live.is_dir() and foreign.is_dir() and unrepresentable.is_dir()
    assert not dead.exists() and not zero_pid.exists() and not legacy.exists()


def test_scratch_dirs_embed_the_owner_pid() -> None:
    created = sb._create_sandbox_scratch_dir()
    assert created.name.startswith(f"{sb._SANDBOX_SCRATCH_PREFIX}{os.getpid()}-")
    assert created.is_dir()
    sb._remove_sandbox_tree(created)
    assert not created.exists()


def test_cache_bootstrap_lock_is_a_noop_off_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    # Non-POSIX hosts have no flock: the in-process asyncio lock is the only control.
    monkeypatch.setattr(sb, "_IS_POSIX", False)
    fd = sb._acquire_cache_bootstrap_lock(Path("/nonexistent/cache-root/sandbox-x"))
    assert fd == -1
    sb._release_cache_bootstrap_lock(fd)  # -1 is a no-op: nothing to unlock or close


@pytest.mark.asyncio
async def test_cache_bootstrap_second_process_sees_published_cache(tmp_path: Path) -> None:
    """A bootstrap waiting on the cross-process lock must not republish over a sibling."""
    cache_dir = sb.sandbox_cache_dir(tmp_path)
    sibling_fd = sb._acquire_cache_bootstrap_lock(cache_dir)
    sandbox = sb.DenoPyodideSandbox(cache_root=tmp_path)
    with patch.object(sb, "_spawn_worker") as spawn:
        task = asyncio.create_task(sandbox._bootstrap_cache(cache_dir, tmp_path / "scratch"))
        await asyncio.sleep(0.05)
        assert not task.done(), "bootstrap should block on the sibling's flock"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / ".populated").write_text("populated\n", encoding="utf-8")
        sb._release_cache_bootstrap_lock(sibling_fd)
        await asyncio.wait_for(task, timeout=5)
        spawn.assert_not_called()
    assert not (tmp_path / f".{cache_dir.name}.staging").exists()
    assert sb._sandbox_cache_is_populated(cache_dir)


@pytest.mark.asyncio
async def test_cache_bootstrap_failure_cleans_only_its_staging_dir(tmp_path: Path) -> None:
    """A failed bootstrap removes its own staging dir and never touches an existing cache_dir."""
    cache_dir = sb.sandbox_cache_dir(tmp_path)
    cache_dir.mkdir(parents=True)
    stale_file = cache_dir / "partial.js"
    stale_file.write_text("stale", encoding="utf-8")
    staging = tmp_path / f".{cache_dir.name}.staging"
    sandbox = sb.DenoPyodideSandbox(cache_root=tmp_path)
    with (
        patch.object(sb, "_spawn_worker", return_value=_fake_popen()),
        patch.object(sb, "_seal_sandbox_cache", side_effect=OSError("seal failed")),
        pytest.raises(OSError, match="seal failed"),
    ):
        await sandbox.start()
    sandbox.stop()
    assert not staging.exists()
    assert stale_file.read_text(encoding="utf-8") == "stale"
    assert not sb._sandbox_cache_is_populated(cache_dir)

    # A bootstrap that dies before any seal task exists still cleans its staging.
    cache_dir2 = sb.sandbox_cache_dir(tmp_path / "spawn_fail")
    staging2 = tmp_path / "spawn_fail" / f".{cache_dir2.name}.staging"
    sandbox2 = sb.DenoPyodideSandbox(cache_root=tmp_path / "spawn_fail")
    with (
        patch.object(sb, "_spawn_worker", return_value=_fake_popen()),
        patch.object(sb, "_await_ready", side_effect=RuntimeError("ready boom")),
        pytest.raises(RuntimeError, match="ready boom"),
    ):
        await sandbox2.start()
    assert not staging2.exists()


def test_publish_sealed_cache_publishes_stale_and_refuses_guards(tmp_path: Path) -> None:
    staging = tmp_path / ".staging"
    staging.mkdir()
    (staging / "mod.js").write_text("x", encoding="utf-8")
    sb._seal_sandbox_cache(staging, world_readable=False)

    cache_dir = tmp_path / "sandbox-target"
    sb._publish_sealed_cache(staging, cache_dir)
    assert sb._sandbox_cache_is_populated(cache_dir)
    assert stat.S_IMODE(cache_dir.lstat().st_mode) == 0o500
    assert not staging.exists()

    stale = tmp_path / "sandbox-stale"
    stale.mkdir()
    (stale / "partial.js").write_text("partial", encoding="utf-8")
    staging2 = tmp_path / ".staging2"
    staging2.mkdir()
    (staging2 / "fresh.js").write_text("fresh", encoding="utf-8")
    sb._seal_sandbox_cache(staging2, world_readable=False)
    sb._publish_sealed_cache(staging2, stale)
    assert sb._sandbox_cache_is_populated(stale)
    assert not (stale / "partial.js").exists()

    # A populated cache and a symlinked path are never displaced.
    populated = tmp_path / "sandbox-populated"
    populated.mkdir()
    (populated / ".populated").write_text("populated\n", encoding="utf-8")
    staging3 = tmp_path / ".staging3"
    staging3.mkdir()
    with pytest.raises(OSError, match="already populated"):
        sb._publish_sealed_cache(staging3, populated)
    assert (populated / ".populated").is_file()

    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep", encoding="utf-8")
    link = tmp_path / "sandbox-link"
    link.symlink_to(victim)
    staging4 = tmp_path / ".staging4"
    staging4.mkdir()
    with pytest.raises(OSError, match="symlink"):
        sb._publish_sealed_cache(staging4, link)
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_pipe_readers_stdout_stderr_and_decode() -> None:
    raw = io.BytesIO(b"hello\nworld")
    reader = sb._ChunkedPipeReader(raw)
    assert reader.next_piece() == (b"hello\n", True, False)
    assert reader.next_piece() == (b"world", False, False)
    assert reader.next_piece() == (b"", True, True)

    err_pipe = _FakePipe(b"boot\npyodi" + b"de:ready\n")
    be = sb._BoundedStderr(err_pipe, limit=6)
    line1 = be.readline()
    assert line1.endswith(b"\n")
    line2 = be.readline()
    assert line2.endswith(b"\n")
    assert be.ready is True
    assert len(be.diagnostics) <= 6

    be_zero = sb._BoundedStderr(_FakePipe(b"pyodide:ready\n"), limit=0)
    assert be_zero.readline() == sb._READY_SIGNAL
    be_eof = sb._BoundedStderr(_FakePipe(b""), limit=0)
    assert be_eof.readline() == b""
    be_disc = sb._BoundedStderr(_FakePipe(b"abc"), limit=0)
    assert be_disc.readline() == b""

    called: list[int] = []
    bs = sb._BoundedStdout(_FakePipe(b"a" * 50 + b"\n"), limit=10, on_overflow=lambda: called.append(1))
    with pytest.raises(sb.ResultTooLarge):
        bs.readline()
    assert called == [1]

    err = sb._startup_error(["x" * 2500])
    assert "..." in str(err)

    frame = sb._request_frame("r1", "x=1", ValidatedPayload({"a": 1}, '{"a":1}'))
    assert json.loads(frame)["data"] == {"a": 1}
    frame2 = sb._request_frame("r2", "x=1", None)
    assert json.loads(frame2)["data"] == {}

    assert sb._decode_response(b'{"id":"r1","result":{"ok":true}}\n', "r1") == {"ok": True}
    with pytest.raises(sb._WorkerGone, match="died"):
        sb._decode_response(b"", "r1")
    with pytest.raises(sb._WorkerGone, match="Invalid"):
        sb._decode_response(b"{bad", "r1")
    with pytest.raises(sb._WorkerGone, match="Invalid"):
        sb._decode_response(b'{"id":"wrong","result":{}}', "r1")
    with pytest.raises(RuntimeError, match="boom"):
        sb._decode_response(b'{"id":"r1","error":"boom"}', "r1")
    deep = "[" * 120 + "1" + "]" * 120
    with pytest.raises(sb._WorkerGone, match="Invalid"):
        sb._decode_response(f'{{"id":"r1","result":{deep}}}'.encode(), "r1")


@pytest.mark.asyncio
async def test_startup_failure_surfaces_the_worker_exit_code() -> None:
    """A worker that dies before Pyodide boots — a QEMU-emulated V8 SIGSEGV
    (``-11``) or SIGILL (``-4``) most often writes no stderr at all — must
    surface its exit code, because the bare header would leave that crash
    indistinguishable from a hang. A worker still running at EOF (``poll()``
    None) keeps the bare header."""
    assert str(sb._startup_error(["boom"], returncode=-4)) == "Pyodide sandbox failed to start (exit code -4):\nboom"
    assert str(sb._startup_error(["boom"])) == "Pyodide sandbox failed to start:\nboom"

    crash = _fake_popen(stderr_bytes=b"")
    crash.poll.return_value = -11
    with pytest.raises(sb.SandboxFailure, match=r"\(exit code -11\)"):
        await sb._await_ready(crash)

    running = _fake_popen(stderr_bytes=b"")
    running.poll.return_value = None
    with pytest.raises(sb.SandboxFailure, match=r"^Pyodide sandbox failed to start:$"):
        await sb._await_ready(running)


def test_reap_process_and_close_pipe() -> None:
    sb._close_pipe(None)
    proc = _fake_popen()
    sb._reap_process(proc)
    proc.terminate.assert_called_once()
    proc.kill.assert_not_called()

    stubborn = _fake_popen()
    stubborn.wait.side_effect = [subprocess.TimeoutExpired("deno", 5), 0]
    sb._reap_process(stubborn)
    stubborn.kill.assert_called_once()


@pytest.mark.asyncio
async def test_sandbox_full_lifecycle_bootstrap_and_run(tmp_path: Path) -> None:
    resp_line = b'{"id":"fixed","result":{"$prefab":{"version":"0.3"}}}\n'
    boot_proc = _fake_popen()
    exec_proc = _fake_popen(stdout_bytes=resp_line)
    procs = [boot_proc, exec_proc]

    def spawn_side_effect(*_a: Any, **_kw: Any) -> subprocess.Popen[bytes]:
        return procs.pop(0)

    sandbox = sb.DenoPyodideSandbox(cache_root=tmp_path)
    with (
        patch.object(sb, "_spawn_worker", side_effect=spawn_side_effect),
        patch.object(sb, "uuid4", return_value=MagicMock(hex="fixed")),
    ):
        result = await sandbox.run("x = 1", data=ValidatedPayload({"a": 1}, '{"a":1}'))
    assert result == {"$prefab": {"version": "0.3"}}
    assert sandbox.closed is True
    assert sandbox.reap_finished is True
    assert sb._sandbox_cache_is_populated(sb.sandbox_cache_dir(tmp_path)) is True
    assert sb._prefab_bundle_path(sb.sandbox_cache_dir(tmp_path)).is_file()

    with pytest.raises(sb.SandboxFailure, match="shut down"):
        await sandbox.run("x = 1")
    with pytest.raises(sb._WorkerGone, match="shut down"):
        await sandbox.start()

    cache_dir = await sb.prebake_cache(tmp_path)
    assert cache_dir == sb.sandbox_cache_dir(tmp_path)


def test_sandbox_main_cli_prebake_existing(tmp_path: Path) -> None:
    cache_dir = sb.sandbox_cache_dir(tmp_path)
    cache_dir.mkdir(parents=True)
    (cache_dir / ".populated").write_text("populated\n", encoding="utf-8")
    assert sb.main(["--prebake", str(tmp_path)]) == 0


def test_sandbox_module_main_entrypoint(tmp_path: Path) -> None:
    """The ``__main__`` CLI block (Docker pre-bake entry) runs main() and exits 0."""
    cache_dir = sb.sandbox_cache_dir(tmp_path)
    cache_dir.mkdir(parents=True)
    (cache_dir / ".populated").write_text("populated\n", encoding="utf-8")
    with (
        patch.object(sys, "argv", ["nextdns-mcp-sandbox", "--prebake", str(tmp_path)]),
        pytest.raises(SystemExit) as exit_info,
    ):
        runpy.run_module("nextdns_mcp.apps.generative.sandbox", run_name="__main__")
    assert exit_info.value.code == 0


@pytest.mark.asyncio
async def test_sandbox_error_cancel_and_prebake_branches(tmp_path: Path) -> None:
    sandbox = sb.DenoPyodideSandbox(cache_root=tmp_path / "fail")
    with (
        patch.object(sb, "_spawn_worker", return_value=_fake_popen()),
        patch.object(sb, "_seal_sandbox_cache", side_effect=OSError("seal failed")),
        pytest.raises(OSError, match="seal failed"),
    ):
        await sandbox.start()
    sandbox.stop()
    assert not sb._sandbox_cache_is_populated(sb.sandbox_cache_dir(tmp_path / "fail"))

    no_err = _fake_popen()
    no_err.stderr = None
    with pytest.raises(sb.SandboxFailure, match="no stderr pipe"):
        await sb._await_ready(no_err)

    eof_err = _fake_popen(stderr_bytes=b"fatal boom\n")
    with pytest.raises(sb.SandboxFailure, match="fatal boom"):
        await sb._await_ready(eof_err)

    no_in = _fake_popen()
    no_in.stdin = None
    with pytest.raises(sb._WorkerGone, match="failed to start"):
        sb._wrap_worker(no_in, lambda: None)

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[subprocess.Popen[bytes]] = loop.create_future()
    late_proc = _fake_popen()
    sb2 = sb.DenoPyodideSandbox(cache_root=tmp_path / "cancel")
    with patch.object(sb, "_spawn_deno", return_value=fut):
        task = asyncio.create_task(sb2._spawn_and_ready(tmp_path / "c", tmp_path / "s"))
        await asyncio.sleep(0)
        task.cancel()
        fut.set_result(late_proc)
        with pytest.raises(asyncio.CancelledError):
            await task
    late_proc.terminate.assert_called_once()
    assert sb2.reap_finished is True

    broken_proc = _fake_popen()
    broken_proc.stdin = _FakePipe(b"", fail_write=True)
    worker = sb._wrap_worker(broken_proc, lambda: None)
    with pytest.raises(sb._WorkerGone, match="died"):
        await sb2._exchange(worker, "id1", "code", None)

    with patch.object(sb, "_spawn_worker", side_effect=[_fake_popen(), _fake_popen()]):
        baked = await sb.prebake_cache(tmp_path / "fresh_bake")
    assert sb._sandbox_cache_is_populated(baked) is True

    sb3 = sb.DenoPyodideSandbox(cache_root=tmp_path / "fresh_bake")
    with patch.object(sb, "_spawn_worker", return_value=_fake_popen()):
        await sb3.start()
        assert sb3.has_live_worker() is True
    sb3.stop()
    assert sb3.has_live_worker() is False


@pytest.mark.asyncio
async def test_sandbox_reap_and_concurrency_edge_branches(tmp_path: Path) -> None:
    import threading

    scratch = tmp_path / "jan"
    scratch.mkdir()
    bad_entry = scratch / "nextdns-mcp-sandbox-oserr"
    bad_entry.mkdir()
    real_lstat = Path.lstat

    def flaky_lstat(self: Path) -> os.stat_result:
        if self == bad_entry:
            raise OSError("vanished")
        return real_lstat(self)

    with patch.object(Path, "lstat", flaky_lstat):
        assert sb.cleanup_orphan_sandbox_dirs(scratch) == 0

    proc = _fake_popen()
    with patch.object(sb, "_reap_process"):
        await sb._reap_process_off_loop(proc)
    with patch.object(sb, "_reap_process"):
        t = asyncio.create_task(sb._reap_process_off_loop(proc))
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    loop = asyncio.get_running_loop()
    failed_fut: asyncio.Future[subprocess.Popen[bytes]] = loop.create_future()
    failed_fut.set_exception(RuntimeError("spawn failed"))
    await sb._reap_cancelled_startup(failed_fut)

    be = sb._BoundedStderr(_FakePipe(b"1234567890" * 3 + b"\n"), limit=5)
    line = be.readline()
    assert len(line) == 5
    be2 = sb._BoundedStderr(_FakePipe(b"abcdefghijkl"), limit=5)
    be2._retain(b"ab")
    be2._retain(b"cd")
    be2._retain(b"efgh")
    assert len(be2.diagnostics) == 5

    sb_s = sb.DenoPyodideSandbox(cache_root=tmp_path / "stop_start")
    sp = _fake_popen()
    sb_s._starting_process = sp
    sb_s.stop()
    sp.terminate.assert_called_once()

    sb_w = sb.DenoPyodideSandbox(cache_root=tmp_path / "wait_reap")
    ev = threading.Event()
    sb_w._stopped_reap_done = ev
    scratch_p = tmp_path / "scratch_wait"
    scratch_p.mkdir()
    sb_w._scratch_dir = scratch_p
    timer = threading.Timer(0.01, ev.set)
    timer.start()
    sb_w.stop()
    assert not scratch_p.exists()

    sb_pub = sb.DenoPyodideSandbox(cache_root=tmp_path / "pub")
    wp = _fake_popen(stdout_bytes=b'{"id":"p1","result":{"ok":true}}\n')
    sb_pub._worker = sb._wrap_worker(wp, lambda: None)
    with patch.object(sb, "uuid4", return_value=MagicMock(hex="p1")):
        assert await sb_pub._execute("x=1", None) == {"ok": True}
    sb_pub._closed = True
    with pytest.raises(sb._WorkerGone, match="shut down"):
        await sb_pub._execute("x=1", None)

    with pytest.raises(sb._WorkerGone, match="shut down"):
        sb_pub._prepare_scratch_dir()
    sb_prev = sb.DenoPyodideSandbox(cache_root=tmp_path / "prev")
    prev_dir = tmp_path / "old_scratch"
    prev_dir.mkdir()
    sb_prev._scratch_dir = prev_dir
    created = sb_prev._prepare_scratch_dir()
    assert not prev_dir.exists()
    sb_prev._drop_scratch_dir()
    assert not created.exists()

    sb_c = sb.DenoPyodideSandbox(cache_root=tmp_path / "start_cancel")
    ready_ev = threading.Event()
    release_ev = threading.Event()

    def slow_prep() -> Path:
        ready_ev.set()
        release_ev.wait(timeout=1.0)
        d = tmp_path / "late_scratch"
        d.mkdir(exist_ok=True)
        return d

    with patch.object(sb_c, "_prepare_scratch_dir", side_effect=slow_prep):
        task = asyncio.create_task(sb_c._start())
        await asyncio.sleep(0.01)
        task.cancel()
        release_ev.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    sb_n = sb.DenoPyodideSandbox(cache_root=tmp_path / "not_owned")
    boot_w = sb._wrap_worker(_fake_popen(), lambda: None)
    sb_n._stopped_reap_done = threading.Event()
    t2 = threading.Timer(0.01, sb_n._stopped_reap_done.set)
    t2.start()
    with pytest.raises(sb._WorkerGone, match="shut down"):
        await sb_n._settle_bootstrap_teardown(boot_w)

    sb_p = sb.DenoPyodideSandbox(cache_root=tmp_path / "proc_not_owned")
    sb_p._stopped_reap_done = threading.Event()
    t3 = threading.Timer(0.01, sb_p._stopped_reap_done.set)
    t3.start()
    await sb_p._settle_process_reap(_fake_popen())

    sb_x = sb.DenoPyodideSandbox(cache_root=tmp_path / "x")
    sb_x._closed = True
    assert sb_x._submit_spawn(tmp_path, tmp_path) is None
    with pytest.raises(sb._WorkerGone, match="shut down"):
        await sb_x._spawn_and_ready(tmp_path, tmp_path)

    sb_y = sb.DenoPyodideSandbox(cache_root=tmp_path / "y")
    with patch.object(sb, "_spawn_deno", side_effect=OSError("no deno")), pytest.raises(OSError):
        sb_y._submit_spawn(tmp_path, tmp_path)
    assert sb_y.reap_finished is True

    bad_fut: asyncio.Future[subprocess.Popen[bytes]] = loop.create_future()
    bad_fut.set_exception(OSError("boom"))
    sb_y._begin_reap_locked()
    with pytest.raises(OSError, match="boom"):
        await sb_y._await_pending_spawn(bad_fut)
    assert sb_y.reap_finished is True

    with patch.object(sb, "_reap_cancelled_startup", side_effect=RuntimeError("reap boom")):
        sb_y._begin_reap_locked()
        await sb_y._reap_cancelled_startup_tracked(bad_fut)
    assert sb_y.reap_finished is True

    # _spawn_and_ready when closed between spawn return and _track_starting_process.
    sb_z = sb.DenoPyodideSandbox(cache_root=tmp_path / "z")
    z_proc = _fake_popen()
    with (
        patch.object(sb, "_spawn_worker", return_value=z_proc),
        patch.object(sb_z, "_track_starting_process", return_value=False),
        pytest.raises(sb._WorkerGone, match="shut down"),
    ):
        await sb_z._spawn_and_ready(tmp_path, tmp_path)
    assert sb_z._track_starting_process(z_proc) is True
    sb_z._closed = True
    assert sb_z._track_starting_process(z_proc) is False
    assert sb_z._register_worker(sb._wrap_worker(z_proc, lambda: None)) is False

    # _spawn_and_ready when closed between _await_ready and _register_worker.
    sb_r = sb.DenoPyodideSandbox(cache_root=tmp_path / "r")
    r_proc = _fake_popen()
    with (
        patch.object(sb, "_spawn_worker", return_value=r_proc),
        patch.object(sb_r, "_register_worker", return_value=False),
        pytest.raises(sb._WorkerGone, match="shut down"),
    ):
        await sb_r._spawn_and_ready(tmp_path, tmp_path)
    assert sb_r._register_worker(sb._wrap_worker(r_proc, lambda: None)) is True

    staging_none = tmp_path / "staging_none"
    staging_none.mkdir()
    await sb._discard_staged_cache(None, staging_none)
    assert not staging_none.exists()

    sb_l = sb.DenoPyodideSandbox(cache_root=tmp_path / "live")
    sb_l._worker = sb._wrap_worker(_fake_popen(), lambda: None)
    assert await sb_l._ensure_worker() is sb_l._worker
    sb_l.stop()

    done_proc = _fake_popen()
    done_proc.poll.return_value = 0
    sb._reap_process(done_proc)
    done_proc.terminate.assert_not_called()

    pending_fut: asyncio.Future[subprocess.Popen[bytes]] = loop.create_future()
    reap_waiter = asyncio.create_task(sb._reap_cancelled_startup(pending_fut))
    await asyncio.sleep(0)
    reap_waiter.cancel()
    await asyncio.sleep(0)
    pending_fut.set_result(_fake_popen())
    with patch.object(sb, "_reap_process"):
        await reap_waiter

    be_ready = sb._BoundedStderr(_FakePipe(b"pyodide:ready\nmore\n"))
    be_ready.ready = True
    be_ready._observe(b"more")

    bs_ok = sb._BoundedStdout(_FakePipe(b"ok\n"), limit=100, on_overflow=lambda: None)
    assert bs_ok.readline() == b"ok\n"
    bs_eof = sb._BoundedStdout(_FakePipe(b""), limit=100, on_overflow=lambda: None)
    assert bs_eof.readline() == b""
    bs_partial = sb._BoundedStdout(_FakePipe(b"123456"), limit=5, on_overflow=lambda: None)
    with pytest.raises(sb.ResultTooLarge):
        bs_partial.readline()
    bs_zero = sb._BoundedStdout(_FakePipe(b"a"), limit=-1, on_overflow=lambda: None)
    with pytest.raises(sb.ResultTooLarge):
        bs_zero.readline()
    # The deno binary resolution is faked so this spawn probe stays hermetic
    # on a host without deno on PATH; the patched Popen never runs the command.
    with (
        patch.object(subprocess, "Popen", return_value=_fake_popen()) as popen_spy,
        patch.object(sb, "_deno_binary", return_value="/usr/bin/deno"),
    ):
        sb._spawn_worker(tmp_path / "c", tmp_path / "s", False)
    popen_spy.assert_called_once()

    sb_s2 = sb.DenoPyodideSandbox(cache_root=tmp_path / "stop_scratch_wait")
    ev2 = threading.Event()
    sb_s2._stopped_reap_done = ev2
    sb_s2._worker = sb._wrap_worker(_fake_popen(), lambda: None)
    sc2 = tmp_path / "sc2"
    sc2.mkdir()
    sb_s2._scratch_dir = sc2
    with patch.object(sb_s2, "_end_reap"):
        timer2 = threading.Timer(0.01, ev2.set)
        timer2.start()
        sb_s2.stop()
    assert not sc2.exists()

    no_stdin_worker = sb._Worker(_fake_popen(), sb._BoundedStdout(_FakePipe(b""), 10, lambda: None))
    no_stdin_worker.process.stdin = None  # type: ignore[assignment]
    with pytest.raises(sb._WorkerGone, match="failed to start"):
        await sb_l._exchange(no_stdin_worker, "r", "x=1", None)

    sb_settle = sb.DenoPyodideSandbox(cache_root=tmp_path / "settle_done")
    with pytest.raises(sb._WorkerGone, match="shut down"):
        await sb_settle._settle_bootstrap_teardown(no_stdin_worker)
    await sb_settle._settle_process_reap(_fake_popen())

    sb_ready_err = sb.DenoPyodideSandbox(cache_root=tmp_path / "ready_err")
    with (
        patch.object(sb, "_spawn_worker", return_value=_fake_popen()),
        patch.object(sb, "_await_ready", side_effect=RuntimeError("ready boom")),
        pytest.raises(RuntimeError, match="ready boom"),
    ):
        await sb_ready_err._spawn_and_ready(tmp_path, tmp_path)

    started_reap = threading.Event()
    release_reap = threading.Event()

    def slow_reap(_p: Any) -> None:
        started_reap.set()
        release_reap.wait(timeout=1.0)

    with patch.object(sb, "_reap_process", side_effect=slow_reap):
        rt = asyncio.create_task(sb._reap_process_off_loop(_fake_popen()))
        await asyncio.sleep(0.01)
        rt.cancel()
        release_reap.set()
        with pytest.raises(asyncio.CancelledError):
            await rt
