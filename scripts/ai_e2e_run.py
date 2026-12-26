"""The per-run orchestration of the AI E2E harness.

The responsibilities of ``_run_harness_scoped`` (``scripts/ai_e2e_harness.py``)
live here as focused functions: the run state shared between the step loop and
the teardown, the harness-owned profile provisioning, the plot-profile setup,
one attempt of one step, the per-step body that assembles the verdict, the
teardown, and the run flow. This module also owns the scratch directory setup
and the lock serializing in-process runs; the harness module keeps the thin
delegator.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, cast

from scripts import ai_e2e_common as common
from scripts.ai_e2e_actor import run_actor
from scripts.ai_e2e_checklist import (
    CALL_LOG_NAME,
    _expected_call_ok,
    _read_new_calls,
    needs_harness_setup,
    needs_harness_teardown,
    select_steps,
)
from scripts.ai_e2e_common import CheckResult, Report
from scripts.ai_e2e_config import (
    HarnessConfig,
    _profile_protection_probe,
    set_run_plot_profile,
    write_mcp_config,
)
from scripts.ai_e2e_feedback import (
    PROVIDER_OUTAGE_STEPS,
    TRANSIENT_ATTEMPTS,
    _actor_read_the_instrument,
    _extract_error_events,
    _feedback_block,
    _provider_outage,
    _summarize_calls,
    _transient_actor_failure,
)
from scripts.ai_e2e_measure import (
    MeasureClient,
    _created_ids_from_records,
    _deletable_by_this_run,
    _ensure_plot_profile,
    _find_profile_or_rename,
    _harness_delete_profile,
    _harness_provision_profile,
    _profile_gone,
    _progress,
    _proven_created_id,
    _self_heal_profile,
    _sweep_stray_profiles,
)
from scripts.ai_e2e_steps import build_steps
from scripts.ai_e2e_task import TaskTargets
from scripts.ai_e2e_verify import verify_step

_RATE_LIMIT_KIND = "rate-limited"
_RATE_LIMIT_PAUSE_S = 30.0


class _RunState:
    """Mutable state of one harness run, shared between the step loop and the teardown."""

    def __init__(
        self,
        config: Any,
        targets: Any,
        report: Any,
        workdir: Path,
        call_log: Path,
        step_cfg: Any,
        selected: list[tuple[int, Any]],
        total: int,
    ) -> None:
        self.config = config
        self.targets = targets
        self.report = report
        self.workdir = workdir
        self.call_log = call_log
        self.step_cfg = step_cfg
        self.selected = selected
        self.total = total
        self.pid = ""
        self.plot_profile = config.effective_env().get("NEXTDNS_PLOT_PROFILE", "").strip()
        self.started = time.monotonic()
        self.budget = config.timeout_s
        self.total_events = 0
        self.tools_used: list[str] = []
        self.last_stderr = ""
        self.all_raw: deque[str] = deque(maxlen=500)
        # Profiles this run PROVED it created (successful createProfile receipts in
        # the server's call log, plus harness provisioning and self-heal). The
        # stray sweep at teardown deletes only these — never anything that merely
        # appeared during the run, which a concurrent user or another run may
        # have created.
        self.created_ids: set[str] = set()
        self.aborted_reason = ""
        self.outage_streak = 0
        self.instrument_read = False


@dataclass
class _Attempt:
    """One attempt's record: the actor run, both halves of its verdict, retry flag."""

    run: Any
    status: str
    error: str
    reason: str
    rest_v: dict[str, Any]
    call_ok: bool
    call_why: str
    server_calls: list[dict[str, Any]] = field(default_factory=list)
    transient: bool = False


def _check_teardown_receipt(state: _RunState) -> str:
    """The id this run may delete, or "" when it holds no createProfile receipt.

    Every path that set ``pid`` (harness provisioning via createProfile,
    self-heal from a create response, a receipt-backed adoption) put the id
    in created_ids; an id that got there any other way is not this run's to
    delete, and the run says so in its notes instead of destroying it.
    """
    pid = state.pid
    if pid and not _deletable_by_this_run(pid, state.created_ids):
        note = f"test profile {pid} has no createProfile receipt from this run: teardown refuses to delete it"
        state.report.notes.append(note)
        _progress(f"  NOTE    : {note}")
        state.pid = ""
        return ""
    return pid


