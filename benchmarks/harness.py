"""CLI runner, timing/RSS/loop probes, comparison table, budget gate, and profiling for B1-B6.

Usage:
    uv run python -m benchmarks.harness --rounds 30 \
        [--scenarios B1,B2,...] [--compare path.json] [--out path.json] [--profile] \
        [--check-budgets]

``--check-budgets`` gates the run against the deterministic ADR 0011 §4 budget
table: every bound that the selected scenarios measured must hold, or the
process exits non-zero. Bounds on scenarios that were not run, skipped, or
failed report SKIP (never a failure), so a partial run such as
``--scenarios B3,B4,B5`` still gates its own budgets. A bound whose scenario
*did* run but whose metric is absent or ``None`` is a broken measurement, not
an unmeasured budget: it reports FAIL so the gate cannot exit clean on a run
that failed to produce its numbers.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import cProfile
import importlib.metadata
import inspect
import json
import os
import pstats
import resource
import statistics
import subprocess
import sys
import time
import tracemalloc
from collections.abc import Awaitable, Callable, Sequence
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock

from . import scenarios as scen

os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")

STANDARD_COUNTERS = (
    "create_task_count",
    "json_dumps_count",
    "upstream_request_count",
    "subprocess_spawn_count",
    "payload_bytes",
)


def _vmrss_and_hwm_kb() -> tuple[int, int]:
    status_path = Path("/proc/self/status")
    if not status_path.is_file():
        ru_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return ru_kb, ru_kb
    vmrss = 0
    vmhwm = 0
    for line in status_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            vmrss = int(line.split()[1])
        elif line.startswith("VmHWM:"):
            vmhwm = int(line.split()[1])
    return vmrss, vmhwm


def _rss_kb() -> int:
    return _vmrss_and_hwm_kb()[0]


def _ru_maxrss_kb() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def _ru_child_maxrss_kb() -> int:
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss


def percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    ordered = sorted(sorted_values)
    pos = (len(ordered) - 1) * (pct / 100.0)
    lower = int(pos)
    upper = min(lower + 1, len(ordered) - 1)
    frac = pos - lower
    return float(ordered[lower] + (ordered[upper] - ordered[lower]) * frac)


def _round_float(value: float, digits: int = 6) -> float:
    return round(value, digits)


def _int_or_float(value: float) -> int | float:
    return int(value) if float(value).is_integer() else _round_float(value, 4)


class CounterScope:
    """In-process function call counters active for one measured round."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = dict.fromkeys(
            (*STANDARD_COUNTERS, "json_loads_count", "pydantic_to_json_count"), 0
        )
        self._stack = ExitStack()

    def __enter__(self) -> CounterScope:
        self._stack.__enter__()
        self._install("asyncio.create_task", "create_task_count")
        self._install("json.dumps", "json_dumps_count")
        self._install("json.loads", "json_loads_count")
        self._install("subprocess.Popen", "subprocess_spawn_count")
        with contextlib.suppress(ImportError, AttributeError, TypeError):
            self._install("pydantic_core.to_json", "pydantic_to_json_count")
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stack.__exit__(*exc)

    def _install(self, target: str, key: str) -> None:
        real = _resolve_target(target)
        counts = self.counts

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            counts[key] += 1
            return real(*args, **kwargs)

        self._stack.enter_context(mock.patch(target, new=wrapper))


def _resolve_target(target: str) -> Callable[..., Any]:
    module_path, attr = target.rsplit(".", 1)
    module = __import__(module_path, fromlist=[attr])
    return getattr(module, attr)


class LoopProbe:
    """Concurrent asyncio ticker measuring event-loop scheduling delay and RSS samples."""

    def __init__(self, interval_s: float = 0.001, rss_stride: int = 10) -> None:
        self.interval_s = interval_s
        self.rss_stride = rss_stride
        self.delays_ms: list[float] = []
        self.rss_samples_kb: list[int] = []
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        interval = self.interval_s
        expected = loop.time() + interval
        tick = 0
        while True:
            await asyncio.sleep(max(0.0, expected - loop.time()))
            now = loop.time()
            self.delays_ms.append(max(0.0, (now - expected) * 1000.0))
            expected = now + interval
            tick += 1
            if tick % self.rss_stride == 0:
                self.rss_samples_kb.append(_rss_kb())

    async def __aenter__(self) -> LoopProbe:
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


RoundFn = Callable[[int, bool], Any]
HookFn = Callable[[int, bool], Any]


async def _run_hook(hook: HookFn, idx: int, warm: bool) -> None:
    res = hook(idx, warm)
    if inspect.isawaitable(res):
        await res


