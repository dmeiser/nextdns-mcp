"""Unit tests for the per-run orchestration in scripts/ai_e2e_run.py.

Covers receipt-gated teardown, MCP/REST deletion fallbacks, stray-profile
sweeps, crash-safe teardown, profile self-healing and adoption, transient
retries (including rate-limit pauses), child-resource equivalence, outage and
instrument-read notes, and scratch/TMPDIR restoration in run_harness_scoped.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _run_mod(harness: Any) -> Any:
    return importlib.import_module("scripts.ai_e2e_run")


def _p(monkeypatch: pytest.MonkeyPatch, run_mod: Any, harness: Any, name: str, value: Any) -> None:
    """Patch a collaborator wherever it is bound.

    ai_e2e_run imports its siblings by name, so a test that patches only the
    facade (scripts.ai_e2e_harness) would miss the reference run_mod already
    holds in its own namespace.
    """
    monkeypatch.setattr(harness, name, value, raising=False)
    monkeypatch.setattr(run_mod, name, value, raising=False)


def _recording_step(order: list[str], name: str) -> Callable[..., Awaitable[None]]:
    async def _step(*args: object) -> None:
        order.append(name)

    return _step


def _scratch_stub(path: Path) -> Callable[[], Path]:
    def _prepare() -> Path:
        path.mkdir(parents=True, exist_ok=True)
        os.environ["TMPDIR"] = str(path)
        tempfile.tempdir = str(path)
        return path

    return _prepare


def _make_step(
    harness: Any,
    *,
    id: str = "profiles.list",
    section: str = "profiles",
    prompt: str = "List {profile_id}",
    verify: str = "tool_ok",
) -> Any:
    return harness.Step(id=id, section=section, tool="listProfiles", description=id, prompt=prompt, verify=verify)


def _make_state(harness: Any, tmp_path: Path, selected: list[tuple[int, Any]] | None = None, **cfg_kw: Any) -> Any:
    run_mod = _run_mod(harness)
    cfg = harness.HarnessConfig(**cfg_kw)
    return run_mod._RunState(
        config=cfg,
        targets=harness.TaskTargets(profile_name="P", tag="t0"),
        report=harness.Report(),
        workdir=tmp_path,
        call_log=tmp_path / harness.CALL_LOG_NAME,
        step_cfg=cfg,
        selected=selected if selected is not None else [(1, _make_step(harness))],
        total=1,
    )


class _Rest:
    def __init__(self, delete_results: list[Any] | None = None, get_results: list[Any] | None = None) -> None:
        self.delete_results = list(delete_results or [{"ok": True}])
        self.get_results = list(get_results or [])
        self.deletes: list[str] = []
        self.gets: list[str] = []

    async def rest_delete(self, path: str) -> Any:
        self.deletes.append(path)
        return self.delete_results.pop(0)

    async def rest_get(self, path: str, params: Any = None) -> Any:
        self.gets.append(path)
        if self.get_results:
            return self.get_results.pop(0)
        return {"status": 404, "ok": False, "body": {}}

    async def find_profile(self, name: str) -> Any:
        return None


def test_teardown_receipt_gate_and_cleanup_verdict(harness: Any, tmp_path: Path) -> None:
    run_mod = _run_mod(harness)
    state = _make_state(harness, tmp_path)
    state.pid = "unproven"
    assert run_mod._check_teardown_receipt(state) == ""
    assert state.pid == ""
    assert "no createProfile receipt" in state.report.notes[-1]

    state.pid = "proven"
    state.created_ids.add("proven")
    assert run_mod._check_teardown_receipt(state) == "proven"
    state.pid = ""
    assert run_mod._check_teardown_receipt(state) == ""

    run_mod._cleanup_verdict(state, "proven", True)
    assert state.report.cleanup.startswith("clean:")
    assert state.report.profile_id == "proven"
    run_mod._cleanup_verdict(state, "proven", False)
    assert state.report.cleanup == "FAILED (profile still present)"


async def test_delete_via_mcp_and_rest_fallbacks(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    state = _make_state(harness, tmp_path)
    client = _Rest(delete_results=[{"ok": False}, {"ok": False}, {"ok": True}])
    monkeypatch.setattr(run_mod.asyncio, "sleep", AsyncMock(return_value=None))
    _p(monkeypatch, run_mod, harness, "_profile_gone", AsyncMock(return_value=(True, harness.ABSENT)))

    async def _raise_delete(cfg: Any, pid: str) -> str:
        raise RuntimeError("mcp down")

    _p(monkeypatch, run_mod, harness, "_harness_delete_profile", _raise_delete)
    assert await run_mod._delete_via_mcp(state, client, "pid1") is True

    _p(monkeypatch, run_mod, harness, "_harness_delete_profile", AsyncMock(return_value=""))
    assert await run_mod._delete_via_mcp(state, client, "pid1") is True

    # Exhaust all four REST attempts without success, then one that succeeds on retry 2.
    client = _Rest(delete_results=[{"ok": False}] * 4)
    assert await run_mod._delete_via_rest(state, client, "pid1") is True
    assert len(client.deletes) == 4


async def test_teardown_owned_profile_paths(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    state = _make_state(harness, tmp_path)
    client = _Rest()
    _p(
        monkeypatch,
        run_mod,
        harness,
        "_sweep_stray_profiles",
        lambda m, created, keep, **kw: asyncio.sleep(0, result=""),
    )

    # No profile id at all.
    await run_mod._teardown_profiles(state, client)
    assert state.report.cleanup == "skipped (test profile not found on the server)"

    # Already gone.
    state.pid = "pid1"
    state.created_ids.add("pid1")
    _p(
        monkeypatch,
        run_mod,
        harness,
        "_profile_gone",
        lambda m, pid, t: asyncio.sleep(0, result=(True, harness.ABSENT)),
    )
    await run_mod._teardown_profiles(state, client)
    assert state.report.cleanup.startswith("clean:")

    # Needs MCP teardown, MCP succeeds.
    _p(monkeypatch, run_mod, harness, "needs_harness_teardown", lambda sel: True)
    _p(
        monkeypatch,
        run_mod,
        harness,
        "_profile_gone",
        lambda m, pid, t: asyncio.sleep(0, result=(False, harness.PRESENT)),
    )
    _p(monkeypatch, run_mod, harness, "_delete_via_mcp", lambda s, m, pid: asyncio.sleep(0, result=True))
    await run_mod._teardown_profiles(state, client)
    assert state.report.cleanup.startswith("clean:")

    # MCP teardown fails -> falls back to REST; sweep emits a note.
    _p(monkeypatch, run_mod, harness, "_delete_via_mcp", lambda s, m, pid: asyncio.sleep(0, result=False))
    _p(monkeypatch, run_mod, harness, "_delete_via_rest", lambda s, m, pid: asyncio.sleep(0, result=False))
    _p(
        monkeypatch,
        run_mod,
        harness,
        "_sweep_stray_profiles",
        lambda m, created, keep, **kw: asyncio.sleep(0, result="swept 1 stray"),
    )
    await run_mod._teardown_profiles(state, client)
    assert state.report.cleanup == "FAILED (profile still present)"
    assert "swept 1 stray" in state.report.notes

    # Non-targeted run skips MCP teardown.
    _p(monkeypatch, run_mod, harness, "needs_harness_teardown", lambda sel: False)
    called: list[str] = []

    async def _rest_only(s: Any, m: Any, pid: str) -> bool:
        called.append(pid)
        return True

    _p(monkeypatch, run_mod, harness, "_delete_via_rest", _rest_only)
    await run_mod._teardown_profiles(state, client)
    assert called == ["pid1"]


async def test_teardown_profiles_crash_unwinding_preserves_original_exception(
    harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_mod = _run_mod(harness)
    state = _make_state(harness, tmp_path)
    state.pid = "pid1"

    async def _boom(s: Any, m: Any) -> None:
        raise RuntimeError("teardown exploded")

    _p(monkeypatch, run_mod, harness, "_teardown_owned_profile", _boom)
    with pytest.raises(RuntimeError, match="teardown exploded"):
        await run_mod._teardown_profiles(state, None)

    async def _mid_crash() -> None:
        try:
            raise ValueError("original crash")
        finally:
            await run_mod._teardown_profiles(state, None)

    with pytest.raises(ValueError, match="original crash"):
        await _mid_crash()
    assert "teardown interrupted while a mid-run crash was unwinding" in state.report.notes[-1]


async def test_setup_heal_and_adopt_profile(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    state = _make_state(harness, tmp_path)
    client = _Rest()

    _p(monkeypatch, run_mod, harness, "needs_harness_setup", lambda sel: False)
    await run_mod._setup_test_profile(state)
    assert state.pid == ""

    _p(monkeypatch, run_mod, harness, "needs_harness_setup", lambda sel: True)
    _p(
        monkeypatch,
        run_mod,
        harness,
        "_harness_provision_profile",
        lambda cfg, t: asyncio.sleep(0, result=("pid-setup", "created")),
    )
    await run_mod._setup_test_profile(state)
    assert state.pid == "pid-setup" and state.created_ids == {"pid-setup"}
    assert state.report.setup == "created" and state.report.profile_id == "pid-setup"

    # Self-heal: same id is a no-op; new id records a note; empty id clears created set addition.
    _p(monkeypatch, run_mod, harness, "_self_heal_profile", lambda m, pid, t: asyncio.sleep(0, result=pid))
    await run_mod._heal_profile(state, client)
    assert state.report.notes == []

    _p(monkeypatch, run_mod, harness, "_self_heal_profile", lambda m, pid, t: asyncio.sleep(0, result="pid-healed"))
    await run_mod._heal_profile(state, client)
    assert state.pid == "pid-healed" and "pid-healed" in state.created_ids
    assert "self-heal" in state.report.notes[-1]

    _p(monkeypatch, run_mod, harness, "_self_heal_profile", lambda m, pid, t: asyncio.sleep(0, result=""))
    await run_mod._heal_profile(state, client)
    assert state.pid == ""

    # Adoption: no profile, unproven profile, and proven profile.
    await run_mod._adopt_profile_id(state, client)
    assert state.pid == ""

    async def _find_other(name: str) -> dict[str, str] | None:
        return {"id": "pid-other"} if name == "P" else None

    monkeypatch.setattr(client, "find_profile", _find_other)
    await run_mod._adopt_profile_id(state, client)
    assert state.pid == ""
    assert "has no createProfile receipt from this run" in state.report.notes[-1]

    state.created_ids.add("pid-other")
    await run_mod._adopt_profile_id(state, client)
    assert state.pid == "pid-other" and state.report.profile_id == "pid-other"


def test_plot_profile_resolution_and_prompt_rendering(
    harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_mod = _run_mod(harness)
    plot_step = _make_step(harness, id="plots.status", section="plots", prompt="Chart {profile_id}")
    state = _make_state(harness, tmp_path, selected=[(1, plot_step)])
    state.pid = "pid-test"
    client = _Rest()

    monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)
    _p(monkeypatch, run_mod, harness, "_ensure_plot_profile", lambda m, pid, **kw: asyncio.sleep(0, result=("", "")))
    asyncio.run(run_mod._resolve_plot_profile(state, client))

    written: list[str] = []
    _p(monkeypatch, run_mod, harness, "write_mcp_config", lambda cfg, wd: written.append(str(wd)))
    _p(monkeypatch, run_mod, harness, "_protect_server_profile", lambda cfg, pid: None)
    monkeypatch.setenv("NEXTDNS_PLOT_PROFILE", "plot-prod")
    _p(
        monkeypatch,
        run_mod,
        harness,
        "_ensure_plot_profile",
        lambda m, pid, **kw: asyncio.sleep(0, result=("plot-prod", "using plot-prod")),
    )
    asyncio.run(run_mod._resolve_plot_profile(state, client))
    assert written == [str(tmp_path)]
    assert "using plot-prod" in state.report.notes

    prompt, pid = run_mod._render_step_prompt(state, plot_step)
    assert (prompt, pid) == ("Chart plot-prod", "plot-prod")

    plain_step = _make_step(harness, prompt="List {profile_id}")
    prompt, pid = run_mod._render_step_prompt(state, plain_step)
    assert (prompt, pid) == ("List pid-test", "pid-test")

    monkeypatch.delenv("NEXTDNS_PLOT_PROFILE")
    # Plot profile resolution now writes onto state.plot_profile itself, not the
    # process env; clear the attribute to exercise the no-plot fallback branch.
    state.plot_profile = ""
    prompt, pid = run_mod._render_step_prompt(state, plot_step)
    assert (prompt, pid) == ("Chart pid-test", "pid-test")

    # Reprotect is a no-op without the env var.
    monkeypatch.delenv("NEXTDNS_PLOT_PROFILE", raising=False)
    run_mod._reprotect_plot_profile(state)


def test_record_attempt_and_transient_decision(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    state = _make_state(harness, tmp_path)
    log = tmp_path / harness.CALL_LOG_NAME
    log.write_text("existing\n")
    assert run_mod._call_log_offset(state) == len("existing\n")
    assert run_mod._call_log_offset(_make_state(harness, tmp_path / "sub")) == 0

    run = harness.ActorRun(
        ok=True,
        tool_calls=[harness.ToolCall("search_tools", {"q": "x"}, result_text="res"), harness.ToolCall("search_tools")],
        final_text="done",
        stderr="warn",
        raw_lines=["line1", "line2"],
    )
    create_record = {"ok": True, "endpoint": harness._endpoint("createProfile"), "evidence": {"created_id": "c1"}}
    _p(monkeypatch, run_mod, harness, "_read_new_calls", lambda path, off: [create_record])
    calls = run_mod._record_attempt(state, run, 9)
    assert len(calls) == 1
    assert state.total_events == 2 and state.tools_used == ["search_tools"]
    assert state.last_stderr == "warn" and list(state.all_raw) == ["line1", "line2"]
    assert state.created_ids == {"c1"}

    attempts: dict[str, int] = dict.fromkeys(harness.TRANSIENT_ATTEMPTS, 0)
    transients: list[str] = []
    assert run_mod._transient_decision("", "why", attempts, transients) is False
    assert run_mod._transient_decision("unknown-tool", "why", attempts, transients) is True
    assert attempts["unknown-tool"] == 1 and transients == ["unknown-tool: why"]
    attempts["unknown-tool"] = harness.TRANSIENT_ATTEMPTS["unknown-tool"]
    assert run_mod._transient_decision("unknown-tool", "why", attempts, transients) is False


async def test_equivalent_truth_and_read_child_truth(harness: Any, tmp_path: Path) -> None:
    run_mod = _run_mod(harness)
    eq = {"equivalent": {"field": "x"}}
    assert await run_mod._equivalent_truth(_Rest(), {}, "pid1") is None
    assert await run_mod._equivalent_truth(_Rest(), eq, "pid1") is None
    assert await run_mod._equivalent_truth(_Rest(), {"endpoints": ["/profiles/{profile_id}/security"]}, "pid1") is None

    for bad in ({"ok": False}, "not-a-dict", {"ok": True, "body": []}):
        client = _Rest(get_results=[bad])
        assert (
            await run_mod._equivalent_truth(
                client, {**eq, "endpoints": ["GET /profiles/{profile_id}/security"]}, "pid1"
            )
            is None
        )
        assert client.gets == ["/profiles/pid1/security"]

    client = _Rest(get_results=[{"ok": True, "body": {"data": {"x": 1}}}])
    assert await run_mod._equivalent_truth(
        client, {**eq, "endpoints": ["/profiles/{profile_id}/security"]}, "pid1"
    ) == {"x": 1}


async def test_attempt_step_verdict_and_transient_flag(
    harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_mod = _run_mod(harness)
    step = _make_step(harness)
    step.expect = {"tool": "listProfiles"}
    state = _make_state(harness, tmp_path, selected=[(1, step)])
    run = harness.ActorRun(ok=True, tool_calls=[harness.ToolCall("listProfiles", result_text="{}")])
    _p(monkeypatch, run_mod, harness, "run_actor", lambda cfg, prompt, wd, retries=0: asyncio.sleep(0, result=run))
    _p(monkeypatch, run_mod, harness, "_read_new_calls", lambda path, off: [])
    _p(
        monkeypatch,
        run_mod,
        harness,
        "verify_step",
        lambda m, t, pid, s: asyncio.sleep(0, result=("passed", "", "", {})),
    )

    attempts: dict[str, int] = dict.fromkeys(harness.TRANSIENT_ATTEMPTS, 0)
    # Expected call fails -> overall status flips to failed, but not a transient actor failure.
    _p(
        monkeypatch,
        run_mod,
        harness,
        "_expected_call_ok",
        lambda calls, exp, pid, alt_pid=None, equivalent_truth=None: (False, "missing listProfiles"),
    )
    att = await run_mod._attempt_step(state, None, step, "p", "pid1", [], attempts)
    assert att.status == "failed" and att.error == "missing listProfiles" and att.transient is False

    # Failed with transient unknown-tool reported by the client -> transient True.
    run.error = "unknown tool: x"
    _p(
        monkeypatch,
        run_mod,
        harness,
        "verify_step",
        lambda m, t, pid, s: asyncio.sleep(0, result=("failed", "unknown tool: x", "", {})),
    )
    att = await run_mod._attempt_step(state, None, step, "p", "pid1", [], attempts)
    assert att.transient is True


async def test_note_outage_and_instrument_read(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    state = _make_state(harness, tmp_path)
    clean = harness.ActorRun(ok=True)
    outage = harness.ActorRun(ok=False, error="provider_model_doesnt_exist")
    run_mod._note_outage(state, clean)
    assert state.outage_streak == 0
    for expected in (1, 2):
        _p(monkeypatch, run_mod, harness, "_provider_outage", lambda r: True)
        run_mod._note_outage(state, outage)
        assert state.outage_streak == expected and state.aborted_reason == ""
    run_mod._note_outage(state, outage)
    assert state.aborted_reason != "" and "provider outage after 1 step(s)" in state.report.notes[-1]
    _p(monkeypatch, run_mod, harness, "_provider_outage", lambda r: False)
    run_mod._note_outage(state, clean)
    assert state.outage_streak == 0

    call_log = tmp_path / harness.CALL_LOG_NAME
    call_log.write_text("{}\n")
    reader = harness.ActorRun(tool_calls=[harness.ToolCall("read_file", {"path": str(call_log)})])
    _p(monkeypatch, run_mod, harness, "_actor_read_the_instrument", lambda r, p: True)
    run_mod._note_instrument_read(state, reader)
    run_mod._note_instrument_read(state, reader)
    assert sum("actor read the harness call log" in n for n in state.report.notes) == 1
    state.instrument_read = False
    _p(monkeypatch, run_mod, harness, "_actor_read_the_instrument", lambda r, p: False)
    run_mod._note_instrument_read(state, clean)
    assert state.instrument_read is False


async def test_attempt_all_retries_and_rate_limit_pause(
    harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_mod = _run_mod(harness)
    step = _make_step(harness)
    state = _make_state(harness, tmp_path, selected=[(1, step)])
    run = harness.ActorRun(ok=True)
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(run_mod.asyncio, "sleep", _sleep)
    outcomes = [True, False]

    async def _fake_attempt(
        state: Any, m: Any, step: Any, prompt: str, pid: str, transients: list[str], attempts: dict[str, int]
    ) -> Any:
        retry = outcomes.pop(0)
        if not retry:
            transients.append("resolved: ok")
        return run_mod._Attempt(run, "failed", "e", "", {}, False, "", [], retry)

    _p(monkeypatch, run_mod, harness, "_attempt_step", _fake_attempt)
    transients = ["rate-limited: 429"]
    att, attempt = await run_mod._attempt_all(state, None, 1, step, "p", "pid1", transients, {})
    assert attempt == 2 and att.transient is False
    assert sleeps == [30.0]

    # Non-rate-limit transient retries without a pause.
    sleeps.clear()
    outcomes[:] = [True, False]
    transients[:] = ["unknown-tool: MCP tool not registered yet"]
    att, attempt = await run_mod._attempt_all(state, None, 1, step, "p", "pid1", transients, {})
    assert attempt == 2 and sleeps == []
    assert run_mod._attempt_label(1) == "" and run_mod._attempt_label(2) == " (retry 1)"


def test_select_reported_and_step_result(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    steps = [_make_step(harness, id=f"s{i}") for i in range(13)]
    selected = list(enumerate(steps, 1))
    assert harness._selection_ids_text(selected) == "s0 .. s12"
    assert harness._selection_ids_text(selected[:3]) == "s0, s1, s2"

    state = _make_state(harness, tmp_path, selected=selected[:1])
    state.instrument_read = True
    run = harness.ActorRun(ok=True, exit_code=0, final_text="hello", duration_ms=12)
    _p(monkeypatch, run_mod, harness, "_actor_read_the_instrument", lambda r, p: True)
    att = run_mod._Attempt(run, "passed", "", "", {}, True, "", [])
    row = run_mod._step_result(state, steps[0], att, "prompt", 1, [], [])
    assert row.status == "passed" and row.mcp_response["instrument_read"] is True
    assert row.mcp_request["attempts"] == 1


async def test_run_one_step_and_run_steps_with_client(
    harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_mod = _run_mod(harness)
    step = _make_step(harness, verify="profile_exists")
    state = _make_state(harness, tmp_path, selected=[(1, step)])
    state.pid = "pid1"
    run = harness.ActorRun(ok=True, exit_code=0, final_text="ok")

    monkeypatch.setattr(
        run_mod,
        "_attempt_all",
        lambda s, m, i, st, p, pp, tr, ab: asyncio.sleep(
            0, result=(run_mod._Attempt(run, "passed", "", "", {}, True, "", []), 1)
        ),
    )
    await run_mod._run_one_step(state, None, 1, step)
    assert state.report.results[-1].status == "passed"

    # Skipped when aborted.
    state.aborted_reason = "outage"
    await run_mod._run_one_step(state, None, 1, step)
    assert state.report.results[-1].status == "skipped"

    # Full client loop with setup + plot resolution + teardown on both success and crash.
    state.aborted_reason = ""
    state.pid = ""
    order: list[str] = []

    class _Client:
        async def __aenter__(self) -> Any:
            order.append("enter")
            return self

        async def __aexit__(self, *exc: object) -> None:
            order.append("exit")

    _p(monkeypatch, run_mod, harness, "MeasureClient", lambda key, **kw: _Client())
    _p(monkeypatch, run_mod, harness, "_setup_test_profile", _recording_step(order, "setup"))
    _p(monkeypatch, run_mod, harness, "_resolve_plot_profile", _recording_step(order, "plot"))
    _p(monkeypatch, run_mod, harness, "_teardown_profiles", _recording_step(order, "teardown"))
    _p(monkeypatch, run_mod, harness, "_run_one_step", _recording_step(order, "step"))

    await run_mod._run_steps_with_client(state, "sk-test")
    assert order == ["enter", "setup", "plot", "step", "teardown", "exit"]

    order.clear()

    async def _crash(s: Any, m: Any, i: Any, st: Any) -> None:
        order.append("step")
        raise RuntimeError("step crashed")

    _p(monkeypatch, run_mod, harness, "_run_one_step", _crash)
    with pytest.raises(RuntimeError, match="step crashed"):
        await run_mod._run_steps_with_client(state, "sk-test")
    assert order == ["enter", "setup", "plot", "step", "teardown", "exit"]


def test_restore_temp_environment(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    scratch = tmp_path / "scratch"
    monkeypatch.setenv("TMPDIR", str(scratch))
    tempfile.tempdir = str(scratch)
    run_mod._restore_temp_environment(scratch, "/old/tmp", "/old/pinned")
    assert os.environ["TMPDIR"] == "/old/tmp" and tempfile.tempdir == "/old/pinned"

    monkeypatch.setenv("TMPDIR", str(scratch))
    tempfile.tempdir = str(scratch)
    monkeypatch.delenv("TMPDIR")
    run_mod._restore_temp_environment(scratch, None, None)
    assert "TMPDIR" not in os.environ and tempfile.tempdir is None

    monkeypatch.setenv("TMPDIR", "/elsewhere")
    run_mod._restore_temp_environment(scratch, "/old/tmp", None)
    assert os.environ["TMPDIR"] == "/elsewhere"


async def test_run_harness_scoped_end_to_end(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    scratch = tmp_path / "scratch"
    _p(monkeypatch, run_mod, harness, "_prepare_scratch_dir", _scratch_stub(scratch))
    _p(monkeypatch, run_mod, harness, "select_steps", lambda steps, sel: list(enumerate(steps[:2], 1)))
    _p(monkeypatch, run_mod, harness, "_profile_protection_probe", lambda cfg: None)
    seen: list[str] = []

    async def _steps(state: Any, api_key: str) -> None:
        seen.append(str(state.workdir))
        state.total_events = 4
        state.tools_used.append("listProfiles")
        state.last_stderr = "e"
        state.all_raw.extend(["r1"])

    _p(monkeypatch, run_mod, harness, "_run_steps_with_client", _steps)
    monkeypatch.setenv("TMPDIR", "/ambient/tmp")
    tempfile.tempdir = "/ambient/pinned"
    try:
        cfg = harness.HarnessConfig(workdir="")
        report = await run_mod.run_harness_scoped("sk-test", cfg)
        assert report.actor_tool_calls == 4 and report.actor_tools_used == ["listProfiles"]
        assert report.actor_raw_lines == ["r1"] and report.finished_at > 0
        assert seen and not scratch.exists()
        assert os.environ["TMPDIR"] == "/ambient/tmp" and tempfile.tempdir == "/ambient/pinned"

        # Explicit workdir path + failure inside the run still cleans scratch and restores env.
        explicit = tmp_path / "explicit"
        _p(monkeypatch, run_mod, harness, "_prepare_scratch_dir", _scratch_stub(scratch))

        async def _boom(state: Any, api_key: str) -> None:
            raise RuntimeError("run failed")

        _p(monkeypatch, run_mod, harness, "_run_steps_with_client", _boom)
        with pytest.raises(RuntimeError, match="run failed"):
            await run_mod.run_harness_scoped("sk-test", harness.HarnessConfig(workdir=str(explicit)))
        assert (explicit / "opencode.json").exists()
        assert not scratch.exists() and os.environ["TMPDIR"] == "/ambient/tmp"
    finally:
        tempfile.tempdir = None


async def test_remaining_orchestration_branches(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_mod = _run_mod(harness)
    state = _make_state(harness, tmp_path)
    monkeypatch.setattr(run_mod.asyncio, "sleep", AsyncMock(return_value=None))

    # MCP teardown returns not-gone with an empty error message.
    _p(monkeypatch, run_mod, harness, "_harness_delete_profile", AsyncMock(return_value=""))
    _p(monkeypatch, run_mod, harness, "_profile_gone", AsyncMock(return_value=(False, harness.PRESENT)))
    assert await run_mod._delete_via_mcp(state, _Rest(), "pid1") is False

    # REST delete with a non-dict response retries.
    client = _Rest(delete_results=["bad", {"ok": True}])
    assert await run_mod._delete_via_rest(state, client, "pid1") is False

    # Setup returning an empty pid does not record a created id.
    _p(monkeypatch, run_mod, harness, "needs_harness_setup", lambda sel: True)
    _p(monkeypatch, run_mod, harness, "_harness_provision_profile", AsyncMock(return_value=("", "failed")))
    await run_mod._setup_test_profile(state)
    assert state.created_ids == set()

    # A non-plot selection returns early from plot resolution.
    _p(monkeypatch, run_mod, harness, "_ensure_plot_profile", AsyncMock(return_value="should not be called"))
    await run_mod._resolve_plot_profile(state, client)

    # Budget exhaustion and missing profile id skips.
    state.started = time.monotonic() - 10
    state.budget = 1.0
    assert run_mod._skip_step(state, _make_step(harness)) is True
    assert "time budget" in state.report.results[-1].reason

    state = _make_state(harness, tmp_path)
    assert run_mod._skip_step(state, _make_step(harness)) is True
    assert state.report.results[-1].reason == "test profile was not provisioned"
    create_step = _make_step(harness, id="profiles.create", prompt="Create a profile")
    assert run_mod._skip_step(state, create_step) is False

    # Adoption after a profile_exists step when no pid is held yet.
    _p(monkeypatch, run_mod, harness, "_adopt_profile_id", AsyncMock())
    await run_mod._adopt_after_step(state, None, _make_step(harness, verify="profile_exists"))
    run_mod._adopt_profile_id.assert_awaited_once()

    # Non-profiles step with a pid heals before running.
    state.pid = "pid1"
    other_step = _make_step(harness, id="settings.read", section="settings", prompt="Read")
    _p(monkeypatch, run_mod, harness, "_heal_profile", AsyncMock())
    monkeypatch.setattr(
        run_mod,
        "_attempt_all",
        AsyncMock(return_value=(run_mod._Attempt(harness.ActorRun(), "passed", "", "", {}, True, "", []), 1)),
    )
    _p(monkeypatch, run_mod, harness, "_report_step", lambda *a: None)
    await run_mod._run_one_step(state, None, 1, other_step)
    run_mod._heal_profile.assert_awaited_once()

    # run_harness_scoped without an ambient TMPDIR restores it to absent and logs targeted selection.
    scratch = tmp_path / "scratch2"
    _p(monkeypatch, run_mod, harness, "_prepare_scratch_dir", _scratch_stub(scratch))
    _p(monkeypatch, run_mod, harness, "select_steps", lambda steps, sel: [(1, steps[0])])
    _p(monkeypatch, run_mod, harness, "_profile_protection_probe", lambda cfg: None)
    _p(monkeypatch, run_mod, harness, "_run_steps_with_client", AsyncMock())
    monkeypatch.delenv("TMPDIR", raising=False)
    old_pin = tempfile.tempdir
    try:
        report = await run_mod.run_harness_scoped("sk-test", harness.HarnessConfig())
        assert report.finished_at > 0
        assert "TMPDIR" not in os.environ
    finally:
        tempfile.tempdir = old_pin

    # Full unfiltered selection takes the len(selected) == total branch.
    scratch = tmp_path / "scratch3"
    _p(monkeypatch, run_mod, harness, "_prepare_scratch_dir", _scratch_stub(scratch))
    monkeypatch.undo()
    # Re-apply the scratch stub after undo so the real _prepare_scratch_dir never touches $HOME.
    _p(monkeypatch, run_mod, harness, "_prepare_scratch_dir", _scratch_stub(scratch))
    _p(monkeypatch, run_mod, harness, "_run_steps_with_client", AsyncMock())
    try:
        await run_mod.run_harness_scoped("sk-test", harness.HarnessConfig())
    finally:
        tempfile.tempdir = None
