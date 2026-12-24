"""Tests for the owned Deno sandbox behind PrefabGenerativeUI.

Covers bounded concurrent renders, bounded stdout reads, request/response
framing, worker lifecycle and reaping, sandbox environment sanitization, the
Deno command and cache directory, and startup readiness. The provider half
lives in ``test_generative.py`` and generated-tree validation in
``test_generative_tree_validation.py``.
"""

import asyncio
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import pytest
from prefab_ui.app import PrefabApp

from nextdns_mcp import generative as generative_module
from nextdns_mcp import generative_sandbox as sandbox_module
from nextdns_mcp.constants import MAX_RESULT_BYTES
from nextdns_mcp.generative import MAX_CONCURRENT_SANDBOXES, PrefabGenerativeUI
from nextdns_mcp.generative_validation import MAX_JSON_DEPTH, result_size_bytes
from tests.unit._generative_support import (
    passive_app as _passive_app,
)
from tests.unit._generative_support import (
    stub_worker as _stub_worker,
)
from tests.unit._generative_support import (
    tool_map as _tool_map,
)


def _assert_typed_generation_error(result: Any, code: str, message_part: str) -> None:
    """The generate_prefab_ui failure contract: a flagged result with a typed payload."""
    assert result.is_error is True
    assert result.structured_content["code"] == code
    assert message_part in result.structured_content["error"]


def _blocking_worker(name: str, entered: threading.Event, release: threading.Event) -> MagicMock:
    """A worker double whose reap blocks until released, as the real ~5s reap does."""
    worker = _stub_worker(name)

    def blocking_stop() -> None:
        entered.set()
        assert release.wait(timeout=10), "test never released the reap"

    worker.stop.side_effect = blocking_stop
    return worker


@pytest.mark.asyncio
async def test_a_render_executes_while_a_peer_render_is_paused_in_its_reap():
    """The PERF-7 acceptance probe: a slow reap never serializes the next render.

    Render A is paused inside its worker's reap; render B must enter execution
    on a different single-use worker before A's reap is released, both calls
    return their own results, and both workers are reaped.
    """
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]

    reap_a_entered = threading.Event()
    release_reap_a = threading.Event()
    worker_a = _blocking_worker("worker-a", reap_a_entered, release_reap_a)
    worker_b = _stub_worker()

    app_a = _passive_app()
    app_b = _passive_app()

    def _exec_result(code, *, data=None, sandbox=None):
        return app_a if "print('a')" in code else app_b

    with (
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", side_effect=[worker_a, worker_b]),
    ):
        mock_exec.side_effect = _exec_result

        render_a = asyncio.create_task(gen_tool.fn(code="print('a')"))
        assert await asyncio.to_thread(reap_a_entered.wait, 10)

        render_b = asyncio.create_task(gen_tool.fn(code="print('b')"))
        result_b = await asyncio.wait_for(render_b, timeout=10)
        assert result_b.to_json() == app_b.to_json()
        assert not release_reap_a.is_set()

        release_reap_a.set()
        result_a = await asyncio.wait_for(render_a, timeout=10)
        assert result_a.to_json() == app_a.to_json()

    assert worker_a is not worker_b
    assert mock_exec.call_args_list[0].kwargs["sandbox"] is worker_a
    assert mock_exec.call_args_list[1].kwargs["sandbox"] is worker_b
    worker_a.stop.assert_called_once()
    worker_b.stop.assert_called_once()


@pytest.mark.asyncio
async def test_render_concurrency_is_bounded_by_the_worker_capacity():
    """A render beyond MAX_CONCURRENT_SANDBOXES waits for a permit to free."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]

    release_reaps = threading.Event()
    reaps_entered = [threading.Event() for _ in range(MAX_CONCURRENT_SANDBOXES)]
    blocked_workers = [
        _blocking_worker(f"worker-{index}", entered, release_reaps) for index, entered in enumerate(reaps_entered)
    ]
    free_worker = _stub_worker()

    with (
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", side_effect=[*blocked_workers, free_worker]),
    ):
        mock_exec.side_effect = lambda code, *, data=None, sandbox: _passive_app()

        renders = [
            asyncio.create_task(gen_tool.fn(code=f"print({index})")) for index in range(MAX_CONCURRENT_SANDBOXES)
        ]
        for entered in reaps_entered:
            assert await asyncio.to_thread(entered.wait, 10)

        waiting_render = asyncio.create_task(gen_tool.fn(code="print('waiting')"))
        await asyncio.sleep(0.1)
        assert mock_exec.await_count == MAX_CONCURRENT_SANDBOXES

        release_reaps.set()
        waiting_result = await asyncio.wait_for(waiting_render, timeout=10)
        assert isinstance(waiting_result, PrefabApp)
        for _index, render in enumerate(renders):
            result = await asyncio.wait_for(render, timeout=10)
            assert isinstance(result, PrefabApp)

    free_worker.stop.assert_called_once()
    assert gen_ui._active_workers == set()


class _ChunkedRaw:
    """Raw stream stub returning fixed-size chunks across read calls."""

    def __init__(self, data: bytes, chunk_size: int) -> None:
        self._data = data
        self._chunk_size = chunk_size
        self._pos = 0
        self.closed = False

    def read(self, _n: int) -> bytes:
        if self._pos >= len(self._data):
            return b""
        chunk = self._data[self._pos : self._pos + self._chunk_size]
        self._pos += len(chunk)
        return chunk

    def read1(self, n: int) -> bytes:
        return self.read(n)

    def close(self) -> None:
        self.closed = True

    def fileno(self) -> int:
        return 0


def test_bounded_stdout_readline_reassembles_chunked_line():
    bounded = sandbox_module._BoundedStdout(
        _ChunkedRaw(b'{"id": "abc", "result": {"view": {}}}\n{"id": "def"}\n', chunk_size=7),
        limit=1024,
        on_overflow=MagicMock(),
    )
    assert bounded.readline() == b'{"id": "abc", "result": {"view": {}}}\n'
    # Bytes past the newline belong to the next response.
    assert bounded.readline() == b'{"id": "def"}\n'
    assert bounded.readline() == b""


def test_bounded_stdout_readline_raises_past_limit_and_stops_sandbox():
    overflow = MagicMock()
    bounded = sandbox_module._BoundedStdout(
        _ChunkedRaw(b"x" * 100 + b"\n", chunk_size=16),
        limit=32,
        on_overflow=overflow,
    )
    with pytest.raises(ValueError, match="result exceeds maximum size"):
        bounded.readline()
    overflow.assert_called_once_with()


def test_bounded_stdout_readline_rejects_newline_chunk_past_limit():
    """A line whose newline arrives in the chunk that crosses the limit is still rejected."""
    overflow = MagicMock()
    bounded = sandbox_module._BoundedStdout(
        _ChunkedRaw(b"x" * 100 + b"\n", chunk_size=128),
        limit=32,
        on_overflow=overflow,
    )
    with pytest.raises(ValueError, match="result exceeds maximum size"):
        bounded.readline()
    overflow.assert_called_once_with()


def test_bounded_stdout_readline_returns_partial_line_at_eof():
    bounded = sandbox_module._BoundedStdout(
        _ChunkedRaw(b'{"id": "abc"}', chunk_size=4),
        limit=1024,
        on_overflow=MagicMock(),
    )
    assert bounded.readline() == b'{"id": "abc"}'
    assert bounded.readline() == b""


class _StubStream:
    """A pipe stand-in the sandbox can write to, read from, and close."""

    def __init__(self, owner: "_StubProcess", readline: Callable[[], bytes] | None = None) -> None:
        self._owner = owner
        self._readline = readline
        self.closed = False

    def readline(self) -> bytes:
        if self._readline is not None:
            return self._readline()
        return self._owner.next_answer()

    def read(self, _n: int) -> bytes:
        return self.readline()

    def write(self, data: bytes) -> None:
        self._owner.add_request(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _StubProcess:
    """A worker stand-in that speaks the sandbox wire protocol.

    Answers are built from the request being answered, so a test can pin the
    request framing (id/code/data) while the answer's id still matches. The
    lifecycle methods record what the sandbox did to the worker.
    """

    def __init__(self, responder: Callable[[dict[str, Any]], bytes] | None = None) -> None:
        self._responder = responder or _result_answer
        self.requests: list[dict[str, Any]] = []
        self._answered = 0
        self._pending = b""
        self.stdin = _StubStream(self)
        self.stdout = _StubStream(self)
        self.stderr = _StubStream(self)
        self.terminated = False
        self.killed = False
        self.terminate_calls = 0

    def add_request(self, frame: bytes) -> None:
        self._pending += frame
        while b"\n" in self._pending:
            line, self._pending = self._pending.split(b"\n", 1)
            self.requests.append(json.loads(line))

    def next_answer(self) -> bytes:
        request = self.requests[self._answered]
        self._answered += 1
        return self._responder(request)

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.terminated = True
        self.terminate_calls += 1

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        self.killed = True


def _attach_worker(sandbox: sandbox_module.DenoPyodideSandbox, proc: Any) -> None:
    """Place a stub process in the sandbox's worker slot, wrapped as `_start` wraps a live one."""
    sandbox._worker = sandbox_module._wrap_worker(proc, sandbox.stop)


def _publish_stub(self: sandbox_module.DenoPyodideSandbox, proc: Any) -> sandbox_module._Worker:
    """Stand-in for `_spawn_and_ready`: wrap the stub process and publish it on ``self``."""
    worker = sandbox_module._wrap_worker(proc, self.stop)
    self._worker = worker
    return worker


def _result_answer(request: dict[str, Any]) -> bytes:
    return json.dumps({"id": request["id"], "result": {"view": "ok"}}).encode() + b"\n"


def _error_answer(request: dict[str, Any]) -> bytes:
    return json.dumps({"id": request["id"], "error": "boom"}).encode() + b"\n"


class _BrokenStdIn(_StubStream):
    def write(self, data: bytes) -> None:
        raise OSError("broken pipe")


@pytest.mark.asyncio
async def test_run_frames_one_request_per_execution_and_discards_the_worker():
    """run() owns the wire round trip: one frame in, one frame out, then the worker is reaped."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()
    _attach_worker(sandbox, proc)

    result = await sandbox.run("print(1)", data={"k": "v"})

    assert result == {"view": "ok"}
    (request,) = proc.requests
    assert set(request) == {"id", "code", "data"}
    assert request["code"] == "print(1)"
    assert request["data"] == {"k": "v"}
    assert len(request["id"]) == 32
    int(request["id"], 16)
    assert sandbox._worker is None
    assert proc.terminated


@pytest.mark.asyncio
async def test_run_defaults_data_to_an_empty_object():
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()
    _attach_worker(sandbox, proc)

    await sandbox.run("print(1)")

    assert proc.requests[0]["data"] == {}


@pytest.mark.asyncio
async def test_run_never_frames_a_non_finite_number():
    """The request serializer refuses NaN/Infinity: the worker's JSON.parse would reject the frame (issue #764)."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()
    _attach_worker(sandbox, proc)

    with pytest.raises(ValueError, match="Out of range float"):
        await sandbox.run("print(1)", data={"k": float("nan")})

    assert proc.requests == []


@pytest.mark.asyncio
async def test_run_reports_a_code_error_frame():
    """A worker-reported failure reaches the caller as RuntimeError (execute() maps it to the tool error)."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, _StubProcess(responder=_error_answer))

    with pytest.raises(RuntimeError, match="boom"):
        await sandbox.run("print(1)")


@pytest.mark.asyncio
async def test_run_ignores_a_null_error_field_on_a_result_frame():
    """A frame with a result and a null error is a success; only a string error is a failure."""

    def null_error_answer(request: dict[str, Any]) -> bytes:
        return json.dumps({"id": request["id"], "result": {"view": "ok"}, "error": None}).encode() + b"\n"

    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, _StubProcess(responder=null_error_answer))

    assert await sandbox.run("print(1)") == {"view": "ok"}


@pytest.mark.asyncio
async def test_run_rejects_a_frame_for_another_request():
    def wrong_id_answer(request: dict[str, Any]) -> bytes:
        return json.dumps({"id": "not-the-request", "result": {"view": "ok"}}).encode() + b"\n"

    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, _StubProcess(responder=wrong_id_answer))

    with pytest.raises(RuntimeError, match="Invalid sandbox response"):
        await sandbox.run("print(1)")


@pytest.mark.asyncio
async def test_run_rejects_a_frame_without_a_payload():
    def payloadless_answer(request: dict[str, Any]) -> bytes:
        return json.dumps({"id": request["id"]}).encode() + b"\n"

    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, _StubProcess(responder=payloadless_answer))

    with pytest.raises(RuntimeError, match="Invalid sandbox response"):
        await sandbox.run("print(1)")


@pytest.mark.asyncio
async def test_run_rejects_a_malformed_frame():
    def garbage_answer(request: dict[str, Any]) -> bytes:
        return b"{not json\n"

    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, _StubProcess(responder=garbage_answer))

    with pytest.raises(RuntimeError, match="Invalid sandbox response"):
        await sandbox.run("print(1)")


def _nested_result_answer(request: dict[str, Any], depth: int) -> bytes:
    """Answer frame whose innermost array sits at container level ``depth``.

    The frame root is container level 1 and ``result`` is level 2, matching
    ``generative_validation.check_json_limits``.
    """
    value: Any = 1
    for _ in range(depth - 2):
        value = [value]
    return json.dumps({"id": request["id"], "result": {"view": value}}).encode() + b"\n"


def test_decode_response_rejects_an_over_depth_frame():
    """A 20 KiB answer nested past MAX_JSON_DEPTH parses on Python 3.14 yet must be refused."""
    line = b'{"id":"x","result":{"v":' + b"[" * 10000 + b"0" + b"]" * 10000 + b"}}"
    assert len(line) <= sandbox_module.MAX_WIRE_LINE_BYTES

    with pytest.raises(sandbox_module._WorkerGone, match="Invalid sandbox response") as raised:
        sandbox_module._decode_response(line, "x")
    assert isinstance(raised.value.__cause__, ValueError)


def test_decode_response_maps_a_decoder_stack_blowout_to_worker_gone():
    """A C-scanner stack overflow raises RecursionError, not ValueError, and must map to _WorkerGone."""
    line = b'{"id":"x","result":{"view":"ok"}}'
    with (
        patch.object(sandbox_module.json, "loads", side_effect=RecursionError("maximum recursion depth")),
        pytest.raises(sandbox_module._WorkerGone, match="Invalid sandbox response") as raised,
    ):
        sandbox_module._decode_response(line, "x")
    assert isinstance(raised.value.__cause__, RecursionError)


@pytest.mark.asyncio
async def test_run_rejects_an_over_depth_frame_and_discards_the_worker():
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess(responder=lambda request: _nested_result_answer(request, MAX_JSON_DEPTH))
    _attach_worker(sandbox, proc)

    with pytest.raises(RuntimeError, match="Invalid sandbox response"):
        await sandbox.run("print(1)")

    assert proc.terminated
    assert sandbox._worker is None


@pytest.mark.asyncio
async def test_run_accepts_a_frame_within_the_depth_cap():
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess(responder=lambda request: _nested_result_answer(request, MAX_JSON_DEPTH - 1))
    _attach_worker(sandbox, proc)

    result = await sandbox.run("print(1)")

    value: Any = result["view"]
    for _ in range(MAX_JSON_DEPTH - 3):
        assert isinstance(value, list) and len(value) == 1
        value = value[0]
    assert value == 1


@pytest.mark.asyncio
async def test_run_reports_a_worker_that_answers_nothing():
    def empty_answer(request: dict[str, Any]) -> bytes:
        return b""

    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, _StubProcess(responder=empty_answer))

    with pytest.raises(sandbox_module.SandboxFailure, match="Sandbox process died unexpectedly"):
        await sandbox.run("print(1)")


@pytest.mark.asyncio
async def test_run_reports_a_worker_whose_pipes_are_gone():
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()
    _attach_worker(sandbox, proc)
    proc.stdin = None

    with pytest.raises(RuntimeError, match="Sandbox failed to start"):
        await sandbox.run("print(1)")


@pytest.mark.asyncio
async def test_run_reports_a_broken_pipe_and_discards_the_worker():
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()
    proc.stdin = _BrokenStdIn(proc)
    _attach_worker(sandbox, proc)

    with pytest.raises(RuntimeError, match="Sandbox process died unexpectedly"):
        await sandbox.run("print(1)")

    assert proc.terminated
    assert sandbox._worker is None


@pytest.mark.asyncio
async def test_run_stops_the_worker_when_the_call_is_cancelled():
    """A cancelled execution re-raises CancelledError and reaps the worker (lock released)."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()

    def blocked_until_stopped() -> bytes:
        for _ in range(200):
            if proc.terminated:
                return b""
            time.sleep(0.02)
        return b""

    proc.stdout = _StubStream(proc, readline=blocked_until_stopped)
    _attach_worker(sandbox, proc)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(sandbox.run("print(1)"), timeout=0.05)

    assert proc.terminated
    assert sandbox._worker is None


