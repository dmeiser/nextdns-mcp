"""Offline unit tests for PrefabGenerativeUI provider, pool discipline, and tools."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import prefab_ui.generative as prefab_generative
import pytest
from fastmcp.apps.config import AppConfig
from fastmcp.tools.base import ToolResult

from nextdns_mcp.apps.generative import COMPATIBILITY_FOOTER
from nextdns_mcp.apps.generative import provider as prov
from nextdns_mcp.apps.generative.sandbox import ResultTooLarge, SandboxFailure
from nextdns_mcp.apps.generative.validator import ValidatedPayload
from nextdns_mcp.apps.tool_base import TypedArgumentTool, bind_normalization
from nextdns_mcp.constants import MAX_RESULT_BYTES
from nextdns_mcp.spec.normalize import normalize_arguments, with_ignored_arguments


def _sc(res: ToolResult) -> dict[str, Any]:
    assert res.structured_content is not None
    return res.structured_content


def _wired_tool_base() -> type[TypedArgumentTool]:
    """The composition layer's bound base - the hooks ``server`` injects into both tool families."""
    return bind_normalization(TypedArgumentTool, normalizer=normalize_arguments, with_ignored_fn=with_ignored_arguments)


def _note_text(res: ToolResult) -> str:
    """Every text block of ``res`` joined, so a test can assert on the ignored-argument note."""
    return "\n".join(getattr(block, "text", "") for block in res.content)


def _worker(wire: dict[str, Any] | None = None, *, live: bool = True) -> MagicMock:
    w = MagicMock()
    w.closed = False
    w.reap_finished = False
    w.has_live_worker = MagicMock(return_value=live)
    w.start = AsyncMock()
    w.run = AsyncMock(return_value=wire or {"$prefab": {"version": "0.3"}, "view": {"type": "Text", "content": "ok"}})

    def _stop() -> None:
        w.closed = True
        w.reap_finished = True

    w.stop.side_effect = _stop
    return w


@pytest.mark.asyncio
async def test_pool_constants_janitor_and_warm_task_checkout() -> None:
    assert prov.WORKER_POOL_SIZE == 1
    assert prov.MAX_CONCURRENT_SANDBOXES == 2

    started = asyncio.Event()
    gate = asyncio.Event()
    spawned: list[MagicMock] = []

    def make_worker() -> MagicMock:
        w = _worker()

        async def slow_start() -> None:
            started.set()
            await gate.wait()

        w.start = AsyncMock(side_effect=slow_start)
        spawned.append(w)
        return w

    gen_ui = prov.PrefabGenerativeUI()
    with (
        patch.object(prov, "cleanup_orphan_sandbox_dirs", return_value=2) as janitor,
        patch.object(gen_ui, "_new_worker", side_effect=make_worker),
    ):
        async with gen_ui.lifespan():
            janitor.assert_called_once()
            await started.wait()
            # Checkout while warm task is in flight awaits it rather than spawning a duplicate.
            checkout_task = asyncio.create_task(gen_ui._run_in_sandbox("x=1", None))
            await asyncio.sleep(0)
            assert len(spawned) == 1
            gate.set()
            wire = await checkout_task
            assert wire["$prefab"] == {"version": "0.3"}
            # After releasing semaphore, pool refills with a replacement worker.
            await asyncio.sleep(0.02)
            assert len(spawned) >= 2
        assert gen_ui._active_workers == set()


