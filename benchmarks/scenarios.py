"""Reproducible offline scenarios B1-B6 against mocked/simulated-transport
seams: the budget gate's numbers must not depend on a live account or its
state, so nothing here touches the real API.

Each scenario returns a common result dictionary plus named ``subscenarios``
whose timing, loop-ticker, RSS, tracemalloc, and structural counters are
aggregated by ``benchmarks.harness.RoundMeasurer``. Module and symbol lookups
go through small adapters so moving modules in Phases 1-3 stay maintainable.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import gzip
import importlib
import inspect
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Generator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol
from unittest import mock

import httpx

os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")

B1_COLD_ROUND_CAP = 3
B1_BURST_SIZE = 4
B4_SYNC_BATCH_REPS = 10
BENCH_PROFILE_ID = "abc123"
BENCH_BASE_URL = "https://api.nextdns.io"

_INHERIT_KEYS = (
    "median_ms",
    "median_us",
    "p95_ms",
    "min_ms",
    "mean_ms",
    "max_loop_delay_ms",
    "p95_loop_delay_ms",
    "rss",
    "peak_rss_kb",
    "ru_maxrss_kb",
    "tracemalloc_allocated_bytes",
    "counters",
    "rounds_actual",
)

_B1_CODE = 'with PrefabApp() as app:\n    with Column(gap=4):\n        Text("Benchmark card")\n'
_PROFILE_APP: Any = None
_PROFILE_TOOLS: list[Any] | None = None


class MeasurerProtocol(Protocol):
    rounds: int
    warmup: int

    async def measure(
        self,
        name: str,
        # The harness's RoundMeasurer accepts sync or async round functions
        # (_invoke_round awaits when awaitable), so the protocol admits Any.
        run_once: Callable[[int, bool], Any],
        **kwargs: Any,
    ) -> dict[str, Any]: ...


# ---------------------------------------------------------------------------
# Shared adapters
# ---------------------------------------------------------------------------


def _import_any(candidates: Sequence[str]) -> ModuleType:
    last_error: ModuleNotFoundError | None = None
    for name in candidates:
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
            last_error = exc
    if last_error is not None:
        raise last_error
    raise ModuleNotFoundError(f"no candidate modules supplied: {list(candidates)}")


def _optional_import(candidates: Sequence[str]) -> ModuleType | None:
    try:
        return _import_any(candidates)
    except ModuleNotFoundError:
        return None


def _attr_any(obj: Any, names: Sequence[str], default: Any = None) -> Any:
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


@dataclass
class _BoundRequest:
    """Stands in for FastMCP's request context so the resource resolvers bind."""

    lifespan_context: dict[str, Any]


@contextlib.contextmanager
def _serving_owner(owner: Any) -> Generator[None, None, None]:
    """Publish one owner as the serving server's resource for the block.

    The state resolvers read owners from the request's ``ServerResources``
    (ADR 0004), so a benchmark driving the tool functions directly binds the
    way a server lifespan does: the owner rides on a ``ServerResources``
    published through FastMCP's request context, and the binding is withdrawn
    on exit.
    """
    resources_mod = _import_any(("nextdns_mcp.resources",))
    config_mod = _import_any(("nextdns_mcp.config",))
    dependencies = _import_any(("fastmcp.server.dependencies",))
    resources = resources_mod.ServerResources(api_client=owner)
    bound = _BoundRequest({config_mod.RESOURCES_LIFESPAN_KEY: resources})
    token = dependencies.fastmcp_request_ctx.set(bound)
    try:
        yield
    finally:
        dependencies.fastmcp_request_ctx.reset(token)


def _base_environ() -> dict[str, str]:
    return {
        "NEXTDNS_API_KEY": "bench-api-key-0123456789",
        "NEXTDNS_READABLE_PROFILES": "ALL",
        "NEXTDNS_WRITABLE_PROFILES": "ALL",
        "NEXTDNS_PROTECTED_PROFILES": "",
        "NEXTDNS_READ_ONLY": "false",
        "NEXTDNS_DEFAULT_PROFILE": BENCH_PROFILE_ID,
        "NEXTDNS_GENERATIVE_UI": "off",
    }


def _make_server_config(environ: dict[str, str], generative_ui: bool = False) -> Any:
    cfg_cls = _attr_any(_import_any(("nextdns_mcp.config",)), ("ServerConfig",))
    try:
        return cfg_cls(environ, generative_ui)
    except TypeError:
        with mock.patch.dict(os.environ, environ, clear=False):
            return cfg_cls.from_env(generative_ui_enabled=generative_ui)


def _build_mcp_server(environ: dict[str, str] | None = None) -> Any:
    server_mod = _import_any(("nextdns_mcp.server", "nextdns_mcp.server_factory"))
    build_fn = _attr_any(server_mod, ("build_mcp_server",))
    cfg = _make_server_config(environ or _base_environ(), generative_ui=False)
    return build_fn(cfg)


def _spec_routes() -> list[Any]:
    routes_mod = _import_any(("nextdns_mcp.spec.loader", "nextdns_mcp.spec_routes"))
    return list(_attr_any(routes_mod, ("spec_routes",))())


def _route_by_operation(operation_id: str) -> Any:
    for route in _spec_routes():
        if str(getattr(route, "operation_id", "")) == operation_id:
            return route
    raise KeyError(f"OpenAPI operationId {operation_id!r} not found in spec routes")


def _spec_tool_cls() -> Any:
    mod = _import_any(("nextdns_mcp.spec_tools", "nextdns_mcp.spec.tools"))
    return _attr_any(mod, ("SpecApiTool",))


def _make_spec_tool(operation_id: str, transport: Callable[..., Any] | None = None) -> Any:
    cls = _spec_tool_cls()
    route = _route_by_operation(operation_id)
    if transport is None:
        return cls(route)
    return cls(route, transport=transport)


def _renderer_uri() -> str:
    mod = _import_any(("nextdns_mcp.apps.renderer",))
    return str(_attr_any(mod, ("canonical_renderer_uri",))())


def _skip(name: str, reason: str, rounds: int, iterations: int = 1) -> dict[str, Any]:
    return {
        "name": name,
        "skipped": True,
        "skip_reason": reason,
        "iterations_per_round": iterations,
        "warmup_actual": 0,
        "rounds_requested": rounds,
        "rounds_actual": 0,
        "median_ms": None,
        "median_us": None,
        "p95_ms": None,
        "min_ms": None,
        "mean_ms": None,
        "max_loop_delay_ms": None,
        "p95_loop_delay_ms": None,
        "rss": {},
        "peak_rss_kb": None,
        "ru_maxrss_kb": None,
        "tracemalloc_allocated_bytes": None,
        "counters": {},
        "extra": {},
    }


def _wrap_scenario(
    sid: str,
    name: str,
    description: str,
    primary: str,
    subscenarios: dict[str, dict[str, Any]],
    diagnostics: dict[str, Any] | None = None,
    rounds_requested: int = 30,
) -> dict[str, Any]:
    active = [sub for sub in subscenarios.values() if not sub.get("skipped")]
    primary_sub = subscenarios.get(primary)
    if primary_sub is None or primary_sub.get("skipped"):
        primary_sub = active[0] if active else {}
    chosen_name = primary_sub.get("name") if primary_sub else None
    result: dict[str, Any] = {
        "scenario_id": sid,
        "name": name,
        "description": description,
        "primary_subscenario": chosen_name,
        "skipped": not active,
        "skip_reason": None if active else "all subscenarios skipped",
        "rounds_requested": rounds_requested,
        "rounds_actual": 0,
        "subscenarios": subscenarios,
        "diagnostics": diagnostics or {},
    }
    for key in _INHERIT_KEYS:
        result[key] = primary_sub.get(key) if primary_sub else None
    if not active:
        reasons = [str(s.get("skip_reason")) for s in subscenarios.values() if s.get("skip_reason")]
        result["skip_reason"] = "; ".join(dict.fromkeys(reasons)) or "all subscenarios skipped"
    return result


def failed_scenario(sid: str, message: str) -> dict[str, Any]:
    return {
        "scenario_id": sid,
        "name": sid,
        "failed": True,
        "error": message,
        "skipped": False,
        "skip_reason": None,
        "median_ms": None,
        "p95_ms": None,
        "min_ms": None,
        "median_us": None,
        "rounds_actual": 0,
        "subscenarios": {},
        "counters": {},
    }


def scenario_runners() -> dict[str, Callable[[MeasurerProtocol, float], Awaitable[dict[str, Any]]]]:
    return {"B1": run_b1, "B2": run_b2, "B3": run_b3, "B4": run_b4, "B5": run_b5, "B6": run_b6}