@pytest.mark.asyncio
async def test_run_cold_starts_a_worker_when_none_is_running(monkeypatch):
    """run() lazily starts a worker, holds its bounded stdout by composition, and reports framing through it."""
    procs: list[_StubProcess] = []

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
        proc = _StubProcess()
        procs.append(proc)
        future.set_result(proc)
        return future

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())
    sandbox = sandbox_module.DenoPyodideSandbox()

    result = await sandbox.run("print(1)")

    assert result == {"view": "ok"}
    assert procs[0].terminated, "the throwaway bootstrap worker is reaped before user code runs"
    for proc in procs:
        assert proc.terminated
        assert isinstance(proc.stdout, _StubStream), "the raw process.stdout pipe must not be overwritten"
        assert proc.stdout.closed
    assert sandbox._worker is None


@pytest.mark.asyncio
async def test_start_cold_starts_only_when_no_live_worker_runs(monkeypatch):
    """start() cold-starts once, then no-ops while a live worker exists and restarts a dead one."""
    spawned: list[object] = []

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        spawned.append(_cache)
        future = asyncio.get_running_loop().create_future()
        future.set_result(_StubProcess())
        return future

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())
    sandbox = sandbox_module.DenoPyodideSandbox()

    await sandbox.start()
    assert len(spawned) == 2  # throwaway cache bootstrap + execution worker
    await sandbox.start()
    assert len(spawned) == 2
    sandbox._worker = None
    await sandbox.start()
    assert len(spawned) == 3


@pytest.mark.asyncio
async def test_concurrent_renders_own_their_own_worker(monkeypatch):
    """Cleanup for one render leaves a render still in flight able to finish (#746).

    Ran through the real ``DenoPyodideSandbox`` with stubbed worker processes:
    the first render reaps only the process it started, and the second render's
    process is still un-terminated — and still registered for shutdown — while
    that render executes.
    """
    procs: list[_StubProcess] = []

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
        proc = _StubProcess()
        procs.append(proc)
        future.set_result(proc)
        return future

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())

    gen_ui = PrefabGenerativeUI()
    # Key by render code, not arrival order: after the first render releases the
    # bootstrap lock, the second render may legitimately reach execute() first.
    seen: dict[str, sandbox_module.DenoPyodideSandbox] = {}
    both_entered = asyncio.Event()
    released = {code: asyncio.Event() for code in ("print(1)", "print(2)")}

    async def fake_execute(code: str, *, data: dict[str, Any] | None = None, sandbox: Any = None) -> str:
        seen[code] = sandbox
        if len(seen) == 2:
            both_entered.set()
        await released[code].wait()
        return f"app-{code.removeprefix('print(').removesuffix(')')}"

    monkeypatch.setattr(generative_module.prefab_generative, "execute", fake_execute)

    first = asyncio.create_task(gen_ui._run_in_sandbox("print(1)", None))
    second = asyncio.create_task(gen_ui._run_in_sandbox("print(2)", None))
    await asyncio.wait_for(both_entered.wait(), timeout=5)

    worker1, worker2 = seen["print(1)"], seen["print(2)"]
    assert worker1 is not worker2, "both renders shared one worker"
    assert gen_ui._active_workers == {worker1, worker2}
    slot1, slot2 = worker1._worker, worker2._worker
    assert slot1 is not None and slot2 is not None
    proc1, proc2 = slot1.process, slot2.process
    assert proc1 is not proc2
    assert not proc1.terminated and not proc2.terminated

    released["print(1)"].set()
    assert await first == "app-1"
    assert proc1.terminated, "the first render did not reap its own worker"
    assert not proc2.terminated, "the first render's cleanup reached the other render's worker"
    assert gen_ui._active_workers == {worker2}

    released["print(2)"].set()
    assert await second == "app-2"
    assert proc2.terminated
    assert gen_ui._active_workers == set()


@pytest.mark.asyncio
async def test_result_size_bytes_model_dump_json():
    class DumpApp:
        def model_dump_json(self):
            return '{"payload": "' + "x" * (MAX_RESULT_BYTES + 1) + '"}'

    assert result_size_bytes(DumpApp()) > MAX_RESULT_BYTES


def test_result_size_bytes_counts_utf8_without_ascii_escaping():
    r"""Raw UTF-8 in the wire's compact form: no ``\uXXXX``, no separator padding."""
    text = "é" * 50_000
    expected = len(json.dumps({"text": text}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert expected == 100_011
    assert expected < MAX_RESULT_BYTES

    class UnicodeApp:
        def to_json(self):
            return {"text": text}

    assert result_size_bytes(UnicodeApp()) == expected


def test_result_size_bytes_serialization_failures_raise():
    class UnserializableApp:
        def to_json(self):
            raise TypeError("not serializable")

        def __str__(self):
            return "small"

    with pytest.raises(ValueError, match="via to_json failed"):
        result_size_bytes(UnserializableApp())

    class BrokenDumpApp:
        def model_dump_json(self):
            raise TypeError("broken")

        def __str__(self):
            return "tiny"

    with pytest.raises(ValueError, match="via model_dump_json failed"):
        result_size_bytes(BrokenDumpApp())


def test_result_size_bytes_falls_back_to_str_without_serializers():
    """A result with neither serializer is measured by its string form."""
    assert result_size_bytes("fake_app") == len(b"fake_app")


@pytest.mark.asyncio
async def test_generate_ui_execution_timeout():
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]
    worker = _stub_worker()
    cancelled = {"seen": False}

    async def never_resolves(*args, **kwargs):
        try:
            await asyncio.sleep(9999)
        except asyncio.CancelledError:
            cancelled["seen"] = True
            raise

    with (
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=worker),
    ):
        mock_exec.side_effect = never_resolves
        result = await gen_tool.fn(code="print(1)")
        _assert_typed_generation_error(result, "timeout", "execution exceeded")
        assert cancelled["seen"]
    worker.stop.assert_called_once()


def test_sandbox_env_strips_host_secrets(monkeypatch):
    """Host variables outside the allowlist never reach the Deno subprocess.

    The sanitizer is an allowlist, not a name-substring blocklist, so
    credential-bearing variables with unmarked names are dropped too.
    """
    monkeypatch.setenv("NEXTDNS_API_KEY", "super-secret-key")
    monkeypatch.setenv("NEXTDNS_API_KEY_FILE", "/run/secrets/key")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("SOME_PASSWORD", "hunter2")
    monkeypatch.setenv("MY_PRIVATE_KEY", "pem")
    monkeypatch.setenv("DB_DSN", "postgres://user:pass@db/internal")
    monkeypatch.setenv("SERVICE_ACCOUNT_JSON", '{"client_email":"svc@example.com"}')
    monkeypatch.setenv("APP_CONFIG_JSON", '{"api_key":"leak-me"}')
    monkeypatch.setenv("RANDOM_UNMARKED_VAR", "whatever")
    # Credential-bearing names inside the DENO_ namespace must not pass on a prefix.
    monkeypatch.setenv("DENO_AUTH_TOKENS", "deadbeef@deno.land")
    monkeypatch.setenv("DENO_KV_ACCESS_TOKEN", "kv_pat_x")
    env = sandbox_module._sandbox_env()
    for stripped in (
        "NEXTDNS_API_KEY",
        "NEXTDNS_API_KEY_FILE",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "SOME_PASSWORD",
        "MY_PRIVATE_KEY",
        "DB_DSN",
        "SERVICE_ACCOUNT_JSON",
        "APP_CONFIG_JSON",
        "RANDOM_UNMARKED_VAR",
        "DENO_AUTH_TOKENS",
        "DENO_KV_ACCESS_TOKEN",
    ):
        assert stripped not in env
    assert env.get("PATH") == os.environ.get("PATH")
    assert env.get("HOME") == os.environ.get("HOME")
    monkeypatch.setenv("DENO_DIR", "/tmp/deno-cache")
    monkeypatch.setenv("DENO_NO_UPDATE_CHECK", "1")
    env = sandbox_module._sandbox_env()
    assert env["DENO_DIR"] == "/tmp/deno-cache"
    assert env["DENO_NO_UPDATE_CHECK"] == "1"


def test_sandbox_env_is_a_copy(monkeypatch):
    """Mutating the returned dict must not touch the host environment."""
    env = sandbox_module._sandbox_env()
    before = dict(os.environ)
    env["INJECTED"] = "x"
    assert os.environ.get("INJECTED") is None
    assert dict(os.environ) == before


