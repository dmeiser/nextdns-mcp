"""Actor half of the NextDNS MCP E2E harness: driving the model harness.

SPDX-License-Identifier: MIT

The actor is an MCP-native LLM harness (default ``opencode``) that mounts the
in-tree MCP server over stdio and does the tool calling itself. This module
holds the actor result model (``ToolCall`` / ``ActorRun``), the
harness-agnostic event-stream parser (``parse_actor_events``), and the
subprocess driver (``run_actor``). Split out of ``ai_e2e_harness.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scripts.ai_e2e_common import _content_texts
from scripts.ai_e2e_config import (
    PLACEHOLDER_CONFIG_FILE,
    PLACEHOLDER_MODEL,
    PLACEHOLDER_PROMPT,
    PLACEHOLDER_SERVER_COMMAND,
    PLACEHOLDER_SERVER_ENV,
    PLACEHOLDER_WORKDIR,
    HarnessConfig,
    _redacted_server_env,
)


@dataclass
class ToolCall:
    """A tool the actor used, as observed in the harness's event stream."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False
    result_text: str = ""

    @property
    def ok(self) -> bool:
        return not self.is_error


@dataclass
class ActorRun:
    """Outcome of driving the actor harness once."""

    command: list[str] = field(default_factory=list)
    ok: bool = False
    exit_code: int | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    final_text: str = ""
    error: str = ""
    stderr: str = ""
    raw_lines: list[str] = field(default_factory=list)
    duration_ms: int = 0

    def tools_used(self) -> list[str]:
        seen: list[str] = []
        for c in self.tool_calls:
            if c.name not in seen:
                seen.append(c.name)
        return seen


def _flatten_text(res: Any) -> str:
    """Flatten a tool result into readable text (bounded).

    Reading the text field of a block, in either shape it arrives in, is the
    shared reader's answer (``ai_e2e_common``); what is the harness's own is
    how the answer is used: an actor event joins every block that carries text,
    because the failure it reports can be split across them, and anything that
    is not a tool result is rendered as its string form.
    """
    if isinstance(res, dict) and isinstance(res.get("content"), list):
        return "".join(_content_texts(res))[:5000]
    if isinstance(res, str):
        return res[:5000]
    if res is None:
        return ""
    return str(res)[:5000]


_GENERIC_WRAPPER_TOOLS = ("execute", "bash", "run", "")

# Match a wrapper's proxied operation before the synthetic call_tool itself,
# or a progressive-disclosure call is attributed to the wrong tool.
_WRAPPER_CODE_PATTERNS = (
    re.compile(r'call_tool\(\s*\{[^}]*?name["\']?\s*:\s*["\']([A-Za-z0-9_]+)'),
    re.compile(r'nextdns["\']?\s*\[\s*["\']([A-Za-z0-9_]+)'),
    re.compile(r"nextdns[._]([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r'["\']nextdns_([A-Za-z][A-Za-z0-9_]*)["\']'),
)


def _event_code(part: dict[str, Any]) -> str:
    """The code a wrapper-tool event ran, or "" when the event carries none."""
    state = part.get("state")
    if not isinstance(state, dict):
        return ""
    return str(_or_dict(state.get("input"), {}).get("code", ""))


def _tool_name_in_code(code: str) -> str:
    """The MCP tool a wrapper's code names, by the first spelling that matches."""
    for pattern in _WRAPPER_CODE_PATTERNS:
        match = pattern.search(code)
        if match:
            return match.group(1)
    return ""


def _normalize_tool_name(name: str) -> str:
    return name.removeprefix("nextdns_").removeprefix("tools.nextdns.")


def _or_dict(value: Any, default: dict[str, Any]) -> dict[str, Any]:
    """A value read out of an event, kept only when it is really a mapping."""
    return value if isinstance(value, dict) else default


def _nonempty_str(value: Any) -> str:
    """A string field of an event, or "" when absent, non-string, or blank."""
    return value if isinstance(value, str) and value.strip() else ""