def _cleanup_verdict(state: _RunState, pid: str, gone: bool) -> None:
    state.report.cleanup = (
        "clean: profile deleted and verified gone via REST" if gone else "FAILED (profile still present)"
    )
    state.report.profile_id = pid


async def _delete_via_mcp(state: _RunState, client: Any, pid: str) -> bool:
    try:
        err = await _harness_delete_profile(state.config, pid)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    gone, _verdict = await _profile_gone(client, pid, state.targets)
    if gone:
        _progress("targeted teardown: test profile deleted via deleteProfile")
    else:
        _progress(f"targeted teardown incomplete via MCP ({err or 'profile still present'})")
    return gone


async def _delete_via_rest(state: _RunState, client: Any, pid: str) -> bool:
    _progress("safety cleanup: deleting the test profile via REST")
    for attempt in range(4):
        resp = await client.rest_delete(f"/profiles/{pid}")
        if isinstance(resp, dict) and resp.get("ok"):
            break
        await asyncio.sleep(5 * (attempt + 1))
    gone, _verdict = await _profile_gone(client, pid, state.targets)
    return gone


async def _teardown_owned_profile(state: _RunState, client: Any) -> None:
    pid = _check_teardown_receipt(state)
    if not pid:
        state.report.cleanup = "skipped (test profile not found on the server)"
        return
    gone, _verdict = await _profile_gone(client, pid, state.targets)
    if not gone and needs_harness_teardown(state.selected):
        gone = await _delete_via_mcp(state, client, pid)
    if not gone:
        gone = await _delete_via_rest(state, client, pid)
    _cleanup_verdict(state, pid, gone)


async def _sweep_created_extras(state: _RunState, client: Any) -> None:
    sweep_note = await _sweep_stray_profiles(
        client, state.created_ids, {state.pid} if state.pid else set(), env=state.config.effective_env()
    )
    if sweep_note:
        _progress(f"  NOTE    : {sweep_note}")
        state.report.notes.append(sweep_note)


async def _teardown_profiles(state: _RunState, client: Any) -> None:
    """Delete the profiles this run proved it created; record the cleanup verdict."""
    crashing = sys.exc_info()[0] is not None
    try:
        await _teardown_owned_profile(state, client)
        await _sweep_created_extras(state, client)
    except BaseException as e:
        # A teardown site that explodes must not replace the crash already
        # unwinding: the original exception propagates and the teardown failure
        # is recorded instead.
        if not crashing:
            raise
        note = f"teardown interrupted while a mid-run crash was unwinding: {e!r}"
        _progress(note)
        state.report.notes.append(note)


async def _setup_test_profile(state: _RunState) -> None:
    """Harness-owned provisioning for targeted runs that skip profiles.create."""
    if needs_harness_setup(state.selected):
        pid, note = await _harness_provision_profile(state.config, state.targets)
        state.pid = pid
        state.report.setup = note
        state.report.profile_id = pid
        if pid:
            state.created_ids.add(pid)
        _progress(f"targeted setup: {note}")


def _needs_plot_profile(state: _RunState) -> bool:
    return any(_targets_plot_profile(step) for _, step in state.selected)


def _reprotect_plot_profile(state: _RunState) -> None:
    # The fallback selection must reach the child server's protected
    # set too: the explicit NEXTDNS_PLOT_PROFILE is protected when the
    # config is built, but a fallback resolved after that point was
    # left writable — the one data-bearing profile the actor must never
    # mutate. Re-protect and re-write the config before any step launches.
    # Recording it on the run's own server env (never os.environ) keeps
    # later in-process runs from inheriting this run's plot profile.
    if state.plot_profile:
        # Journaled through the config, so the next run's _begin_run undoes this
        # selection (and only this selection) instead of inheriting it.
        set_run_plot_profile(state.config, state.plot_profile)
        write_mcp_config(state.config, state.workdir)


# The read-only steps run against the data-bearing plot profile instead of the
# freshly created (query-less) test profile; the predicate is consulted both
# when resolving that profile and when rendering each step's prompt (issue #1009).
_PLOT_SECTIONS = frozenset({"plots", "dashboard"})
_LOGS_DOWNLOAD_STEP = "logs.download"