def test_sandbox_startup_env_bounds_v8_heap(monkeypatch, tmp_path):
    """The worker heap is bounded well below the upstream 4 GiB ceiling."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "super-secret-key")
    monkeypatch.setenv("DENO_V8_FLAGS", "--max-old-space-size=8192")
    env = sandbox_module._sandbox_startup_env(tmp_path, tmp_path)
    assert env["DENO_V8_FLAGS"] == f"--max-old-space-size={sandbox_module.SANDBOX_V8_HEAP_MB}"
    assert sandbox_module.SANDBOX_V8_HEAP_MB < 4096
    assert "NEXTDNS_API_KEY" not in env


@pytest.mark.asyncio
async def test_start_spawns_with_sanitized_env_and_a_bounded_heap(monkeypatch, tmp_path):
    """_start spawns with a sanitized environment and a bounded heap, assembled at the spawn."""
    monkeypatch.setenv("NEXTDNS_API_KEY", "super-secret-key")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    procs: list[_StubProcess] = []
    spawn_kwargs: list[dict[str, Any]] = []

    def fake_popen(_cmd: list[str], **kwargs: Any) -> _StubProcess:
        spawn_kwargs.append(kwargs)
        proc = _StubProcess()
        procs.append(proc)
        return proc

    monkeypatch.setattr(sandbox_module, "_deno_command", lambda *_args, **_kwargs: ["deno"])
    monkeypatch.setattr(sandbox_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())

    sandbox = sandbox_module.DenoPyodideSandbox()
    started = await sandbox._start()

    assert started.process is procs[-1]
    env = spawn_kwargs[-1]["env"]
    assert "NEXTDNS_API_KEY" not in env
    assert env["DENO_V8_FLAGS"] == f"--max-old-space-size={sandbox_module.SANDBOX_V8_HEAP_MB}"
    assert sandbox._worker is started
    assert isinstance(started.stdout, sandbox_module._BoundedStdout)
    assert isinstance(started.process.stdout, _StubStream)


@pytest.mark.asyncio
async def test_start_reaps_the_worker_when_readiness_fails(monkeypatch):
    proc = _StubProcess()

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock(side_effect=RuntimeError("boot failed")))

    sandbox = sandbox_module.DenoPyodideSandbox()
    with pytest.raises(RuntimeError, match="boot failed"):
        await sandbox._start()
    assert proc.terminated
    assert sandbox._worker is None


class _SpyFuture(asyncio.Future):
    """Future that records done-callbacks so cancellation behaviour is observable."""

    def __init__(self) -> None:
        super().__init__()
        self.recorded_callbacks: list[Callable[..., object]] = []

    def add_done_callback(self, fn, *, context=None):
        self.recorded_callbacks.append(fn)
        return super().add_done_callback(fn, context=context)


@pytest.mark.asyncio
async def test_start_cancellation_waits_for_the_spawn_and_its_reap(monkeypatch):
    """A cancelled cold start keeps the child owned until it is reaped (issue #996).

    The spawn runs in an executor thread, so cancelling the start cannot stop
    ``Popen``. If the reap were left to a detached done-callback, the caller
    could return while the child was still starting; the start must stay alive
    through the spawn resolving and the reap finishing.
    """
    spawned = asyncio.Event()
    pending = _SpyFuture()
    proc = _StubProcess()
    reaped: list[object] = []

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        spawned.set()
        return pending

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_reap_process", lambda process: reaped.append(process))
    sandbox = sandbox_module.DenoPyodideSandbox()

    task = asyncio.ensure_future(sandbox._start())
    await spawned.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done(), "the cancelled start returned before its spawn resolved"
    assert reaped == []

    pending.set_result(proc)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert reaped == [proc]


@pytest.mark.asyncio
async def test_stop_during_cold_start_reaps_the_worker_that_boots_after_it(monkeypatch):
    """A worker that finishes booting after shutdown must not leak (issue #746).

    ``stop()`` used to swap the process slot with no coordination with the cold
    start, so ``_start`` published a subprocess afterwards that nothing owned:
    a Deno/Pyodide process surviving the server that spawned it.
    """
    proc = _StubProcess()
    booted = asyncio.Event()
    release_boot = asyncio.Event()

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    async def slow_ready(process: Any) -> None:
        booted.set()
        await release_boot.wait()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", slow_ready)

    sandbox = sandbox_module.DenoPyodideSandbox()
    task = asyncio.ensure_future(sandbox._start())
    await booted.wait()
    sandbox.stop()
    release_boot.set()

    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await task
    assert proc.terminated
    assert sandbox._worker is None


@pytest.mark.asyncio
async def test_a_stopped_sandbox_starts_no_new_worker(monkeypatch):
    """After teardown the sandbox is closed: a late render fails instead of spawning."""
    spawned: list[Path] = []

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        spawned.append(_cache)
        future = asyncio.get_running_loop().create_future()
        future.set_result(_StubProcess())
        return future

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())

    sandbox = sandbox_module.DenoPyodideSandbox()
    sandbox.stop()

    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await sandbox.start()
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await sandbox.run("print(1)")
    assert spawned == []


def test_stop_is_locked_and_idempotent():
    """Two stops (the render's finally plus lifespan) reap the worker exactly once."""
    proc = _StubProcess()
    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, proc)
    assert not sandbox.closed
    assert sandbox.reap_finished

    sandbox.stop()
    sandbox.stop()

    assert proc.terminated
    assert proc.terminate_calls == 1
    assert sandbox._worker is None
    assert sandbox._closed
    assert sandbox.closed
    assert sandbox.reap_finished


def test_concurrent_stop_waits_for_an_in_flight_reap(monkeypatch):
    """A teardown sweep cannot return over a render's in-flight reap (#996).

    The render's finally-block stops the worker first; the provider's
    teardown sweep stops the same worker a heartbeat later. The second
    stop must wait for the first reap to finish instead of finding an
    empty process slot and returning over a still-live subprocess.
    """
    proc = _StubProcess()
    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, proc)

    reap_entered = threading.Event()
    release_reap = threading.Event()

    def gated_reap(process: Any) -> None:
        reap_entered.set()
        assert release_reap.wait(timeout=5)

    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    first_stop = threading.Thread(target=sandbox.stop, name="first-stop")
    first_stop.start()
    assert reap_entered.wait(timeout=5)

    second_finished = threading.Event()

    def second_stop() -> None:
        sandbox.stop()
        second_finished.set()

    second_thread = threading.Thread(target=second_stop, name="second-stop")
    second_thread.start()
    # The second stop blocks on the in-flight reap; it must not return early.
    assert not second_finished.wait(timeout=1)
    # A third stop started now also waits rather than returning.
    third_thread = threading.Thread(target=sandbox.stop, name="third-stop")
    third_thread.start()

    release_reap.set()
    first_stop.join(timeout=5)
    second_thread.join(timeout=5)
    third_thread.join(timeout=5)

    assert second_finished.is_set()
    assert sandbox._stopped_reap_done.is_set()
    assert proc.terminate_calls == 0  # the gated stub replaced _reap_process; nothing else ran


def _reap_mock(**poll_return: Any) -> MagicMock:
    proc = MagicMock(name="proc")
    proc.poll.return_value = poll_return.get("value")
    return proc


def test_reap_process_terminates_and_closes_every_pipe():
    proc = _reap_mock(value=None)

    sandbox_module._reap_process(proc)

    proc.terminate.assert_called_once()
    proc.wait.assert_called_once_with(timeout=sandbox_module.SANDBOX_REAP_TIMEOUT)
    proc.kill.assert_not_called()
    proc.communicate.assert_not_called()
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        stream.close.assert_called_once()


def test_reap_process_leaves_an_exited_worker_unterminated():
    proc = _reap_mock(value=0)

    sandbox_module._reap_process(proc)

    proc.terminate.assert_not_called()
    proc.wait.assert_called_once_with(timeout=sandbox_module.SANDBOX_REAP_TIMEOUT)


def test_reap_process_kills_a_worker_that_ignores_terminate():
    proc = _reap_mock(value=None)
    proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="deno", timeout=sandbox_module.SANDBOX_REAP_TIMEOUT),
        None,
    ]

    sandbox_module._reap_process(proc)

    proc.kill.assert_called_once()
    proc.wait.assert_has_calls([call(timeout=sandbox_module.SANDBOX_REAP_TIMEOUT), call()])
    assert proc.wait.call_count == 2
    proc.communicate.assert_not_called()


def test_reap_process_never_drains_worker_pipes_into_host_memory():
    """Teardown must not buffer a dead or overflowing worker's output (FUNC-13)."""
    proc = _reap_mock(value=None)
    proc.communicate.side_effect = AssertionError("reap must not call communicate()")
    for stream in (proc.stdout, proc.stderr):
        stream.read.side_effect = AssertionError("reap must not read worker output")
        stream.read1.side_effect = AssertionError("reap must not read worker output")
        stream.readline.side_effect = AssertionError("reap must not read worker output")

    sandbox_module._reap_process(proc)

    proc.communicate.assert_not_called()


def test_reap_process_closes_remaining_pipes_when_one_close_raises():
    """A broken descriptor on stdin must not skip closing stdout or stderr."""
    proc = _reap_mock(value=0)
    proc.stdin.close.side_effect = OSError("bad file descriptor")

    sandbox_module._reap_process(proc)

    proc.stdin.close.assert_called_once()
    proc.stdout.close.assert_called_once()
    proc.stderr.close.assert_called_once()


def test_reap_process_tolerates_unopened_pipes():
    proc = _reap_mock(value=0)
    proc.stdin = None

    sandbox_module._reap_process(proc)

    proc.terminate.assert_not_called()


@pytest.mark.asyncio
async def test_spawn_deno_runs_popen_on_the_running_loop(monkeypatch, tmp_path):
    """`_spawn_deno` uses the running loop's executor to spawn with piped stdio and the sandbox env."""
    proc = _StubProcess()
    with (
        patch.object(sandbox_module, "_deno_command", return_value=["/usr/bin/deno"]),
        patch.object(sandbox_module.subprocess, "Popen", return_value=proc) as popen,
    ):
        spawned = await sandbox_module._spawn_deno(tmp_path, tmp_path)

    assert spawned is proc
    popen.assert_called_once_with(
        ["/usr/bin/deno"],
        stdin=sandbox_module.subprocess.PIPE,
        stdout=sandbox_module.subprocess.PIPE,
        stderr=sandbox_module.subprocess.PIPE,
        env=sandbox_module._sandbox_startup_env(tmp_path, tmp_path),
    )
    assert popen.call_args.kwargs["env"]["TMPDIR"] == str(tmp_path)


def test_wrap_worker_rejects_a_missing_stdout_pipe():
    proc = _StubProcess()
    proc.stdout = None  # type: ignore[assignment]

    with pytest.raises(sandbox_module._WorkerGone, match="Sandbox failed to start"):
        sandbox_module._wrap_worker(proc, lambda: None)


def test_deno_command_raises_when_deno_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox_module.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="Deno is required"):
        sandbox_module._deno_command(tmp_path, tmp_path)


def test_has_live_worker_reports_the_published_worker():
    """The liveness gate behind the pool re-start answers for all three slot states.

    A sandbox that never started, one whose worker is running, and one whose
    worker died while idle must read differently: the last is the case that
    would otherwise charge the replacement's boot to the execution budget (#996).
    """
    sandbox = sandbox_module.DenoPyodideSandbox()
    assert not sandbox.has_live_worker()

    live = _StubProcess()
    _attach_worker(sandbox, live)
    assert sandbox.has_live_worker()

    dead = _StubProcess()
    dead.poll = lambda: 1
    _attach_worker(sandbox, dead)
    assert not sandbox.has_live_worker()


@pytest.mark.asyncio
async def test_dispatch_never_restarts_a_published_worker(monkeypatch):
    """A published worker\u2019s death cannot reach a boot inside the execution budget (#996).

    Case B: the worker is live when the provider checks it and dies before the
    render reaches the sandbox. Dispatch takes the published worker once and
    never re-polls or re-enters ``_ensure_worker``, so there is no second poll
    that could see the death and call ``_start()`` under
    ``EXECUTION_TIMEOUT``. The exited worker surfaces through the exchange\u2019s
    own dead-worker error instead.
    """
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()
    proc.stdin.write = Mock(side_effect=BrokenPipeError("worker exited"))
    _attach_worker(sandbox, proc)

    ensure = AsyncMock(side_effect=AssertionError("dispatch re-polled the published worker"))
    start = AsyncMock()
    monkeypatch.setattr(sandbox, "_ensure_worker", ensure)
    monkeypatch.setattr(sandbox, "_start", start)

    with pytest.raises(RuntimeError, match="Sandbox process died unexpectedly"):
        await sandbox.run("pass")

    ensure.assert_not_awaited()
    start.assert_not_awaited()
    assert proc.terminated


@pytest.mark.asyncio
async def test_dispatch_refuses_a_worker_the_shutdown_already_closed() -> None:
    """A concurrent stop() cannot leave a published-but-closed worker dispatched.

    ``_execute`` snapshots the worker slot and the closed flag under
    ``_state_lock`` together; the third state QA probed directly — live child,
    closed flag raised, worker slot still published — is refused with the
    shut-down error before any exchange starts.
    """
    sandbox = sandbox_module.DenoPyodideSandbox()
    proc = _StubProcess()
    _attach_worker(sandbox, proc)
    sandbox._closed = True  # the transient state a racing stop() presents

    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await sandbox.run("pass")

    assert proc.requests == [], "the closed sandbox must not dispatch a frame"


def test_start_on_a_live_worker_spawns_nothing(monkeypatch):
    """A live pooled worker's start() is a no-op that never spawns Deno (issue #996).

    The liveness decision and the boot share the sandbox's own lock, so a worker
    that is already live neither re-checks liveness again in a racy way nor
    spawns a second subprocess.
    """

    def fail_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("start() spawned a worker for a live pool worker")

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fail_spawn)
    sandbox = sandbox_module.DenoPyodideSandbox()
    live = _StubProcess()
    _attach_worker(sandbox, live)
    import asyncio as _asyncio

    _asyncio.run(sandbox.start())


@pytest.mark.asyncio
async def test_cancelled_start_logs_a_failed_reap(caplog, monkeypatch):
    """A reap that fails during a cancelled start is logged, not surfaced as the failure (issue #996)."""
    import logging

    spawned = asyncio.Event()
    pending: asyncio.Future = asyncio.get_running_loop().create_future()

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        spawned.set()
        return pending

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(
        sandbox_module, "_reap_process", lambda process: (_ for _ in ()).throw(RuntimeError("reap blew up"))
    )
    sandbox = sandbox_module.DenoPyodideSandbox()

    with caplog.at_level(logging.WARNING, logger="nextdns_mcp.generative_sandbox"):
        task = asyncio.ensure_future(sandbox._start())
        await spawned.wait()
        task.cancel()
        await asyncio.sleep(0)
        pending.set_result(_StubProcess())
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "Failed to reap a cancelled sandbox startup" in caplog.text


@pytest.mark.asyncio
async def test_reap_cancelled_startup_survives_repeated_cancellation(monkeypatch):
    """Further cancels of the waiter must not abandon a spawn still running in the executor."""
    pending: asyncio.Future = asyncio.get_running_loop().create_future()
    proc = _StubProcess()
    reaped: list[object] = []
    monkeypatch.setattr(sandbox_module, "_reap_process", lambda process: reaped.append(process))

    waiter = asyncio.create_task(sandbox_module._reap_cancelled_startup(pending))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.sleep(0.02)
    waiter.cancel()
    await asyncio.sleep(0.02)
    assert not waiter.done(), "the waiter gave up on a spawn that had not resolved"
    assert reaped == []

    pending.set_result(proc)
    await asyncio.wait_for(waiter, timeout=5)
    assert reaped == [proc]


@pytest.mark.asyncio
async def test_reap_cancelled_startup_reclaims_only_a_resolved_spawn():
    """A cancelled or failed spawn reclaims nothing; a resolved one is reaped off the loop."""
    stopped: list[object] = []
    fake_proc = MagicMock(name="proc")
    with patch.object(sandbox_module, "_reap_process", lambda p: stopped.append(p)):
        done: asyncio.Future = asyncio.get_running_loop().create_future()
        done.set_result(fake_proc)
        await sandbox_module._reap_cancelled_startup(done)
        assert stopped == [fake_proc]

        cancelled: asyncio.Future = asyncio.get_running_loop().create_future()
        cancelled.cancel()
        await sandbox_module._reap_cancelled_startup(cancelled)
        assert stopped == [fake_proc]

        failed: asyncio.Future = asyncio.get_running_loop().create_future()
        failed.set_exception(RuntimeError("spawn error"))
        await sandbox_module._reap_cancelled_startup(failed)
        assert stopped == [fake_proc]


def test_startup_error_truncates_long_output():
    short_exc = sandbox_module._startup_error(["boom"])
    assert isinstance(short_exc, sandbox_module.SandboxFailure)
    assert str(short_exc) == "Pyodide sandbox failed to start:\nboom"

    long = str(sandbox_module._startup_error(["x" * 1500, "y" * 1500]))
    assert long.startswith("Pyodide sandbox failed to start:")
    assert "\n...\n" in long
    assert len(long) < 2200


class _FakeStderr:
    """A stderr pipe that answers from a canned list, then reports EOF.

    ``reads`` counts submissions, and ``max_reads`` makes a reader that keeps
    submitting after EOF fail loudly instead of spinning for the whole test run.
    """

    def __init__(self, lines: list[bytes], max_reads: int = 4) -> None:
        self._lines = list(lines)
        self._max_reads = max_reads
        self.reads = 0

    def readline(self) -> bytes:
        self.reads += 1
        assert self.reads <= self._max_reads, f"stderr read {self.reads} times; expected at most {self._max_reads}"
        return self._lines.pop(0) if self._lines else b""

    def read1(self, _n: int) -> bytes:
        """The bounded startup reader reads in chunks, one canned line at a time."""
        return self.readline()