# ---------------------------------------------------------------------------
# B1: Generative UI sandbox render latency
# ---------------------------------------------------------------------------


def _count_deno_processes() -> int:
    proc = Path("/proc")
    if not proc.is_dir():
        return 0
    total = 0
    for entry in os.scandir(proc):
        if not entry.name.isdigit():
            continue
        try:
            cmdline = Path(f"/proc/{entry.name}/cmdline").read_bytes()
        except OSError:
            continue
        if b"runner.js" in cmdline and b"deno" in cmdline:
            total += 1
    return total


def _count_tmp_dirs(root: Path, prefix: str) -> int:
    if not root.is_dir():
        return 0
    return sum(1 for p in root.iterdir() if p.name.startswith(prefix) and p.is_dir())


_NET_TABLES = ("tcp", "tcp6", "udp", "udp6")
_SOCKET_FD_PREFIX = "socket:["


def _socket_inodes(pid: int) -> set[int]:
    """Return the socket inodes behind ``pid``'s open file descriptors.

    An empty set means the process is gone or unreadable, which callers treat
    as "stop watching" rather than an error.
    """
    fd_dir = Path(f"/proc/{pid}/fd")
    inodes: set[int] = set()
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return inodes
    for name in names:
        try:
            target = os.readlink(fd_dir / name)
        except OSError:
            continue
        if target.startswith(_SOCKET_FD_PREFIX):
            try:
                inodes.add(int(target[len(_SOCKET_FD_PREFIX) : -1]))
            except ValueError:
                continue
    return inodes


def _is_outbound_entry(fields: list[str], table: str) -> bool:
    """Whether one net-table row is an outbound connection: remote endpoint set, not listening."""
    if fields[2].replace(":", "").strip("0") == "":
        return False
    return not (table.startswith("tcp") and fields[3] == "0A")