def _targets_plot_profile(step: Any) -> bool:
    """Whether this step reads the plot profile instead of the test profile."""
    return step.section in _PLOT_SECTIONS or bool(step.id == _LOGS_DOWNLOAD_STEP)


async def _resolve_plot_profile(state: _RunState, client: Any) -> None:
    """Resolve the data-bearing profile the read-only steps run against."""
    # The verifiers read ``client.plot_profile`` while the prompts read
    # ``state.plot_profile``; they must be the same value on every path, not
    # only on the path that resolves a fallback. A run with no plot steps, or a
    # cleared NEXTDNS_PLOT_PROFILE, otherwise leaves the measuring client on the
    # value captured at construction while the prompts follow the live state.
    client.plot_profile = state.plot_profile
    if not _needs_plot_profile(state):
        return
    chosen, plot_note = await _ensure_plot_profile(
        client,
        state.pid,
        env=state.config.effective_env(),
        auto_protected=state.config.auto_protected,
    )
    if chosen:
        state.plot_profile = chosen
    client.plot_profile = state.plot_profile
    _reprotect_plot_profile(state)
    if plot_note:
        state.report.notes.append(plot_note)
        _progress(f"plot profile: {plot_note}")


async def _heal_profile(state: _RunState, client: Any) -> None:
    """Recreate the test profile if the actor deleted it between steps."""
    healed = await _self_heal_profile(client, state.pid, state.targets)
    if healed == state.pid:
        return
    state.pid = healed
    state.report.profile_id = healed
    if healed:
        state.created_ids.add(healed)
    # The profile vanished between steps. This harness deleted
    # it zero times in the run this happened in, so something
    # else is using the account and every step around it is
    # measuring a 404, not the model.
    state.report.notes.append(
        f"self-heal: test profile was deleted mid-run and recreated as {healed}; "
        "another process is using this NextDNS account"
    )


def _render_step_prompt(state: _RunState, step: Any) -> tuple[str, str]:
    """The step's prompt with the profile id it should act on rendered in."""
    prompt_pid: str = state.pid
    if _targets_plot_profile(step) and state.plot_profile:
        prompt_pid = cast(str, state.plot_profile)
    rendered: str = step.prompt.replace("{profile_id}", prompt_pid)
    return rendered, prompt_pid


def _call_log_offset(state: _RunState) -> int:
    return state.call_log.stat().st_size if state.call_log.exists() else 0


_CALLS_TRUNCATED_NOTE = "actor tool-call capture hit its memory bound: only the first parsed calls were observed"
_OUTPUT_TRUNCATED_NOTE = "actor stream capture hit a bound: only bounded tails of raw output and stderr were kept"
_SPOOL_DEGRADED_NOTE = "actor raw-stream spool error: bounded capture continued with in-memory tails"
_STDERR_CAPTURE_NOTE = "actor stderr capture error: bounded capture continued with partial stderr"


def _note_once(state: _RunState, note: str) -> None:
    if note not in state.report.notes:
        state.report.notes.append(note)


def _note_spool_error(state: _RunState, spool_error: str) -> None:
    if not any(n.startswith(_SPOOL_DEGRADED_NOTE) for n in state.report.notes):
        state.report.notes.append(f"{_SPOOL_DEGRADED_NOTE} ({spool_error})")


def _note_stderr_error(state: _RunState, stderr_error: str) -> None:
    if not any(n.startswith(_STDERR_CAPTURE_NOTE) for n in state.report.notes):
        state.report.notes.append(f"{_STDERR_CAPTURE_NOTE} ({stderr_error})")


def _note_capture_bounds(state: _RunState, run: Any) -> None:
    """Record when a capture bound made the run's observation partial."""
    if run.calls_truncated:
        _note_once(state, _CALLS_TRUNCATED_NOTE)
    if run.raw_truncated and not run.spool_error:
        _note_once(state, _OUTPUT_TRUNCATED_NOTE)
    _note_capture_errors(state, run)


def _note_capture_errors(state: _RunState, run: Any) -> None:
    if run.spool_error:
        _note_spool_error(state, run.spool_error)
    if run.stderr_error:
        _note_stderr_error(state, run.stderr_error)