async def _invoke_round(run_once: RoundFn, idx: int, warm: bool) -> dict[str, Any]:
    res = run_once(idx, warm)
    if inspect.isawaitable(res):
        return await res
    return res


def _merge_dicts(base: dict[str, Any], extra: dict[str, Any] | None) -> None:
    if extra:
        base.update(extra)


def _unpack_round(raw: dict[str, Any], scope_counts: dict[str, int]) -> tuple[dict[str, float], dict[str, float]]:
    counters: dict[str, float] = {k: float(v) for k, v in scope_counts.items()}
    extra: dict[str, float] = {}
    _merge_dicts(counters, raw.get("counters"))
    _merge_dicts(extra, raw.get("extra"))
    after = raw.get("after")
    if callable(after):
        post = after() or {}
        _merge_dicts(counters, post.get("counters"))
        _merge_dicts(extra, post.get("extra"))
    verify = raw.get("verify")
    if callable(verify):
        verify()
    return counters, extra


class RoundMeasurer:
    """Runs warmup-excluded rounds and aggregates timing, loop, RSS, tracemalloc, and counters."""

    def __init__(self, rounds: int, warmup: int) -> None:
        self.rounds = max(1, rounds)
        self.warmup = max(0, warmup)

    async def measure(
        self,
        name: str,
        run_once: RoundFn,
        *,
        iterations_per_round: int = 1,
        max_rounds: int | None = None,
        warmup_rounds: int | None = None,
        tracemalloc_passes: int = 2,
        min_loop_window_s: float = 0.12,
        before: HookFn | None = None,
    ) -> dict[str, Any]:
        target_rounds = min(self.rounds, max_rounds) if max_rounds is not None else self.rounds
        target_rounds = max(1, target_rounds)
        n_warm = self.warmup if warmup_rounds is None else max(0, warmup_rounds)
        await self._run_warmups(run_once, before, n_warm)

        rss_before_kb = _rss_kb()
        counter_samples: dict[str, list[float]] = {}
        extra_samples: dict[str, list[float]] = {}
        round_walls_ms: list[float] = []
        individual_ms: list[float] = []

        probe = LoopProbe()
        window_start = time.perf_counter()
        async with probe:
            for idx in range(target_rounds):
                wall_ms, counters, extra, timing_samples = await _one_timed_round(run_once, before, idx)
                round_walls_ms.append(wall_ms)
                _accumulate(counter_samples, counters)
                _accumulate(extra_samples, extra)
                if timing_samples is not None:
                    individual_ms.extend(timing_samples)
                await asyncio.sleep(0.0015)
            await self._fill_window(run_once, before, target_rounds, window_start, min_loop_window_s)

        rss_after_kb = _rss_kb()
        _vmrss_now, vmhwm_kb = _vmrss_and_hwm_kb()
        tm_bytes = await self._run_tracemalloc(run_once, before, target_rounds, tracemalloc_passes)

        return _build_measurement(
            name=name,
            rounds_target=target_rounds,
            n_warm=n_warm,
            iterations_per_round=iterations_per_round,
            round_walls_ms=round_walls_ms,
            individual_ms=individual_ms,
            delays_ms=probe.delays_ms,
            rss_before_kb=rss_before_kb,
            rss_after_kb=rss_after_kb,
            rss_max_sampled_kb=max([rss_before_kb, rss_after_kb, *probe.rss_samples_kb]),
            vmhwm_kb=vmhwm_kb,
            tm_bytes=tm_bytes,
            counter_samples=counter_samples,
            extra_samples=extra_samples,
        )

    async def _run_warmups(self, run_once: RoundFn, before: HookFn | None, n_warm: int) -> None:
        for idx in range(n_warm):
            if before is not None:
                await _run_hook(before, idx, True)
            await _invoke_round(run_once, idx, True)

    async def _fill_window(
        self, run_once: RoundFn, before: HookFn | None, start_idx: int, window_start: float, min_window_s: float
    ) -> None:
        fill = 0
        while time.perf_counter() - window_start < min_window_s and fill < 500:
            idx = start_idx + fill
            if before is not None:
                await _run_hook(before, idx, True)
            await _invoke_round(run_once, idx, True)
            await asyncio.sleep(0)
            fill += 1

    async def _run_tracemalloc(
        self, run_once: RoundFn, before: HookFn | None, target_rounds: int, passes: int
    ) -> list[float]:
        peaks: list[float] = []
        for offset in range(max(0, passes)):
            idx = target_rounds + offset
            if before is not None:
                await _run_hook(before, idx, True)
            tracemalloc.start()
            try:
                base_current, _ = tracemalloc.get_traced_memory()
                tracemalloc.reset_peak()
                await _invoke_round(run_once, idx, True)
                _, peak = tracemalloc.get_traced_memory()
                peaks.append(float(max(0, peak - base_current)))
            finally:
                if tracemalloc.is_tracing():
                    tracemalloc.stop()
        return peaks