def _tool_event_name(part: dict[str, Any]) -> str:
    """Best-effort tool name from a harness tool event.

    Harnesses differ: opencode exposes each MCP tool as ``nextdns_<tool>`` and
    may additionally route calls through a generic ``execute`` tool, whose
    ``input`` code references the underlying ``nextdns_<tool>``. We normalise
    both so coverage (an *observational*, non-verdicting signal) is useful.
    """
    tool = str(part.get("tool") or "")
    if tool not in _GENERIC_WRAPPER_TOOLS:
        return _normalize_tool_name(tool)
    return _normalize_tool_name(_tool_name_in_code(_event_code(part)) or tool)


_OK_STATUSES = ("completed", "success", "succeeded")


def _iter_events(lines: list[str]) -> Iterator[dict[str, Any]]:
    """The JSON-object events of a raw stream, skipping anything unparseable."""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(ev, dict):
            yield ev


def _tool_call(name: str, raw_args: Any, result_text: str, status: str) -> ToolCall:
    return ToolCall(
        name=name,
        args=_or_dict(raw_args, {}),
        is_error=status not in _OK_STATUSES,
        result_text=result_text,
    )


def _tool_use_event(ev: dict[str, Any]) -> tuple[list[ToolCall], str]:
    # ``or {}``, not _or_dict: a *present but malformed* state/part must keep
    # raising like the original event parser did. Coercing it to {} recorded a
    # phantom completed call, which hid a provider outage and its retry signal.
    part = ev.get("part") or {}
    state = part.get("state") or {}
    call = _tool_call(
        _tool_event_name(part),
        state.get("input"),
        _state_output(state),
        str(state.get("status", "completed")),
    )
    return [call], ""


def _state_output(state: dict[str, Any]) -> str:
    # opencode reports a failed call's reason in state.error. Without it, a
    # provider-side drop ("OpenAI Chat stream ended without finish_reason") is
    # invisible to the verdict, and the step gets judged as though the model
    # chose to emit an empty call.
    output = _flatten_text(state.get("output"))
    if output or not state.get("error"):
        return output
    return _flatten_text(state["error"])


def _block_text(block: dict[str, Any]) -> str:
    """The text a content block carries, or "" for any other block kind."""
    if block.get("type") != "text":
        return ""
    return _nonempty_str(block.get("text"))


def _content_blocks(content: Any) -> Iterator[dict[str, Any]]:
    """The mapping content blocks of a message, in order, nothing else."""
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict):
            yield block


def _block_event(block: dict[str, Any]) -> tuple[list[ToolCall], str]:
    if block.get("type") != "tool_use":
        return [], _block_text(block)
    return [_tool_call(str(block.get("name") or ""), block.get("input"), "", "completed")], ""


def _message_event(ev: dict[str, Any]) -> tuple[list[ToolCall], str]:
    calls: list[ToolCall] = []
    final_text = ""
    for block in _content_blocks(_or_dict(ev.get("message"), {}).get("content")):
        new_calls, text = _block_event(block)
        calls.extend(new_calls)
        final_text = text or final_text
    return calls, final_text


def _result_event(ev: dict[str, Any]) -> tuple[list[ToolCall], str]:
    return [], _nonempty_str(ev.get("result"))


def _part_text_event(ev: dict[str, Any]) -> tuple[list[ToolCall], str]:
    part = ev.get("part") or {}
    return [], _nonempty_str(part.get("text"))


def _no_event(_ev: dict[str, Any]) -> tuple[list[ToolCall], str]:
    return [], ""


_EventHandler = Callable[[dict[str, Any]], tuple[list[ToolCall], str]]

_EVENT_HANDLERS: dict[str, _EventHandler] = {
    "tool_use": _tool_use_event,
    "message": _message_event,
    "assistant": _message_event,
    "result": _result_event,
    "text": _part_text_event,
}


def parse_actor_events(lines: list[str]) -> tuple[list[ToolCall], str]:
    """Parse a harness ``--format json``-style event stream.

    Recognises the two shapes we support out of the box:

    * opencode: ``tool_use`` events with ``part.tool`` (+ ``part.state``),
      ``text`` events, and an ``error`` event.
    * Claude Code ``stream-json``: assistant ``message`` events with
      ``tool_use`` content blocks, and a final ``result`` event.

    This is the *measuring* side reading what the *actor* did. It is best
    effort: the verdict never depends on it.
    """
    calls: list[ToolCall] = []
    final_text = ""
    for ev in _iter_events(lines):
        new_calls, text = _handler_for(ev.get("type"))(ev)
        calls.extend(new_calls)
        final_text = text or final_text
    return calls, final_text