def _record_attempt(state: _RunState, run: Any, log_offset: int) -> list[dict[str, Any]]:
    state.total_events += len(run.tool_calls)
    _note_capture_bounds(state, run)
    for tool in run.tools_used():
        if tool not in state.tools_used:
            state.tools_used.append(tool)
    if run.stderr:
        state.last_stderr = run.stderr
    state.all_raw.extend(run.raw_lines)
    server_calls = _read_new_calls(state.call_log, log_offset)
    state.created_ids |= _created_ids_from_records(server_calls)
    return server_calls


def _call_result_texts(run: Any) -> list[str]:
    return [call.result_text or "" for call in run.tool_calls]


def _server_error_texts(server_calls: list[dict[str, Any]]) -> list[str]:
    return [str(record.get("error") or "") for record in server_calls]


def _final_text_part(run: Any) -> list[str]:
    return [run.final_text] if run.final_text else []


def _attempt_text(error: str, reason: str, run: Any, server_calls: list[dict[str, Any]]) -> str:
    return " ".join(
        [
            error,
            reason,
            *_extract_error_events(run),
            *_call_result_texts(run),
            *_server_error_texts(server_calls),
            *_final_text_part(run),
        ]
    ).lower()


def _transient_decision(kind: str, why: str, attempts_by_kind: dict[str, int], transients: list[str]) -> bool:
    if not kind:
        return False
    if attempts_by_kind[kind] >= TRANSIENT_ATTEMPTS[kind]:
        return False
    attempts_by_kind[kind] += 1
    transients.append(f"{kind}: {why}")
    _progress(f"  RETRY   : transient actor failure ({why}); retrying")
    return True


async def _equivalent_truth(client: Any, expect: dict[str, Any], pid: str, server_calls: Any = None) -> Any:
    """What the child endpoint returns, so a parent read can be checked against it.

    A step that also accepts its parent resource (`expect["equivalent"]`) is only
    equivalent when the parent's embedded field matches what the child endpoint
    returns. The harness reads the child itself rather than trusting the actor's
    copy: an unreadable child leaves ``None``, which refuses the substitution.

    The child is read only when a call actually landed on the equivalent
    endpoint — otherwise no candidate can stand in for the primary read and the
    child fetch would be spent on a verdict that never uses it. ``server_calls``
    is the record of calls this attempt made; when it names no such call, the
    fetch is skipped (``None``, which refuses the substitution, the same as an
    unreadable child).
    """
    equivalent = expect.get("equivalent") or {}
    if not equivalent:
        return None
    endpoint = str(equivalent.get("endpoint") or "")
    if not _should_fetch_equivalent_truth(server_calls, endpoint):
        return None
    return await _read_child_truth(client, _child_path(expect, pid))


def _should_fetch_equivalent_truth(server_calls: Any, endpoint: str) -> bool:
    """Whether the child endpoint is worth reading for this attempt.

    The fetch is skipped when no call landed on the equivalent (parent)
    endpoint, because no candidate can stand in for the primary read and the
    child fetch would be spent on a verdict that never uses it. When the
    caller did not supply the call record, the original (always fetch)
    behaviour is preserved.
    """
    if server_calls is None or not endpoint:
        return True
    return any(str(record.get("endpoint", "")) == endpoint for record in server_calls)


def _child_path(expect: dict[str, Any], pid: str) -> str:
    child = str((expect.get("endpoints") or [""])[0]).replace("{profile_id}", pid)
    return child.split(" ", 1)[1] if " " in child else child


async def _read_child_truth(client: Any, path: str) -> Any:
    body = common._ok_body(await client.rest_get(path))
    return body.get("data") if body is not None else None


async def _attempt_step(
    state: _RunState,
    client: Any,
    step: Any,
    prompt: str,
    prompt_pid: str,
    transients: list[str],
    attempts_by_kind: dict[str, int],
) -> _Attempt:
    """Run one attempt of one step: the actor, then both halves of its verdict."""
    log_offset = _call_log_offset(state)
    # One subprocess per attempt: run_actor's own internal retry is
    # off here because it would silently double the window this
    # step's call-log slice covers. Observed: a step whose first
    # attempt timed out at 300s and whose second produced no parsed
    # events reported "actor=0, server=56" - the server records
    # were real, they just came from both attempts. The step loop
    # already retries transients, with the bookkeeping.
    run = await run_actor(state.step_cfg, prompt, state.workdir, retries=0)
    server_calls = _record_attempt(state, run, log_offset)
    status, error, reason, rest_v = await verify_step(client, state.targets, state.pid, step)
    call_ok, call_why = _expected_call_ok(
        server_calls,
        step.expect,
        state.pid,
        alt_pid=prompt_pid,
        equivalent_truth=await _equivalent_truth(client, step.expect, state.pid, server_calls),
    )
    if status == "passed" and not call_ok:
        status = "failed"
        error = call_why
    kind, why = _transient_actor_failure(run, _attempt_text(error, reason, run, server_calls))
    transient = status == "failed" and _transient_decision(kind, why, attempts_by_kind, transients)
    return _Attempt(run, status, error, reason, rest_v, call_ok, call_why, server_calls, transient)


