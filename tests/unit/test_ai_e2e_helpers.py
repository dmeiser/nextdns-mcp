"""Unit tests for the remaining branches of the AI E2E helper modules.

Covers actor event parsing and process cleanup, checklist identity/payload
matching, common skip/unsupported/unwrap helpers, config file/env layering,
MeasureClient error handling, feedback formatting, and report rendering and
failure-mode summarization.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _mod(name: str) -> Any:
    return importlib.import_module(f"scripts.{name}")


# --- ai_e2e_actor ---------------------------------------------------------


def test_actor_tools_used_and_flatten_text(harness: Any) -> None:
    actor = _mod("ai_e2e_actor")
    assert harness.ActorRun().tools_used() == []
    run = harness.ActorRun(tool_calls=[harness.ToolCall("b"), harness.ToolCall("a"), harness.ToolCall("b")])
    assert run.tools_used() == ["b", "a"]
    assert actor._flatten_text({"content": [{"type": "text", "text": "hi"}]}) == "hi"
    assert actor._flatten_text(123) == "123"
    assert actor._event_code({"state": "not-a-dict"}) == ""
    assert actor._tool_event_name({"tool": "execute", "state": None}) == "execute"
    assert actor.parse_actor_events(["[1, 2]", "null", '{"type": "text"}']) == ([], "")
    assert actor._block_text({"type": "image"}) == ""
    assert list(actor._content_blocks(["bad", {"type": "text", "text": "x"}])) == [{"type": "text", "text": "x"}]
    assert actor._handler_for(123) is actor._no_event


def test_actor_kill_group_permission_fallback_and_stream_none() -> None:
    actor = _mod("ai_e2e_actor")
    proc = SimpleNamespace(pid=999999, kill=lambda: killed.append(True))
    killed: list[bool] = []
    with pytest.MonkeyPatch.context() as m:
        m.setattr("os.killpg", lambda pid, sig: (_ for _ in ()).throw(PermissionError("denied")))
        actor._kill_process_group(proc)
    assert killed == [True]

    class _Proc:
        pid = 4242
        stdout = None
        stderr = None
        returncode = 0

        async def wait(self) -> int:
            return 0

        def kill(self) -> None:
            return None

    with pytest.MonkeyPatch.context() as m:
        m.setattr("os.killpg", lambda pid, sig: None)
        capture, timed_out = asyncio.run(actor._collect_streams(_Proc(), timeout_s=1.0))
    assert capture.parser.tool_calls == [] and capture.parser.final_text == "" and timed_out is False


async def test_run_actor_retries_and_spawn_failure(
    harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = _mod("ai_e2e_actor")
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def _sleep(s: float) -> None:
        sleeps.append(s)
        await real_sleep(0)

    monkeypatch.setattr(actor.asyncio, "sleep", _sleep)
    real_attempt = actor._actor_attempt
    outcomes = [(harness.ActorRun(ok=False, error="ECONNRESET"), True), (harness.ActorRun(ok=True), False)]
    monkeypatch.setattr(actor, "_actor_attempt", AsyncMock(side_effect=outcomes))
    cfg = harness.HarnessConfig()
    run = await actor.run_actor(cfg, "hi", tmp_path, retries=2)
    assert run.ok is True and sleeps == [2]

    # Every attempt retryable exhausts the loop and returns a fresh ActorRun.
    monkeypatch.setattr(actor, "_actor_attempt", AsyncMock(return_value=(harness.ActorRun(ok=False), True)))
    exhausted = await actor.run_actor(cfg, "hi", tmp_path, retries=1)
    assert exhausted.ok is False and exhausted.exit_code is None

    # _actor_attempt returns retryable=True when the process could not be spawned.
    monkeypatch.setattr(actor.shutil, "which", lambda name: "/bin/true")
    monkeypatch.setattr(actor, "_spawn_actor", AsyncMock(return_value=None))
    result, retryable = await real_attempt(["true"], {}, tmp_path, 1.0)
    assert result.exit_code is None and retryable is True

    monkeypatch.setattr(actor.asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("exec format error")))
    spawned = await actor._spawn_actor(["bad-bin"], {}, tmp_path, harness.ActorRun(), 1.0)
    assert spawned is None


# --- ai_e2e_checklist -----------------------------------------------------


def test_checklist_answered_identities_and_payloads(harness: Any) -> None:
    checklist = _mod("ai_e2e_checklist")
    assert checklist._answered("not json but non-empty") is True
    assert checklist._answered("   ") is False

    out: dict[str, list[str]] = {}
    checklist._add_evidence_ids(
        {
            "evidence": {
                "ids": [
                    "bad",
                    {"id": 1, "name": "toolong"},
                    {"id": "x", "name": "short"},
                    {"id": "id-1", "name": "entry.example"},
                ]
            }
        },
        out,
    )
    assert out == {"entry.example": ["id-1"]}

    wanted = {"label": "list", "data": True, "result": []}
    assert "returned no payload" in checklist._answer_rejection({"result": "{}"}, wanted)
    assert checklist._answer_rejection({"result": '{"data": [1]}'}, wanted) == ""

    assert checklist._embedded_field({"result": "{bad"}, "a.b") is checklist._MISSING
    assert checklist._answer_payload({"result": [1, 2]}) == [1, 2]
    assert checklist._answer_payload({"result": None}) is None

    assert checklist._server_calls_text([]) == "(no tool call reached the server)"
    step = harness.Step(id="s", section="s", tool="t", description="d", prompt="", verify="tool_ok")
    assert checklist._expect_label(step) == "(no call expectation)"


# --- ai_e2e_common --------------------------------------------------------


def test_common_skip_unsupported_and_unwrap(harness: Any) -> None:
    common = harness.common
    # Structured dict with none of the skip/unsupported flags falls through.
    res = {"structured": {"other": 1}}
    assert common._structured_skip_reason(res["structured"], res) == ""
    assert common._skip_reason(res) == "skipped"

    err_res = {"is_error": True, "text": "nope"}
    assert common._skip_reason(err_res) == "nope"
    assert common._skip_reason({"is_error": True}) == "skipped"

    err_plain = {"is_error": True, "text": "not supported here"}
    assert common._not_supported_reason(err_plain) == "not supported here"
    assert common._not_supported_reason({"is_error": True}) == "unsupported"
    assert common._not_supported_reason("plain") == "unsupported"

    assert common._unwrap_id("not-a-dict") == ""


# --- ai_e2e_config --------------------------------------------------------


def test_config_file_and_env_overrides(harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_mod = _mod("ai_e2e_config")
    cfg = harness.HarnessConfig()
    cfg_mod._apply_server_env_field(cfg, {"env": "not-a-dict"})
    cfg_mod._apply_config_file(
        cfg, {"server": {"command": "python3", "args": ["-m", "srv"], "cwd": "/tmp", "env": {1: 2}}}
    )
    assert cfg.server == {"command": "python3", "args": ["-m", "srv"], "cwd": "/tmp", "env": {"1": "2"}}

    monkeypatch.setenv("NEXTDNS_E2E_PROFILE_NAME", "custom-{run}")
    monkeypatch.setenv("NEXTDNS_MCP_CWD", "/srv")
    cfg_mod._apply_harness_env_overrides(cfg)
    cfg_mod._apply_server_env_overrides(cfg)
    assert cfg.profile_name == "custom-{run}" and cfg.server["cwd"] == "/srv"

    # Missing httpx aborts with HarnessAbortError.
    import builtins

    real_import = builtins.__import__

    def _no_httpx(name: str, *args: Any, **kw: Any) -> Any:
        if name == "httpx":
            raise ImportError("no httpx")
        return real_import(name, *args, **kw)

    monkeypatch.setattr(builtins, "__import__", _no_httpx)
    with pytest.raises(harness.HarnessAbortError, match="requires httpx"):
        cfg_mod._probe_httpx()


# --- ai_e2e_measure -------------------------------------------------------


async def test_measure_client_requests_and_self_heal(harness: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    measure = _mod("ai_e2e_measure")
    client = harness.MeasureClient("sk-test")
    client.http = SimpleNamespace(
        request=AsyncMock(
            side_effect=[
                RuntimeError("network down"),
                SimpleNamespace(
                    status_code=200, json=lambda: (_ for _ in ()).throw(ValueError("bad json")), text="plain"
                ),
                SimpleNamespace(status_code=201, json=lambda: {"id": "p1"}),
                SimpleNamespace(status_code=204, json=dict),
            ]
        )
    )
    assert (await client.rest_get("/x"))["status"] is None
    fallback = await client.rest_get("/text")
    assert fallback == {"status": 200, "ok": True, "body": "plain"}
    assert (await client.rest_post("/profiles", {"name": "P"}))["body"] == {"id": "p1"}
    assert (await client.rest_delete("/profiles/p1"))["status"] == 204

    monkeypatch.setattr(measure, "_all_profile_rows", AsyncMock(return_value=None))
    assert await client.find_profile("P") is None
    monkeypatch.setattr(measure, "_all_profile_rows", AsyncMock(return_value=[{"id": "p1", "name": "P"}]))
    assert await client.find_profile("P") == {"id": "p1", "name": "P"}

    assert await measure._self_heal_profile(None, "", harness.TaskTargets("P", "t")) == ""
    res = SimpleNamespace(data=None, structured_content={"data": {"id": "p1"}})
    assert measure._mcp_result_data(res) == {"data": {"id": "p1"}}


# --- ai_e2e_feedback ------------------------------------------------------


def test_feedback_lines_and_attempt_overflow(harness: Any) -> None:
    fb = _mod("ai_e2e_feedback")
    assert fb._error_message_from_line("{not-json") == ""
    run = harness.ActorRun(tool_calls=[harness.ToolCall("listProfiles", {"a": 1}, result_text="ok")])
    assert fb._summarize_calls(run)[0]["result"] == "ok"

    with_err = harness.ActorRun(raw_lines=[json.dumps({"type": "error", "error": {"message": "boom"}})])
    assert "boom" in fb._no_call_lines(with_err)[0]
    assert "exited code 2" in fb._no_call_lines(harness.ActorRun(exit_code=2, stderr="bad"))[0]

    catalog = frozenset({"listProfiles"})
    many = harness.ActorRun(tool_calls=[harness.ToolCall("listProfiles", {"i": i}) for i in range(6)])
    lines, _shown = fb._actor_lines(many, catalog)
    assert any("... 2 more call(s)" in ln for ln in lines)

    hidden = harness.ActorRun(tool_calls=[harness.ToolCall(f"unknown_{i}", {}, is_error=True) for i in range(6)])
    attempt_lines = fb._attempt_lines(hidden, set(), catalog)
    assert attempt_lines[-1] == "  ATTEMPT : ... 2 more attempt(s)"


# --- ai_e2e_reporting -----------------------------------------------------


def test_reporting_render_write_and_summarize(harness: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    reporting = _mod("ai_e2e_reporting")
    rep = harness.Report(
        started_at=1.0,
        finished_at=2.0,
        profile_id="pid1",
        profile_name="P",
        setup="created via MCP",
        skipped_sections=["analytics"],
        actor_raw_lines=["raw-line"],
    )
    rep.results.append(harness.CheckResult(id="p1", section="profiles", description="ok", status="passed"))
    rep.results.append(
        harness.CheckResult(id="s1", section="lists", description="skip", status="skipped", reason="no data")
    )

    # Stdout report includes the raw actor stream on stderr.
    reporting.write_report(rep, "-")
    captured = capsys.readouterr()
    assert "--- actor event stream ---" in captured.err and "raw-line" in captured.err

    # File report writes the default .actor.jsonl sidecar.
    target = tmp_path / "out" / "report.jsonl"
    reporting.write_report(rep, str(target))
    sidecar = tmp_path / "out" / "report.actor.jsonl"
    assert sidecar.read_text() == "raw-line\n"

    # Explicit actor_log path is honoured.
    explicit = tmp_path / "custom" / "events.jsonl"
    reporting.write_report(rep, str(target), str(explicit))
    assert explicit.exists()

    text = reporting.render_text_report(rep)
    assert "skipped sections: analytics" in text and "setup   : created via MCP" in text
    assert reporting._failed_step_lines(rep) == []

    # Failure-mode grouping covers ok records, plain server errors, unmatched expected calls, and blank lines.
    summary_file = tmp_path / "failures.jsonl"
    rows = [
        {
            "status": "failed",
            "id": "f1",
            "mcp_tool": "getLogs",
            "mcp_response": {"server_calls": [{"ok": True}, {"ok": False, "error": "Internal Server Error"}]},
        },
        {
            "status": "failed",
            "id": "f2",
            "mcp_tool": "t",
            "mcp_response": {"expected_call": {"ok": False, "why": "unmatched text", "expect": {}}},
        },
    ]
    summary_file.write_text("\n" + "\n".join(json.dumps(r) for r in rows) + "\n")
    out = reporting.summarize_reports([str(summary_file)])
    assert "server error: Internal Server Error" in out


async def test_actor_empty_retry_loop_and_spawn_error(
    harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = _mod("ai_e2e_actor")
    cfg = harness.HarnessConfig()
    # A negative retry count skips the attempt loop entirely and returns a fresh run.
    fresh = await actor.run_actor(cfg, "hi", tmp_path, retries=-1)
    assert fresh.ok is False and fresh.command == cfg.render_argv(actor._argv_values(cfg, "hi", tmp_path))

    monkeypatch.setattr(actor.asyncio, "create_subprocess_exec", AsyncMock(side_effect=RuntimeError("boom")))
    run = harness.ActorRun()
    assert await actor._spawn_actor(["bin"], {}, tmp_path, run, 0.0) is None
    assert "failed to spawn actor harness: RuntimeError: boom" in run.error


def test_remaining_helper_edges(harness: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    checklist = _mod("ai_e2e_checklist")
    out: dict[str, list[str]] = {}
    checklist._add_identity(out, "site.example", "id-1")
    checklist._add_identity(out, "site.example", "id-1")
    assert out == {"site.example": ["id-1"]}

    monkeypatch.delenv("NEXTDNS_E2E_PROFILE_NAME", raising=False)
    assert harness.common._resolve_profile_name(None).startswith("TEST_PROFILE_")
    assert harness.common._resolve_profile_name("explicit") == "explicit"

    cfg_mod = _mod("ai_e2e_config")
    cfg = harness.HarnessConfig()
    cfg_mod._apply_config_file(cfg, {"server": {}})
    cfg_mod._apply_config_file(cfg, {"server": "not-a-dict"})

    measure = _mod("ai_e2e_measure")
    client = harness.MeasureClient("sk-test")
    asyncio.run(client.__aexit__())
    with pytest.MonkeyPatch.context() as m:
        m.setattr(measure, "_all_profile_rows", AsyncMock(return_value=[{}]))
        assert asyncio.run(measure._all_profile_ids(harness.MeasureClient("sk-test"))) == {}

    from scripts import validate_schema as vs

    spec = {
        "components": {"schemas": {"A": {"$ref": "#/components/schemas/B"}, "B": {"$ref": "#/components/schemas/A"}}}
    }
    members = [{"type": "string"}, {"$ref": "#/components/schemas/A"}]
    assert vs._member_cycle(spec, {"allOf": members}, ("members", 0)) is not None


def test_count_checks_reject_booleans(harness: Any) -> None:
    """A boolean is not a positive count (WORK-640): ``True > 0`` must not pass."""
    common = harness.common
    assert common._row_has_count({"queries": True}) is False
    assert common._row_has_count({"queries": 1}) is True
    assert common._body_has_count({"queries": True}) is False
    assert common._body_has_count({"total": 2}) is True