def _handler_for(event_type: Any) -> Any:
    if not isinstance(event_type, str):
        return _no_event
    return _EVENT_HANDLERS.get(event_type, _no_event)


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the actor's whole process group, falling back to the direct child.

    The actor is its own session (``start_new_session=True``), so the group is
    the actor plus everything it spawned — the MCP server included. Without
    this, a timed-out or crashed actor left its MCP server alive, and that
    server kept writing state and call records that later steps attributed to
    themselves. Best effort throughout: an already-dead group is success.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
        return
    except ProcessLookupError:
        return
    except PermissionError:
        pass
    with contextlib.suppress(Exception):
        proc.kill()


async def _reap_killed_process(proc: asyncio.subprocess.Process) -> None:
    """Reap the killed actor so it cannot linger as a zombie until GC.

    Only the bounded wait itself is best-effort: a reap that times out is
    swallowed, but cancellation or KeyboardInterrupt still propagates so the
    caller tears the drain tasks down before returning.
    """
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except TimeoutError:
        pass


async def _cancel_drains_and_reap(proc: asyncio.subprocess.Process, drains: list[asyncio.Task[None]]) -> None:
    """Cancel and gather pending pipe drains, then reap the actor process."""
    for drain in drains:
        drain.cancel()
    with contextlib.suppress(Exception):
        await asyncio.gather(*drains, return_exceptions=True)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=5)


async def _teardown_after_timeout(proc: asyncio.subprocess.Process, drains: list[asyncio.Task[None]]) -> None:
    """Kill and reap after a timeout, preserving cancellation semantics."""
    _kill_process_group(proc)
    try:
        await _reap_killed_process(proc)
    except (asyncio.CancelledError, KeyboardInterrupt):
        await _cancel_drains_and_reap(proc, drains)
        raise


async def _collect_streams(proc: asyncio.subprocess.Process, timeout_s: float) -> tuple[list[bytes], list[bytes], bool]:
    """Drain the actor's stdout and stderr while it runs, up to ``timeout_s``.

    Returns (stdout lines, stderr chunks, timed_out). On a timeout whatever the
    actor had already written is returned with it: the event stream is what
    shows whether the model stalled before its first tool call or in the middle
    Every abnormal exit — timeout, task cancellation (Ctrl-C arrives as
    :class:`asyncio.CancelledError` inside the loop), or a
    :class:`KeyboardInterrupt` — kills the actor's whole process group before
    propagating, so neither the actor nor the MCP server it spawned survives
    teardown to keep writing state or call records.
    """
    out: list[bytes] = []
    err: list[bytes] = []

    async def _drain(stream: asyncio.StreamReader | None, sink: list[bytes]) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.readline()
            if not chunk:
                return
            sink.append(chunk)

    drains = [
        asyncio.create_task(_drain(proc.stdout, out)),
        asyncio.create_task(_drain(proc.stderr, err)),
    ]
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout_s)
    except TimeoutError:
        timed_out = True
        await _teardown_after_timeout(proc, drains)
    except (asyncio.CancelledError, KeyboardInterrupt):
        _kill_process_group(proc)
        await _cancel_drains_and_reap(proc, drains)
        raise
    # The pipes close when the process does, so the drains finish on their own;
    # bounded so a child that leaves a grandchild holding a pipe cannot hang the
    # harness here. Cancellation arriving DURING this drain used to be swallowed
    # by a broad ``suppress(BaseException)`` and vanish: the run kept going while
    # the actor's process group stayed alive. It now propagates - after the same
    # group teardown as any other abnormal exit.
    try:
        # Exception, never BaseException: CancelledError and KeyboardInterrupt must propagate.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.gather(*drains, return_exceptions=True), timeout=10)
    except (asyncio.CancelledError, KeyboardInterrupt):
        _kill_process_group(proc)
        await _cancel_drains_and_reap(proc, drains)
        raise
    return out, err, timed_out


def _is_transient(err: str) -> bool:
    """Whether an actor error names a provider/transport drop rather than a verdict."""
    low = (err or "").lower()
    return any(tok in low for tok in _TRANSIENT_TOKENS)