def _skipped_result(step: Any, reason: str) -> Any:
    """The report row for a step the run never attempted."""
    return CheckResult(step.id, step.section, step.description, "skipped", mcp_tool=step.tool, reason=reason)


def _note_outage(state: _RunState, run: Any) -> None:
    """Count consecutive provider-outage steps and end the run at the cap."""
    report = state.report
    if _provider_outage(run):
        state.outage_streak += 1
        if state.outage_streak >= PROVIDER_OUTAGE_STEPS:
            state.aborted_reason = "model provider is not serving this model (run aborted)"
            events = _extract_error_events(run)
            report.notes.append(
                f"provider outage after {len(report.results) + 1} step(s): {(events[0] if events else run.error)[:200]}"
            )
            _progress(f"  ABORT   : {state.aborted_reason}; every remaining step is skipped")
    else:
        state.outage_streak = 0


def _note_instrument_read(state: _RunState, run: Any) -> None:
    """Say once per run when the actor opened the log the verdict is made from."""
    if state.instrument_read or not _actor_read_the_instrument(run, state.call_log):
        return
    state.instrument_read = True
    state.report.notes.append(
        f"actor read the harness call log ({state.call_log}): the record this verdict is made "
        "from was visible to the subject"
    )
    _progress("  NOTE    : actor read the harness call log; this run's ground truth was visible")


def _step_result(
    state: _RunState,
    step: Any,
    att: _Attempt,
    prompt: str,
    attempt: int,
    transients: list[str],
    fb: list[str],
) -> Any:
    """The report row for one finished step."""
    run = att.run
    return CheckResult(
        id=step.id,
        section=step.section,
        description=step.description,
        status=att.status,
        mcp_tool=step.tool,
        mcp_request={
            "prompt": prompt[:500],
            "exit_code": run.exit_code,
            "tool_events": len(run.tool_calls),
            "attempts": attempt,
        },
        mcp_response={
            "calls": _summarize_calls(run),
            "final_text": run.final_text[:1000],
            "error_events": _extract_error_events(run)[:3],
            "feedback": fb,
            "transients": transients,
            "server_calls": att.server_calls,
            "expected_call": {"ok": att.call_ok, "why": att.call_why, "expect": step.expect},
            "instrument_read": state.instrument_read and _actor_read_the_instrument(run, state.call_log),
        },
        rest_verification=att.rest_v,
        reason=att.reason,
        error=att.error,
        duration_ms=run.duration_ms,
    )


async def _adopt_profile_id(state: _RunState, client: Any) -> None:
    """Adopt the test profile's id once this run can prove it created it."""
    # Capture the profile id as soon as the profile exists — even when
    # this step's own verdict failed. Otherwise every later prompt
    # renders a literal "{profile_id}" and the report measures a
    # cascade of argument errors instead of the model's behaviour.
    # A name lookup may only supply an id this run holds a create
    # receipt for (_proven_created_id): when the actor created the
    # profile, the server's call log carries the createProfile receipt
    # and its id is a created_ids member; when nobody in this run
    # created it, the lookup is ambiguity - it is not adopted, not
    # written to, and never deleted.
    prof = await _find_profile_or_rename(client, state.targets)
    pid = _proven_created_id(prof, state.created_ids)
    state.pid = pid
    if prof is not None and not pid:
        note = (
            f"a profile answering to {state.targets.profile_name!r} (id {prof.get('id')}) has no "
            "createProfile receipt from this run: not adopted, not written to, not deleted"
        )
        state.report.notes.append(note)
        _progress(f"  NOTE    : {note}")
    if pid:
        state.report.profile_id = pid