def _outbound_socket_inodes(inodes: set[int]) -> set[int]:
    """Return the subset of ``inodes`` holding an outbound, non-listening connection.

    Socket inodes are matched against the namespace ``tcp``/``tcp6``/``udp``/
    ``udp6`` tables: an all-zero remote address (which covers every listening
    TCP socket and every unconnected UDP socket) is not outbound, and any other
    entry whose inode belongs to the watched process is an outbound connection
    that process opened.
    """
    outbound: set[int] = set()
    if not inodes:
        return outbound
    for table in _NET_TABLES:
        try:
            text = Path(f"/proc/self/net/{table}").read_text(encoding="ascii", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            fields = line.split()
            if len(fields) < 10:
                continue
            try:
                inode = int(fields[9])
            except ValueError:
                continue
            if inode in inodes and _is_outbound_entry(fields, table):
                outbound.add(inode)
    return outbound


class _ColdRenderNetProbe:
    """Watches one cold-render round's Deno worker for network access.

    ``DenoPyodideSandbox`` spawns each render worker through ``subprocess.Popen``
    (off the event loop, in the default executor), so this probe wraps
    ``subprocess.Popen`` for the duration of one measured round and inspects
    every spawn. The deterministic enforcement is the ``--allow-net`` flag
    count: a render against the sealed cache is granted ``--cached-only`` and
    no network permission, and Deno blocks every network syscall unless
    ``--allow-net`` is granted, so verifying ``allow_net_flag_count == 0`` on
    every spawned command proves hermetic network denial for the worker's
    whole lifetime. The ``/proc`` watcher is only a supplement: it samples the
    worker's ``/proc/<pid>/fd`` socket descriptors against the namespace
    ``tcp``/``tcp6``/``udp``/``udp6`` tables every 5 ms while the render runs,
    catching outbound sockets that are live at a sample instant; a socket
    opened and closed between two samples can go unobserved. A worker that
    exits before a poll notices is not an error: the watcher simply stops when
    ``/proc/<pid>`` disappears.
    """

    def __init__(self, interval_s: float = 0.005) -> None:
        self._interval_s = interval_s
        self.allow_net_flags = 0
        self._outbound_inodes: set[int] = set()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    @contextlib.contextmanager
    def install(self) -> Generator[None, None, None]:
        real_popen = subprocess.Popen

        def spy(*args: Any, **kwargs: Any) -> Any:
            cmd = args[0] if args else kwargs.get("args")
            if isinstance(cmd, (list, tuple)):
                self.allow_net_flags += sum(1 for arg in cmd if isinstance(arg, str) and arg.startswith("--allow-net"))
            process = real_popen(*args, **kwargs)
            watcher = threading.Thread(target=self._watch, args=(process.pid,), daemon=True)
            self._threads.append(watcher)
            watcher.start()
            return process

        with mock.patch("subprocess.Popen", new=spy):
            yield

    def _watch(self, pid: int) -> None:
        # Best-effort sampling only (see class docstring): sockets opened and
        # closed between two samples are invisible here; the deterministic
        # hermetic-denial guarantee is allow_net_flag_count == 0 per spawn.
        while not self._stop.is_set():
            if not os.path.isdir(f"/proc/{pid}"):
                break
            inodes = _socket_inodes(pid)
            if inodes:
                self._outbound_inodes |= _outbound_socket_inodes(inodes)
            self._stop.wait(self._interval_s)

    def collect(self) -> tuple[int, int]:
        """Stop every watcher thread and return ``(outbound_sockets, allow_net_flags)``."""
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads.clear()
        return len(self._outbound_inodes), self.allow_net_flags


class _ProcessSampler:
    def __init__(self, interval_s: float = 0.005) -> None:
        self.interval_s = interval_s
        self.peak = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.peak = max(self.peak, _count_deno_processes())
            self._stop.wait(self.interval_s)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _ready_workers_count(provider: Any) -> int:
    ready = _attr_any(provider, ("ready_workers", "_ready_workers"), default=None)
    return len(ready) if ready is not None else 0


async def _wait_pool_ready(provider: Any, deadline_s: float = 90.0) -> None:
    deadline = time.monotonic() + deadline_s
    while _ready_workers_count(provider) < 1:
        if time.monotonic() > deadline:
            raise TimeoutError("sandbox worker pool did not produce a ready worker in time")
        await asyncio.sleep(0.05)


def _sandbox_runner(provider: Any) -> Callable[[str, Any], Awaitable[Any]]:
    fn = _attr_any(provider, ("run_in_sandbox", "_run_in_sandbox"), default=None)
    if fn is None:
        raise AttributeError("provider has no run_in_sandbox adapter")
    return fn


def _b1_sandbox_types() -> tuple[Any, str, Any, Any]:
    sb_mod = _import_any(("nextdns_mcp.generative_sandbox", "nextdns_mcp.apps.generative.sandbox"))
    sandbox_cls = _attr_any(sb_mod, ("DenoPyodideSandbox",))
    gen_mod = _import_any(("nextdns_mcp.generative", "nextdns_mcp.apps.generative.provider"))
    prelude = _attr_any(gen_mod, ("SANDBOX_PRELUDE",), default=None)
    if prelude is None:
        comp_mod = _import_any(("nextdns_mcp.apps.generative.components",))
        prelude = _attr_any(comp_mod, ("SANDBOX_PRELUDE",))
    provider_cls = _attr_any(gen_mod, ("PrefabGenerativeUI",), default=None)
    if provider_cls is None:
        provider_cls = _attr_any(_import_any(("nextdns_mcp.apps.generative",)), ("PrefabGenerativeUI",))
    return sandbox_cls, str(prelude), provider_cls, gen_mod


def _validate_tree_adapter() -> Callable[[Any], Any] | None:
    mod = _optional_import(("nextdns_mcp.generative_validation", "nextdns_mcp.apps.generative.validator"))
    if mod is None:
        return None
    return _attr_any(mod, ("validate_generated_tree",), default=None)


class _StubSandboxWorker:
    """Subprocess-free worker double exercising the real provider pool lifecycle."""

    def __init__(self) -> None:
        self.closed = False
        self.reap_finished = True

    async def start(self) -> None:
        self.closed = False
        self.reap_finished = False

    def has_live_worker(self) -> bool:
        return not self.closed

    async def run(self, code: str, data: Any = None, **kwargs: Any) -> dict[str, Any]:
        self.closed = True
        self.reap_finished = True
        return {
            "$prefab": {"version": "0.3"},
            "view": {"type": "Column", "children": [{"type": "Text", "content": "ok"}]},
        }

    def stop(self) -> None:
        self.closed = True
        self.reap_finished = True


async def _b1_cold_subscenario(
    measurer: MeasurerProtocol, sandbox_cls: Any, full_code: str, env_patch: dict[str, str]
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        bootstrap = sandbox_cls()
        await asyncio.wait_for(bootstrap.run(full_code), timeout=120.0)
    except Exception as exc:
        return None, f"sandbox cache bootstrap/render unavailable: {type(exc).__name__}: {exc}"

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        probe = _ColdRenderNetProbe()
        try:
            with probe.install():
                worker = sandbox_cls()
                t0 = time.perf_counter()
                await worker.start()
                t1 = time.perf_counter()
                wire = await worker.run(full_code)
                t2 = time.perf_counter()
        finally:
            # collect() runs even when start()/run() raises or the round is
            # cancelled, so self._stop is always set and every watcher thread
            # is joined instead of leaking into later scenarios.
            outbound_sockets, allow_net_flags = probe.collect()

        def after() -> dict[str, Any]:
            size = len(json.dumps(wire, separators=(",", ":")).encode("utf-8"))
            return {"counters": {"payload_bytes": size}, "extra": {"wire_bytes": size}}

        return {
            "extra": {
                "worker_start_ms": (t1 - t0) * 1000.0,
                "exec_and_reap_ms": (t2 - t1) * 1000.0,
                "outbound_network_sockets": float(outbound_sockets),
                "allow_net_flag_count": float(allow_net_flags),
            },
            "after": after,
        }

    with mock.patch.dict(os.environ, env_patch, clear=False):
        sub = await measurer.measure(
            "cold_worker_render",
            run_once,
            iterations_per_round=1,
            max_rounds=B1_COLD_ROUND_CAP,
            warmup_rounds=1,
            tracemalloc_passes=0,
        )
    return sub, None


async def _b1_pool_ready_subscenario(measurer: MeasurerProtocol, provider: Any, full_code: str) -> dict[str, Any]:
    validate_fn = _validate_tree_adapter()
    sandbox_run = _sandbox_runner(provider)
    state: dict[str, float] = {"refill_wait_ms": 0.0}

    async def before(_idx: int, _warm: bool) -> None:
        t0 = time.perf_counter()
        await _wait_pool_ready(provider)
        state["refill_wait_ms"] = (time.perf_counter() - t0) * 1000.0

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        app = await sandbox_run(full_code, None)

        def after() -> dict[str, Any]:
            wire = app.to_json() if hasattr(app, "to_json") else app
            size = len(json.dumps(wire, separators=(",", ":")).encode("utf-8"))
            v_ms = _time_validate(validate_fn, app)
            return {
                "counters": {"payload_bytes": size},
                "extra": {
                    "pool_refill_wait_ms": state["refill_wait_ms"],
                    "validate_generated_tree_ms": v_ms,
                    "wire_bytes": size,
                },
            }

        return {"after": after}

    return await measurer.measure(
        "pool_ready_render",
        run_once,
        iterations_per_round=1,
        max_rounds=B1_COLD_ROUND_CAP,
        warmup_rounds=1,
        tracemalloc_passes=1,
        min_loop_window_s=0.0,
        before=before,
    )


def _time_validate(validate_fn: Callable[[Any], Any] | None, app: Any) -> float:
    if validate_fn is None:
        return 0.0
    t0 = time.perf_counter()
    validate_fn(app)
    return (time.perf_counter() - t0) * 1000.0


async def _b1_burst_subscenario(
    measurer: MeasurerProtocol, provider_cls: Any, full_code: str, env_patch: dict[str, str]
) -> dict[str, Any]:
    """Four concurrent ``generate_prefab_ui`` calls through one real provider pool.

    The provider's pool (``WORKER_POOL_SIZE`` warm workers) plus its concurrency
    semaphore (``MAX_CONCURRENT_SANDBOXES``) bound live Deno processes at
    pool + semaphore; the process sampler verifies that bound on ``/proc`` rather
    than trusting the constants, and every call travels the real tool path
    (validation, checkout, execute, discard, pool refill).
    """
    box: dict[str, _ProcessSampler] = {}

    def before(_idx: int, _warm: bool) -> None:
        sampler = _ProcessSampler()
        sampler.start()
        box["sampler"] = sampler

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        # The sampler daemon thread ``before`` started is stopped by ``after``
        # on the happy path. A failure anywhere in the body below would skip
        # ``after`` and leak the thread - still polling /proc on its interval -
        # into B2-B6, so the failure path stops it before re-raising.
        try:
            provider = provider_cls()
            async with provider.lifespan():
                tools = {str(tool.name): tool for tool in await provider.list_tools()}
                gen_tool = tools["generate_prefab_ui"]
                results = await asyncio.gather(*(gen_tool.run({"code": _B1_CODE}) for _ in range(B1_BURST_SIZE)))

                def after() -> dict[str, Any]:
                    sampler = box["sampler"]
                    sampler.stop()
                    size = sum(
                        len(json.dumps(r.structured_content, separators=(",", ":")).encode("utf-8"))
                        for r in results
                        if getattr(r, "structured_content", None) is not None
                    )
                    return {
                        "counters": {"payload_bytes": size},
                        "extra": {"peak_deno_processes": sampler.peak},
                    }

                def verify() -> None:
                    bad = [r for r in results if getattr(r, "is_error", False)]
                    if bad:
                        raise AssertionError(f"burst generate_prefab_ui call failed: {bad[0].structured_content}")

                return {"after": after, "verify": verify}
        except BaseException:
            sampler = box.get("sampler")
            if sampler is not None:
                sampler.stop()
            raise

    with mock.patch.dict(os.environ, env_patch, clear=False):
        sub = await measurer.measure(
            "burst_4_concurrent_cold",
            run_once,
            iterations_per_round=B1_BURST_SIZE,
            max_rounds=1,
            warmup_rounds=0,
            tracemalloc_passes=0,
            min_loop_window_s=0.0,
            before=before,
        )
    sub["concurrency"] = B1_BURST_SIZE
    return sub


async def _b1_mocked_pool(measurer: MeasurerProtocol, provider_cls: Any, full_code: str) -> dict[str, Any]:
    provider = provider_cls()
    async with contextlib.AsyncExitStack() as stack:
        stack.enter_context(mock.patch.object(provider, "_new_worker", new=lambda: _StubSandboxWorker()))
        await stack.enter_async_context(provider.lifespan())
        await _wait_pool_ready(provider, deadline_s=10.0)
        sandbox_run = _sandbox_runner(provider)

        async def before(_idx: int, _warm: bool) -> None:
            await _wait_pool_ready(provider, deadline_s=5.0)

        async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
            app = await sandbox_run(full_code, None)

            def after() -> dict[str, Any]:
                wire = app.to_json() if hasattr(app, "to_json") else {}
                return {"counters": {"payload_bytes": len(json.dumps(wire).encode("utf-8"))}}

            return {"after": after}

        sub = await measurer.measure(
            "mocked_pool_diagnostics",
            run_once,
            iterations_per_round=1,
            warmup_rounds=2,
            tracemalloc_passes=3,
            before=before,
        )
        sub["pool_size"] = _attr_any(provider, ("pool_size", "_pool_size"), default=None)
        return sub


async def run_b1(measurer: MeasurerProtocol, _csv_mb: float) -> dict[str, Any]:
    sandbox_cls, prelude, provider_cls, gen_mod = _b1_sandbox_types()
    full_code = f"{prelude}\n{_B1_CODE}" if prelude else _B1_CODE
    env_patch = {**_base_environ(), "NEXTDNS_GENERATIVE_UI": "on", "NEXTDNS_READ_ONLY": "false"}
    tmp_root = Path(tempfile.gettempdir())
    tmp_prefix = "nextdns-mcp-sandbox-"
    tmp_before = _count_tmp_dirs(tmp_root, tmp_prefix)
    deno_path = shutil.which("deno")

    diagnostics: dict[str, Any] = {
        "deno_path": deno_path,
        "worker_pool_size_const": _attr_any(gen_mod, ("WORKER_POOL_SIZE",), default=None),
        "max_concurrent_sandboxes_const": _attr_any(gen_mod, ("MAX_CONCURRENT_SANDBOXES",), default=None),
        "tmp_sandbox_dirs_before": tmp_before,
    }
    subscenarios: dict[str, dict[str, Any]] = {}

    if deno_path is None:
        reason = "deno binary not found on PATH"
        diagnostics["sandbox_available"] = False
        subscenarios["cold_worker_render"] = _skip("cold_worker_render", reason, measurer.rounds)
        subscenarios["pool_ready_render"] = _skip("pool_ready_render", reason, measurer.rounds)
        subscenarios["burst_4_concurrent_cold"] = _skip("burst_4_concurrent_cold", reason, 1, B1_BURST_SIZE)
    else:
        cold_sub, cold_reason = await _b1_cold_subscenario(measurer, sandbox_cls, full_code, env_patch)
        if cold_reason is not None or cold_sub is None:
            reason = cold_reason or "cold render unavailable"
            diagnostics["sandbox_available"] = False
            diagnostics["sandbox_skip_reason"] = reason
            subscenarios["cold_worker_render"] = _skip("cold_worker_render", reason, measurer.rounds)
            subscenarios["pool_ready_render"] = _skip("pool_ready_render", reason, measurer.rounds)
            subscenarios["burst_4_concurrent_cold"] = _skip("burst_4_concurrent_cold", reason, 1, B1_BURST_SIZE)
        else:
            diagnostics["sandbox_available"] = True
            subscenarios["cold_worker_render"] = cold_sub
            provider = provider_cls()
            async with provider.lifespan():
                subscenarios["pool_ready_render"] = await _b1_pool_ready_subscenario(measurer, provider, full_code)
            subscenarios["burst_4_concurrent_cold"] = await _b1_burst_subscenario(
                measurer, provider_cls, full_code, env_patch
            )

    subscenarios["mocked_pool_diagnostics"] = await _b1_mocked_pool(measurer, provider_cls, full_code)
    diagnostics["tmp_sandbox_dirs_after"] = _count_tmp_dirs(tmp_root, tmp_prefix)
    diagnostics["tmp_sandbox_dirs_delta"] = diagnostics["tmp_sandbox_dirs_after"] - tmp_before

    return _wrap_scenario(
        "B1",
        "Generative UI sandbox render latency",
        "Cold worker on sealed cache, pre-warmed pool hit, burst of 4, and stubbed pool overhead.",
        "cold_worker_render",
        subscenarios,
        diagnostics,
        measurer.rounds,
    )


# ---------------------------------------------------------------------------
# B2: Bundled renderer HTTP resources/read via Starlette ASGI + in-process read
# ---------------------------------------------------------------------------


async def _rpc_read_raw(
    client: httpx.AsyncClient, headers: dict[str, str], uri: str, encoding: str
) -> tuple[int, str | None, bytes]:
    payload = {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": uri}}
    req_headers = {**headers, "Accept-Encoding": encoding}
    async with client.stream("POST", "/mcp", json=payload, headers=req_headers) as resp:
        chunks = [chunk async for chunk in resp.aiter_raw()]
        encoding_header: str | None = resp.headers.get("content-encoding")
        return resp.status_code, encoding_header, b"".join(chunks)


async def _mcp_session_headers(client: httpx.AsyncClient) -> dict[str, str]:
    init = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "nextdns-bench", "version": "1"},
            },
        },
        headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
    )
    if init.status_code != 200:
        raise RuntimeError(f"MCP initialize failed with HTTP {init.status_code}: {init.text[:200]}")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    session_id: str | None = init.headers.get("mcp-session-id")
    if session_id:
        headers["mcp-session-id"] = session_id
    note = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=headers,
    )
    if note.status_code not in (200, 202, 204):
        raise RuntimeError(f"notifications/initialized failed with HTTP {note.status_code}")
    return headers