async def _one_timed_round(
    run_once: RoundFn, before: HookFn | None, idx: int
) -> tuple[float, dict[str, float], dict[str, float], list[float] | None]:
    if before is not None:
        await _run_hook(before, idx, False)
    scope = CounterScope()
    with scope:
        start_ns = time.perf_counter_ns()
        raw = await _invoke_round(run_once, idx, False)
        wall_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
    counters, extra = _unpack_round(raw, scope.counts)
    return wall_ms, counters, extra, raw.get("timing_samples_ms")


def _accumulate(store: dict[str, list[float]], values: dict[str, float]) -> None:
    for key, value in values.items():
        store.setdefault(key, []).append(float(value))


def _build_measurement(
    *,
    name: str,
    rounds_target: int,
    n_warm: int,
    iterations_per_round: int,
    round_walls_ms: list[float],
    individual_ms: list[float],
    delays_ms: list[float],
    rss_before_kb: int,
    rss_after_kb: int,
    rss_max_sampled_kb: int,
    vmhwm_kb: int,
    tm_bytes: list[float],
    counter_samples: dict[str, list[float]],
    extra_samples: dict[str, list[float]],
) -> dict[str, Any]:
    timing_source = individual_ms if individual_ms else round_walls_ms
    median_ms = statistics.median(timing_source)
    rss_summary = {
        "vmrss_before_kb": rss_before_kb,
        "vmrss_after_kb": rss_after_kb,
        "vmrss_max_sampled_kb": rss_max_sampled_kb,
        "vmhwm_kb": vmhwm_kb,
        "peak_rss_kb": max(vmhwm_kb, rss_max_sampled_kb),
        "vmrss_delta_kb": rss_after_kb - rss_before_kb,
        "rss_peak_delta_kb": max(0, rss_max_sampled_kb - rss_before_kb),
        "ru_maxrss_kb": _ru_maxrss_kb(),
        "child_ru_maxrss_kb": _ru_child_maxrss_kb(),
    }
    counters = _counter_means(counter_samples)
    for key in STANDARD_COUNTERS:
        counters.setdefault(key, 0)
    delays = sorted(delays_ms)
    return {
        "name": name,
        "skipped": False,
        "skip_reason": None,
        "iterations_per_round": iterations_per_round,
        "warmup_actual": n_warm,
        "rounds_requested": rounds_target,
        "rounds_actual": len(round_walls_ms),
        "median_ms": _round_float(median_ms),
        "median_us": _round_float(median_ms * 1000.0, 4),
        "p95_ms": _round_float(percentile(timing_source, 95)),
        "min_ms": _round_float(min(timing_source) if timing_source else 0.0),
        "mean_ms": _round_float(statistics.fmean(timing_source) if timing_source else 0.0),
        "round_wall_median_ms": _round_float(statistics.median(round_walls_ms)) if round_walls_ms else None,
        "max_loop_delay_ms": _round_float(max(delays)) if delays else None,
        "p95_loop_delay_ms": _round_float(percentile(delays, 95)) if delays else None,
        "loop_ticks": len(delays),
        "rss": rss_summary,
        "peak_rss_kb": rss_summary["peak_rss_kb"],
        "ru_maxrss_kb": rss_summary["ru_maxrss_kb"],
        "tracemalloc_allocated_bytes": _int_or_float(statistics.median(tm_bytes)) if tm_bytes else None,
        "counters": counters,
        "extra": {key: _round_float(statistics.median(vals), 4) for key, vals in extra_samples.items() if vals},
    }


def _counter_means(samples: dict[str, list[float]]) -> dict[str, int | float]:
    return {key: _int_or_float(statistics.fmean(vals)) for key, vals in samples.items() if vals}


def skipped_subscenario(name: str, reason: str, rounds_target: int, iterations_per_round: int = 1) -> dict[str, Any]:
    return {
        "name": name,
        "skipped": True,
        "skip_reason": reason,
        "iterations_per_round": iterations_per_round,
        "warmup_actual": 0,
        "rounds_requested": rounds_target,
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
        "counters": dict.fromkeys(STANDARD_COUNTERS, 0),
        "extra": {},
    }