@pytest.mark.asyncio
async def test_provider_tools_generate_and_search_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    gen_ui = prov.PrefabGenerativeUI()
    tools: dict[str, Any] = {t.name: t for t in await gen_ui.list_tools()}
    assert set(tools) == {"generate_prefab_ui", "search_prefab_components"}
    resources = await gen_ui.list_resources()
    assert len(resources) == 1

    gen_tool = tools["generate_prefab_ui"]
    search_tool = tools["search_prefab_components"]

    # Read-only mode refuses generate_prefab_ui.
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "true")
    ro_res = await gen_tool.fn(code="with PrefabApp() as app:\n    Text('x')\n")
    assert isinstance(ro_res, ToolResult)
    assert ro_res.is_error is True
    assert _sc(ro_res)["code"] == "write_access_denied"

    monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
    # Pre-sandbox validation failure (DataTable searchable -> search).
    bad_kw = await gen_tool.fn(code="DataTable(columns=[], rows=[], searchable=True)\n")
    assert bad_kw.is_error is True
    assert bad_kw.structured_content["code"] == "invalid_argument"
    assert "did you mean 'search'" in bad_kw.structured_content["error"]

    # Valid run returns ToolResult directly with short summary + validated wire dict.
    valid_wire = {
        "$prefab": {"version": "0.3"},
        "view": {"type": "Column", "children": [{"type": "Text", "content": "hi"}]},
    }
    w = _worker(valid_wire)
    with patch.object(gen_ui, "_new_worker", return_value=w):
        ok_res = await gen_tool.fn(code="with PrefabApp() as app:\n    Text('hi')\n")
    assert isinstance(ok_res, ToolResult)
    assert ok_res.is_error is False
    assert ok_res.structured_content == valid_wire
    assert "Column" in str(ok_res.content[0])

    # Invalid wire tree returned by sandbox is rejected.
    bad_wire = {"$prefab": {"version": "0.3"}, "view": {"type": "Embed", "html": "1"}}
    with patch.object(gen_ui, "_new_worker", return_value=_worker(bad_wire)):
        rej = await gen_tool.fn(code="with PrefabApp() as app:\n    Text('hi')\n")
    assert rej.is_error is True
    assert rej.structured_content["code"] == "invalid_argument"

    # search_prefab_components appends compatibility footer and enforces limit bounds.
    with patch.object(prefab_generative, "search_components", return_value="upstream text") as spy:
        out = search_tool.fn(query="table", detail=False, limit=5)
    spy.assert_called_once_with("table", detail=False, limit=5)
    assert out == "upstream text" + COMPATIBILITY_FOOTER

    bad_lim = search_tool.fn(query="table", limit=0)
    assert isinstance(bad_lim, ToolResult)
    assert bad_lim.is_error is True
    assert _sc(bad_lim)["code"] == "invalid_argument"