async def _b2_http_sub(
    measurer: MeasurerProtocol,
    client: httpx.AsyncClient,
    headers: dict[str, str],
    uri: str,
    encoding: str,
    identity_ref: list[bytes],
    mode: str,
    renderer_uri_count: int | None = None,
) -> dict[str, Any]:
    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        status, ce, raw = await _rpc_read_raw(client, headers, uri, encoding)
        if mode == "identity" and not identity_ref:
            identity_ref.append(raw)

        def after() -> dict[str, Any]:
            extra: dict[str, float] = {
                "wire_bytes": float(len(raw)),
                "is_gzip_encoded": float(1 if ce == "gzip" else 0),
            }
            if renderer_uri_count is not None:
                extra["nextdns_renderer_uri_count"] = float(renderer_uri_count)
            return {"counters": {"payload_bytes": len(raw)}, "extra": extra}

        def verify() -> None:
            _verify_renderer_response(mode, status, ce, raw, identity_ref)

        return {"after": after, "verify": verify}

    sub = await measurer.measure(encoding, run_once, iterations_per_round=1, warmup_rounds=2, tracemalloc_passes=2)
    sub["uncompressed_identity_verified"] = mode in ("identity", "gzip_q0")
    return sub


def _verify_renderer_response(mode: str, status: int, ce: str | None, raw: bytes, identity_ref: list[bytes]) -> None:
    if status != 200:
        raise AssertionError(f"B2 renderer HTTP read returned status {status}: {raw[:200]!r}")
    if mode == "identity" and ce not in (None, "identity"):
        raise AssertionError(f"identity Accept-Encoding returned content-encoding {ce!r}")
    if mode == "gzip":
        if ce != "gzip":
            raise AssertionError(f"gzip Accept-Encoding expected content-encoding gzip, got {ce!r}")
        if identity_ref and gzip.decompress(raw) != identity_ref[0]:
            raise AssertionError("gzip body does not decompress byte-identically to identity JSON-RPC body")
    if mode == "gzip_q0":
        if ce not in (None, "identity"):
            raise AssertionError(f"gzip;q=0 must return uncompressed identity, got content-encoding {ce!r}")
        if identity_ref and raw != identity_ref[0]:
            raise AssertionError("gzip;q=0 body is not byte-identical to uncompressed identity body")


async def _in_process_resource_sub(measurer: MeasurerProtocol, server: Any, uri: str) -> dict[str, Any]:
    read_fn = _attr_any(server, ("read_resource",))

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        res = await read_fn(uri)

        def after() -> dict[str, Any]:
            contents = getattr(res, "contents", None) or []
            text = getattr(contents[0], "content", "") if contents else ""
            byte_len = len(text.encode("utf-8")) if isinstance(text, str) else len(text or b"")
            has_csp_meta = '<meta http-equiv="Content-Security-Policy"' in (text if isinstance(text, str) else "")
            return {
                "counters": {"payload_bytes": byte_len},
                "extra": {
                    "resource_chars": len(text) if isinstance(text, str) else 0,
                    "csp_meta_present": int(has_csp_meta),
                },
            }

        return {"after": after}

    return await measurer.measure(
        "in_process_read_resource", run_once, iterations_per_round=1, warmup_rounds=2, tracemalloc_passes=3
    )


async def run_b2(measurer: MeasurerProtocol, _csv_mb: float) -> dict[str, Any]:
    uri = _renderer_uri()
    server = _build_mcp_server()
    app = server.http_app()
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(app.router.lifespan_context(app))
        client = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")
        )
        headers = await _mcp_session_headers(client)
        list_resp = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}}, headers=headers
        )
        resources = list_resp.json().get("result", {}).get("resources", [])
        resource_uris = [item.get("uri") for item in resources]
        nextdns_uris = [u for u in resource_uris if isinstance(u, str) and u.startswith("ui://nextdns/")]

        identity_ref: list[bytes] = []
        # Budget requires exactly one canonical renderer URI in resources/list:
        # the count must be 1 iff ``uri`` appears exactly once AND no other
        # ``ui://nextdns/`` URIs are listed. When the canonical uri appears
        # exactly once, report the full nextdns count (extras or a duplicate
        # then fail the budget); otherwise report the canonical uri's own count
        # (0 when absent, >=2 when duplicated).
        canonical_uri_count = resource_uris.count(uri)
        renderer_uri_count = len(nextdns_uris) if canonical_uri_count == 1 else canonical_uri_count
        subs = {
            "http_identity": await _b2_http_sub(
                measurer, client, headers, uri, "identity", identity_ref, "identity", renderer_uri_count
            ),
            "http_gzip": await _b2_http_sub(
                measurer, client, headers, uri, "gzip", identity_ref, "gzip", renderer_uri_count
            ),
            "http_gzip_q0": await _b2_http_sub(
                measurer, client, headers, uri, "gzip;q=0", identity_ref, "gzip_q0", renderer_uri_count
            ),
            "in_process_read_resource": await _in_process_resource_sub(measurer, server, uri),
        }

    diagnostics = {
        "renderer_uri": uri,
        "resources_list_uris": resource_uris,
        "nextdns_renderer_uri_count": len(nextdns_uris),
        "identity_wire_bytes": len(identity_ref[0]) if identity_ref else None,
        "uncompressed_identity_verified": True,
    }
    return _wrap_scenario(
        "B2",
        "Bundled renderer HTTP resources/read and in-process read_resource",
        "Starlette ASGI via httpx.ASGITransport with lifespan; identity, gzip, gzip;q=0 and read_resource.",
        "http_gzip",
        subs,
        diagnostics,
        measurer.rounds,
    )


# ---------------------------------------------------------------------------
# B3: SpecApiTool.run bulk validation + serialization on mocked transport
# ---------------------------------------------------------------------------


def _denylist_items(count: int) -> list[dict[str, Any]]:
    return [{"id": f"blocked-{i}.example.com", "active": True} for i in range(count)]


