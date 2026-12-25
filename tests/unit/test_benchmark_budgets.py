"""Per-round extrema gates for the ADR 0011 §4 structural budget rows.

The budget table judges ``counters.*`` and ``extra.*`` rows on the min/max
observed across every measured round, never on the mean or median: a
minority round that breaks a structural bound must fail the gate even when
the aggregate blesses it. These tests pin the harness's extrema recording
(``counters_min``/``counters_max``/``extra_min``/``extra_max``) - including
the omission of keys missing from any measured round - and the fail-closed
evaluation of every Round-4 mixed-round counterexample, plus a uniform run
that must pass all 46 rows with 0 FAIL and 0 SKIP.
"""

from __future__ import annotations

import json
import statistics
from typing import Any

from benchmarks import harness


def _sub_from_rounds(
    name: str,
    *,
    rounds: int,
    counters: dict[str, list[float]] | None = None,
    extra: dict[str, list[float]] | None = None,
    median_ms: float = 1.0,
    median_us: float | None = None,
    p95_loop_delay_ms: float = 1.0,
    rss: dict[str, float] | None = None,
    flags: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A measured subscenario built from per-round samples, extrema included.

    The aggregates (mean counters, median extra) are what the pre-extrema gate
    evaluated; the extrema maps are what the Round-4 gate evaluates. Building
    both from the same samples keeps every counterexample honest: the
    aggregate that blessed the violating round sits next to the extrema that
    fail it.
    """
    counter_samples = counters or {}
    extra_samples = extra or {}
    sub: dict[str, Any] = {
        "name": name,
        "skipped": False,
        "rounds_actual": rounds,
        "median_ms": median_ms,
        "p95_loop_delay_ms": p95_loop_delay_ms,
        "counters": {key: statistics.fmean(vals) for key, vals in counter_samples.items()},
        "counters_min": {key: min(vals) for key, vals in counter_samples.items()},
        "counters_max": {key: max(vals) for key, vals in counter_samples.items()},
        "extra": {key: statistics.median(vals) for key, vals in extra_samples.items()},
        "extra_min": {key: min(vals) for key, vals in extra_samples.items()},
        "extra_max": {key: max(vals) for key, vals in extra_samples.items()},
    }
    if median_us is not None:
        sub["median_us"] = median_us
    if rss is not None:
        sub["rss"] = rss
    if flags:
        sub.update(flags)
    return sub


def _run_with(scenario_id: str, subs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Wrap subscenarios in the run shape ``_check_budgets`` consumes."""
    return {"scenarios": {scenario_id: {"subscenarios": subs}}}


def _row(outcomes: list[harness.BudgetOutcome], label: str, metric: str) -> harness.BudgetOutcome:
    """Fetch one budget row, failing loudly when the table lost it."""
    for outcome in outcomes:
        if outcome.label == label and outcome.metric == metric:
            return outcome
    raise AssertionError(f"no budget row for {label} {metric}")


async def test_roundmeasurer_records_extrema_across_mixed_rounds() -> None:
    """counters_min/max and extra_min/max bracket every round; aggregates stay alongside.

    Round 2 deliberately omits ``custom_counter`` and ``outbound_network_sockets``:
    a round that did not report the key demonstrated nothing for it, so the
    extrema maps omit the key entirely - the budget gate fails closed on it -
    while ``_counter_means`` and the extra median keep summarizing only the
    reporting rounds.
    """
    rounds: list[dict[str, Any]] = [
        {"custom_counter": 5.0, "payload": 100.0, "sockets": 0.0, "dumps": 0},
        {"payload": 3000.0, "dumps": 2},  # custom_counter and sockets absent this round
        {"custom_counter": 7.0, "payload": 200.0, "sockets": 0.0, "dumps": 1},
    ]
    calls = iter(rounds)

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        spec = next(calls)
        for _ in range(spec["dumps"]):
            json.dumps({"measured": True})  # counted by the harness's CounterScope
        counters: dict[str, Any] = {"payload_bytes": spec["payload"]}
        if "custom_counter" in spec:
            counters["custom_counter"] = spec["custom_counter"]
        extra: dict[str, Any] = {}
        if "sockets" in spec:
            extra["outbound_network_sockets"] = spec["sockets"]
        return {"counters": counters, "extra": extra}

    measurer = harness.RoundMeasurer(rounds=3, warmup=0)
    sub = await measurer.measure("mixed", run_once, min_loop_window_s=0.0, tracemalloc_passes=0)

    # Partially sampled keys are omitted from the extrema, never defaulted to 0.
    assert "custom_counter" not in sub["counters_min"]
    assert "custom_counter" not in sub["counters_max"]
    assert "outbound_network_sockets" not in sub["extra_min"]
    assert "outbound_network_sockets" not in sub["extra_max"]
    # The aggregates still summarize only the reporting rounds, as before.
    assert sub["counters"]["custom_counter"] == 6
    assert sub["extra"]["outbound_network_sockets"] == 0.0  # the median of [0.0, 0.0]
    # Keys sampled in every round keep their extrema.
    assert sub["counters_min"]["payload_bytes"] == 100
    assert sub["counters_max"]["payload_bytes"] == 3000
    # CounterScope saw 0, 2, and 1 json.dumps calls across the three rounds.
    assert sub["counters_min"]["json_dumps_count"] == 0
    assert sub["counters_max"]["json_dumps_count"] == 2
    assert sub["rounds_actual"] == 3
    assert sub["skipped"] is False


def test_partially_sampled_keys_omit_extrema_and_fail_closed() -> None:
    """A key reported in fewer rounds than were measured is omitted and FAILs the gate.

    ``subprocess_spawn_count`` is a STANDARD_COUNTER, and the zero-default
    loop in ``_build_measurement`` must not re-populate it after
    ``_sample_extremes`` dropped it for the missing round: an inferred
    ``(0.0, 0.0)`` would bless ``== 0`` or upper-bound budgets on a run
    whose rounds never demonstrated them. The partially sampled
    ``outbound_network_sockets`` is omitted from the extra extrema too, so
    both rows report FAIL on missing extrema while fully sampled rows still
    evaluate normally.
    """
    sub = harness._build_measurement(
        name="cold_worker_render",
        rounds_target=3,
        n_warm=0,
        iterations_per_round=1,
        round_walls_ms=[1.0, 2.0, 3.0],
        individual_ms=[],
        delays_ms=[0.5],
        rss_before_kb=100,
        rss_after_kb=100,
        rss_max_sampled_kb=100,
        vmhwm_kb=100,
        tm_bytes=[],
        counter_samples={
            # STANDARD_COUNTER reported in only 2 of the 3 measured rounds.
            "subprocess_spawn_count": [1.0, 1.0],
            "json_dumps_count": [0.0, 0.0, 0.0],
        },
        extra_samples={
            # extra key reported in only 2 of the 3 measured rounds.
            "outbound_network_sockets": [0.0, 0.0],
        },
    )
    assert "subprocess_spawn_count" not in sub["counters_min"]
    assert "subprocess_spawn_count" not in sub["counters_max"]
    assert "outbound_network_sockets" not in sub["extra_min"]
    assert "outbound_network_sockets" not in sub["extra_max"]
    # Fully sampled keys keep their extrema; aggregates still summarize.
    assert sub["counters_min"]["json_dumps_count"] == sub["counters_max"]["json_dumps_count"] == 0
    assert sub["counters"]["subprocess_spawn_count"] == 1
    assert sub["extra"]["outbound_network_sockets"] == 0.0
    outcomes = harness._check_budgets(_run_with("B1", {"cold_worker_render": sub}))
    spawn = _row(outcomes, "B1.cold_worker_render", "counters.subprocess_spawn_count")
    assert spawn.status == "FAIL"
    assert spawn.value == "n/a"
    assert "extrema" in spawn.note
    sockets = _row(outcomes, "B1.cold_worker_render", "extra.outbound_network_sockets")
    assert sockets.status == "FAIL"
    assert sockets.value == "n/a"
    assert "extrema" in sockets.note
    # The non-structural rows in the same subscenario still evaluate.
    assert _row(outcomes, "B1.cold_worker_render", "median_ms").status == "PASS"
    assert _row(outcomes, "B1.cold_worker_render", "flag.rounds_actual").status == "PASS"


async def test_roundmeasurer_single_round_min_equals_max() -> None:
    """One measured round: min == max == the observed value, not a mean of one."""

    async def run_once(_idx: int, _warm: bool) -> dict[str, Any]:
        return {"counters": {"payload_bytes": 408.0}, "extra": {"allow_net_flag_count": 0.0}}

    measurer = harness.RoundMeasurer(rounds=1, warmup=0)
    sub = await measurer.measure("single", run_once, min_loop_window_s=0.0, tracemalloc_passes=0)
    assert sub["counters_min"]["payload_bytes"] == sub["counters_max"]["payload_bytes"] == 408
    assert sub["extra_min"]["allow_net_flag_count"] == sub["extra_max"]["allow_net_flag_count"] == 0.0


def test_skipped_subscenario_carries_extrema_shape() -> None:
    """A skipped subscenario keeps the extrema keys so every result has one shape."""
    sub = harness.skipped_subscenario("cold_worker_render", "deno binary not found", 3)
    assert sub["counters_min"] == sub["counters_max"] == dict.fromkeys(harness.STANDARD_COUNTERS, 0)
    assert sub["extra_min"] == sub["extra_max"] == {}


def test_extrema_holds_judges_the_worst_round() -> None:
    """== demands both endpoints; upper bounds turn on max; lower bounds on min."""
    assert harness._extrema_holds("==", 1.0, 1.0, 1.0)
    assert not harness._extrema_holds("==", 0.0, 2.0, 1.0)  # mean/median 1.0 would bless [0, 1, 2]
    assert harness._extrema_holds("<=", 0.0, 3.0, 3.0)
    assert not harness._extrema_holds("<=", 2.0, 4.0, 3.0)  # median 3.0 would bless the 4
    assert harness._extrema_holds("<", 0.0, 2047.0, 2048.0)
    assert not harness._extrema_holds("<", 0.0, 3000.0, 2048.0)  # mean 1272 would bless the 3000
    assert harness._extrema_holds(">=", 30.0, 31.0, 30.0)
    assert not harness._extrema_holds(">=", 29.0, 31.0, 30.0)  # mean 30 would bless the 29


def test_b1_cold_worker_render_mixed_rounds_fail() -> None:
    """U1 counterexample: mean 1.0 and median 0.0 blessed a round that broke all 3 bounds.

    ``subprocess_spawn_count = [0, 1, 2]`` averages to exactly 1.0 and
    ``outbound_network_sockets``/``allow_net_flag_count`` of ``[0, 1, 0]``
    medians to 0.0, so the pre-extrema gate passed a cold render that
    spawned twice, opened an outbound socket, and granted --allow-net once.
    """
    sub = _sub_from_rounds(
        "cold_worker_render",
        rounds=3,
        counters={"subprocess_spawn_count": [0.0, 1.0, 2.0]},
        extra={"outbound_network_sockets": [0.0, 1.0, 0.0], "allow_net_flag_count": [0.0, 1.0, 0.0]},
        median_ms=1000.0,
    )
    assert sub["counters"]["subprocess_spawn_count"] == 1.0  # the mean that blessed [0, 1, 2]
    assert sub["extra"]["outbound_network_sockets"] == 0.0  # the median that blessed [0, 1, 0]
    outcomes = harness._check_budgets(_run_with("B1", {"cold_worker_render": sub}))
    spawn = _row(outcomes, "B1.cold_worker_render", "counters.subprocess_spawn_count")
    assert spawn.status == "FAIL"
    assert spawn.value == "[0..2]"  # the failing range, not the blessing mean
    sockets = _row(outcomes, "B1.cold_worker_render", "extra.outbound_network_sockets")
    assert sockets.status == "FAIL"
    assert sockets.value == "[0..1]"
    allow_net = _row(outcomes, "B1.cold_worker_render", "extra.allow_net_flag_count")
    assert allow_net.status == "FAIL"
    assert allow_net.value == "[0..1]"


def test_b3_replace_denylist_50000_mixed_rounds_fail() -> None:
    """U1 counterexample: chunk-serialization mean 25.0 and a median-1 kwarg miss blessed.

    ``pydantic_to_json_count = [24, 25, 26]`` means exactly 25.0 while
    ``content_kwarg_count = [1, 0, 1]`` medians to 1.0, so the pre-extrema
    gate passed rounds that serialized 24 or 26 chunks and a round that
    encoded the body without the ``content`` kwarg.
    """
    sub = _sub_from_rounds(
        "replaceDenylist_50000",
        rounds=3,
        counters={
            "pydantic_to_json_count": [24.0, 25.0, 26.0],
            "json_dumps_count": [0.0, 0.0, 0.0],
            "jsonschema_iter_errors_count": [0.0, 0.0, 0.0],
        },
        extra={"content_kwarg_count": [1.0, 0.0, 1.0], "json_body_kwarg_count": [0.0, 0.0, 0.0]},
        median_ms=20.0,
    )
    assert sub["counters"]["pydantic_to_json_count"] == 25.0  # the mean that blessed [24, 25, 26]
    assert sub["extra"]["content_kwarg_count"] == 1.0  # the median that blessed [1, 0, 1]
    outcomes = harness._check_budgets(_run_with("B3", {"replaceDenylist_50000": sub}))
    pydantic = _row(outcomes, "B3.replaceDenylist_50000", "counters.pydantic_to_json_count")
    assert pydantic.status == "FAIL"
    assert pydantic.value == "[24..26]"
    kwarg = _row(outcomes, "B3.replaceDenylist_50000", "extra.content_kwarg_count")
    assert kwarg.status == "FAIL"
    assert kwarg.value == "[0..1]"
    # The uniform rows in the same subscenario still pass.
    assert _row(outcomes, "B3.replaceDenylist_50000", "counters.json_dumps_count").status == "PASS"
    assert _row(outcomes, "B3.replaceDenylist_50000", "extra.json_body_kwarg_count").status == "PASS"


def test_b6_csv_escape_mixed_rounds_fail() -> None:
    """U1 counterexample: median 1.0 blessed a round that wrote the wrong mode and row count.

    ``output_mode_0600 = [1, 0, 1]`` and ``exact_logical_row_count = [1, 0, 1]``
    both median to 1.0, so the pre-extrema gate passed a CSV escape that
    once wrote a non-0600 file and once lost an embedded-CRLF logical row.
    """
    sub = _sub_from_rounds(
        "csv_escape",
        rounds=3,
        counters={"disk_files_created": [1.0, 1.0, 1.0]},
        extra={"output_mode_0600": [1.0, 0.0, 1.0], "exact_logical_row_count": [1.0, 0.0, 1.0]},
        median_ms=5.0,
        rss={"rss_peak_delta_kb": 1000.0},
    )
    assert sub["extra"]["output_mode_0600"] == 1.0  # the median that blessed [1, 0, 1]
    outcomes = harness._check_budgets(_run_with("B6", {"csv_escape": sub}))
    mode = _row(outcomes, "B6.csv_escape", "extra.output_mode_0600")
    assert mode.status == "FAIL"
    assert mode.value == "[0..1]"
    rows = _row(outcomes, "B6.csv_escape", "extra.exact_logical_row_count")
    assert rows.status == "FAIL"
    assert rows.value == "[0..1]"
    assert _row(outcomes, "B6.csv_escape", "counters.disk_files_created").status == "PASS"


def test_b4_search_tools_zero_hit_payload_max_fails() -> None:
    """U1 counterexample: mean 1272 < 2048 blessed a 3000-byte round; the max fails."""
    sub = _sub_from_rounds(
        "search_tools_zero_hit",
        rounds=3,
        counters={"payload_bytes": [408.0, 408.0, 3000.0]},
        median_ms=4.0,
    )
    assert sub["counters"]["payload_bytes"] == 1272.0  # < 2048 on the mean alone
    outcomes = harness._check_budgets(_run_with("B4", {"search_tools_zero_hit": sub}))
    row = _row(outcomes, "B4.search_tools_zero_hit", "counters.payload_bytes")
    assert row.status == "FAIL"
    assert row.value == "3000"  # the < bound turns on the maximum round


def test_missing_extrema_maps_fail_closed() -> None:
    """A pre-extrema (or hand-built) result has no per-round data: structural rows fail closed.

    The aggregates alone must not bless the rows: ``subprocess_spawn_count``
    mean 1.0 and ``outbound_network_sockets`` median 0.0 would have passed
    the old gate, so both rows FAIL while the non-structural rows still
    evaluate their scalars.
    """
    sub: dict[str, Any] = {
        "name": "cold_worker_render",
        "skipped": False,
        "rounds_actual": 3,
        "median_ms": 1000.0,
        "counters": {"subprocess_spawn_count": 1.0},
        "extra": {"outbound_network_sockets": 0.0, "allow_net_flag_count": 0.0},
    }
    outcomes = harness._check_budgets(_run_with("B1", {"cold_worker_render": sub}))
    spawn = _row(outcomes, "B1.cold_worker_render", "counters.subprocess_spawn_count")
    assert spawn.status == "FAIL"
    assert spawn.value == "n/a"
    assert "extrema" in spawn.note
    sockets = _row(outcomes, "B1.cold_worker_render", "extra.outbound_network_sockets")
    assert sockets.status == "FAIL"
    allow_net = _row(outcomes, "B1.cold_worker_render", "extra.allow_net_flag_count")
    assert allow_net.status == "FAIL"
    # Non-structural rows keep their scalar evaluation.
    assert _row(outcomes, "B1.cold_worker_render", "median_ms").status == "PASS"
    assert _row(outcomes, "B1.cold_worker_render", "flag.rounds_actual").status == "PASS"


def test_undemonstrated_key_fails_closed() -> None:
    """The maps exist but neither the samples nor the aggregate ever carried the key."""
    sub: dict[str, Any] = {
        "name": "csv_escape",
        "skipped": False,
        "rounds_actual": 30,
        "median_ms": 5.0,
        "counters": {},
        "counters_min": {},
        "counters_max": {},
        "extra": {},
        "extra_min": {},
        "extra_max": {},
    }
    outcomes = harness._check_budgets(_run_with("B6", {"csv_escape": sub}))
    row = _row(outcomes, "B6.csv_escape", "counters.disk_files_created")
    assert row.status == "FAIL"
    assert row.value == "n/a"
    assert "extrema" in row.note


def _post_measurement_scalar_sub(iter_errors: float, *, record_extrema: bool = False) -> dict[str, Any]:
    """A B3-style sub whose iter-error counter was measured once outside the round loop.

    ``record_extrema`` mirrors what scenarios.py now does: the single
    post-measurement count is also recorded in the extrema maps as both
    endpoints (min == max). Without it the key exists only in the aggregate
    ``counters``/``extra`` maps.
    """
    sub: dict[str, Any] = {
        "name": "replaceDenylist_50000",
        "skipped": False,
        "rounds_actual": 30,
        "median_ms": 20.0,
        "p95_loop_delay_ms": 5.0,
        "counters": {
            "json_dumps_count": 0,
            "pydantic_to_json_count": 25,
            # Measured post-measurement: never in any round's samples, so
            # the aggregate carries the single value.
            "jsonschema_iter_errors_count": iter_errors,
        },
        "counters_min": {"json_dumps_count": 0, "pydantic_to_json_count": 25},
        "counters_max": {"json_dumps_count": 0, "pydantic_to_json_count": 25},
        "extra": {
            "json_body_kwarg_count": 0.0,
            "content_kwarg_count": 1.0,
            "jsonschema_iter_errors_per_call": float(iter_errors),
        },
        "extra_min": {"json_body_kwarg_count": 0.0, "content_kwarg_count": 1.0},
        "extra_max": {"json_body_kwarg_count": 0.0, "content_kwarg_count": 1.0},
    }
    if record_extrema:
        sub["counters_min"]["jsonschema_iter_errors_count"] = iter_errors
        sub["counters_max"]["jsonschema_iter_errors_count"] = iter_errors
        sub["extra_min"]["jsonschema_iter_errors_per_call"] = float(iter_errors)
        sub["extra_max"]["jsonschema_iter_errors_per_call"] = float(iter_errors)
    return sub


def test_post_measurement_scalar_without_extrema_fails_closed() -> None:
    """A structural key missing from the extrema maps fails closed on the aggregate.

    B3's ``jsonschema_iter_errors_count`` is counted once outside the round
    loop. If the result carries it only in the aggregate ``counters``/``extra``
    maps, the gate has no per-round endpoints to judge: the row FAILs even
    when the aggregate value satisfies the budget (0.0 == 0.0), instead of
    blessing the aggregate. Only a result that records the measurement in
    ``*_min``/``*_max`` - as scenarios.py now does - is judged on its
    endpoints: 0.0 passes, a violating count still fails.
    """
    orphan = _post_measurement_scalar_sub(0.0)
    assert "jsonschema_iter_errors_count" not in orphan["counters_min"]
    assert "jsonschema_iter_errors_count" not in orphan["counters_max"]
    assert orphan["counters"]["jsonschema_iter_errors_count"] == 0.0  # matches the budget
    outcomes = harness._check_budgets(_run_with("B3", {"replaceDenylist_50000": orphan}))
    row = _row(outcomes, "B3.replaceDenylist_50000", "counters.jsonschema_iter_errors_count")
    assert row.status == "FAIL"
    assert row.value == "n/a"
    assert "extrema" in row.note
    # The aggregate-only extra key is undemonstrated too, never judged on the aggregate.
    assert harness._structural_spread(orphan, "extra.jsonschema_iter_errors_per_call") is None
    # The keys that do carry extrema still evaluate normally.
    assert _row(outcomes, "B3.replaceDenylist_50000", "counters.pydantic_to_json_count").status == "PASS"

    # With the min == max endpoints recorded (scenarios.py's shape), judged.
    clean = _post_measurement_scalar_sub(0.0, record_extrema=True)
    outcomes = harness._check_budgets(_run_with("B3", {"replaceDenylist_50000": clean}))
    row = _row(outcomes, "B3.replaceDenylist_50000", "counters.jsonschema_iter_errors_count")
    assert row.status == "PASS"
    assert row.value == "0"

    violating = _post_measurement_scalar_sub(1.0, record_extrema=True)
    outcomes = harness._check_budgets(_run_with("B3", {"replaceDenylist_50000": violating}))
    row = _row(outcomes, "B3.replaceDenylist_50000", "counters.jsonschema_iter_errors_count")
    assert row.status == "FAIL"


def _uniform_run() -> dict[str, Any]:
    """A synthetic run satisfying all 46 ADR 0011 §4 rows with uniform rounds.

    Every structural key reports the same value in every measured round, so
    min == max == the bound's neighbor and the extrema gate blesses exactly
    what the old mean/median gate blessed - the gate tightened, the budget
    table did not move.
    """
    return {
        "scenarios": {
            "B1": {
                "subscenarios": {
                    "cold_worker_render": _sub_from_rounds(
                        "cold_worker_render",
                        rounds=3,
                        counters={"subprocess_spawn_count": [1.0, 1.0, 1.0]},
                        extra={
                            "outbound_network_sockets": [0.0, 0.0, 0.0],
                            "allow_net_flag_count": [0.0, 0.0, 0.0],
                        },
                        median_ms=1000.0,
                    ),
                    "pool_ready_render": _sub_from_rounds(
                        "pool_ready_render",
                        rounds=3,
                        counters={"subprocess_spawn_count": [0.0, 0.0, 0.0]},
                        median_ms=50.0,
                    ),
                    "burst_4_concurrent_cold": _sub_from_rounds(
                        "burst_4_concurrent_cold",
                        rounds=1,
                        extra={"peak_deno_processes": [2.0]},
                    ),
                }
            },
            "B2": {
                "subscenarios": {
                    "http_gzip": _sub_from_rounds(
                        "http_gzip",
                        rounds=30,
                        extra={"nextdns_renderer_uri_count": [1.0] * 30},
                        median_ms=100.0,
                    ),
                    "http_gzip_q0": _sub_from_rounds(
                        "http_gzip_q0",
                        rounds=30,
                        flags={"uncompressed_identity_verified": True},
                    ),
                }
            },
            "B3": {
                "subscenarios": {
                    "replaceDenylist_50000": _sub_from_rounds(
                        "replaceDenylist_50000",
                        rounds=30,
                        counters={
                            "jsonschema_iter_errors_count": [0.0] * 30,
                            "json_dumps_count": [0.0] * 30,
                            "pydantic_to_json_count": [25.0] * 30,
                        },
                        extra={
                            "json_body_kwarg_count": [0.0] * 30,
                            "content_kwarg_count": [1.0] * 30,
                        },
                        median_ms=20.0,
                        p95_loop_delay_ms=5.0,
                    ),
                    "replaceDenylist_1000": _sub_from_rounds(
                        "replaceDenylist_1000",
                        rounds=30,
                        counters={
                            "jsonschema_iter_errors_count": [0.0] * 30,
                            "json_dumps_count": [0.0] * 30,
                            "pydantic_to_json_count": [1.0] * 30,
                        },
                        extra={
                            "json_body_kwarg_count": [0.0] * 30,
                            "content_kwarg_count": [1.0] * 30,
                        },
                        median_ms=1.0,
                    ),
                }
            },
            "B4": {
                "subscenarios": {
                    "get_async_warm": _sub_from_rounds(
                        "get_async_warm",
                        rounds=30,
                        counters={"create_task_count": [0.0] * 30},
                        median_us=0.1,
                    ),
                    "get_sync_warm": _sub_from_rounds("get_sync_warm", rounds=30, median_us=0.04),
                    "search_tools_zero_hit": _sub_from_rounds(
                        "search_tools_zero_hit",
                        rounds=30,
                        counters={"payload_bytes": [408.0] * 30},
                        median_ms=4.0,
                    ),
                }
            },
            "B5": {
                "subscenarios": {
                    "concurrent_get_100": _sub_from_rounds(
                        "concurrent_get_100",
                        rounds=30,
                        counters={"upstream_request_count": [1.0] * 30},
                    ),
                    "sequential_get_100_no_cache": _sub_from_rounds(
                        "sequential_get_100_no_cache",
                        rounds=30,
                        counters={"upstream_request_count": [100.0] * 30},
                    ),
                }
            },
            "B6": {
                "subscenarios": {
                    "csv_escape": _sub_from_rounds(
                        "csv_escape",
                        rounds=30,
                        counters={"disk_files_created": [1.0] * 30},
                        extra={
                            "output_mode_0600": [1.0] * 30,
                            "exact_logical_row_count": [1.0] * 30,
                        },
                        rss={"rss_peak_delta_kb": 1000.0},
                    ),
                }
            },
        }
    }


def test_uniform_valid_run_passes_all_46_rows() -> None:
    """Every budget row PASSes when all measured rounds are uniform and valid."""
    assert len(harness._BUDGET_CHECKS) == 46  # the ADR 0011 §4 table, one-for-one
    outcomes = harness._check_budgets(_uniform_run())
    assert len(outcomes) == 46
    assert all(outcome.status == "PASS" for outcome in outcomes)
    assert not any(outcome.status in ("FAIL", "SKIP") for outcome in outcomes)