def _needs_profile_id(step: Any) -> bool:
    """Whether the step can only run once this run holds a profile id."""
    # A step whose prompt names {profile_id} — profiles.delete included —
    # cannot run without one: it used to launch the actor on a prompt with the
    # placeholder rendered empty, and the deletion verifier then false-passed
    # on the empty id.
    return bool(step.section != "profiles") or "{profile_id}" in step.prompt


def _skip_step(state: _RunState, step: Any) -> bool:
    """Whether the step is skipped before any attempt, recording the row."""
    if state.aborted_reason:
        state.report.results.append(_skipped_result(step, state.aborted_reason))
        return True
    if time.monotonic() - state.started > state.budget:
        state.report.results.append(_skipped_result(step, f"overall time budget ({state.budget:.0f}s) exhausted"))
        return True
    if not state.pid and _needs_profile_id(step):
        state.report.results.append(_skipped_result(step, "test profile was not provisioned"))
        return True
    return False


async def _attempt_all(
    state: _RunState,
    client: Any,
    i: int,
    step: Any,
    prompt: str,
    prompt_pid: str,
    transients: list[str],
    attempts_by_kind: dict[str, int],
) -> tuple[_Attempt, int]:
    """Attempt the step until it passes or the transient budget is spent."""
    attempt = 0
    att: _Attempt
    while True:
        attempt += 1
        _progress(f"[{i}/{state.total}] {step.id}" + _attempt_label(attempt))
        att = await _attempt_step(state, client, step, prompt, prompt_pid, transients, attempts_by_kind)
        if not att.transient:
            break
        if transients and transients[-1].startswith(_RATE_LIMIT_KIND):
            # A 429 is the server's pacing, not its verdict: wait for the window
            # to clear before asking again, or the retry spends its attempts
            # hammering the same limit.
            _progress(f"  WAIT    : upstream rate limit; {int(_RATE_LIMIT_PAUSE_S)}s before the retry")
            await asyncio.sleep(_RATE_LIMIT_PAUSE_S)
    return att, attempt


def _attempt_label(attempt: int) -> str:
    return f" (retry {attempt - 1})" if attempt > 1 else ""


def _report_step(state: _RunState, step: Any, att: _Attempt, prompt: str, attempt: int, transients: list[str]) -> None:
    fb = _feedback_block(
        step,
        att.run,
        att.status,
        att.error,
        att.reason,
        att.rest_v,
        server_calls=att.server_calls,
        verbose=state.config.verbose,
        env=state.config.effective_env(),
    )
    for ln in fb:
        _progress(ln)
    state.report.results.append(_step_result(state, step, att, prompt, attempt, transients, fb))


async def _adopt_after_step(state: _RunState, client: Any, step: Any) -> None:
    if not state.pid and step.verify in ("profile_exists", "profile_renamed"):
        await _adopt_profile_id(state, client)


async def _run_one_step(state: _RunState, client: Any, i: int, step: Any) -> None:
    """The per-step body: skip checks, heal, attempts, verdict assembly."""
    if _skip_step(state, step):
        return
    if step.section != "profiles" and state.pid:
        await _heal_profile(state, client)
    prompt, prompt_pid = _render_step_prompt(state, step)
    attempts_by_kind = dict.fromkeys(TRANSIENT_ATTEMPTS, 0)
    transients: list[str] = []
    att, attempt = await _attempt_all(state, client, i, step, prompt, prompt_pid, transients, attempts_by_kind)
    _note_outage(state, att.run)
    _note_instrument_read(state, att.run)
    _report_step(state, step, att, prompt, attempt, transients)
    await _adopt_after_step(state, client, step)