def _make_b3_transport(state: dict[str, int], known_body_bytes: int) -> Callable[..., Awaitable[dict[str, Any]]]:
    def mock_transport(
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | str | None = None,
        **kwargs: Any,
    ) -> Awaitable[dict[str, Any]]:
        state["requests"] += 1
        if content is not None:
            state["content_calls"] += 1
            size = len(content.encode("utf-8")) if isinstance(content, str) else len(content)
        elif json_body is not None:
            state["json_body_calls"] += 1
            size = known_body_bytes
        else:
            size = 0
        state["upstream_bytes"] += size
        fut = asyncio.get_running_loop().create_future()
        fut.set_result({"success": True})
        return fut

    return mock_transport


async def _b3_spec_sub(
    measurer: MeasurerProtocol,
    operation_id: str,
    args: dict[str, Any],
    label: str,
) -> dict[str, Any]:
    state = {"requests": 0, "upstream_bytes": 0, "json_body_calls": 0, "content_calls": 0}
    body_items = args.get("body")
    known_size = len(json.dumps(body_items, separators=(",", ":")).encode("utf-8")) if body_items is not None else 0
    tool = _make_spec_tool(operation_id, transport=_make_b3_transport(state, known_size))

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        r0, b0 = state["requests"], state["upstream_bytes"]
        jc0, cc0 = state["json_body_calls"], state["content_calls"]
        res = await tool.run(dict(args))

        def after() -> dict[str, Any]:
            req_delta = state["requests"] - r0
            byte_delta = state["upstream_bytes"] - b0
            return {
                "counters": {"upstream_request_count": req_delta, "payload_bytes": byte_delta},
                "extra": {
                    "upstream_request_body_bytes": byte_delta / max(1, req_delta),
                    "json_body_kwarg_count": state["json_body_calls"] - jc0,
                    "content_kwarg_count": state["content_calls"] - cc0,
                    "is_error": int(bool(getattr(res, "is_error", False))),
                },
            }

        def verify() -> None:
            if getattr(res, "is_error", False):
                raise AssertionError(f"{operation_id} benchmark call returned is_error=True: {res.structured_content}")

        return {"after": after, "verify": verify}

    sub = await measurer.measure(label, run_once, iterations_per_round=1, warmup_rounds=2, tracemalloc_passes=2)
    sub["input_argument_items"] = len(body_items) if body_items is not None else 0
    iter_calls = await _count_iter_errors_once(tool, dict(args))
    sub["counters"]["jsonschema_iter_errors_count"] = iter_calls
    sub["extra"]["jsonschema_iter_errors_per_call"] = float(iter_calls)
    # The budget gate judges counters.*/extra.* rows strictly on the per-round
    # extrema maps and never falls back to the aggregates: a key that exists
    # only in counters/extra fails closed. Record the single post-measurement
    # count as both endpoints (min == max) so the row is judged, not left
    # undemonstrated.
    sub["counters_min"]["jsonschema_iter_errors_count"] = iter_calls
    sub["counters_max"]["jsonschema_iter_errors_count"] = iter_calls
    sub["extra_min"]["jsonschema_iter_errors_per_call"] = float(iter_calls)
    sub["extra_max"]["jsonschema_iter_errors_per_call"] = float(iter_calls)
    return sub


async def _count_iter_errors_once(tool: Any, args: dict[str, Any]) -> int:
    with contextlib.ExitStack() as stack:
        counter = [0]
        try:
            import jsonschema
        except ImportError:
            return 0
        real = jsonschema.Draft202012Validator.iter_errors

        def iter_errors(self_validator: Any, *a: Any, **kw: Any) -> Any:
            counter[0] += 1
            yield from real(self_validator, *a, **kw)

        stack.enter_context(mock.patch.object(jsonschema.Draft202012Validator, "iter_errors", new=iter_errors))
        await tool.run(args)
        return counter[0]


async def run_b3(measurer: MeasurerProtocol, _csv_mb: float) -> dict[str, Any]:
    env = {**_base_environ(), "NEXTDNS_READ_ONLY": "false"}
    with mock.patch.dict(os.environ, env, clear=False):
        subs = {
            "replaceDenylist_1000": await _b3_spec_sub(
                measurer,
                "replaceDenylist",
                {"profile_id": BENCH_PROFILE_ID, "body": _denylist_items(1_000)},
                "replaceDenylist_1000",
            ),
            "replaceDenylist_50000": await _b3_spec_sub(
                measurer,
                "replaceDenylist",
                {"profile_id": BENCH_PROFILE_ID, "body": _denylist_items(50_000)},
                "replaceDenylist_50000",
            ),
            "getAllowlist_small": await _b3_spec_sub(
                measurer, "getAllowlist", {"profile_id": BENCH_PROFILE_ID}, "getAllowlist_small"
            ),
        }
    return _wrap_scenario(
        "B3",
        "SpecApiTool.run validation and serialization",
        "replaceDenylist 1k/50k and getAllowlist via mocked transport with json.dumps and jsonschema spies.",
        "replaceDenylist_50000",
        subs,
        {"note": "payload_bytes = upstream request body bytes; counters averaged per round (1 tool.run per round)."},
        measurer.rounds,
    )


# ---------------------------------------------------------------------------
# B4: Micro hot paths (get_async, ACL env load, search_tools, CallLogMiddleware)
# ---------------------------------------------------------------------------


class _DummyAsyncClient:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


def _set_private(obj: Any, name: str, value: Any) -> None:
    setattr(obj, name, value)


def _owner_with_client(owner_cls: Any, client: Any, factory: Callable[[Any], Any]) -> Any:
    try:
        return owner_cls(factory, None, client)
    except TypeError:
        owner = owner_cls(factory)
        _set_private(owner, "_client", client)
        return owner


def _per_call_samples_ms_sync(fn: Callable[[], Any], count: int) -> list[float]:
    samples = [0.0] * count
    for k in range(count):
        t0 = time.perf_counter_ns()
        fn()
        samples[k] = (time.perf_counter_ns() - t0) / 1_000_000.0
    return samples


async def _per_call_samples_ms_async(awaitable_fn: Callable[[], Awaitable[Any]], count: int) -> list[float]:
    samples = [0.0] * count
    for k in range(count):
        t0 = time.perf_counter_ns()
        await awaitable_fn()
        samples[k] = (time.perf_counter_ns() - t0) / 1_000_000.0
    return samples


async def _b4_get_async_sub(measurer: MeasurerProtocol, count: int) -> dict[str, Any]:
    """Tight-batch timing for a warm ``get_async`` plus a structural task probe.

    Per-call awaits each pay the event-loop's scheduling cost, so the per-call
    floor is measured as one tight batch of ``count`` awaits divided by
    ``count`` - the honest raw number the warm client can reach, with no
    transport in the way. A second batch of bare ``await noop()`` calls reports
    the interpreter's coroutine-await floor for comparison, and
    ``asyncio.create_task`` is counted across the batch to prove the warm path
    creates no task per call.
    """
    mod = _import_any(("nextdns_mcp.clients",))
    owner_cls = _attr_any(mod, ("LazyAsyncClientOwner",))
    owner = _owner_with_client(owner_cls, _DummyAsyncClient(), lambda _cfg: None)
    for _ in range(2_000):
        await owner.get_async()

    async def noop() -> None:  # ruff: ignore[unused-async] - awaiting this bare coroutine IS the floor measurement
        return None

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        created = 0
        real_create_task = asyncio.create_task

        def counting_create_task(*args: Any, **kwargs: Any) -> Any:
            nonlocal created
            created += 1
            return real_create_task(*args, **kwargs)

        with mock.patch.object(asyncio, "create_task", new=counting_create_task):
            t0 = time.perf_counter_ns()
            for _ in range(count):
                await owner.get_async()
            batch_us = (time.perf_counter_ns() - t0) / 1000.0 / count

        t1 = time.perf_counter_ns()
        for _ in range(count):
            await noop()
        floor_us = (time.perf_counter_ns() - t1) / 1000.0 / count

        return {
            "timing_samples_ms": [batch_us / 1000.0],
            "counters": {"create_task_count": created},
            "extra": {"coroutine_floor_us": floor_us, "batch_per_call_us": batch_us},
        }

    return await measurer.measure(
        "get_async_warm",
        run_once,
        iterations_per_round=count,
        tracemalloc_passes=1,
        min_loop_window_s=0.2,
    )