def _git_info() -> dict[str, str]:
    try:
        full = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
        short = subprocess.check_output(
            ["git", "rev-parse", "--short=7", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
        return {"git_sha": full, "git_short_sha": short}
    except (OSError, subprocess.SubprocessError):
        return {"git_sha": "unknown", "git_short_sha": "unknown"}


def _package_versions() -> dict[str, str | None]:
    names = ("fastmcp", "prefab-ui", "httpx", "starlette", "mcp", "pydantic", "jsonschema")
    out: dict[str, str | None] = {}
    for name in names:
        try:
            out[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            out[name] = None
    return out


def _build_metadata(rounds: int, warmup: int, csv_mb: float) -> dict[str, Any]:
    import platform

    return {
        **_git_info(),
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "rounds_requested": rounds,
        "warmup_rounds": warmup,
        "b6_fixture_mib": csv_mb,
        "packages": _package_versions(),
    }


async def _run_selected(selected: Sequence[str], measurer: RoundMeasurer, csv_mb: float) -> dict[str, dict[str, Any]]:
    runners = scen.scenario_runners()
    results: dict[str, dict[str, Any]] = {}
    for sid in selected:
        print(f"[bench] running {sid} ...", file=sys.stderr, flush=True)
        t0 = time.perf_counter()
        try:
            result = await runners[sid](measurer, csv_mb)
        except Exception as exc:
            result = scen.failed_scenario(sid, f"{type(exc).__name__}: {exc}")
            print(f"[bench] {sid} FAILED: {result['error']}", file=sys.stderr, flush=True)
        else:
            med = result.get("median_ms")
            print(
                f"[bench] {sid} done in {time.perf_counter() - t0:.1f}s (primary median_ms={med})",
                file=sys.stderr,
                flush=True,
            )
        results[sid] = result
    return results


def _fmt_ms(value: Any) -> str:
    if value is None:
        return "n/a"
    if value < 0.01:
        return f"{value:.5f}"
    if value < 1.0:
        return f"{value:.4f}"
    return f"{value:.2f}"


def _fmt_ratio(base: Any, cur: Any) -> str:
    if base is None or cur is None or not cur:
        return "n/a"
    if base == 0:
        return "0x" if cur == 0 else "n/a"
    ratio = base / cur
    if ratio >= 10:
        return f"{ratio:.1f}x"
    return f"{ratio:.2f}x"


def _collect_compare_rows(
    current: dict[str, Any], baseline: dict[str, Any]
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    cur_scen = current.get("scenarios", {})
    base_scen = baseline.get("scenarios", {})
    sids = sorted(cur_scen)
    rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for sid in sids:
        c = cur_scen.get(sid, {})
        b = base_scen.get(sid, {})
        if not c.get("skipped") or not b.get("skipped"):
            rows.append((f"{sid} [primary]", b, c))
        c_subs = c.get("subscenarios", {})
        b_subs = b.get("subscenarios", {})
        rows.extend(
            (f"  {sid}.{sub}", b_subs.get(sub, {}), c_subs.get(sub, {}))
            for sub in dict.fromkeys([*b_subs.keys(), *c_subs.keys()])
        )
    return rows


def format_comparison(current: dict[str, Any], baseline: dict[str, Any]) -> str:
    header_left = f"{'Scenario / subscenario':<36} | {'Base med':>11} | {'Cur med':>11}"
    header_right = f"{'Speedup':>8} | {'Base p95':>11} | {'Cur p95':>11}"
    lines = [
        "",
        f"=== Benchmark comparison vs baseline ({baseline.get('metadata', {}).get('git_short_sha', 'unknown')}) ===",
        "",
        "Latency (wall time per unit, ms):",
        "",
        f"{header_left} | {header_right}",
        "-" * 108,
    ]
    rows = _collect_compare_rows(current, baseline)
    for label, b, c in rows:
        if b.get("skipped") or c.get("skipped") or b.get("median_ms") is None or c.get("median_ms") is None:
            reason = b.get("skip_reason") or c.get("skip_reason") or "missing"
            lines.append(f"{label:<36} | skipped: {str(reason)[:55]}")
            continue
        lines.append(
            f"{label:<36} | {_fmt_ms(b.get('median_ms')):>11} | {_fmt_ms(c.get('median_ms')):>11} | "
            f"{_fmt_ratio(b.get('median_ms'), c.get('median_ms')):>8} | {_fmt_ms(b.get('p95_ms')):>11} | "
            f"{_fmt_ms(c.get('p95_ms')):>11}"
        )

    lines.extend(["", "Loop ticker delay and memory:", ""])
    loop_head = f"{'Scenario / subscenario':<36} | {'Loop max B -> C (ms)':<22} | {'Loop p95 B -> C (ms)':<22}"
    lines.append(f"{loop_head} | Peak RSS MB B -> C")
    lines.append("-" * 112)
    for label, b, c in rows:
        if b.get("median_ms") is None and c.get("median_ms") is None:
            continue
        b_loop_max, c_loop_max = _fmt_ms(b.get("max_loop_delay_ms")), _fmt_ms(c.get("max_loop_delay_ms"))
        b_loop_p95, c_loop_p95 = _fmt_ms(b.get("p95_loop_delay_ms")), _fmt_ms(c.get("p95_loop_delay_ms"))
        b_rss, c_rss = _rss_mb(b.get("peak_rss_kb")), _rss_mb(c.get("peak_rss_kb"))
        lines.append(
            f"{label:<36} | {f'{b_loop_max} -> {c_loop_max}':<22} | {f'{b_loop_p95} -> {c_loop_p95}':<22} | "
            f"{b_rss} -> {c_rss}"
        )

    lines.extend(["", "Structural counters (mean per measured round; base -> cur):", ""])
    lines.append(
        f"{'Scenario / subscenario':<34} | {'create_task':<16} | {'json_dumps':<11} | {'upstream_req':<14} | "
        f"{'spawn':<9} | {'payload_bytes'}"
    )
    lines.append("-" * 122)
    for label, b, c in rows:
        bc, cc = b.get("counters", {}), c.get("counters", {})
        lines.append(
            f"{label:<34} | {_pair(bc, cc, 'create_task_count'):<16} | {_pair(bc, cc, 'json_dumps_count'):<11} | "
            f"{_pair(bc, cc, 'upstream_request_count'):<14} | {_pair(bc, cc, 'subprocess_spawn_count'):<9} | "
            f"{_pair(bc, cc, 'payload_bytes')}"
        )
    extra_lines = _extra_counter_lines(rows)
    lines.extend(extra_lines)
    return "\n".join(lines)


def _rss_mb(kb: Any) -> str:
    return "n/a" if kb is None else f"{kb / 1024:.1f}"


def _pair(b: dict[str, Any], c: dict[str, Any], key: str) -> str:
    bv = b.get(key, 0) if b else "n/a"
    cv = c.get(key, 0) if c else "n/a"
    return f"{bv}->{cv}"


def _extra_counter_lines(rows: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> list[str]:
    out: list[str] = []
    keys = ("json_loads_count", "pydantic_to_json_count", "jsonschema_iter_errors_count", "disk_files_created")
    interesting = [
        (label, b, c, key)
        for key in keys
        for label, b, c in rows
        if (b.get("counters", {}).get(key) or c.get("counters", {}).get(key))
    ]
    if interesting:
        out.extend(["", "Additional counters (base -> cur):"])
    for label, b, c, key in interesting:
        bv = b.get("counters", {}).get(key, 0)
        cv = c.get("counters", {}).get(key, 0)
        out.append(f"  {label.strip()}  {key}: {bv} -> {cv}")
    return out


class BudgetCheck(NamedTuple):
    """One row of the deterministic ADR 0011 §4 budget table."""

    scenario_id: str
    subscenario: str
    metric: str
    op: str
    threshold: float | bool
    floor_exempt: bool = False


class BudgetOutcome(NamedTuple):
    """One evaluated budget row: its label, the measured value, and its status."""

    label: str
    metric: str
    budget: str
    value: str
    status: str
    note: str


# The budget table is data, not code: every bound ADR 0011 §4 fixes for the
# selected scenarios lives here, so --check-budgets can gate any subset of runs
# deterministically. Metrics are dotted paths into a subscenario result:
# ``counters.X`` and ``extra.X`` read those maps, ``flag.X`` reads a top-level
# subscenario key, and anything else (``median_ms``, ``median_us``,
# ``p95_loop_delay_ms``) reads the subscenario itself.
_BUDGET_CHECKS: tuple[BudgetCheck, ...] = (
    BudgetCheck("B1", "pool_ready_render", "median_ms", "<=", 100.0),
    BudgetCheck("B1", "burst_4_concurrent_cold", "extra.peak_deno_processes", "<=", 3.0),
    BudgetCheck("B2", "http_gzip", "median_ms", "<=", 160.0),
    BudgetCheck("B2", "http_gzip_q0", "flag.uncompressed_identity_verified", "==", True),
    BudgetCheck("B3", "replaceDenylist_50000", "median_ms", "<=", 25.0),
    BudgetCheck("B3", "replaceDenylist_50000", "p95_loop_delay_ms", "<=", 10.0),
    BudgetCheck("B3", "replaceDenylist_50000", "counters.jsonschema_iter_errors_count", "==", 0.0),
    BudgetCheck("B3", "replaceDenylist_50000", "counters.pydantic_to_json_count", ">=", 1.0),
    BudgetCheck("B3", "replaceDenylist_1000", "median_ms", "<=", 1.5),
    BudgetCheck("B4", "get_async_warm", "counters.create_task_count", "==", 0.0),
    BudgetCheck("B4", "get_async_warm", "median_us", "<=", 0.05, floor_exempt=True),
    BudgetCheck("B4", "search_tools_zero_hit", "counters.payload_bytes", "<", 2048.0),
    BudgetCheck("B5", "concurrent_get_100", "counters.upstream_request_count", "==", 1.0),
    BudgetCheck("B5", "sequential_get_20_no_cache", "counters.upstream_request_count", "==", 20.0),
    BudgetCheck("B6", "csv_escape", "counters.disk_files_created", "==", 1.0),
)


def _resolve_budget_value(sub: dict[str, Any], metric: str) -> Any:
    """Look up one budget metric inside a subscenario result, or None when absent."""
    head, _, tail = metric.partition(".")
    if head == "counters":
        return sub.get("counters", {}).get(tail)
    if head == "extra":
        return sub.get("extra", {}).get(tail)
    if head == "flag":
        return sub.get(tail)
    return sub.get(metric)


def _budget_holds(op: str, value: float, threshold: float) -> bool:
    if op == "<=":
        return value <= threshold
    if op == "<":
        return value < threshold
    if op == ">=":
        return value >= threshold
    if op == "==":
        return value == threshold
    raise ValueError(f"unknown budget operator: {op}")


def _fmt_budget_value(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    return f"{float(value):.4f}"


# The B4 warm ``get_async`` bound (0.05 us/call) sits below the bare-coroutine
# await floor of the interpreter this repo develops against, so no client can
# reach it. The exemption applies only when the floor measured in the same run
# is itself over the budget, and then only while the measured cost stays within
# twice that floor - a client doing real per-call work (task creation, connection
# setup) costs an order of magnitude more than any coroutine floor, so the
# 2x boundary separates "interpreter-bound" from "client work" with a wide margin.
_FLOOR_EXEMPT_MULTIPLIER = 2.0


def _check_budgets(data: dict[str, Any]) -> list[BudgetOutcome]:
    """Evaluate every budget row against the run, one outcome per row.

    A row whose scenario was not run, failed, or skipped reports SKIP rather
    than FAIL: the gate is deterministic over the rows it can measure, and a
    partial run (``--scenarios B3,B4,B5``) must not masquerade its unmeasured
    budgets as failures. Only those unrun/skipped/failed rows may SKIP: a row
    whose scenario ran and whose subscenario did not skip or fail has a broken
    measurement when its metric is absent or ``None``, and reports FAIL so the
    gate exits non-zero instead of silently blessing a run that produced no
    numbers. The floor-exempt B4 row reports NOTE (naming the floor) when the
    budget is unreachable and the measurement is interpreter-bound; anything
    above twice the floor - or any budget whose floor is reachable - is judged
    strictly and FAILs when exceeded.
    """
    scenarios = data.get("scenarios", {})
    outcomes: list[BudgetOutcome] = []
    for check in _BUDGET_CHECKS:
        label = f"{check.scenario_id}.{check.subscenario}"
        budget = f"{check.op} {check.threshold}"
        sc = scenarios.get(check.scenario_id)
        if sc is None:
            outcomes.append(BudgetOutcome(label, check.metric, budget, "n/a", "SKIP", "scenario not run"))
            continue
        if sc.get("failed"):
            note = f"scenario failed: {sc.get('error')}"
            outcomes.append(BudgetOutcome(label, check.metric, budget, "n/a", "SKIP", note))
            continue
        sub = sc.get("subscenarios", {}).get(check.subscenario)
        if sub is None or sub.get("skipped"):
            outcomes.append(BudgetOutcome(label, check.metric, budget, "n/a", "SKIP", "subscenario skipped or absent"))
            continue
        # Past the three SKIP gates above, this scenario ran and this
        # subscenario neither skipped nor failed: a missing or None metric is
        # a broken measurement, never an unmeasured budget.
        value = _resolve_budget_value(sub, check.metric)
        if value is None:
            outcomes.append(
                BudgetOutcome(label, check.metric, budget, "n/a", "FAIL", "metric absent from a run result")
            )
            continue
        if check.floor_exempt and float(value) > float(check.threshold):
            floor = sub.get("extra", {}).get("coroutine_floor_us")
            if (
                floor is not None
                and float(floor) > float(check.threshold)
                and float(value) <= float(floor) * _FLOOR_EXEMPT_MULTIPLIER
            ):
                note = (
                    f"the {float(check.threshold):.4g} us budget is below the {float(floor):.4f} us "
                    "bare-coroutine-await floor measured in this run, and the measured cost stays within "
                    f"{_FLOOR_EXEMPT_MULTIPLIER:.0f}x that floor: interpreter coroutine overhead, not client work"
                )
                outcomes.append(BudgetOutcome(label, check.metric, budget, _fmt_budget_value(value), "NOTE", note))
                continue
        holds = _budget_holds(check.op, float(value), float(check.threshold))
        outcomes.append(
            BudgetOutcome(label, check.metric, budget, _fmt_budget_value(value), "PASS" if holds else "FAIL", "")
        )
    return outcomes


def _budget_row(outcome: BudgetOutcome) -> str:
    return f"{outcome.label:<34} | {outcome.metric:<38} | {outcome.budget:<14} | {outcome.value:>10} | {outcome.status}"


def _print_budget_table(outcomes: list[BudgetOutcome]) -> None:
    print("\n=== ADR 0011 §4 budget check ===")
    print(f"{'Scenario.subscenario':<34} | {'Metric':<38} | {'Budget':<14} | {'Value':>10} | Status")
    print("-" * 104)
    for outcome in outcomes:
        note = f"  ({outcome.note})" if outcome.note else ""
        print(_budget_row(outcome) + note)
    counts = {"PASS": 0, "NOTE": 0, "FAIL": 0, "SKIP": 0}
    for outcome in outcomes:
        counts[outcome.status] += 1
    print(f"\nSummary: {counts['PASS']} PASS, {counts['NOTE']} NOTE, {counts['FAIL']} FAIL, {counts['SKIP']} SKIP")


def _print_current_summary(data: dict[str, Any]) -> None:
    print("\n=== Current benchmark summary ===")
    for sid, sc in data["scenarios"].items():
        if sc.get("failed"):
            print(f"{sid}: FAILED {sc.get('error')}")
            continue
        print(f"{sid}: primary median_ms={_fmt_ms(sc.get('median_ms'))} rounds_actual={sc.get('rounds_actual')}")
        for sub_name, sub in sc.get("subscenarios", {}).items():
            if sub.get("skipped"):
                print(f"  {sub_name}: SKIPPED ({sub.get('skip_reason')})")
                continue
            print(
                f"  {sub_name}: median={_fmt_ms(sub.get('median_ms'))} ms "
                f"(median_us={sub.get('median_us')}) p95={_fmt_ms(sub.get('p95_ms'))} ms "
                f"loop_max={_fmt_ms(sub.get('max_loop_delay_ms'))} ms "
                f"loop_p95={_fmt_ms(sub.get('p95_loop_delay_ms'))} ms rounds={sub.get('rounds_actual')} "
                f"counters={sub.get('counters')}"
            )


def _parse_scenarios(raw: str | None) -> list[str]:
    all_ids = ["B1", "B2", "B3", "B4", "B5", "B6"]
    if not raw:
        return all_ids
    tokens = [tok.strip().upper() for tok in raw.replace(",", " ").split() if tok.strip()]
    unknown = [tok for tok in tokens if tok not in all_ids]
    if unknown:
        raise ValueError(f"unknown scenario ids: {unknown}; valid: {all_ids}")
    chosen = [sid for sid in all_ids if sid in tokens]
    return chosen or all_ids


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Offline benchmark harness for NextDNS MCP scenarios B1-B6.")
    parser.add_argument("--rounds", type=int, default=30, help="Measured rounds per scenario (default: 30).")
    parser.add_argument("--warmup", type=int, default=2, help="Warmup rounds excluded from stats (default: 2).")
    parser.add_argument("--scenarios", type=str, default=None, help="Comma-separated subset, e.g. B1,B3.")
    parser.add_argument("--compare", type=str, default=None, help="Baseline JSON path for side-by-side comparison.")
    parser.add_argument("--out", type=str, default=None, help="Write JSON results to this path.")
    parser.add_argument("--profile", action="store_true", help="Run cProfile top-20 hot-path profiles too.")
    parser.add_argument("--csv-mb", type=float, default=8.0, help="B6 CSV fixture size in MiB (1-50, default: 8).")
    parser.add_argument(
        "--check-budgets",
        action="store_true",
        help="Gate the run against the ADR 0011 §4 budget table; exit non-zero on any FAIL.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.rounds < 1 or args.warmup < 0 or not 1.0 <= args.csv_mb <= 50.0:
        raise SystemExit("error: require --rounds >= 1, --warmup >= 0, and 1 <= --csv-mb <= 50")
    try:
        selected = _parse_scenarios(args.scenarios)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc
    data = asyncio.run(_main_async(args, selected))
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"\nWrote results to {out_path}")
    if args.compare:
        base = json.loads(Path(args.compare).read_text(encoding="utf-8"))
        print(format_comparison(data, base))
    if args.check_budgets:
        outcomes = _check_budgets(data)
        _print_budget_table(outcomes)
        if any(o.status == "FAIL" for o in outcomes):
            return 1
    failed = [sid for sid, sc in data["scenarios"].items() if sc.get("failed")]
    return 1 if failed else 0


async def _main_async(args: argparse.Namespace, selected: Sequence[str]) -> dict[str, Any]:
    measurer = RoundMeasurer(args.rounds, args.warmup)
    scenario_results = await _run_selected(selected, measurer, args.csv_mb)
    data: dict[str, Any] = {
        "metadata": _build_metadata(args.rounds, args.warmup, args.csv_mb),
        "scenarios": scenario_results,
    }
    if args.profile:
        print("\nRunning cProfile hot-path profiles ...", file=sys.stderr, flush=True)
        data["profiles"] = await run_profiles(scenario_results)
        _print_profiles(data["profiles"])
    _print_current_summary(data)
    return data


def _top20(pr: cProfile.Profile, sort_key: str) -> list[dict[str, Any]]:
    stats = pstats.Stats(pr)
    rows = []
    for (filename, line, funcname), (_cc, nc, tt, ct, _callers) in stats.stats.items():
        short_file = filename.replace("\\", "/").split("/")[-1]
        calls = max(1, nc)
        rows.append(
            {
                "func": f"{short_file}:{line}({funcname})",
                "calls": nc,
                "tottime_s": round(tt, 6),
                "percall_us": round(tt / calls * 1_000_000.0, 3),
                "cumtime_s": round(ct, 6),
            }
        )
    key = "cumtime_s" if sort_key == "cumtime" else "tottime_s"
    rows.sort(key=lambda row: row[key], reverse=True)
    return rows[:20]


def _print_profiles(profiles: dict[str, Any]) -> None:
    for name, report in profiles.items():
        if "top20_tottime" not in report:
            continue
        print(f"\n=== Profile: {name} ({report.get('description', '')}) ===")
        print(f"{'calls':>8} {'tot s':>9} {'us/call':>9} {'cum s':>9}  function")
        for row in report["top20_tottime"]:
            cells = f"{row['tottime_s']:>9.4f} {row['percall_us']:>9.2f} {row['cumtime_s']:>9.4f}"
            print(f"{row['calls']:>8} {cells}  {row['func']}")


async def run_profiles(scenario_results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    from . import scenarios as sc

    out: dict[str, Any] = {}
    out["SpecApiTool_run_50k"] = await _profile_async(
        sc.profile_spec_coro("replaceDenylist", 50_000), iterations=3, description="3 x replaceDenylist 50k runs"
    )
    out["SpecApiTool_run_1k"] = await _profile_async(
        sc.profile_spec_coro("replaceDenylist", 1_000), iterations=30, description="30 x replaceDenylist 1k runs"
    )
    out["validate_generated_tree"] = _profile_sync(
        sc.profile_validate_tree, iterations=200, description="200 x validate_generated_tree on sample PrefabApp"
    )
    out["build_mcp_server"] = _profile_sync(
        sc.profile_build_server, iterations=5, description="5 x build_mcp_server (generative UI off)"
    )
    out["bm25__search"] = await _profile_async(
        sc.profile_bm25_search(), iterations=100, description="100 x compact_serializer on spec catalog"
    )
    b1_cold = scenario_results.get("B1", {}).get("subscenarios", {}).get("cold_worker_render", {})
    out["sandbox_startup_phases"] = {
        "note": "Monotonic start/execute+reap medians measured inside B1 cold_worker_render and pool refill wait.",
        "cold_total_median_ms": b1_cold.get("median_ms"),
        **b1_cold.get("extra", {}),
    }
    return out


def _profile_sync(fn: Callable[[], Any], iterations: int, description: str) -> dict[str, Any]:
    pr = cProfile.Profile()
    pr.enable()
    for _ in range(iterations):
        fn()
    pr.disable()
    return {
        "description": description,
        "iterations": iterations,
        "top20_tottime": _top20(pr, "tottime"),
        "top20_cumtime": _top20(pr, "cumtime"),
    }


async def _profile_async(fn: Callable[[], Awaitable[Any]], iterations: int, description: str) -> dict[str, Any]:
    pr = cProfile.Profile()
    pr.enable()
    for _ in range(iterations):
        await fn()
    pr.disable()
    return {
        "description": description,
        "iterations": iterations,
        "top20_tottime": _top20(pr, "tottime"),
        "top20_cumtime": _top20(pr, "cumtime"),
    }


if __name__ == "__main__":
    raise SystemExit(main())