async def _run_steps_with_client(state: _RunState, api_key: str) -> None:
    # effective_env carries the credential and base the probe answered for once
    # it has answered, so the measuring client, the actor's child env, the
    # lifecycle transport and teardown all read ONE resolution. Resolving again
    # per consumer (get_api_key rereads NEXTDNS_API_KEY_FILE) let a credential
    # that rotates mid-run send part of the run to an account whose existing
    # profiles the probe never protected — with writes allowed throughout.
    env = state.config.effective_env()
    async with MeasureClient(
        # "" is a legitimate probe answer (the config declared no credential):
        # it must not fall back to the CLI's ambient api_key argument.
        env.get("NEXTDNS_API_KEY", api_key),
        api_base=common.get_api_base(env),
        plot_profile=state.plot_profile,
    ) as client:
        try:
            # No startup deletion of same-name profiles: a name this run did not
            # create has no proven link to it, and deleting it would destroy a
            # concurrent user's or another run's profile. The default profile name
            # is now run-unique (common._resolve_profile_name), so an interrupted
            # earlier run cannot leave a name collision here either; everything
            # this run deletes it first proved it created (created_ids below).
            await _setup_test_profile(state)
            await _resolve_plot_profile(state, client)
            for i, step in state.selected:
                await _run_one_step(state, client, i, step)
        finally:
            await _teardown_profiles(state, client)


def _prepare_scratch_dir() -> Path:
    """Give the run a TMPDIR off the tmpfs quota, removed when the process ends.

    Set before any actor (and therefore every per-step MCP server, which the
    actor spawns and hands its environment to) can create a temp file: the
    downloadLogs CSV lands here, on the root filesystem, instead of filling
    the /tmp user quota. atexit removes the directory so runs do not
    accumulate.

    This used to also sweep every ``nextdns_logs_*`` directory in the system
    temp at startup. That was removed: a downloadLogs in flight from ANOTHER
    server instance (the product keeps the CSV by design, and hands the path
    to its caller) had its directory deleted mid-download. The sweep would
    have destroyed files the harness never created, to reclaim space a
    per-run scratch dir already reclaims at exit.
    """
    scratch = Path.home() / ".cache" / "nextdns-mcp-e2e" / f"run-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    scratch.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(scratch)
    # tempfile resolves and caches its directory at the first use. Priming
    # the cache here keeps the workdir's mkdtemp inside the scratch even
    # when an earlier tempfile call in this process already pinned the
    # ambient temp dir.
    tempfile.tempdir = str(scratch)
    atexit.register(partial(shutil.rmtree, scratch, ignore_errors=True))
    return scratch


def _restore_temp_environment(scratch: Path, old_tmpdir: str | None, old_tempfile_tempdir: Any) -> None:
    # The scratch dir is gone; a TMPDIR still pointing at it breaks every
    # later mktemp in this process (run-scoped tests drive run_harness
    # in-process). Restore the ambient value - but only if nothing else
    # moved TMPDIR after we set it.
    if os.environ.get("TMPDIR") == str(scratch):
        if old_tmpdir is not None:
            os.environ["TMPDIR"] = old_tmpdir
        else:
            os.environ.pop("TMPDIR", None)
    # Also restore the resolved-cache tempfile pinned at the scratch: it
    # takes precedence over TMPDIR, so leaving it dangling would keep
    # routing later mktemp calls at the deleted directory. Restore the
    # value that was in force before this run - not unconditionally None,
    # which silently dropped a pre-existing explicit tempdir.
    if tempfile.tempdir == str(scratch):
        tempfile.tempdir = old_tempfile_tempdir


def _step_config(config: HarnessConfig) -> HarnessConfig:
    """The per-step config the actor is launched from.

    Built from the run's config but not the same object: a step may render its
    own overrides, and the run's answers must not be mutated per step. The
    probe's pinned account and auto_protected delta DO travel (see
    ``HarnessConfig.adopt_run_answer``): without them a child launched from
    this copy re-resolves the credential — rereading a key file that may have
    rotated since the probe answered — and writes to an account never listed.
    """
    step_cfg = HarnessConfig()
    step_cfg.command = list(config.command)
    step_cfg.model = config.model
    step_cfg.server = config.server
    step_cfg.timeout_s = config.step_timeout_s
    step_cfg.adopt_run_answer(config)
    return step_cfg