async def _b4_get_sync_sub(measurer: MeasurerProtocol, count: int) -> dict[str, Any]:
    """Tight-batch timing for a warm sync ``get``, reported per batch.

    Each round runs ``B4_SYNC_BATCH_REPS`` back-to-back batches of ``count``
    warm ``owner.get()`` lookups and reports every batch's per-call cost; the
    budget takes the median across all reported samples. Back-to-back batches
    matter: the harness rests between rounds, and the first batch after a
    rest pays the CPU's idle-ramp penalty, so one batch per round would
    report the post-idle cost rather than the warm steady-state cost the
    budget describes.
    """
    mod = _import_any(("nextdns_mcp.clients",))
    owner_cls = _attr_any(mod, ("LazyAsyncClientOwner",))
    owner = _owner_with_client(owner_cls, _DummyAsyncClient(), lambda _cfg: None)

    def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        samples_ms: list[float] = []
        for _ in range(B4_SYNC_BATCH_REPS):
            t0 = time.perf_counter_ns()
            for _ in range(count):
                owner.get()
            batch_us = (time.perf_counter_ns() - t0) / 1000.0 / count
            samples_ms.append(batch_us / 1000.0)
        return {"timing_samples_ms": samples_ms}

    return await measurer.measure(
        "get_sync_warm",
        run_once,
        iterations_per_round=count * B4_SYNC_BATCH_REPS,
        tracemalloc_passes=1,
        min_loop_window_s=0.2,
    )


async def _b4_acl_sub(measurer: MeasurerProtocol, count: int) -> dict[str, Any]:
    mod = _import_any(("nextdns_mcp.profile_access", "nextdns_mcp.config"))
    fn = _attr_any(mod, ("load_profile_access_control",))
    env = {
        "NEXTDNS_READ_ONLY": "false",
        "NEXTDNS_READABLE_PROFILES": "abc123,def456,ghi789",
        "NEXTDNS_WRITABLE_PROFILES": "abc123",
        "NEXTDNS_PROTECTED_PROFILES": "def456",
    }
    with mock.patch.dict(os.environ, env, clear=False):
        fn()

        def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
            return {"timing_samples_ms": _per_call_samples_ms_sync(fn, count)}

        return await measurer.measure(
            "load_profile_access_control",
            run_once,
            iterations_per_round=count,
            tracemalloc_passes=2,
            min_loop_window_s=0.2,
        )


def _search_result_metrics(res: Any) -> dict[str, int]:
    content = getattr(res, "content", None) or []
    text = "".join(getattr(block, "text", "") for block in content)
    structured = getattr(res, "structured_content", None)
    payload_bytes = len(text.encode("utf-8"))
    structured_bytes = len(json.dumps(structured).encode("utf-8")) if structured is not None else 0
    entries = 0
    if isinstance(structured, dict) and isinstance(structured.get("result"), list):
        entries = len(structured["result"])
    return {"payload_bytes": payload_bytes, "structured_payload_bytes": structured_bytes, "result_entries": entries}


async def _b4_search_sub(measurer: MeasurerProtocol, client: Any, query: str, name: str) -> dict[str, Any]:
    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        res = await client.call_tool("search_tools", {"query": query}, raise_on_error=False)

        def after() -> dict[str, Any]:
            metrics = _search_result_metrics(res)
            return {"counters": {"payload_bytes": metrics["payload_bytes"]}, "extra": metrics}

        return {"after": after}

    return await measurer.measure(name, run_once, iterations_per_round=1, warmup_rounds=2, tracemalloc_passes=2)


def _count_file_lines(path: str) -> int:
    if not os.path.exists(path):
        return 0
    with open(path, "rb") as fh:
        return sum(1 for _ in fh)


async def _b4_call_log_sub(measurer: MeasurerProtocol, iterations: int = 100) -> dict[str, Any]:
    mw_mod = _import_any(("nextdns_mcp.call_log.middleware", "nextdns_mcp.call_log"))
    mw_cls = _attr_any(mw_mod, ("CallLogMiddleware",))
    mw_ctx_mod = importlib.import_module("fastmcp.server.middleware")
    mcp_types = importlib.import_module("mcp.types")
    tmp_dir = tempfile.mkdtemp(prefix="bench-calllog-")
    log_path = os.path.join(tmp_dir, "call-log.jsonl")
    mw = mw_cls(
        path=log_path,
        endpoints={"getProfile": ("GET", "/profiles/{profile_id}")},
        default_profile=BENCH_PROFILE_ID,
    )
    ctx = mw_ctx_mod.MiddlewareContext(
        message=mcp_types.CallToolRequestParams(name="getProfile", arguments={"profile_id": BENCH_PROFILE_ID}),
        method="tools/call",
    )

    def call_next(_ctx: Any) -> Awaitable[dict[str, Any]]:
        fut = asyncio.get_running_loop().create_future()
        fut.set_result({"data": {"id": BENCH_PROFILE_ID, "name": "Bench Profile"}})
        return fut

    state = {"before_lines": 0, "written": 0}

    def before(_idx: int, _warm: bool) -> None:
        state["before_lines"] = _count_file_lines(log_path)

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        samples = await _per_call_samples_ms_async(lambda: mw.on_call_tool(ctx, call_next), iterations)

        def after() -> dict[str, Any]:
            state["written"] = _count_file_lines(log_path) - state["before_lines"]
            return {"extra": {"rows_written_verified": state["written"]}}

        def verify() -> None:
            if state["written"] != iterations:
                raise AssertionError(f"CallLogMiddleware wrote {state['written']} rows, expected {iterations}")

        return {"timing_samples_ms": samples, "after": after, "verify": verify}

    try:
        sub = await measurer.measure(
            "call_log_write",
            run_once,
            iterations_per_round=iterations,
            tracemalloc_passes=1,
            before=before,
        )
        sub["rows_written_total_verified"] = iterations * int(sub.get("rounds_actual", 0))
        return sub
    finally:
        await mw.aclose()
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def run_b4(measurer: MeasurerProtocol, _csv_mb: float) -> dict[str, Any]:
    subs: dict[str, dict[str, Any]] = {}
    subs["get_async_warm"] = await _b4_get_async_sub(measurer, 10_000)
    subs["get_sync_warm"] = await _b4_get_sync_sub(measurer, 10_000)
    subs["load_profile_access_control"] = await _b4_acl_sub(measurer, 10_000)
    subs["call_log_write"] = await _b4_call_log_sub(measurer, iterations=100)

    env = {**_base_environ(), "NEXTDNS_TOOL_SEARCH": "bm25"}
    server = _build_mcp_server(env)
    client_cls = _attr_any(importlib.import_module("fastmcp"), ("Client",))
    async with client_cls(server) as client:
        subs["search_tools_warm"] = await _b4_search_sub(measurer, client, "denylist", "search_tools_warm")
        subs["search_tools_zero_hit"] = await _b4_search_sub(
            measurer, client, "zzzqqqxxxyyy_nonexistent_zzz", "search_tools_zero_hit"
        )

    return _wrap_scenario(
        "B4",
        "Micro hot paths: client acquisition, ACL load, search_tools, call log",
        "get_async/get_sync warm lookups in 10k-lookup tight-loop batches (median_us, create_task count); "
        "ACL, call log, and search_tools payloads.",
        "get_async_warm",
        subs,
        {
            "get_async_iterations": 10_000,
            "get_sync_batch_size": 10_000,
            "get_sync_batches_per_round": B4_SYNC_BATCH_REPS,
            "acl_iterations": 10_000,
            "call_log_writes_per_round": 100,
        },
        measurer.rounds,
    )


# ---------------------------------------------------------------------------
# B5: overviewDashboard fan-out and concurrent identical GET singleflight
# ---------------------------------------------------------------------------