_TRANSIENT_TOKENS = ("econnreset", "transport:", "timed out", "connection reset", "socket hang up")


def _argv_values(config: HarnessConfig, prompt: str, workdir: Path) -> dict[str, str]:
    return {
        PLACEHOLDER_PROMPT: prompt,
        PLACEHOLDER_MODEL: config.model,
        PLACEHOLDER_WORKDIR: str(workdir),
        PLACEHOLDER_CONFIG_FILE: str(workdir / "opencode.json"),
        PLACEHOLDER_SERVER_COMMAND: config.server["command"] + " " + " ".join(config.server["args"]),
        # Redacted, like the config file: a template that places {server_env}
        # into the actor's argv must never render the real key into it (SEC-4) —
        # the reference expands inside the child, from the child's environment.
        PLACEHOLDER_SERVER_ENV: json.dumps(_redacted_server_env(config.server)),
    }


def _child_env(workdir: Path, config: HarnessConfig) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("NO_COLOR", "1")
    # The generated opencode.json carries the API key only as the
    # {env:NEXTDNS_API_KEY} reference, which the client expands from THIS
    # process's environment (SEC-4). When the config overrides the key —
    # directly or through another {env:...} name — the actor must carry the
    # same effective value, or the child server authenticates as the ambient
    # account while the protection probe and MeasureClient guard another. That
    # holds for an override to an empty value too: the child then has no
    # credential and fails loudly, which is what the probe and the measuring
    # client already report for that config.
    #
    # NEXTDNS_API_KEY_FILE travels with the answer, not on its own. The child
    # resolves a credential through get_api_key(), which falls back to that file;
    # leaving it set while the effective key is empty would let the child write
    # under NEXTDNS_WRITABLE_PROFILES=ALL on an account the probe never protected
    # and the measurement never read. One credential source, one account.
    # NEXTDNS_API_BASE travels with it. opencode.json declares server.env's
    # base as a literal, but a literal entry does not override this process's
    # environment for the child server, so an ambient base would keep winning
    # there while the probe and MeasureClient talk to the config's base — the
    # same wrong-account split, one variable over.
    effective = config.effective_env()
    # The run's answer, not a fresh resolution. A probe pins the credential and
    # base it protected (run_run_account_*); re-resolving here — get_api_key
    # rereads NEXTDNS_API_KEY_FILE — would let the actor write through
    # NEXTDNS_WRITABLE_PROFILES=ALL to an account whose profiles the probe never
    # listed. Before any probe (a direct run_actor caller) fall back to this
    # config's own resolution, and an empty pinned key is still an answer: it
    # suppresses the key-file fallback below rather than reopening it.
    if config.run_run_account_api_key is not None:
        effective = {
            **effective,
            "NEXTDNS_API_KEY": config.run_run_account_api_key,
        }
    if config.run_run_account_api_base:
        effective = {**effective, "NEXTDNS_API_BASE": config.run_run_account_api_base}
    # Presence, not truthiness. get_api_base falls back to the documented
    # default only when the variable is ABSENT; an explicitly empty value fails
    # its https check and the server refuses to start. Collapsing absent and
    # explicitly-empty into one falsy bucket would let the child fall back to
    # the default base while the probe aborts on the same value — two answers
    # for one run. Omit only what was never set anywhere.
    if "NEXTDNS_API_BASE" in effective:
        env["NEXTDNS_API_BASE"] = effective["NEXTDNS_API_BASE"]
    else:
        env.pop("NEXTDNS_API_BASE", None)
    key = effective.get("NEXTDNS_API_KEY", "")
    if key:
        env["NEXTDNS_API_KEY"] = key
        env.pop("NEXTDNS_API_KEY_FILE", None)
    else:
        env.pop("NEXTDNS_API_KEY", None)
        env.pop("NEXTDNS_API_KEY_FILE", None)
    # asyncio's cwd= sets the child's working directory but NOT the $PWD env
    # var; opencode resolves its project config from $PWD. Without this it
    # reads the harness's directory, finds no opencode.json, and never mounts
    # the MCP server. OPENCODE_CONFIG pins the generated config explicitly.
    env["PWD"] = str(workdir)
    env["OPENCODE_CONFIG"] = str(Path(workdir) / "opencode.json")
    return env