class _FakeProc:
    """Minimal stand-in for the Deno subprocess during startup."""

    def __init__(self, lines: list[bytes], returncode: int | None = None) -> None:
        self.stderr = _FakeStderr(lines)
        self._returncode = returncode

    def poll(self) -> int | None:
        return self._returncode


def _flag_paths(flag: str, cmd: list[str]) -> list[str]:
    """Paths carried by one ``--allow-*`` launch flag; empty for a bare (unscoped) flag."""
    for arg in cmd:
        if arg == flag:
            return []  # bare flag: the whole host filesystem
        if arg.startswith(f"{flag}="):
            return arg[len(flag) + 1 :].split(",")
    raise AssertionError(f"{flag} missing from the Deno launch arguments")


def test_deno_command_scopes_host_filesystem_access(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """Regression (dmeiser/nextdns-mcp#593, #958): the Deno launch bounds host filesystem access.

    Before the fix `_deno_command` passed bare ``--allow-read`` and ``--allow-write``,
    so the subprocess running LLM-generated Prefab/Pyodide code could read or write
    every file the server process can touch — a mounted ``NEXTDNS_API_KEY_FILE``
    secret and the application source tree included. The fix scopes reads to the
    sandbox assets and shared dependency cache, and writes to the per-execution
    scratch directory alone — never the shared cache.
    """
    from prefab_ui.sandbox._pyodide import DENO_LOCK, PREFAB_SRC, RUNNER_JS

    from nextdns_mcp import generative_sandbox

    monkeypatch.setattr(generative_sandbox.shutil, "which", lambda _name: "/usr/local/bin/deno")
    scratch_dir = (tmp_path / "scratch").resolve()
    cache_dir = generative_sandbox._sandbox_deno_dir()
    cmd = generative_sandbox._deno_command(cache_dir, scratch_dir)
    bootstrap_cmd = generative_sandbox._deno_command(cache_dir, scratch_dir, cache_writable=True)

    assert "--allow-read" not in cmd
    assert "--allow-write" not in cmd
    read_paths = {Path(p).resolve() for p in _flag_paths("--allow-read", cmd)}
    write_paths = {Path(p).resolve() for p in _flag_paths("--allow-write", cmd)}
    assert read_paths, "--allow-read must be scoped to explicit paths"
    assert write_paths, "--allow-write must be scoped to explicit paths"

    sandbox_dir = generative_sandbox._sandbox_deno_dir().resolve()

    assert {Path(RUNNER_JS).resolve(), Path(PREFAB_SRC).resolve(), Path(DENO_LOCK).resolve()} <= read_paths
    assert read_paths <= {
        Path(RUNNER_JS).resolve(),
        Path(PREFAB_SRC).resolve(),
        Path(DENO_LOCK).resolve(),
        sandbox_dir,
        scratch_dir,
    }
    source_tree = Path(generative_sandbox.__file__).resolve().parents[1]
    assert not any(p == source_tree or p.is_relative_to(source_tree) for p in read_paths)

    assert write_paths == {scratch_dir}
    assert sandbox_dir not in write_paths
    assert {Path(p).resolve() for p in _flag_paths("--allow-write", bootstrap_cmd)} == {sandbox_dir, scratch_dir}
    assert sandbox_dir != Path(tempfile.gettempdir()).resolve()


@pytest.fixture(autouse=True)
def isolated_sandbox_deno_dir(monkeypatch, tmp_path):
    """Pin the sandbox cache directory to ``tmp_path`` and reset the process-scoped cache.

    ``_sandbox_deno_dir()`` caches one directory per process, so a test that
    leaves that cache set both leaks a directory into the real temp dir and
    leaks a sealed (or half-populated) cache into whichever test runs next.
    Autouse so stubbed cold starts never seal the real process cache.
    """
    from nextdns_mcp import generative_sandbox

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(generative_sandbox, "_sandbox_deno_dir_path", None)
    monkeypatch.setattr(generative_sandbox, "_deno_binary_path", None)
    yield tmp_path
    generative_sandbox._drop_sandbox_deno_dir()


def test_sandbox_deno_dir_never_adopts_a_preexisting_path(isolated_sandbox_deno_dir):
    """A planted directory or symlink at a guessable name is never adopted (issue #593 review).

    The sandbox's writable path has to be created exclusively (``O_CREAT |
    O_EXCL``, mode 0700). A predictable ``<tmp>/nextdns-mcp-sandbox-<uid>``
    adopted with ``mkdir(exist_ok=True)`` silently accepts a symlink to ``/``,
    which grants the worker the whole host, or another user's world-writable
    directory, which exposes the module and wheel cache to poisoning before the
    runner revokes its permissions.
    """
    from nextdns_mcp import generative_sandbox

    tmp = isolated_sandbox_deno_dir
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    planted_dir = tmp / f"nextdns-mcp-sandbox-{uid}"
    planted_dir.mkdir()
    planted_dir.chmod(0o777)  # umask would otherwise clip mkdir(mode=0o777)
    planted_link = tmp / "nextdns-mcp-sandbox-link"
    planted_link.symlink_to("/")

    sandbox_dir = generative_sandbox._sandbox_deno_dir()

    assert sandbox_dir not in (planted_dir, planted_link)
    st = os.lstat(sandbox_dir)
    assert stat.S_ISDIR(st.st_mode)
    assert stat.S_IMODE(st.st_mode) == 0o700
    if hasattr(os, "getuid"):
        assert st.st_uid == os.getuid()
    assert sandbox_dir.name.startswith("nextdns-mcp-sandbox-")
    assert sandbox_dir.name != f"nextdns-mcp-sandbox-{uid}"
    assert os.readlink(planted_link) == "/"
    assert stat.S_IMODE(planted_dir.stat().st_mode) == 0o777


def test_sandbox_deno_dir_is_canonical_reused_and_recreated(isolated_sandbox_deno_dir):
    """The directory is resolved, reused for the process lifetime, and recreated if removed.

    A symlinked ``TMPDIR`` (or macOS ``/var`` -> ``/private/var``) must not put a
    lexical path in the Deno flags that Deno resolves somewhere else, and a cache
    directory removed mid-run must not leave the worker pointed at a missing path.
    """
    from nextdns_mcp import generative_sandbox

    tmp = isolated_sandbox_deno_dir
    link_root = tmp / "link-root"
    link_root.symlink_to(tmp, target_is_directory=True)

    first = generative_sandbox._sandbox_deno_dir()
    assert not first.is_symlink()
    assert first == first.resolve()
    assert first != link_root / first.name
    assert generative_sandbox._sandbox_deno_dir() == first

    shutil.rmtree(first)
    second = generative_sandbox._sandbox_deno_dir()
    assert second != first
    assert second.is_dir()


def test_launch_sites_keep_shared_cache_read_only_and_writes_in_scratch(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """``_deno_command`` and ``_sandbox_startup_env`` share the read cache but isolate writes."""
    from nextdns_mcp import generative_sandbox

    monkeypatch.setattr(generative_sandbox.shutil, "which", lambda _name: "/usr/local/bin/deno")
    sandbox_dir = generative_sandbox._sandbox_deno_dir()
    scratch_dir = tmp_path / "scratch"

    assert _flag_paths("--allow-write", generative_sandbox._deno_command(sandbox_dir, scratch_dir)) == [
        str(scratch_dir)
    ]
    assert str(sandbox_dir) in _flag_paths("--allow-read", generative_sandbox._deno_command(sandbox_dir, scratch_dir))
    env = generative_sandbox._sandbox_startup_env(sandbox_dir, scratch_dir)
    assert env["DENO_DIR"] == str(sandbox_dir)
    assert env["TMPDIR"] == env["TEMP"] == env["TMP"] == str(scratch_dir)


def test_sandbox_deno_dir_does_not_accumulate_across_restarts(isolated_sandbox_deno_dir):
    """The exit hook unseals and removes the read-only process cache instead of leaving it behind."""
    from nextdns_mcp import generative_sandbox

    sandbox_dir = generative_sandbox._sandbox_deno_dir()
    (sandbox_dir / "npm").mkdir()
    (sandbox_dir / "npm" / "pkg.whl").write_bytes(b"wheel")
    generative_sandbox._seal_sandbox_cache(sandbox_dir)
    assert stat.S_IMODE(sandbox_dir.stat().st_mode) == 0o555
    assert (sandbox_dir / generative_sandbox._SANDBOX_CACHE_READY_MARKER).is_file()

    generative_sandbox._drop_sandbox_deno_dir()
    assert not sandbox_dir.exists()


def _chmod_raises_eperm_for(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``chmod`` fail with EPERM for one path, as it does for an inode this user does not own."""
    real_chmod = Path.chmod
    target = str(path)

    def fake_chmod(entry: Path, mode: int, **kwargs: bool) -> None:
        if str(entry) == target:
            raise PermissionError(errno.EPERM, "Operation not permitted", target)
        real_chmod(entry, mode, **kwargs)

    monkeypatch.setattr(Path, "chmod", fake_chmod)


def test_seal_skips_an_unowned_read_only_entry(isolated_sandbox_deno_dir, monkeypatch):
    """An entry that cannot be chmodded and cannot be written is already sealed, so the walk continues.

    In the images, Deno 2.9 hardlinks ``node_compat_bin/node`` to the root-owned
    Deno binary while the server runs as ``appuser``: ``chmod`` there raised
    EPERM and failed the whole seal, so ``generate_prefab_ui`` could not start.
    """
    from nextdns_mcp import generative_sandbox

    cache = generative_sandbox._sandbox_deno_dir()
    node_dir = cache / "node_compat_bin"
    node_dir.mkdir()
    node = node_dir / "node"
    node.write_bytes(b"\x7fELF")
    node.chmod(0o555)

    _chmod_raises_eperm_for(node, monkeypatch)
    other_uid = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: other_uid)

    generative_sandbox._seal_sandbox_cache(cache)

    assert stat.S_IMODE(node.stat().st_mode) == 0o555
    assert stat.S_IMODE(node_dir.stat().st_mode) == 0o555
    assert (cache / generative_sandbox._SANDBOX_CACHE_READY_MARKER).is_file()


def test_seal_fails_closed_on_an_unowned_writable_entry(isolated_sandbox_deno_dir, monkeypatch):
    """An entry this user cannot chmod but can still write stays mutable, so no cache is published.

    Skipping every refused ``chmod`` would seal a cache whose entry is still
    writable, which is the mutation the read-only cache exists to prevent.
    """
    from nextdns_mcp import generative_sandbox

    cache = generative_sandbox._sandbox_deno_dir()
    node_dir = cache / "node_compat_bin"
    node_dir.mkdir()
    node = node_dir / "node"
    node.write_bytes(b"\x7fELF")
    node.chmod(0o755)

    _chmod_raises_eperm_for(node, monkeypatch)
    other_uid = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: other_uid)

    with pytest.raises(PermissionError):
        generative_sandbox._seal_sandbox_cache(cache)

    assert not (cache / generative_sandbox._SANDBOX_CACHE_READY_MARKER).exists()


def test_seal_leaves_an_owned_hardlink_unsealed(isolated_sandbox_deno_dir):
    """Sealing a hardlinked binary rewrites the mode of the inode outside the cache, so it is skipped.

    On a host the Deno binary is user-owned, so no EPERM fires and the seal
    would strip the execute bit from the real binary through Deno 2.9's
    ``node_compat_bin/node`` hardlink — while the cache's own directories still
    seal normally.
    """
    from nextdns_mcp import generative_sandbox

    cache = generative_sandbox._sandbox_deno_dir()
    binary = isolated_sandbox_deno_dir / "deno-binary"
    binary.write_bytes(b"\x7fELF")
    binary.chmod(0o755)
    node_dir = cache / "node_compat_bin"
    node_dir.mkdir()
    (node_dir / "node").hardlink_to(binary)

    generative_sandbox._seal_sandbox_cache(cache)

    assert stat.S_IMODE(binary.stat().st_mode) == 0o755
    assert stat.S_IMODE(node_dir.stat().st_mode) == 0o555
    assert stat.S_IMODE(cache.stat().st_mode) == 0o555


def test_seal_leaves_a_symlink_to_an_outside_binary_alone(isolated_sandbox_deno_dir):
    """A symlink's own mode is meaningless, so chmod would reach the target binary outside the cache.

    When the cache and the Deno binary sit on different filesystems (as in both
    images), Deno 2.9 symlinks ``node_compat_bin/node`` to the binary instead of
    hardlinking. Sealing the link must leave the binary's execute bit alone.
    """
    from nextdns_mcp import generative_sandbox

    cache = generative_sandbox._sandbox_deno_dir()
    binary = isolated_sandbox_deno_dir / "deno-binary"
    binary.write_bytes(b"\x7fELF")
    binary.chmod(0o755)
    node_dir = cache / "node_compat_bin"
    node_dir.mkdir()
    (node_dir / "node").symlink_to(binary)

    generative_sandbox._seal_sandbox_cache(cache)

    assert stat.S_IMODE(binary.stat().st_mode) == 0o755
    assert stat.S_IMODE(node_dir.stat().st_mode) == 0o555
    assert stat.S_IMODE(cache.stat().st_mode) == 0o555


def test_seal_walks_normally_on_a_host_without_a_uid(isolated_sandbox_deno_dir, monkeypatch):
    """A host with no uid concept still seals the cache instead of failing on a missing ``os.getuid``.

    The module is imported on Windows and the cache seal is exercised there, so
    the ownership checks must not call ``os.getuid`` directly.
    """
    from nextdns_mcp import generative_sandbox

    cache = generative_sandbox._sandbox_deno_dir()
    binary = isolated_sandbox_deno_dir / "deno-binary"
    binary.write_bytes(b"\x7fELF")
    node_dir = cache / "node_compat_bin"
    node_dir.mkdir()
    node = node_dir / "node"
    node.hardlink_to(binary)

    monkeypatch.setattr(generative_sandbox, "_IS_POSIX", False)
    monkeypatch.delattr(os, "getuid")
    assert generative_sandbox._cache_owner_uid() is None
    generative_sandbox._seal_sandbox_cache(cache)

    assert stat.S_IMODE(node.stat().st_mode) == 0o444
    assert (cache / generative_sandbox._SANDBOX_CACHE_READY_MARKER).is_file()


def test_drop_sandbox_deno_dir_without_a_created_cache_is_a_noop(isolated_sandbox_deno_dir):
    """The exit hook must tolerate a cache that was never created (e.g. no sandbox ran)."""
    from nextdns_mcp import generative_sandbox

    generative_sandbox._drop_sandbox_deno_dir()


def test_sandbox_startup_env_relocates_deno_cache(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """DENO_DIR points at the shared cache while temp variables point at the per-call scratch."""
    from nextdns_mcp import generative_sandbox

    monkeypatch.setenv("NEXTDNS_API_KEY", "super-secret-key")
    env = generative_sandbox._sandbox_startup_env(generative_sandbox._sandbox_deno_dir(), tmp_path)
    assert env["DENO_DIR"] == str(generative_sandbox._sandbox_deno_dir())
    assert env["TMPDIR"] == env["TEMP"] == env["TMP"] == str(tmp_path)
    assert "NEXTDNS_API_KEY" not in env


def test_sandbox_scratch_dir_is_private_canonical_and_unique(monkeypatch, tmp_path):
    """Each execution gets an unpredictable 0700 directory of its own (nextdns-mcp#958)."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    first = sandbox_module._create_sandbox_scratch_dir()
    second = sandbox_module._create_sandbox_scratch_dir()
    try:
        assert first != second
        assert first == first.resolve()
        assert first.name.startswith("nextdns-mcp-sandbox-scratch-")
        assert stat.S_IMODE(first.stat().st_mode) == 0o700
    finally:
        shutil.rmtree(first, ignore_errors=True)
        shutil.rmtree(second, ignore_errors=True)
    assert list(tmp_path.iterdir()) == []


def test_rlimit_launcher_caps_file_size_and_allows_smaller_writes(tmp_path):
    """The write ceiling rejects oversized files with EFBIG without killing the host."""
    writer = (
        "import os, sys; fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT, 0o600); "
        "data = b'x' * int(sys.argv[2]); "
        "\nwhile data: data = data[os.write(fd, data):]"
    )
    small = tmp_path / "small.bin"
    big = tmp_path / "big.bin"

    subprocess.run(
        [
            sys.executable,
            "-c",
            sandbox_module._RLIMIT_LAUNCHER,
            "1024",
            sys.executable,
            "-c",
            writer,
            str(small),
            "512",
        ],
        check=True,
        capture_output=True,
    )
    assert small.stat().st_size == 512

    oversized = subprocess.run(
        [sys.executable, "-c", sandbox_module._RLIMIT_LAUNCHER, "1024", sys.executable, "-c", writer, str(big), "2048"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert oversized.returncode != 0
    assert f"Errno {errno.EFBIG}" in oversized.stderr
    assert big.stat().st_size <= 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error", "timeout"])
async def test_sandbox_scratch_is_removed_in_finally_and_never_shared(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path, outcome
):
    """Regression (nextdns-mcp#958): per-call scratch never survives or crosses calls."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    scratch_dirs: list[Path] = []

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        if not cache_writable:
            scratch_dirs.append(_scratch)
        future = asyncio.get_running_loop().create_future()
        future.set_result(_StubProcess())
        return future

    async def fake_exchange(self, process, request_id, code, data):
        (scratch_dirs[-1] / "caller.txt").write_text(code)
        if outcome == "error":
            raise RuntimeError("generated code failed")
        if outcome == "timeout":
            await asyncio.sleep(10)
        return json.dumps({"id": request_id, "result": {"view": "ok"}}).encode()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())
    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_exchange", fake_exchange)

    first = sandbox_module.DenoPyodideSandbox()
    if outcome == "error":
        with pytest.raises(RuntimeError, match="generated code failed"):
            await first.run("first")
    elif outcome == "timeout":
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(first.run("first"), timeout=0.05)
    else:
        assert await first.run("first") == {"view": "ok"}

    first_scratch = scratch_dirs[0]
    assert (first_scratch / "caller.txt").exists() is False
    assert not first_scratch.exists()
    assert first._scratch_dir is None

    second = sandbox_module.DenoPyodideSandbox()
    if outcome == "error":
        with pytest.raises(RuntimeError, match="generated code failed"):
            await second.run("second")
    else:
        await second.run("second")
    second_scratch = scratch_dirs[1]
    assert second_scratch != first_scratch
    assert not second_scratch.exists()
    assert second._scratch_dir is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_site", ["spawn", "ready"])
async def test_sandbox_scratch_is_removed_when_cold_start_fails(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path, failure_site
):
    """A worker that fails to spawn or signal readiness leaves no scratch directory behind."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    proc = _StubProcess()

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
        if failure_site == "spawn":
            future.set_exception(RuntimeError("spawn failed"))
        else:
            future.set_result(proc)
        return future

    ready = AsyncMock(side_effect=RuntimeError("boot failed"))
    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", ready)

    sandbox = sandbox_module.DenoPyodideSandbox()
    with pytest.raises(RuntimeError, match="failed"):
        await sandbox._start()

    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []
    assert sandbox._scratch_dir is None


@pytest.mark.asyncio
async def test_sandbox_scratch_is_removed_on_startup_cancellation(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """Cancelling a cold start removes the scratch directory created before the spawn."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    spawned = asyncio.Event()
    pending = _SpyFuture()

    def fake_spawn(_cache: Path, _scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        spawned.set()
        return pending

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    sandbox = sandbox_module.DenoPyodideSandbox()

    task = asyncio.ensure_future(sandbox._start())
    await spawned.wait()
    assert len(list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*"))) == 1
    task.cancel()
    pending.set_result(_StubProcess())
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []
    assert sandbox._scratch_dir is None


@pytest.mark.skipif(shutil.which("deno") is None, reason="Prefab sandbox requires the Deno binary")
def test_real_deno_keeps_shared_cache_read_only_and_enforces_write_ceiling(isolated_sandbox_deno_dir, tmp_path):
    """Against the real Deno binary: scratch is writable, the shared cache is not, and the cap holds."""
    from prefab_ui.sandbox._pyodide import RUNNER_JS

    scratch = sandbox_module._create_sandbox_scratch_dir()
    cache = sandbox_module._sandbox_deno_dir()
    try:
        probe = scratch / "probe.js"
        probe.write_text(
            "const out = {};\n"
            f"Deno.writeTextFileSync({str(scratch / 'ok.txt')!r}, 'ok');\n"
            "out.scratch = 'ok';\n"
            "try { Deno.writeTextFileSync(" + repr(str(cache / "poison.txt")) + ", 'x'); out.cache = 'WROTE'; }\n"
            "catch (e) { out.cache = e.name; }\n"
            "try { Deno.writeTextFileSync("
            + repr(str(scratch / "big.bin"))
            + ", 'x'.repeat("
            + str(sandbox_module.MAX_SANDBOX_WRITE_BYTES + 1)
            + ")); out.big = 'WROTE'; }\n"
            "catch (e) { out.big = e.message; }\n"
            "console.log(JSON.stringify(out));\n"
        )
        cmd = [str(probe) if arg == str(RUNNER_JS) else arg for arg in sandbox_module._deno_command(cache, scratch)]
        completed = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
        report = json.loads(completed.stdout)

        assert report["scratch"] == "ok"
        assert report["cache"] == "NotCapable"
        assert "File too large" in report["big"]
        assert not (cache / "poison.txt").exists()
        assert (scratch / "big.bin").stat().st_size == sandbox_module.MAX_SANDBOX_WRITE_BYTES
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


@pytest.mark.skipif(shutil.which("deno") is None, reason="Prefab sandbox requires the Deno binary")
@pytest.mark.asyncio
async def test_real_sandbox_removes_per_call_scratch_after_execution(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """End to end: two real Pyodide runs use distinct scratch dirs and both are cleaned up."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    scratch_dirs: list[Path] = []
    real_spawn = sandbox_module._spawn_deno

    def recording_spawn(cache: Path, scratch: Path, *, cache_writable: bool = False) -> asyncio.Future:
        if not cache_writable:
            scratch_dirs.append(scratch)
        return real_spawn(cache, scratch, cache_writable=cache_writable)

    monkeypatch.setattr(sandbox_module, "_spawn_deno", recording_spawn)
    code = (
        "from prefab_ui.app import PrefabApp\n"
        "from prefab_ui.components import Text\n"
        "with PrefabApp() as app:\n"
        '    Text("ok")'
    )

    first = await sandbox_module.DenoPyodideSandbox().run(code)
    second = await sandbox_module.DenoPyodideSandbox().run(code)

    assert first == second
    assert len(scratch_dirs) == 2
    assert scratch_dirs[0] != scratch_dirs[1]
    assert all(not path.exists() for path in scratch_dirs)
    cache = sandbox_module._sandbox_deno_dir()
    assert stat.S_IMODE(cache.stat().st_mode) == 0o555
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()


@pytest.mark.asyncio
async def test_concurrent_cold_starts_populate_cache_once_and_seal_it(isolated_sandbox_deno_dir, monkeypatch):
    """A throwaway worker populates the cache; neither caller's worker ever holds a cache write grant."""
    cache = sandbox_module._sandbox_deno_dir()
    grants: list[bool] = []
    bootstraps: list[_StubProcess] = []
    first_entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_spawn_and_ready(self, cache_dir, scratch_dir, *, cache_writable=False):
        grants.append(cache_writable)
        proc = _StubProcess()
        if cache_writable:
            bootstraps.append(proc)
            worker = _publish_stub(self, proc)
            first_entered.set()
            await release.wait()
            return worker
        return _publish_stub(self, proc)

    async def boot():
        sandbox = sandbox_module.DenoPyodideSandbox()
        worker = await sandbox._start_with_cache(sandbox._prepare_scratch_dir())
        sandbox.stop()
        return worker

    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_spawn_and_ready", fake_spawn_and_ready)
    first = asyncio.create_task(boot())
    await first_entered.wait()
    second = asyncio.create_task(boot())
    await asyncio.sleep(0.02)
    assert grants == [True]
    release.set()
    first_worker, second_worker = await asyncio.gather(first, second)

    assert grants == [True, False, False]
    assert bootstraps[0].terminated
    assert first_worker is not bootstraps[0]
    assert second_worker is not bootstraps[0]
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()


@pytest.mark.asyncio
async def test_start_after_stop_creates_no_scratch_dir(isolated_sandbox_deno_dir, tmp_path):
    """The state-lock guard refuses a start that raced shutdown before scratch creation."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    sandbox.stop()

    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await sandbox._start()
    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []


@pytest.mark.asyncio
async def test_failed_cache_bootstrap_does_not_seal_the_cache(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """A failed first boot leaves the cache unsealed so a later call can retry population."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cache = sandbox_module._sandbox_deno_dir()
    calls: list[bool] = []

    async def flaky_spawn_and_ready(self, cache_dir, scratch_dir, *, cache_writable=False):
        calls.append(cache_writable)
        if len(calls) == 1:
            raise RuntimeError("CDN unavailable")
        return _publish_stub(self, _StubProcess())

    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_spawn_and_ready", flaky_spawn_and_ready)

    with pytest.raises(RuntimeError, match="CDN unavailable"):
        await sandbox_module.DenoPyodideSandbox()._start()
    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []
    assert not (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).exists()

    retry = sandbox_module.DenoPyodideSandbox()
    await retry._start()
    retry.stop()
    assert calls == [True, True, False]
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()


@pytest.mark.asyncio
async def test_failed_cache_seal_reaps_bootstrap_and_leaves_cache_writable(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """If sealing fails, the throwaway worker is reaped and partially sealed dirs are unsealed for retry."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cache = sandbox_module._sandbox_deno_dir()
    subdir = cache / "npm"
    subdir.mkdir()
    bootstrap = _StubProcess()

    async def fake_spawn_and_ready(self, cache_dir, scratch_dir, *, cache_writable=False):
        return _publish_stub(self, bootstrap)

    def failing_seal(cache_dir):
        subdir.chmod(0o555)
        raise OSError("chmod failed")

    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_spawn_and_ready", fake_spawn_and_ready)
    monkeypatch.setattr(sandbox_module, "_seal_sandbox_cache", failing_seal)

    sandbox = sandbox_module.DenoPyodideSandbox()
    with pytest.raises(OSError, match="chmod failed"):
        await sandbox._start()

    assert bootstrap.terminated
    assert sandbox._worker is None
    assert not (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).exists()
    assert os.access(subdir, os.W_OK)
    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []


@pytest.mark.asyncio
async def test_failed_root_seal_removes_marker_and_allows_retry(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """A failure after marker creation (final root chmod) invalidates the marker so retry re-seals."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cache = sandbox_module._sandbox_deno_dir()
    calls: list[bool] = []

    async def fake_spawn_and_ready(self, cache_dir, scratch_dir, *, cache_writable=False):
        calls.append(cache_writable)
        return _publish_stub(self, _StubProcess())

    real_chmod = Path.chmod

    def fail_root_seal(path, mode):
        if path == cache and mode == 0o555:
            raise OSError("root chmod failed")
        return real_chmod(path, mode)

    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_spawn_and_ready", fake_spawn_and_ready)
    monkeypatch.setattr(Path, "chmod", fail_root_seal)

    sandbox = sandbox_module.DenoPyodideSandbox()
    with pytest.raises(OSError, match="root chmod failed"):
        await sandbox._start()

    assert not (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).exists()
    assert os.access(cache, os.W_OK)

    monkeypatch.setattr(Path, "chmod", real_chmod)
    retry = sandbox_module.DenoPyodideSandbox()
    await retry._start()
    retry.stop()
    assert calls == [True, True, False]
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()


@pytest.mark.asyncio
async def test_cancelled_cache_seal_waits_for_thread_and_invalidates_marker(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """Cancelling cold start mid-seal waits for the seal thread to settle, then drops its marker."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cache = sandbox_module._sandbox_deno_dir()
    real_seal = sandbox_module._seal_sandbox_cache
    entered_seal = threading.Event()
    finish_seal = threading.Event()
    calls: list[bool] = []

    async def fake_spawn_and_ready(self, cache_dir, scratch_dir, *, cache_writable=False):
        calls.append(cache_writable)
        return _publish_stub(self, _StubProcess())

    def slow_seal(cache_dir):
        real_seal(cache_dir)
        entered_seal.set()
        finish_seal.wait(timeout=5)

    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_spawn_and_ready", fake_spawn_and_ready)
    monkeypatch.setattr(sandbox_module, "_seal_sandbox_cache", slow_seal)

    sandbox = sandbox_module.DenoPyodideSandbox()
    start_task = asyncio.create_task(sandbox._start())
    while not await asyncio.to_thread(entered_seal.wait, 0.05):
        pass
    start_task.cancel()
    finish_seal.set()
    with pytest.raises(asyncio.CancelledError):
        await start_task

    assert not (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).exists()
    assert os.access(cache, os.W_OK)
    assert calls == [True]
    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []

    monkeypatch.setattr(sandbox_module, "_seal_sandbox_cache", real_seal)
    retry = sandbox_module.DenoPyodideSandbox()
    await retry._start()
    retry.stop()
    assert calls == [True, True, False]
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()


@pytest.mark.asyncio
async def test_invalidate_cache_after_seal_handles_no_seal_and_repeat_cancel(isolated_sandbox_deno_dir):
    """Rollback covers a pre-seal failure and a repeated cancel while the seal thread settles."""
    cache = sandbox_module._sandbox_deno_dir()
    marker = cache / sandbox_module._SANDBOX_CACHE_READY_MARKER
    marker.write_text("populated\n")

    await sandbox_module._invalidate_cache_after_seal(None, cache)
    assert not marker.exists()

    marker.write_text("populated\n")
    seal_task = asyncio.create_task(asyncio.sleep(0.05))
    current = asyncio.current_task()
    assert current is not None
    asyncio.get_running_loop().call_later(0.01, current.cancel)
    await sandbox_module._invalidate_cache_after_seal(seal_task, cache)

    assert not marker.exists()
    assert os.access(cache, os.W_OK)


@pytest.mark.asyncio
async def test_reap_process_off_loop_survives_repeat_cancel(monkeypatch):
    """Repeated cancellation while reaping still waits for the worker thread to exit."""
    proc = _StubProcess()
    reaping = threading.Event()
    finish_reap = threading.Event()
    real_reap = sandbox_module._reap_process

    def slow_reap(process):
        reaping.set()
        finish_reap.wait(timeout=5)
        real_reap(process)

    monkeypatch.setattr(sandbox_module, "_reap_process", slow_reap)
    task = asyncio.create_task(sandbox_module._reap_process_off_loop(proc))
    while not await asyncio.to_thread(reaping.wait, 0.05):
        pass
    task.cancel()
    await asyncio.sleep(0.02)
    task.cancel()
    await asyncio.sleep(0.02)
    finish_reap.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.terminated


@pytest.mark.asyncio
async def test_cancelled_bootstrap_teardown_finishes_before_releasing_cache_lock(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """A second start cannot bootstrap while a cancelled first start's writable worker is still exiting."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cache = sandbox_module._sandbox_deno_dir()
    real_reap = sandbox_module._reap_process
    first_reap_started = threading.Event()
    finish_first_reap = threading.Event()
    grants: list[bool] = []
    alive_writable_workers = 0

    async def fake_spawn_and_ready(self, cache_dir, scratch_dir, *, cache_writable=False):
        nonlocal alive_writable_workers
        if cache_writable and len(grants) == 1:
            assert alive_writable_workers == 0, "a second writable bootstrap started while the first was alive"
        grants.append(cache_writable)
        proc = _StubProcess()
        if cache_writable:
            alive_writable_workers += 1
        return _publish_stub(self, proc)

    def slow_reap(proc):
        nonlocal alive_writable_workers
        if len(grants) == 1:
            first_reap_started.set()
            finish_first_reap.wait(timeout=5)
        real_reap(proc)
        if proc.terminated:
            alive_writable_workers = max(0, alive_writable_workers - 1)

    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_spawn_and_ready", fake_spawn_and_ready)
    monkeypatch.setattr(sandbox_module, "_reap_process", slow_reap)

    first_sandbox = sandbox_module.DenoPyodideSandbox()
    first = asyncio.create_task(first_sandbox._start())
    while not await asyncio.to_thread(first_reap_started.wait, 0.05):
        pass

    second_sandbox = sandbox_module.DenoPyodideSandbox()
    second = asyncio.create_task(second_sandbox._start())
    await asyncio.sleep(0.05)
    assert grants == [True]
    assert alive_writable_workers == 1
    first.cancel()

    finish_first_reap.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).exists()

    second_worker = await second
    second_sandbox.stop()
    assert grants == [True, True, False]
    assert second_worker.process.terminated
    assert not os.access(cache, os.W_OK)
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()


@pytest.mark.asyncio
async def test_bootstrap_teardown_refuses_to_seal_if_sandbox_was_stopped_concurrently(
    isolated_sandbox_deno_dir, monkeypatch
):
    """If shutdown took the bootstrap slot first, startup does not seal the cache over it."""
    cache = sandbox_module._sandbox_deno_dir()

    async def stop_during_bootstrap(self, cache_dir, scratch_dir, *, cache_writable=False):
        worker = _publish_stub(self, _StubProcess())
        self.stop()
        return worker

    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_spawn_and_ready", stop_during_bootstrap)
    sandbox = sandbox_module.DenoPyodideSandbox()
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await sandbox._start()
    assert not (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).exists()
    assert os.access(cache, os.W_OK)


@pytest.mark.asyncio
async def test_stop_owned_bootstrap_reap_finishes_before_releasing_cache_lock(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """A second start waits for a stop()-owned bootstrap reap before launching a writable worker.

    Which of the two concurrent starts claims the shared-cache bootstrap is not
    decided by task creation order (startup steps run in worker threads), so the
    test binds to whichever sandbox registered the bootstrap instead of assuming
    it was the first one created.
    """
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cache = sandbox_module._sandbox_deno_dir()
    real_reap = sandbox_module._reap_process
    real_register = sandbox_module.DenoPyodideSandbox._register_worker
    reap_started = threading.Event()
    finish_reap = threading.Event()
    alive_writable_workers = 0
    grants: list[bool] = []
    bootstrap_owner: list[Any] = []

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        nonlocal alive_writable_workers
        if cache_writable and len(grants) == 1:
            assert alive_writable_workers == 0, "a second writable bootstrap started during stop-owned reap"
        grants.append(cache_writable)
        proc = _StubProcess()
        if cache_writable:
            alive_writable_workers += 1
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    def register_and_stop(self, proc):
        registered = real_register(self, proc)
        if registered and len(grants) == 1:
            assert alive_writable_workers > 0
            bootstrap_owner.append(self)
            threading.Thread(target=self.stop).start()
            assert reap_started.wait(timeout=5)
        return registered

    def slow_reap(proc):
        nonlocal alive_writable_workers
        if len(grants) == 1:
            reap_started.set()
            finish_reap.wait(timeout=5)
        real_reap(proc)
        if proc.terminated:
            alive_writable_workers = max(0, alive_writable_workers - 1)

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())
    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_register_worker", register_and_stop)
    monkeypatch.setattr(sandbox_module, "_reap_process", slow_reap)

    first_sandbox = sandbox_module.DenoPyodideSandbox()
    first = asyncio.create_task(first_sandbox._start())
    second_sandbox = sandbox_module.DenoPyodideSandbox()
    second = asyncio.create_task(second_sandbox._start())

    assert await asyncio.to_thread(reap_started.wait, 5)
    owner = bootstrap_owner[0]
    owner_task = first if owner is first_sandbox else second
    waiting_sandbox = second_sandbox if owner is first_sandbox else first_sandbox
    waiting_task = second if owner is first_sandbox else first

    second_stop = threading.Thread(target=owner.stop)
    second_stop.start()
    second_stop.join(timeout=1)
    assert not owner._stopped_reap_done.is_set(), "a no-op second stop() signalled the first stop's reap done"

    assert not waiting_task.done(), "the second start launched while the stop-owned reap was in flight"
    finish_reap.set()  # release the mock reap instead of letting a passing run wait out its timeout
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await owner_task

    waiting_worker = await waiting_task
    waiting_sandbox.stop()
    assert grants == [True, True, False]
    assert waiting_worker.process.terminated
    assert not os.access(cache, os.W_OK)
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()


@pytest.mark.asyncio
async def test_cancelled_cold_start_after_registration_refused_waits_for_reap(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """Cancelling a cold start after registration is refused still waits for the worker to exit."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cache = sandbox_module._sandbox_deno_dir()
    real_reap = sandbox_module._reap_process
    real_register = sandbox_module.DenoPyodideSandbox._register_worker
    reap_started = threading.Event()
    finish_reap = threading.Event()
    alive_writable_workers = 0
    grants: list[bool] = []

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        nonlocal alive_writable_workers
        if cache_writable and len(grants) == 1:
            assert alive_writable_workers == 0, "a second writable bootstrap started during refused-registration reap"
        grants.append(cache_writable)
        proc = _StubProcess()
        if cache_writable:
            alive_writable_workers += 1
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    def slow_reap(proc):
        nonlocal alive_writable_workers
        if len(grants) == 1:
            reap_started.set()
            finish_reap.wait(timeout=5)
        real_reap(proc)
        if proc.terminated:
            alive_writable_workers = max(0, alive_writable_workers - 1)

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())
    monkeypatch.setattr(
        sandbox_module.DenoPyodideSandbox,
        "_register_worker",
        lambda self, proc: False if len(grants) == 1 else real_register(self, proc),
    )
    monkeypatch.setattr(sandbox_module, "_reap_process", slow_reap)

    first_sandbox = sandbox_module.DenoPyodideSandbox()
    first = asyncio.create_task(first_sandbox._start())
    while not reap_started.is_set():
        await asyncio.sleep(0.01)
    first.cancel()

    second_sandbox = sandbox_module.DenoPyodideSandbox()
    second = asyncio.create_task(second_sandbox._start())
    await asyncio.sleep(0.05)
    assert alive_writable_workers == 1
    assert not second.done()

    finish_reap.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    second_worker = await second
    second_sandbox.stop()
    assert grants == [True, True, False]
    assert second_worker.process.terminated
    assert not os.access(cache, os.W_OK)
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()


@pytest.mark.asyncio
async def test_concurrent_start_waits_for_seal_and_teardown_rollback(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """A concurrent start cannot trust a mid-seal marker before the first start's seal/teardown settles."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    cache = sandbox_module._sandbox_deno_dir()
    real_seal = sandbox_module._seal_sandbox_cache
    marker_written = threading.Event()
    release_failure = threading.Event()
    grants: list[bool] = []

    async def fake_spawn_and_ready(self, cache_dir, scratch_dir, *, cache_writable=False):
        grants.append(cache_writable)
        return _publish_stub(self, _StubProcess())

    def flaky_seal(cache_dir):
        if len(grants) == 1:
            real_seal(cache_dir)
            marker_written.set()
            release_failure.wait(timeout=5)
            raise OSError("seal failed after marker")
        real_seal(cache_dir)

    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_spawn_and_ready", fake_spawn_and_ready)
    monkeypatch.setattr(sandbox_module, "_seal_sandbox_cache", flaky_seal)

    first = asyncio.create_task(sandbox_module.DenoPyodideSandbox()._start())
    while not await asyncio.to_thread(marker_written.wait, 0.05):
        pass

    second_sandbox = sandbox_module.DenoPyodideSandbox()
    second = asyncio.create_task(second_sandbox._start())
    await asyncio.sleep(0.05)
    # Without holding the populate lock across the readiness check, the second
    # start would have spawned an execution worker off the half-sealed cache.
    assert grants == [True]
    assert not second.done()

    release_failure.set()
    with pytest.raises(OSError, match="seal failed after marker"):
        await first

    second_worker = await second
    second_sandbox.stop()
    assert grants == [True, True, False]
    assert second_worker.process.terminated
    assert (cache / sandbox_module._SANDBOX_CACHE_READY_MARKER).is_file()
    assert not os.access(cache, os.W_OK)
    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []


def test_remove_sandbox_tree_unseals_nested_read_only_dirs_in_writable_scratch(tmp_path):
    """A read-only subdirectory inside a 0700 scratch dir cannot survive cleanup."""
    scratch = tmp_path / "scratch"
    nested = scratch / "generated" / "ro"
    nested.mkdir(parents=True)
    (nested / "artifact.bin").write_bytes(b"x")
    nested.chmod(0o555)

    sandbox_module._remove_sandbox_tree(scratch)
    assert not scratch.exists()


def test_remove_sandbox_tree_ignores_unseal_errors_and_still_removes(tmp_path, monkeypatch):
    """An OSError during the unseal walk does not abort removal of a writable tree."""
    sandbox_module._unseal_sandbox_cache(tmp_path / "already-removed")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(sandbox_module, "_unseal_sandbox_cache", MagicMock(side_effect=OSError("race on removed dir")))

    sandbox_module._remove_sandbox_tree(scratch)
    assert not scratch.exists()


@pytest.mark.asyncio
async def test_prepare_scratch_dir_removes_replaced_scratch(isolated_sandbox_deno_dir, tmp_path):
    """Restarting a worker on one sandbox instance removes the previous worker's scratch dir."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    first = sandbox._prepare_scratch_dir()
    second = sandbox._prepare_scratch_dir()

    assert not first.exists()
    assert second.is_dir()
    assert sandbox._scratch_dir == second
    sandbox.stop()
    assert not second.exists()


@pytest.mark.asyncio
async def test_non_posix_host_refuses_uncapped_sandbox_startup(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """Hosts without POSIX RLIMIT_FSIZE refuse startup rather than run without a write ceiling."""
    monkeypatch.setattr(sandbox_module.shutil, "which", lambda _name: "/usr/local/bin/deno")
    monkeypatch.setattr(sandbox_module, "_IS_POSIX", False)

    with pytest.raises(RuntimeError, match="requires a POSIX host"):
        sandbox_module._deno_command(isolated_sandbox_deno_dir, tmp_path)

    sandbox = sandbox_module.DenoPyodideSandbox()
    with pytest.raises(RuntimeError, match="requires a POSIX host"):
        await sandbox.start()
    assert sandbox._worker is None
    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []


def test_bounded_stderr_rolls_bytes_across_lines_to_the_latest_tail():
    raw = _ChunkedRaw(b"first line\n" + b"x" * 100 + b"\npyodide:ready\n", chunk_size=16)
    bounded = sandbox_module._BoundedStderr(raw, limit=24)

    assert bounded.readline() == b"first line\n"
    assert bounded.readline() == b"x" * 23 + b"\n"
    assert bounded.diagnostics == b"x" * 23 + b"\n"
    assert bounded.ready is False

    # Draining continues even though older bytes fell out of the retention tail.
    assert bounded.readline() == b"pyodide:ready\n"
    assert bounded.ready is True
    assert bounded.diagnostics.endswith(b"pyodide:ready\n")


def test_bounded_stderr_bounds_the_line_buffer_as_it_is_read(monkeypatch):
    raw = _ChunkedRaw(b"x" * 1_000, chunk_size=1)
    bounded = sandbox_module._BoundedStderr(raw, limit=20)
    largest_line = 0
    original_append = bounded._append_line_piece

    def observe_append(line: bytearray, piece: bytes) -> None:
        nonlocal largest_line
        original_append(line, piece)
        largest_line = max(largest_line, len(line))

    monkeypatch.setattr(bounded, "_append_line_piece", observe_append)

    assert len(bounded.readline()) == 20
    assert largest_line <= 20
    assert len(bounded.diagnostics) == 20


def test_bounded_stderr_rolls_partial_retention_across_chunks():
    raw = _ChunkedRaw(b"abcd" + b"efgh", chunk_size=4)
    bounded = sandbox_module._BoundedStderr(raw, limit=6)

    assert bounded.readline() == b"cdefgh"
    assert bounded.diagnostics == b"cdefgh"


def test_bounded_stderr_treats_zero_byte_lines_as_lines_not_eof():
    raw = _ChunkedRaw(b"x" * 30 + b"\ndiagnostic\npyodide:ready\n", chunk_size=16)
    bounded = sandbox_module._BoundedStderr(raw, limit=0)

    assert bounded.readline() == sandbox_module._DISCARDED_STDERR_LINE
    assert bounded.readline() == sandbox_module._DISCARDED_STDERR_LINE
    assert bounded.readline() == sandbox_module._READY_SIGNAL
    assert bounded.ready is True


def test_bounded_stderr_detects_ready_split_across_chunks():
    raw = _ChunkedRaw(b"pyodide:rea" + b"dy\n", chunk_size=7)
    bounded = sandbox_module._BoundedStderr(raw)

    assert bounded.readline() == b"pyodide:ready\n"
    assert bounded.ready is True
    bounded._observe(b"pyodide:ready")


def test_bounded_stderr_keeps_lines_past_a_chunk_newline():
    raw = _ChunkedRaw(b"boot log\npyodide:ready\n", chunk_size=64)
    bounded = sandbox_module._BoundedStderr(raw)

    assert bounded.readline() == b"boot log\n"
    assert bounded.ready is False
    assert bounded.readline() == b"pyodide:ready\n"
    assert bounded.ready is True


def test_bounded_readers_share_the_chunked_pipe_reader():
    """Both bounded readers compose the one shared helper (issue #1262).

    The line-chunk buffering used to be duplicated in ``_BoundedStderr`` and
    ``_BoundedStdout``; #1098 extracted ``_ChunkedPipeReader``. Pin both
    readers to it so the duplication cannot silently return.
    """
    stderr = sandbox_module._BoundedStderr(_ChunkedRaw(b"boot log\n", chunk_size=4))
    stdout = sandbox_module._BoundedStdout(_ChunkedRaw(b"answer\n", chunk_size=4), 100, lambda: None)

    assert isinstance(stderr._reader, sandbox_module._ChunkedPipeReader)
    assert isinstance(stdout._reader, sandbox_module._ChunkedPipeReader)
    assert type(stderr._reader) is type(stdout._reader)


def test_bounded_stderr_works_with_read_only_streams():
    class ReadOnly:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 0

        def read(self, n: int) -> bytes:
            chunk = self._data[self._pos : self._pos + n]
            self._pos += len(chunk)
            return chunk

    bounded = sandbox_module._BoundedStderr(ReadOnly(b"boot log\npyodide:ready\n"))
    assert bounded.readline() == b"boot log\n"
    assert bounded.readline() == b"pyodide:ready\n"
    assert bounded.ready is True


@pytest.mark.asyncio
async def test_read_startup_line_replaces_bytes_cut_mid_character():
    bounded = sandbox_module._BoundedStderr(_ChunkedRaw("αβ".encode(), chunk_size=2), limit=1)

    assert await sandbox_module._read_startup_line(bounded) == "\ufffd"


@pytest.mark.asyncio
async def test_read_startup_line_skips_a_fully_discarded_diagnostic():
    bounded = sandbox_module._BoundedStderr(_ChunkedRaw(b"diagnostic\n", chunk_size=16), limit=0)

    assert await sandbox_module._read_startup_line(bounded) == ""


@pytest.mark.asyncio
async def test_await_ready_reaches_signal_past_oversized_stderr():
    """A noisy boot log cannot exhaust memory or hide the readiness handshake."""
    proc = _FakeProc([b"boot log\n", b"x" * 100_000 + b"\n", b"pyodide:ready\n"])
    await sandbox_module._await_ready(proc)
    assert proc.stderr.reads == 3


@pytest.mark.asyncio
async def test_await_ready_consumes_diagnostic_after_stderr_cap():
    """A discarded line after the cap is startup noise, not the pipe reaching EOF."""
    proc = _FakeProc(
        [
            b"x" * (sandbox_module.MAX_STARTUP_STDERR_BYTES + 1) + b"\n",
            b"ordinary diagnostic\n",
            b"pyodide:ready\n",
        ]
    )

    await sandbox_module._await_ready(proc)
    assert proc.stderr.reads == 3


@pytest.mark.asyncio
async def test_await_ready_consumes_lines_until_ready():
    proc = _FakeProc([b"boot log\n", b"pyodide:ready\n"])
    await sandbox_module._await_ready(proc)


@pytest.mark.asyncio
async def test_await_ready_raises_when_stderr_is_missing():
    """The pipe guard must survive python -O: an absent stderr fails startup with RuntimeError."""
    proc = _FakeProc([])
    proc.stderr = None

    with pytest.raises(RuntimeError, match="Pyodide sandbox worker has no stderr pipe"):
        await sandbox_module._await_ready(proc)


@pytest.mark.asyncio
async def test_await_ready_raises_when_worker_dies():
    proc = _FakeProc([b"import error\n", b""], returncode=1)
    with pytest.raises(RuntimeError, match="Pyodide sandbox failed to start"):
        await sandbox_module._await_ready(proc)
    assert proc.stderr.reads == 2


@pytest.mark.asyncio
async def test_await_ready_startup_error_keeps_the_latest_stderr_tail():
    """A fatal diagnostic after noisy startup output must reach the failure report."""
    proc = _FakeProc(
        [
            b"x" * (sandbox_module.MAX_STARTUP_STDERR_BYTES + 1_000) + b"\n",
            b"Traceback: fatal\n",
            b"",
        ]
    )

    with pytest.raises(RuntimeError, match="Pyodide sandbox failed to start") as exc:
        await sandbox_module._await_ready(proc)
    assert str(exc.value).endswith("Traceback: fatal")


@pytest.mark.asyncio
async def test_await_ready_raises_on_stderr_eof_while_worker_alive():
    """A worker that closes stderr without signalling must fail startup, not spin.

    An empty `readline()` is EOF, so readiness can never arrive; before the fix the
    `while True` loop re-submitted reads to the executor until the caller's cold-start
    timeout cancelled it (issue #595).
    """
    proc = _FakeProc([b"boot log\n"], returncode=None)
    with pytest.raises(RuntimeError, match="Pyodide sandbox failed to start"):
        await sandbox_module._await_ready(proc)
    assert proc.stderr.reads == 2


@pytest.mark.asyncio
async def test_read_startup_line_raises_on_eof_while_worker_alive():
    """EOF on a live worker's stderr is a failed startup, the same as a dead one."""
    stderr = _FakeStderr([b""])
    with pytest.raises(RuntimeError, match="Pyodide sandbox failed to start"):
        await sandbox_module._read_startup_line(stderr)
    assert stderr.reads == 1


@pytest.mark.asyncio
async def test_generate_ui_cold_start_timeout_is_distinct():
    """A slow sandbox boot raises a cold-start error and never runs user code."""
    gen_ui = PrefabGenerativeUI()
    gen_tool = (await _tool_map(gen_ui))["generate_prefab_ui"]

    async def never_started():
        await asyncio.sleep(9999)

    worker = _stub_worker()
    worker.start = AsyncMock(side_effect=never_started)
    with (
        patch.object(generative_module.prefab_generative, "execute", new_callable=AsyncMock) as mock_exec,
        patch.object(gen_ui, "_new_worker", return_value=worker),
        patch.object(generative_module, "SANDBOX_START_TIMEOUT", 0.05),
    ):
        result = await gen_tool.fn(code="print(1)")
        _assert_typed_generation_error(result, "timeout", "cold start exceeded")
        mock_exec.assert_not_called()
    worker.stop.assert_called_once()


def test_deno_binary_is_searched_for_once_per_process(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """Regression: the PATH walk behind the Deno lookup runs once, not once per launch."""
    from nextdns_mcp import generative_sandbox

    calls: list[str] = []

    def counting_which(name: str) -> str:
        calls.append(name)
        return "/usr/local/bin/deno"

    monkeypatch.setattr(generative_sandbox.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="Deno is required"):
        generative_sandbox._deno_binary()

    monkeypatch.setattr(generative_sandbox.shutil, "which", counting_which)
    first = generative_sandbox._deno_command(tmp_path, tmp_path)
    second = generative_sandbox._deno_command(tmp_path, tmp_path, cache_writable=True)

    assert calls == ["deno"]
    deno_index = first.index("run") - 1
    assert first[deno_index] == second[second.index("run") - 1] == "/usr/local/bin/deno"


_STARTUP_STEPS = (
    "_sandbox_deno_dir",
    "_sandbox_cache_is_populated",
    "_create_sandbox_scratch_dir",
    "_sandbox_startup_env",
    "_deno_binary",
)


@pytest.mark.asyncio
async def test_cold_start_runs_lock_and_filesystem_work_off_the_event_loop(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """Regression: a cold start never blocks the event loop with locks, temp dirs, stats, or PATH walks."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    loop_thread = threading.get_ident()
    seen: list[str] = []
    on_loop: list[str] = []

    def probe(name: str) -> None:
        seen.append(name)
        if threading.get_ident() == loop_thread:
            on_loop.append(name)

    def wrapping(name: str) -> None:
        step = getattr(sandbox_module, name)

        def run(*args: Any, **kwargs: Any) -> Any:
            probe(name)
            return step(*args, **kwargs)

        monkeypatch.setattr(sandbox_module, name, run)

    for step_name in _STARTUP_STEPS:
        wrapping(step_name)

    probe("self-check")
    assert on_loop == ["self-check"]
    on_loop.clear()

    procs: list[_StubProcess] = []

    def fake_popen(_cmd: list[str], **_kwargs: Any) -> _StubProcess:
        proc = _StubProcess()
        procs.append(proc)
        return proc

    monkeypatch.setattr(sandbox_module.shutil, "which", lambda _name: "/usr/local/bin/deno")
    monkeypatch.setattr(sandbox_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())

    sandbox = sandbox_module.DenoPyodideSandbox()
    await sandbox.start()
    sandbox.stop()

    assert len(procs) == 2, "expected the cache bootstrap worker and the execution worker"
    assert set(seen) >= {"self-check", *_STARTUP_STEPS}
    assert on_loop == []


@pytest.mark.asyncio
async def test_cancelling_scratch_prep_removes_the_directory_that_thread_creates(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """A cancellation landing inside the off-loop scratch prep still cleans up after it."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    entered = threading.Event()
    release = threading.Event()
    real_create = sandbox_module._create_sandbox_scratch_dir

    def blocking_create() -> Path:
        entered.set()
        release.wait(timeout=5)
        return real_create()

    monkeypatch.setattr(sandbox_module, "_create_sandbox_scratch_dir", blocking_create)
    sandbox = sandbox_module.DenoPyodideSandbox()

    task = asyncio.ensure_future(sandbox._start())
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert list(tmp_path.glob("nextdns-mcp-sandbox-scratch-*")) == []
    assert sandbox._scratch_dir is None


@pytest.mark.asyncio
async def test_cancelled_scratch_prep_keeps_the_cancellation_when_prep_fails(
    isolated_sandbox_deno_dir, monkeypatch, tmp_path
):
    """A cold start cancelled during scratch prep still fails as a cancellation."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    entered = threading.Event()
    release = threading.Event()

    def failing_create() -> Path:
        entered.set()
        release.wait(timeout=5)
        raise OSError("scratch preparation failed after the deadline")

    monkeypatch.setattr(sandbox_module, "_create_sandbox_scratch_dir", failing_create)
    sandbox = sandbox_module.DenoPyodideSandbox()

    task = asyncio.ensure_future(sandbox._start())
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sandbox._scratch_dir is None


@pytest.mark.asyncio
async def test_stop_during_await_ready_terminates_and_reaps_starting_process(monkeypatch, tmp_path):
    """stop() called during _await_ready terminates and waits for the cold-starting child (#1247)."""
    proc = _StubProcess()
    ready_entered = asyncio.Event()
    release_ready = asyncio.Event()
    reap_started = threading.Event()
    release_reap = threading.Event()
    reap_calls = 0

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    async def blocked_await_ready(_proc):
        ready_entered.set()
        await release_ready.wait()

    def gated_reap(process):
        nonlocal reap_calls
        reap_calls += 1
        reap_started.set()
        assert release_reap.wait(timeout=5)
        process.terminate()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", blocked_await_ready)
    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    sandbox = sandbox_module.DenoPyodideSandbox()
    spawn_task = asyncio.create_task(sandbox._spawn_and_ready(tmp_path, tmp_path))
    await asyncio.wait_for(ready_entered.wait(), timeout=5)

    stop_finished = threading.Event()

    def call_stop() -> None:
        sandbox.stop()
        stop_finished.set()

    stop_thread = threading.Thread(target=call_stop)
    stop_thread.start()
    assert await asyncio.to_thread(reap_started.wait, 5)
    assert not stop_finished.wait(timeout=0.1)

    release_reap.set()
    await asyncio.to_thread(stop_thread.join, 5)
    assert stop_finished.is_set()
    assert proc.terminated
    assert reap_calls == 1

    release_ready.set()
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await spawn_task
    assert reap_calls == 1
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_stop_waits_for_cancelled_startup_reap(monkeypatch, tmp_path):
    """stop() waits until _reap_cancelled_startup finishes reaping a cancelled spawn (#1247)."""
    proc = _StubProcess()
    spawn_future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    reap_started = threading.Event()
    release_reap = threading.Event()

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        return spawn_future

    def gated_reap(process):
        reap_started.set()
        assert release_reap.wait(timeout=5)
        process.terminate()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    sandbox = sandbox_module.DenoPyodideSandbox()
    spawn_task = asyncio.create_task(sandbox._spawn_and_ready(tmp_path, tmp_path))
    await asyncio.sleep(0)
    spawn_task.cancel()
    await asyncio.sleep(0)
    spawn_future.set_result(proc)
    assert await asyncio.to_thread(reap_started.wait, 5)

    stop_finished = threading.Event()
    stop_thread = threading.Thread(target=lambda: (sandbox.stop(), stop_finished.set()))
    stop_thread.start()
    assert not stop_finished.wait(timeout=0.1)

    release_reap.set()
    await asyncio.to_thread(stop_thread.join, 5)
    assert stop_finished.is_set()
    assert proc.terminated
    with pytest.raises(asyncio.CancelledError):
        await spawn_task
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_stop_waits_for_ready_failure_reap(monkeypatch, tmp_path):
    """stop() waits until _spawn_and_ready's ready-failure reap completes (#1247)."""
    proc = _StubProcess()
    reap_started = threading.Event()
    release_reap = threading.Event()

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    def gated_reap(process):
        reap_started.set()
        assert release_reap.wait(timeout=5)
        process.terminate()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock(side_effect=RuntimeError("boot failed")))
    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    sandbox = sandbox_module.DenoPyodideSandbox()
    spawn_task = asyncio.create_task(sandbox._spawn_and_ready(tmp_path, tmp_path))
    assert await asyncio.to_thread(reap_started.wait, 5)

    stop_finished = threading.Event()
    stop_thread = threading.Thread(target=lambda: (sandbox.stop(), stop_finished.set()))
    stop_thread.start()
    assert not stop_finished.wait(timeout=0.1)

    release_reap.set()
    await asyncio.to_thread(stop_thread.join, 5)
    assert stop_finished.is_set()
    assert proc.terminated
    with pytest.raises(RuntimeError, match="boot failed"):
        await spawn_task
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_stop_waits_for_closed_during_boot_reap(monkeypatch, tmp_path):
    """stop() waits until a closed-during-boot reap completes (#1247)."""
    proc = _StubProcess()
    reap_started = threading.Event()
    release_reap = threading.Event()

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    def gated_reap(process):
        reap_started.set()
        assert release_reap.wait(timeout=5)
        process.terminate()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())
    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_register_worker", lambda self, _worker: False)
    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    sandbox = sandbox_module.DenoPyodideSandbox()
    spawn_task = asyncio.create_task(sandbox._spawn_and_ready(tmp_path, tmp_path))
    assert await asyncio.to_thread(reap_started.wait, 5)

    stop_finished = threading.Event()
    stop_thread = threading.Thread(target=lambda: (sandbox.stop(), stop_finished.set()))
    stop_thread.start()
    assert not stop_finished.wait(timeout=0.1)

    release_reap.set()
    await asyncio.to_thread(stop_thread.join, 5)
    assert stop_finished.is_set()
    assert proc.terminated
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await spawn_task
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_stop_waits_for_bootstrap_reap(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """stop() waits until _populate_and_seal_cache finishes reaping its bootstrap worker (#1247)."""
    proc = _StubProcess()
    reap_started = threading.Event()
    release_reap = threading.Event()

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    def gated_reap(process):
        reap_started.set()
        assert release_reap.wait(timeout=5)
        process.terminate()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())
    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    cache = sandbox_module._sandbox_deno_dir()
    sandbox = sandbox_module.DenoPyodideSandbox()
    populate_task = asyncio.create_task(sandbox._populate_and_seal_cache(cache, tmp_path))
    assert await asyncio.to_thread(reap_started.wait, 5)

    stop_finished = threading.Event()
    stop_thread = threading.Thread(target=lambda: (sandbox.stop(), stop_finished.set()))
    stop_thread.start()
    assert not stop_finished.wait(timeout=0.1)

    release_reap.set()
    await asyncio.to_thread(stop_thread.join, 5)
    assert stop_finished.is_set()
    assert proc.terminated
    await populate_task
    assert sandbox.reap_finished


def test_shutdown_processes_deduplicates_and_handles_empty_slots() -> None:
    """Shutdown claims each distinct live/starting process once, and nothing when both slots are empty."""
    live: Any = _StubProcess()
    starting: Any = _StubProcess()
    sandbox = sandbox_module.DenoPyodideSandbox()
    worker = sandbox_module._wrap_worker(live, sandbox.stop)
    collect = sandbox_module.DenoPyodideSandbox._shutdown_processes
    assert collect(None, None) == []
    assert collect(worker, None) == [live]
    assert collect(None, starting) == [starting]
    assert collect(worker, starting) == [live, starting]
    assert collect(worker, live) == [live]


def test_end_reap_only_signals_when_last_active_reap_finishes() -> None:
    """Overlapping reaps keep ``_stopped_reap_done`` cleared until the final one ends."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    with sandbox._state_lock:
        sandbox._begin_reap_locked()
        sandbox._begin_reap_locked()
    assert not sandbox._stopped_reap_done.is_set()
    sandbox._end_reap()
    assert not sandbox._stopped_reap_done.is_set()
    sandbox._end_reap()
    assert sandbox._stopped_reap_done.is_set()


def test_register_worker_preserves_a_different_starting_process() -> None:
    """Registering a worker does not clear a starting slot tracking another process."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    other: Any = _StubProcess()
    sandbox._starting_process = other
    registered: Any = _StubProcess()
    worker = sandbox_module._wrap_worker(registered, sandbox.stop)
    assert sandbox._register_worker(worker)
    assert sandbox._starting_process is other
    assert sandbox._worker is worker


@pytest.mark.asyncio
async def test_spawn_completing_after_stop_is_reaped_before_start_fails(monkeypatch, tmp_path):
    """A spawn that resolves after stop() is reaped under tracking, and a later stop() waits for it."""
    proc = _StubProcess()
    spawn_future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    reap_started = threading.Event()
    release_reap = threading.Event()

    def gated_reap(process):
        reap_started.set()
        assert release_reap.wait(timeout=5)
        process.terminate()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", lambda *_a, **_k: spawn_future)
    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    sandbox = sandbox_module.DenoPyodideSandbox()
    spawn_task = asyncio.create_task(sandbox._spawn_and_ready(tmp_path, tmp_path))
    await asyncio.sleep(0)
    # stop() during the pending spawn blocks: the pending-spawn reap is
    # already begun, so teardown cannot return over a not-yet-existing child.
    stop_finished = threading.Event()
    stop_thread = threading.Thread(target=lambda: (sandbox.stop(), stop_finished.set()))
    stop_thread.start()
    assert not stop_finished.wait(timeout=0.1)

    spawn_future.set_result(proc)
    assert await asyncio.to_thread(reap_started.wait, 5)
    assert not stop_finished.wait(timeout=0.1)

    release_reap.set()
    await asyncio.to_thread(stop_thread.join, 5)
    assert stop_finished.is_set()
    assert proc.terminated
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await spawn_task
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_settle_reap_waits_for_stop_owned_reap_still_in_flight(monkeypatch, tmp_path):
    """A failed ready check waits for stop()'s in-flight reap instead of reaping again."""
    proc = _StubProcess()
    ready_entered = asyncio.Event()
    release_ready = asyncio.Event()
    reap_started = threading.Event()
    release_reap = threading.Event()
    reap_calls = 0

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    async def blocked_await_ready(_proc):
        ready_entered.set()
        await release_ready.wait()
        raise RuntimeError("boot failed")

    def gated_reap(process):
        nonlocal reap_calls
        reap_calls += 1
        reap_started.set()
        assert release_reap.wait(timeout=5)
        process.terminate()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", blocked_await_ready)
    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    sandbox = sandbox_module.DenoPyodideSandbox()
    spawn_task = asyncio.create_task(sandbox._spawn_and_ready(tmp_path, tmp_path))
    await asyncio.wait_for(ready_entered.wait(), timeout=5)
    stop_thread = threading.Thread(target=sandbox.stop)
    stop_thread.start()
    assert await asyncio.to_thread(reap_started.wait, 5)

    release_ready.set()
    await asyncio.sleep(0.1)
    assert not spawn_task.done()

    release_reap.set()
    await asyncio.to_thread(stop_thread.join, 5)
    with pytest.raises(RuntimeError, match="boot failed"):
        await spawn_task
    assert reap_calls == 1
    assert proc.terminated
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_failed_spawn_releases_pending_reap(monkeypatch, tmp_path):
    """A spawn that fails releases the pending-spawn reap instead of wedging stop()."""
    spawn_future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(sandbox_module, "_spawn_deno", lambda *_a, **_k: spawn_future)
    sandbox = sandbox_module.DenoPyodideSandbox()
    spawn_task = asyncio.create_task(sandbox._spawn_and_ready(tmp_path, tmp_path))
    await asyncio.sleep(0)
    assert not sandbox.reap_finished
    spawn_future.set_exception(OSError("spawn failed"))
    with pytest.raises(OSError, match="spawn failed"):
        await spawn_task
    assert sandbox.reap_finished


def test_stop_defers_scratch_removal_until_async_reap_finishes(tmp_path):
    """stop() does not delete the scratch tree while an async-owned reap still runs over it."""
    proc = _StubProcess()
    sandbox = sandbox_module.DenoPyodideSandbox()
    _attach_worker(sandbox, proc)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "deno-write").write_text("x")
    sandbox._scratch_dir = scratch
    # Simulate an async-owned reap still in flight over the same child.
    with sandbox._state_lock:
        sandbox._begin_reap_locked()

    stop_finished = threading.Event()
    stop_thread = threading.Thread(target=lambda: (sandbox.stop(), stop_finished.set()))
    stop_thread.start()
    assert not stop_finished.wait(timeout=0.2)
    assert scratch.exists()

    sandbox._end_reap()
    stop_thread.join(timeout=5)
    assert stop_finished.is_set()
    assert proc.terminated
    assert not scratch.exists()
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_settle_bootstrap_teardown_refuses_closed_published_worker() -> None:
    """A bootstrap still in the worker slot of a closed sandbox is refused, not reaped again."""
    sandbox = sandbox_module.DenoPyodideSandbox()
    stub: Any = _StubProcess()
    worker = sandbox_module._wrap_worker(stub, sandbox.stop)
    sandbox._worker = worker
    sandbox._closed = True
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await sandbox._settle_bootstrap_teardown(worker)


@pytest.mark.asyncio
async def test_bootstrap_stop_between_publish_and_settle_reaps_once(isolated_sandbox_deno_dir, monkeypatch, tmp_path):
    """stop() landing after bootstrap publish owns the sole reap; settle waits instead of re-reaping."""
    proc = _StubProcess()
    reap_started = threading.Event()
    release_reap = threading.Event()
    reap_calls = 0
    real_register = sandbox_module.DenoPyodideSandbox._register_worker

    def fake_spawn(_cache, _scratch, *, cache_writable=False):
        future = asyncio.get_running_loop().create_future()
        future.set_result(proc)
        return future

    def register_and_stop(self, worker):
        registered = real_register(self, worker)
        if registered:
            threading.Thread(target=self.stop).start()
            assert reap_started.wait(timeout=5)
        return registered

    def gated_reap(process):
        nonlocal reap_calls
        reap_calls += 1
        reap_started.set()
        assert release_reap.wait(timeout=5)
        process.terminate()

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_await_ready", AsyncMock())
    monkeypatch.setattr(sandbox_module.DenoPyodideSandbox, "_register_worker", register_and_stop)
    monkeypatch.setattr(sandbox_module, "_reap_process", gated_reap)

    cache = sandbox_module._sandbox_deno_dir()
    sandbox = sandbox_module.DenoPyodideSandbox()
    populate_task = asyncio.create_task(sandbox._populate_and_seal_cache(cache, tmp_path))
    await asyncio.sleep(0.2)
    assert not populate_task.done()

    release_reap.set()
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await populate_task
    assert reap_calls == 1
    assert proc.terminated
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_spawn_not_submitted_after_stop(monkeypatch, tmp_path):
    """A cold start reaching _spawn_and_ready after stop() submits no spawn at all."""
    spawned = False

    def fake_spawn(*_args, **_kwargs):
        nonlocal spawned
        spawned = True
        raise AssertionError("spawn submitted after shutdown")

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    sandbox = sandbox_module.DenoPyodideSandbox()
    sandbox.stop()
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await sandbox._spawn_and_ready(tmp_path, tmp_path)
    assert not spawned
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_start_with_cache_after_stop_submits_no_spawn(monkeypatch, tmp_path):
    """stop() during the cache-populate wait is honoured before any spawn is submitted."""
    spawned = False

    def fake_spawn(*_args, **_kwargs):
        nonlocal spawned
        spawned = True
        raise AssertionError("spawn submitted after shutdown")

    monkeypatch.setattr(sandbox_module, "_spawn_deno", fake_spawn)
    monkeypatch.setattr(sandbox_module, "_sandbox_cache_is_populated", lambda _cache: True)
    sandbox = sandbox_module.DenoPyodideSandbox()
    sandbox.stop()
    with pytest.raises(RuntimeError, match="Sandbox is shut down"):
        await sandbox._start_with_cache(tmp_path)
    assert not spawned
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_spawn_submission_failure_releases_pending_reap(monkeypatch, tmp_path):
    """A synchronous spawn-submission failure releases the pending-spawn reap."""

    def failing_spawn(*_args, **_kwargs):
        raise OSError("executor closed")

    monkeypatch.setattr(sandbox_module, "_spawn_deno", failing_spawn)
    sandbox = sandbox_module.DenoPyodideSandbox()
    with pytest.raises(OSError, match="executor closed"):
        await sandbox._spawn_and_ready(tmp_path, tmp_path)
    assert sandbox.reap_finished


@pytest.mark.asyncio
async def test_invalidate_cache_after_seal_propagates_rollback_failure(monkeypatch, isolated_sandbox_deno_dir):
    """A rollback failure is surfaced via ``rollback.result()`` instead of silently dropped."""
    cache = sandbox_module._sandbox_deno_dir()

    def fail_invalidate(_path):
        raise RuntimeError("rollback invalidate failed")

    monkeypatch.setattr(sandbox_module, "_invalidate_sandbox_cache", fail_invalidate)
    with pytest.raises(RuntimeError, match="rollback invalidate failed"):
        await sandbox_module._invalidate_cache_after_seal(None, cache)