def _analytics_handler(state: dict[str, int]) -> Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]:
    start = datetime(2026, 11, 1, tzinfo=UTC)
    times = [(start + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ") for h in range(48)]
    rows = [
        {
            "domain": f"d{i}.example.com",
            "name": f"Name {i}",
            "id": f"dev{i}",
            "model": "M",
            "ip": "10.0.0.1",
            "company": "C",
            "code": "US",
            "country": "US",
            "queries": 100 - i,
            "encrypted": True,
            "dnssec": True,
        }
        for i in range(10)
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        state["requests"] += 1
        await asyncio.sleep(0.03)
        path = request.url.path
        if path.endswith("status;series"):
            return httpx.Response(
                200, json={"meta": {"series": {"times": times}}, "data": [{"name": "default", "queries": [10] * 48}]}
            )
        if path.endswith("status"):
            return httpx.Response(
                200, json={"data": [{"status": "default", "queries": 80}, {"status": "blocked", "queries": 20}]}
            )
        return httpx.Response(200, json={"data": rows})

    return handler


def _zero_sleep_handler(state: dict[str, int]) -> Callable[[httpx.Request], httpx.Response]:
    """A zero-sleep mock transport handler for the no-cache structural check.

    Every request is counted and answered instantly, so a sequential batch
    measures per-call overhead only and any caching or coalescing would show
    up as fewer upstream requests than GETs issued.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"] += 1
        return httpx.Response(200, json={"data": [{"id": "dev1", "queries": 10}]})

    return handler


def _owner_with_client_only(owner_cls: Any, client: Any) -> Any:
    try:
        return owner_cls(client=client)
    except TypeError:
        owner = owner_cls()
        _set_private(owner, "_client", client)
        return owner


async def _b5_overview_sub(
    measurer: MeasurerProtocol,
    overview_fn: Callable[..., Awaitable[Any]],
    http_state: dict[str, int],
) -> dict[str, Any]:
    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        r0 = http_state["requests"]
        res = await overview_fn(profile_id=BENCH_PROFILE_ID, section="all")

        def after() -> dict[str, Any]:
            req_delta = http_state["requests"] - r0
            payload = res.app.to_json() if hasattr(res, "app") else getattr(res, "structured_content", None) or {}
            wire = json.dumps(payload, separators=(",", ":")).encode()
            return {
                "counters": {"upstream_request_count": req_delta, "payload_bytes": len(wire)},
                "extra": {"fanout_requests_per_call": req_delta, "result_wire_bytes": len(wire)},
            }

        def verify() -> None:
            if getattr(res, "is_error", False):
                raise AssertionError(f"overviewDashboard(section='all') failed: {res.structured_content}")

        return {"after": after, "verify": verify}

    return await measurer.measure(
        "overviewDashboard_all", run_once, iterations_per_round=1, warmup_rounds=2, tracemalloc_passes=2
    )


async def run_b5(measurer: MeasurerProtocol, _csv_mb: float) -> dict[str, Any]:
    client_mod = _import_any(("nextdns_mcp.clients",))
    acc_cls = _attr_any(client_mod, ("AccessControlledClient",))
    owner_cls = _attr_any(client_mod, ("ApiClientOwner",))
    api_request_payload = _attr_any(_import_any(("nextdns_mcp.transport",)), ("api_request_payload",))
    dash_mod = _import_any(("nextdns_mcp.apps.dashboard.tool", "nextdns_mcp.apps.dashboard"))
    overview_fn = _attr_any(dash_mod, ("overviewDashboard",))
    data_mod = _optional_import(("nextdns_mcp.apps.dashboard.data",))

    http_state = {"requests": 0}
    no_cache_state = {"requests": 0}
    env = _base_environ()
    acc = acc_cls(
        base_url=BENCH_BASE_URL,
        headers={"X-Api-Key": env["NEXTDNS_API_KEY"]},
        transport=httpx.MockTransport(_analytics_handler(http_state)),
    )
    no_cache_acc = acc_cls(
        base_url=BENCH_BASE_URL,
        headers={"X-Api-Key": env["NEXTDNS_API_KEY"]},
        transport=httpx.MockTransport(_zero_sleep_handler(no_cache_state)),
    )
    subs: dict[str, dict[str, Any]] = {}

    try:
        with mock.patch.dict(os.environ, env, clear=False), _serving_owner(_owner_with_client_only(owner_cls, acc)):
            subs["overviewDashboard_all"] = await _b5_overview_sub(measurer, overview_fn, http_state)
            for n in (50, 100):
                subs[f"concurrent_get_{n}"] = await _b5_concurrent_get(
                    measurer, api_request_payload, http_state, n, f"concurrent_get_{n}"
                )
            with _serving_owner(_owner_with_client_only(owner_cls, no_cache_acc)):
                subs["sequential_get_100_no_cache"] = await _b5_sequential_get(
                    measurer, api_request_payload, no_cache_state, 100
                )
    finally:
        await acc.aclose()
        await no_cache_acc.aclose()

    fanout_conc = _attr_any(data_mod, ("OVERVIEW_FANOUT_CONCURRENCY",), default=None) if data_mod else None
    diagnostics = {
        "simulated_rtt_ms": 30.0,
        "overview_fanout_concurrency": fanout_conc,
        "min_waves_for_12_endpoints": (-(-12 // fanout_conc)) if fanout_conc else None,
        "concurrent_gets_via": "transport.api_request_payload -> AccessControlledClient -> 30ms httpx.MockTransport",
        "sequential_no_cache_via": (
            "transport.api_request_payload -> AccessControlledClient -> zero-sleep httpx.MockTransport; "
            "100 sequential GETs per round over all warmup-excluded rounds"
        ),
    }
    return _wrap_scenario(
        "B5",
        "Dashboard fan-out and singleflight GET coalescing",
        "overviewDashboard(section='all'), 50/100 concurrent identical GETs on a 30 ms RTT mock transport, "
        "and 100 sequential GETs per round on a zero-sleep transport proving no post-completion caching.",
        "overviewDashboard_all",
        subs,
        diagnostics,
        measurer.rounds,
    )


async def _b5_concurrent_get(
    measurer: MeasurerProtocol,
    api_request_payload: Callable[..., Awaitable[dict[str, Any]]],
    http_state: dict[str, int],
    n: int,
    name: str,
) -> dict[str, Any]:
    url = f"/profiles/{BENCH_PROFILE_ID}/allowlist"

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        r0 = http_state["requests"]
        results = await asyncio.gather(*(api_request_payload("GET", url) for _ in range(n)))

        def after() -> dict[str, Any]:
            req_delta = http_state["requests"] - r0
            wire_bytes = sum(len(json.dumps(r, separators=(",", ":")).encode("utf-8")) for r in results)
            return {
                "counters": {"upstream_request_count": req_delta, "payload_bytes": wire_bytes},
                "extra": {"upstream_requests_per_get": req_delta / n},
            }

        def verify() -> None:
            bad = [r for r in results if isinstance(r, dict) and r.get("code") and "data" not in r]
            if bad:
                raise AssertionError(f"{name} produced error payloads: {bad[:1]}")

        return {"after": after, "verify": verify}

    return await measurer.measure(name, run_once, iterations_per_round=n, warmup_rounds=2, tracemalloc_passes=2)


async def _b5_sequential_get(
    measurer: MeasurerProtocol,
    api_request_payload: Callable[..., Awaitable[dict[str, Any]]],
    http_state: dict[str, int],
    n: int,
) -> dict[str, Any]:
    """``n`` sequential GETs per round across every warmup-excluded round.

    Sequential calls never overlap, so singleflight cannot coalesce them, and
    the zero-sleep transport keeps ``--rounds 30`` x 100 calls well under two
    seconds. Counting upstream requests per round proves each completed GET
    hits the wire again: no post-completion caching and no TTL read cache.
    """
    url = f"/profiles/{BENCH_PROFILE_ID}/allowlist"

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        r0 = http_state["requests"]
        for _ in range(n):
            await api_request_payload("GET", url)
        req_delta = http_state["requests"] - r0

        def after() -> dict[str, Any]:
            return {
                "counters": {"upstream_request_count": req_delta},
                "extra": {"upstream_requests_per_get": req_delta / n},
            }

        def verify() -> None:
            if req_delta != n:
                raise AssertionError(
                    f"sequential GETs issued {req_delta} upstream requests for {n} GETs: "
                    "a cache or coalescer served repeats after completion"
                )

        return {"after": after, "verify": verify}

    return await measurer.measure(
        f"sequential_get_{n}_no_cache",
        run_once,
        iterations_per_round=n,
        tracemalloc_passes=0,
        min_loop_window_s=0.0,
    )


# ---------------------------------------------------------------------------
# B6: downloadLogs CSV formula escaping on multi-MB fixture with CRLF/quotes
# ---------------------------------------------------------------------------


def _fixture_row(i: int) -> list[str]:
    device = f"device-{i % 100}"
    if i % 5 == 0:
        device = f'=HYPERLINK("http://evil.example/{i}")'
    elif i % 7 == 0:
        device = f'quoted, "device"\r\nline2 {i}'
    elif i % 11 == 0:
        device = "+SUM(1,2)"
    elif i % 13 == 0:
        device = "@risky"
    elif i % 17 == 0:
        device = "\t=1+1"
    elif i % 19 == 0:
        device = "\rleading-cr"
    return [f"2026-12-24T00:00:{i % 60:02d}Z", f"sub{i % 2000}.example.com", device, "A", "OK"]


def _csv_row_count(path: str) -> int:
    with open(path, newline="", encoding="utf-8") as fh:
        return sum(1 for _ in csv.reader(fh))


def _build_csv_fixture(target_mib: float) -> tuple[bytes, int, int]:
    target_bytes = int(target_mib * 1024 * 1024)
    out = bytearray(b"timestamp,domain,device,query_type,status\r\n")
    i = 0
    while len(out) < target_bytes:
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\r\n")
        for _ in range(1000):
            i += 1
            writer.writerow(_fixture_row(i))
        out.extend(buf.getvalue().encode("utf-8"))
    raw = bytes(out)
    logical_rows = sum(1 for _ in csv.reader(io.StringIO(raw.decode("utf-8"), newline="")))
    return raw, logical_rows, raw.count(b"\n")


class _CsvSampler:
    def __init__(self, directory: str, interval_s: float = 0.002) -> None:
        self.directory = directory
        self.interval_s = interval_s
        self.seen: set[str] = set()
        self.peak_files = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _sample(self) -> None:
        with contextlib.suppress(OSError):
            names = os.listdir(self.directory)
            self.seen.update(names)
            if len(names) > self.peak_files:
                self.peak_files = len(names)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._sample()
            self._stop.wait(self.interval_s)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._sample()


def _prepare_round_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)


def _write_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)


def _finish_b6_round(
    out_path: str, round_dir: str, expected_rows: int, fixture_bytes: bytes, state: dict[str, Any]
) -> dict[str, Any]:
    sampler: _CsvSampler = state["sampler"]
    sampler.stop()
    info = state.get("info") or {}
    csv_rows = _csv_row_count(out_path)
    mode = stat.S_IMODE(os.stat(out_path).st_mode)
    final_files = os.listdir(round_dir)
    size = os.path.getsize(out_path)
    seen_count, peak_simul = len(sampler.seen), sampler.peak_files
    shutil.rmtree(round_dir, ignore_errors=True)

    extra: dict[str, float] = {
        "parsed_row_count": csv_rows,
        "expected_row_count": expected_rows,
        "final_output_files": len(final_files),
        "output_file_bytes": size,
        "output_mode_0600": int(mode == 0o600),
        "peak_simultaneous_disk_files": peak_simul,
        "input_fixture_bytes": len(fixture_bytes),
    }
    reported = info.get("row_count") if isinstance(info, dict) else None
    if isinstance(reported, int | float):
        extra["reported_row_count"] = float(reported)
    extra["exact_logical_row_count"] = (
        1.0 if isinstance(reported, int | float) and reported == expected_rows and csv_rows == expected_rows else 0.0
    )
    computed = {
        "counters": {"payload_bytes": size, "disk_files_created": seen_count},
        "extra": extra,
        "_verified": {
            "csv_rows": csv_rows,
            "expected_rows": expected_rows,
            "mode": mode,
            "final_files": len(final_files),
        },
    }
    state["last_verified"] = computed["_verified"]
    return {"counters": computed["counters"], "extra": computed["extra"]}


def _verify_b6_round(state: dict[str, Any]) -> None:
    v = state["last_verified"]
    if v["csv_rows"] != v["expected_rows"]:
        raise AssertionError(f"B6 escaped CSV parsed row count {v['csv_rows']} != expected {v['expected_rows']}")
    if v["mode"] != 0o600:
        raise AssertionError(f"B6 output CSV mode {oct(v['mode'])} != 0o600")
    if v["final_files"] != 1:
        raise AssertionError(f"B6 left {v['final_files']} files in output dir, expected 1")


async def run_b6(measurer: MeasurerProtocol, csv_mb: float) -> dict[str, Any]:
    fixture_bytes, expected_rows, raw_newlines = _build_csv_fixture(csv_mb)
    stream_mod = _import_any(("nextdns_mcp.tools.logs.stream", "nextdns_mcp.tools.logs.csv_escape"))
    write_fn = _attr_any(stream_mod, ("_write_stream_to_tempfile", "write_stream_to_tempfile"), default=None)
    escape_fn = _attr_any(stream_mod, ("_escape_csv_formulas", "escape_csv_formulas"), default=None)
    if write_fn is None and escape_fn is None:
        raise RuntimeError("no CSV streaming writer or formula escape function found in tools.logs.stream")

    base_tmp = tempfile.mkdtemp(prefix="bench-csv-")
    round_dir = os.path.join(base_tmp, "round")
    out_path = os.path.join(round_dir, "logs.csv")
    state: dict[str, Any] = {}
    write_kwargs: dict[str, Any] = {}
    if write_fn is not None and "escape_formulas" in inspect.signature(write_fn).parameters:
        write_kwargs["escape_formulas"] = True

    def fixture_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/csv"}, content=fixture_bytes)

    def before(_idx: int, _warm: bool) -> None:
        _prepare_round_dir(round_dir)
        if write_fn is None:
            _write_bytes(out_path, fixture_bytes)
        sampler = _CsvSampler(round_dir)
        sampler.start()
        state["sampler"] = sampler
        state["info"] = None

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        if write_fn is not None:
            async with client.stream("GET", f"{BENCH_BASE_URL}/download") as resp:
                state["info"] = await write_fn(resp, out_path, **write_kwargs)
        else:
            state["info"] = await asyncio.to_thread(escape_fn, out_path)

        return {
            "after": lambda: _finish_b6_round(out_path, round_dir, expected_rows, fixture_bytes, state),
            "verify": lambda: _verify_b6_round(state),
        }

    try:
        async with contextlib.AsyncExitStack() as stack:
            client = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.MockTransport(fixture_handler)))
            sub = await measurer.measure(
                "csv_escape",
                run_once,
                iterations_per_round=1,
                warmup_rounds=2,
                tracemalloc_passes=1,
                before=before,
            )
    finally:
        shutil.rmtree(base_tmp, ignore_errors=True)

    primary_extra = sub.get("extra", {})
    diagnostics = {
        "fixture_mib": round(len(fixture_bytes) / (1024 * 1024), 3),
        "fixture_bytes": len(fixture_bytes),
        "expected_logical_row_count_csv_reader": expected_rows,
        "fixture_raw_newline_count": raw_newlines,
        "escape_implementation": "streaming_write_plus_escape" if write_fn is not None else "escape_only_fallback",
        "note": (
            "reported_row_count is the downloader's reported count; parsed_row_count is csv.reader ground truth on "
            "the escaped file (equals expected_row_count when embedded CRLF fields are counted as one record)."
        ),
        "reported_vs_logical_median": {
            "reported": primary_extra.get("reported_row_count"),
            "logical": primary_extra.get("parsed_row_count"),
        },
    }
    return _wrap_scenario(
        "B6",
        "downloadLogs CSV formula escaping",
        "Multi-MiB CSV with quoted CRLF, doubled quotes, and formula prefixes through downloadLogs escaping.",
        "csv_escape",
        {"csv_escape": sub},
        diagnostics,
        measurer.rounds,
    )


# ---------------------------------------------------------------------------
# cProfile hot-path helpers used by harness.run_profiles
# ---------------------------------------------------------------------------


def profile_spec_coro(operation_id: str, count: int) -> Callable[[], Awaitable[Any]]:
    items = _denylist_items(count) if operation_id == "replaceDenylist" else None
    args: dict[str, Any] = {"profile_id": BENCH_PROFILE_ID}
    if items is not None:
        args["body"] = items
    state = {"requests": 0, "upstream_bytes": 0, "json_body_calls": 0, "content_calls": 0}
    known_size = len(json.dumps(items, separators=(",", ":")).encode("utf-8")) if items is not None else 0
    tool = _make_spec_tool(operation_id, transport=_make_b3_transport(state, known_size))

    async def _one() -> Any:
        return await tool.run(dict(args))

    return _one


def _profile_sample_app() -> Any:
    global _PROFILE_APP
    if _PROFILE_APP is None:
        app_mod = importlib.import_module("prefab_ui.app")
        comp_mod = importlib.import_module("prefab_ui.components")
        with app_mod.PrefabApp() as app, comp_mod.Column(gap=4):
            comp_mod.Text("Profile sample card")
            for i in range(10):
                comp_mod.Text(f"Row {i}")
        _PROFILE_APP = app
    return _PROFILE_APP


def profile_validate_tree() -> None:
    validate_fn = _validate_tree_adapter()
    if validate_fn is None:
        raise RuntimeError("validate_generated_tree not available")
    validate_fn(_profile_sample_app())


def profile_build_server() -> None:
    _build_mcp_server()


def profile_bm25_search() -> Callable[[], Awaitable[Any]]:
    global _PROFILE_TOOLS
    disclosure_mod = _import_any(("nextdns_mcp.disclosure",))
    serialize = _attr_any(disclosure_mod, ("compact_serializer",))
    if _PROFILE_TOOLS is None:
        cls = _spec_tool_cls()
        _PROFILE_TOOLS = [cls(route) for route in _spec_routes()]
    tools = _PROFILE_TOOLS[:6]

    async def _one() -> Any:  # ruff: ignore[unused-async] - profile hook returns a coroutine for run_profiles
        return serialize(tools)

    return _one