async def run_actor(config: HarnessConfig, prompt: str, workdir: Path, retries: int = 1) -> ActorRun:
    """Launch the actor harness in ``workdir`` and capture its event stream.

    Retries on transient provider/transport failures (e.g. ``ECONNRESET`` from a
    flaky model endpoint) up to ``retries`` times, so a single dropped
    connection does not doom the whole run.
    """
    argv = config.render_argv(_argv_values(config, prompt, workdir))
    env = _child_env(workdir, config)
    for attempt in range(retries + 1):
        run, retryable = await _actor_attempt(argv, env, workdir, config.timeout_s)
        if not retryable or attempt >= retries:
            return run
        await asyncio.sleep(2)
    return ActorRun(command=argv)


def _missing_actor_error(argv: list[str]) -> str:
    return f"actor harness command not found on PATH: {argv[0] if argv else '(empty)'}"


async def _actor_attempt(
    argv: list[str], env: dict[str, str], workdir: Path, timeout_s: float
) -> tuple[ActorRun, bool]:
    """One actor attempt: returns ``(run, would_a_retry_help)``."""
    run = ActorRun(command=argv)
    if not argv or shutil.which(argv[0]) is None:
        run.error = _missing_actor_error(argv)
        return run, False

    started = time.monotonic()
    proc = await _spawn_actor(argv, env, workdir, run, started)
    if proc is None:
        return run, True

    timed_out = await _record_event_stream(run, proc, timeout_s, started)
    if not timed_out:
        _settle_exit(run, proc)
    return run, _retry_after_attempt(run)


async def _spawn_actor(
    argv: list[str], env: dict[str, str], workdir: Path, run: ActorRun, started: float
) -> asyncio.subprocess.Process | None:
    try:
        return await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workdir),
            env=env,
            start_new_session=True,
            # The default 64 KiB StreamReader limit aborts readline() on a
            # single long JSONL event (LimitOverrunError), and the drain
            # gather swallows the dead task: the run then reported zero
            # captured events with an empty error. 16 MiB covers any event
            # the actor can plausibly emit on one line.
            limit=16 * 1024 * 1024,
        )
    except Exception as e:  # noqa: BLE001
        run.error = f"failed to spawn actor harness: {type(e).__name__}: {e}"
        run.duration_ms = int((time.monotonic() - started) * 1000)
        return None


async def _record_event_stream(
    run: ActorRun, proc: asyncio.subprocess.Process, timeout_s: float, started: float
) -> bool:
    # Read the event stream as it arrives rather than buffering to the end.
    # A timed-out attempt used to discard every event the actor had already
    # produced, so the one question that matters most on a timeout - where
    # did the model stop? - was the one the report could not answer.
    out_lines, err_chunks, timed_out = await _collect_streams(proc, timeout_s)
    # Nothing the actor spawned outlives the attempt - on EVERY exit shape,
    # not only abnormal ones. Reproduced live: an actor that exits 0 can
    # leave the MCP server it spawned running, and the nonzero-exit-only
    # cleanup below used to let that whole process group leak; a
    # cancellation arriving mid-drain was swallowed by a broad suppress the same
    # way. killpg on an already-gone group is a no-op (ProcessLookupError),
    # so unconditional teardown costs nothing on the clean path.
    _kill_process_group(proc)

    run.stderr = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
    run.raw_lines = [line.decode("utf-8", errors="replace").rstrip("\r\n") for line in out_lines]
    run.tool_calls, run.final_text = parse_actor_events(run.raw_lines)
    run.duration_ms = int((time.monotonic() - started) * 1000)
    if timed_out:
        run.error = f"actor harness timed out after {timeout_s:.0f}s"
    return timed_out


def _settle_exit(run: ActorRun, proc: asyncio.subprocess.Process) -> None:
    run.exit_code = proc.returncode
    run.ok = proc.returncode == 0
    if run.ok or run.error:
        return
    run.error = run.stderr[-1500:] if run.stderr else f"actor harness exited with code {proc.returncode}"


def _retry_after_attempt(run: ActorRun) -> bool:
    return not run.ok and _is_transient(run.error + " " + run.stderr)