async def run_harness_scoped(api_key: str, config: Any) -> Any:
    """The run flow: checklist selection, scratch setup, step loop, teardown, report.

    The run's own answers land on ``config``, not on a copy: the profile-protection
    probe's denylist and ``auto_protected`` delta, the auto-selected plot profile,
    and the credential/base the probe pinned (``run_probe_api_key`` /
    ``_api_base``). ``_profile_protection_probe`` re-anchors the config to the
    environment it was given at the top of every entry, so a caller that reuses
    the config for a second run inherits none of them — see
    ``HarnessConfig.run_env_writes``.
    """
    tag = common._random_tag()
    resolved_profile_name = common._resolve_profile_name(config.profile_name or None)
    targets = TaskTargets(profile_name=resolved_profile_name, tag=tag)
    report = Report(started_at=time.time(), api_key_present=True, profile_name=targets.profile_name)
    report.actor_kind = "mcp-native-harness (per-step)"
    report.actor_command = config.command

    # Fail closed BEFORE anything is built: the probe is what makes an
    # ALL-writable server safe, and it lives here rather than only in
    # run_harness because run_harness_scoped is itself an importable entrypoint
    # (and was the de-facto one before the split). A caller that goes straight
    # to scoped must not start a run with zero pre-existing profiles protected.
    # It is paged HTTP with a 10 s timeout per page, so it runs off the event
    # loop: a task pinned to the loop stalls every other in-process run's actor
    # I/O and its ``asyncio.wait_for`` step deadlines, which count the stalled
    # wall clock. One probe per run entry: a config reused for a second
    # in-process run probes again, so profiles that appeared since the first
    # answer are protected too.
    await asyncio.to_thread(_profile_protection_probe, config)

    steps = build_steps(targets)
    selected = select_steps(steps, config.step_selection(len(steps)))
    total = len(steps)
    if len(selected) < total:
        _progress(f"targeted run: {len(selected)} of {total} steps ({common._selection_ids_text(selected)})")
    _progress(f"profile name: {targets.profile_name}  ({len(selected)} of {total} steps)")
    # Before any temp file is created (the workdir's mkdtemp and every
    # per-step server's tempfile use TMPDIR), move scratch off the quota'd
    # tmpfs. The scratch dir outlives the whole run; the finally below
    # reclaims it - atexit alone left a 500 MB log CSV behind on any path
    # that unwound without process exit (cancellation, Ctrl-C, a mid-run
    # exception).
    old_tmpdir = os.environ.get("TMPDIR")
    old_tempfile_tempdir = tempfile.tempdir
    scratch = _prepare_scratch_dir()
    try:
        workdir = Path(config.workdir) if config.workdir else Path(tempfile.mkdtemp(prefix="nextdns_e2e_"))
        workdir.mkdir(parents=True, exist_ok=True)
        write_mcp_config(config, workdir)
        call_log = workdir / CALL_LOG_NAME

        step_cfg = _step_config(config)

        state = _RunState(config, targets, report, workdir, call_log, step_cfg, selected, total)

        await _run_steps_with_client(state, api_key)

    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        _restore_temp_environment(scratch, old_tmpdir, old_tempfile_tempdir)

    report.actor_tool_calls = state.total_events
    report.actor_tools_used = state.tools_used
    report.actor_stderr = state.last_stderr[:4000]
    report.actor_raw_lines = list(state.all_raw)
    report.actor_duration_ms = int((time.monotonic() - state.started) * 1000)
    report.finished_at = time.time()
    return report


# Serializes run_harness invocations within one process. The run mutates
# process globals (TMPDIR, tempfile.tempdir) for its whole lifetime; two
# concurrent in-process runs raced on them, and one run's tempfile calls
# landed in the other run's scratch, which that run then deleted. An asyncio
# lock: the realistic in-process concurrency is tasks on one event loop, and
# a threading lock cannot serialize that (its ownership is per-thread, so a
# second task on the same thread would sail through). A run on a DIFFERENT
# loop/thread is refused loudly rather than silently interleaving.
_RUN_HARNESS_LOCK = asyncio.Lock()


async def run_harness(api_key: str, config: HarnessConfig) -> Report:
    """Run the harness; in-process runs serialize on the scratch-dir globals.

    The fail-closed profile-protection probe runs inside
    :func:`run_harness_scoped`, against the config's effective child
    environment, before any scratch dir or run artifact exists:
    ``HarnessConfig.load`` assembles config without network I/O, so every path
    that can start a key-bearing run — the CLI, this function, and
    ``run_harness_scoped`` called directly — probes first.

    The lock stays here because the probe widens this config's protected set
    and two runs probing at once would race on that answer; the probe itself
    runs off the event loop (paged HTTP, 10 s per page) so it cannot stall
    another in-process run's actor I/O or step deadlines.
    """
    async with _RUN_HARNESS_LOCK:
        report: Report = await run_harness_scoped(api_key, config)
        return report