@pytest.mark.asyncio
async def test_generate_prefab_ui_empty_call_reports_the_uniform_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty call refuses as ``missing_required_argument``, wrapper-free (ADR 0010 §3).

    The tool travels the real ``run`` path, so the refusal is the typed one the
    shared tool base renders from structured violations: the code every other
    surface emits for an absent required argument, with no pydantic call-shape
    wrapper (``call[generate_prefab_ui]``) and no documentation URL in the text.
    """
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
    gen_ui = prov.PrefabGenerativeUI()
    tools: dict[str, Any] = {t.name: t for t in await gen_ui.list_tools()}
    gen_tool = tools["generate_prefab_ui"]

    res = await gen_tool.run({})
    assert isinstance(res, ToolResult)
    assert res.is_error is True
    sc = _sc(res)
    assert sc["code"] == "missing_required_argument"
    assert "code" in sc["error"]
    assert "call[" not in sc["error"]
    assert "pydantic.dev" not in sc["error"]


@pytest.mark.asyncio
async def test_run_guarded_error_mappings_and_idle_dead_worker() -> None:
    async def timeout_run(_c: str, _d: Any) -> dict[str, Any]:
        raise TimeoutError("timed out")

    res_to = await prov._run_guarded(timeout_run, "x=1", ValidatedPayload(None, None))
    assert isinstance(res_to, ToolResult) and _sc(res_to)["code"] == "timeout"

    async def large_run(_c: str, _d: Any) -> dict[str, Any]:
        raise ResultTooLarge("too big")

    res_lg = await prov._run_guarded(large_run, "x=1", ValidatedPayload(None, None))
    assert isinstance(res_lg, ToolResult) and _sc(res_lg)["code"] == "response_too_large"

    async def infra_run(_c: str, _d: Any) -> dict[str, Any]:
        raise SandboxFailure("/secret/host/path boom")

    res_in = await prov._run_guarded(infra_run, "x=1", ValidatedPayload(None, None))
    assert isinstance(res_in, ToolResult)
    assert _sc(res_in)["error"] == "Generative UI sandbox failed"
    assert "/secret" not in _sc(res_in)["error"]

    async def wrapped_infra(_c: str, _d: Any) -> dict[str, Any]:
        try:
            raise SandboxFailure("secret stderr")
        except SandboxFailure as exc:
            raise ValueError("wrapped") from exc

    res_w = await prov._run_guarded(wrapped_infra, "x=1", ValidatedPayload(None, None))
    assert isinstance(res_w, ToolResult) and _sc(res_w)["error"] == "Generative UI sandbox failed"

    async def user_err(_c: str, _d: Any) -> dict[str, Any]:
        raise ValueError("bad syntax")

    res_u = await prov._run_guarded(user_err, "x=1", ValidatedPayload(None, None))
    assert isinstance(res_u, ToolResult) and _sc(res_u)["error"] == "bad syntax"

    async def wire_too_big(_c: str, _d: Any) -> dict[str, Any]:
        return {"$prefab": {"version": "0.3"}, "view": {"type": "Text", "content": "x" * MAX_RESULT_BYTES}}

    res_wb = await prov._run_guarded(wire_too_big, "x=1", ValidatedPayload(None, None))
    assert isinstance(res_wb, ToolResult) and _sc(res_wb)["code"] == "response_too_large"

    # Idle-dead pooled worker triggers warning and re-start.
    gen_ui = prov.PrefabGenerativeUI()
    dead = _worker(live=False)
    gen_ui._ready_workers.append(dead)
    await gen_ui._run_in_sandbox("x=1", None)
    dead.start.assert_awaited_once()
    assert dead.closed is True

    # Start & execute timeout wrappers.
    slow = _worker()

    async def hang(*_a: Any, **_kw: Any) -> Any:
        await asyncio.sleep(5)

    slow.start = AsyncMock(side_effect=hang)
    slow.run = AsyncMock(side_effect=hang)
    with patch.object(prov, "SANDBOX_START_TIMEOUT", 0.01), pytest.raises(TimeoutError, match="cold start"):
        await prov._start_within_budget(slow)
    with patch.object(prov, "EXECUTION_TIMEOUT", 0.01), pytest.raises(TimeoutError, match="execution exceeded"):
        await prov._execute_within_budget("x=1", None, slow)

    # Custom tool names and include_generate_tool=False.
    no_gen = prov.PrefabGenerativeUI(
        include_generate_tool=False,
        include_components_tool=True,
        components_tool_name="custom_search",
        include_renderer_resource=False,
    )
    assert [t.name for t in await no_gen.list_tools()] == ["custom_search"]
    assert await no_gen.list_resources() == []
    assert no_gen._pool_size == 0

    # Pool/warm/discard/shutdown edge branches.
    gen2 = prov.PrefabGenerativeUI()
    gen2._fill_pool()  # pool closed -> no-op

    # Failed warm task is logged and pruned.
    async def boom_coro() -> None:
        raise RuntimeError("warm boom")

    bad_task = asyncio.create_task(boom_coro())
    await asyncio.gather(bad_task, return_exceptions=True)
    gen2._warm_tasks.add(bad_task)
    assert gen2._pending_warm_tasks() == set()

    # _warm_worker handles boot failure and pool-closed race.
    failing = _worker()
    failing.start = AsyncMock(side_effect=RuntimeError("boot fail"))
    with patch.object(gen2, "_new_worker", return_value=failing):
        await gen2._warm_worker()
    assert failing.closed is True

    ok_closed = _worker()
    gen2._pool_open = False
    with patch.object(gen2, "_new_worker", return_value=ok_closed):
        await gen2._warm_worker()
    assert ok_closed.closed is True

    # _checkout_worker falls back to _new_worker when warm task fails without populating ready queue.
    gen2._warm_tasks.add(asyncio.create_task(asyncio.sleep(0)))
    fallback = _worker()
    with patch.object(gen2, "_new_worker", return_value=fallback):
        checked_out, prestarted = await gen2._checkout_worker()
    assert checked_out is fallback and prestarted is False

    # _discard_worker already-closed+reaped returns immediately without thread hop.
    done_w = _worker()
    done_w.closed = True
    done_w.reap_finished = True
    gen2._active_workers.add(done_w)
    await gen2._discard_worker(done_w)
    assert done_w not in gen2._active_workers

    # _await_worker_stop and _discard_worker under cancellation & failure.
    async def cancelled_coro() -> None:
        await asyncio.sleep(10)

    c_task: asyncio.Task[None] = asyncio.create_task(cancelled_coro())
    c_task.cancel()
    await asyncio.gather(c_task, return_exceptions=True)
    assert await prov._await_worker_stop(c_task) is True

    async def fail_stop_coro() -> None:
        raise RuntimeError("stop fail")

    f_task = asyncio.create_task(fail_stop_coro())
    await asyncio.gather(f_task, return_exceptions=True)
    assert await prov._await_worker_stop(f_task) is False

    # _discard_worker when stop task raises under cancellation logs and re-raises CancelledError.
    async def _wait_and_return_true(task: asyncio.Task[Any]) -> bool:
        await asyncio.gather(task, return_exceptions=True)
        return True

    err_w = _worker()
    err_w.stop.side_effect = RuntimeError("reap error")
    with (
        patch.object(prov, "await_uninterruptibly", side_effect=_wait_and_return_true),
        pytest.raises(asyncio.CancelledError),
    ):
        await gen2._discard_worker(err_w)
    ok_cancel_w = _worker()
    with (
        patch.object(prov, "await_uninterruptibly", side_effect=_wait_and_return_true),
        pytest.raises(asyncio.CancelledError),
    ):
        await gen2._discard_worker(ok_cancel_w)

    # _join_warm_tasks logs non-cancel exception and propagates cancel flag.
    assert await gen2._join_warm_tasks(set()) is False
    bad_warm = asyncio.create_task(fail_stop_coro())
    assert await gen2._join_warm_tasks({bad_warm}) is False
    cancel_join_w = asyncio.create_task(asyncio.sleep(0))
    with patch.object(prov, "await_uninterruptibly", side_effect=_wait_and_return_true):
        assert await gen2._join_warm_tasks({cancel_join_w}) is True

    # _stop_workers propagates cancellation from active worker stop.
    gen2._warm_tasks.clear()
    gen2._active_workers.add(_worker())
    with patch.object(prov, "_await_worker_stop", return_value=True), pytest.raises(asyncio.CancelledError):
        await gen2._stop_workers()

    # _await_worker_stop on clean success returns False.
    ok_stop_task = asyncio.create_task(asyncio.sleep(0))
    await ok_stop_task
    assert await prov._await_worker_stop(ok_stop_task) is False

    # _wire_summary when view is absent/non-dict.
    assert prov._wire_summary({"$prefab": {"version": "0.3"}}) == "Rendered generated Prefab UI (PrefabApp)."

    # _build_generate_tool skips validation on _run_guarded ToolResult error.
    gen3 = prov.PrefabGenerativeUI()
    gen3_tool: Any = {t.name: t for t in await gen3.list_tools()}["generate_prefab_ui"]
    timeout_w = _worker()
    timeout_w.run = AsyncMock(side_effect=TimeoutError("slow"))
    with patch.object(gen3, "_new_worker", return_value=timeout_w):
        err_res = await gen3_tool.fn(code="with PrefabApp() as app:\n    Text('x')\n")
    assert err_res.is_error is True and err_res.structured_content["code"] == "timeout"

    # A read-only provider (include_generate_tool=False) manages no sandboxes,
    # so its lifespan must skip the orphan janitor sweep entirely.
    gen4 = prov.PrefabGenerativeUI(include_generate_tool=False)
    real_w = gen4._new_worker()
    assert real_w in gen4._active_workers
    gen4._active_workers.discard(real_w)
    with patch.object(prov, "cleanup_orphan_sandbox_dirs") as janitor:
        async with gen4.lifespan():
            pass
    janitor.assert_not_called()
    # A generate-enabled lifespan still sweeps and logs singular/plural + removed == 0.
    gen5 = prov.PrefabGenerativeUI()
    with (
        patch.object(gen5, "_new_worker", return_value=_worker()),
        patch.object(prov, "cleanup_orphan_sandbox_dirs", return_value=1),
    ):
        async with gen5.lifespan():
            pass
    with (
        patch.object(gen5, "_new_worker", return_value=_worker()),
        patch.object(prov, "cleanup_orphan_sandbox_dirs", return_value=0),
    ):
        async with gen5.lifespan():
            pass
    # _pending_warm_tasks keeps genuinely pending task and ignores cancelled task.
    pend = asyncio.create_task(asyncio.sleep(10))
    canc = asyncio.create_task(asyncio.sleep(10))
    canc.cancel()
    await asyncio.gather(canc, return_exceptions=True)
    gen4._warm_tasks = {pend, canc}
    assert gen4._pending_warm_tasks() == {pend}
    pend.cancel()
    await asyncio.gather(pend, return_exceptions=True)

    # _stop_workers when _await_worker_stop returns False.
    gen4._active_workers.add(_worker())
    await gen4._stop_workers()
    assert gen4._active_workers == set()

    # _build_generate_tool skips validation when read_only=False and invalid tree returns ToolResult.
    gen5 = prov.PrefabGenerativeUI(include_components_tool=False)
    assert [t.name for t in await gen5.list_tools()] == ["generate_prefab_ui"]
    assert gen5._pool_size == prov.WORKER_POOL_SIZE

    # _build_generate_tool direct _run_guarded returning ToolResult path.
    async def err_runner(_c: str, _d: Any) -> dict[str, Any]:
        raise TimeoutError("boom")

    t5: Any = prov._build_generate_tool("g5", AppConfig(resource_uri="ui://nextdns/r.html"), err_runner)
    r5 = await t5.fn(code="with PrefabApp() as app:\n    Text('x')\n")
    assert isinstance(r5, ToolResult) and r5.is_error is True


@pytest.mark.asyncio
async def test_wired_generative_tools_strip_unknown_args_and_coerce_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``tool_cls`` wiring reaches both provider tools (review round 2, R1).

    The unwired base refuses an unknown argument with the typed validation
    payload; the base ``server`` injects strips it, runs the call, and reports
    the dropped name - ``ignored_arguments`` on the search result, the note on
    the generated UI wire. A stringified ``limit`` is coerced to ``int`` before
    validation instead of leaning on pydantic's lax mode.
    """
    monkeypatch.setenv("NEXTDNS_READ_ONLY", "false")
    wired = prov.PrefabGenerativeUI(tool_cls=_wired_tool_base())
    tools: dict[str, Any] = {t.name: t for t in await wired.list_tools()}
    search_tool = tools["search_prefab_components"]
    gen_tool = tools["generate_prefab_ui"]

    # Unknown argument stripped and reported; the search itself still succeeds.
    with patch.object(prefab_generative, "search_components", return_value="library text") as spy:
        stripped = await search_tool.run({"query": "Card", "extra_arg": 1})
    assert isinstance(stripped, ToolResult)
    assert stripped.is_error is False
    assert _sc(stripped)["ignored_arguments"] == ["extra_arg"]
    spy.assert_called_once_with("Card", detail=None, limit=None)

    # A stringified limit is coerced to int before validation.
    with patch.object(prefab_generative, "search_components", return_value="library text") as spy:
        coerced = await search_tool.run({"query": "Card", "limit": "5"})
    assert isinstance(coerced, ToolResult)
    assert coerced.is_error is False
    call = spy.call_args
    assert call is not None
    assert call.kwargs["limit"] == 5

    # generate_prefab_ui strips the unknown arg and carries the note (mocked sandbox).
    wire = {"$prefab": {"version": "0.3"}, "view": {"type": "Text", "content": "hi"}}
    w = _worker(wire)
    with patch.object(wired, "_new_worker", return_value=w):
        generated = await gen_tool.run({"code": "with PrefabApp() as app:\n    Text('hi')\n", "extra_arg": 1})
    assert isinstance(generated, ToolResult)
    assert generated.is_error is False
    assert generated.structured_content == wire
    assert "extra_arg" in _note_text(generated)

    # The default unwired base still refuses the unknown argument with the typed payload.
    plain_tools: dict[str, Any] = {t.name: t for t in await prov.PrefabGenerativeUI().list_tools()}
    refused = await plain_tools["search_prefab_components"].run({"query": "Card", "extra_arg": 1})
    assert isinstance(refused, ToolResult)
    assert refused.is_error is True
    assert _sc(refused)["code"] == "invalid_argument"
