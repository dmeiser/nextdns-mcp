"""Branch-gap tests for the scripts/ modules under the 100% coverage gate.

Each test here closes a specific branch that the module's main test file does
not reach: unusual argument shapes, dispatch-table misses, and the error
classifications the happy-path tests never exercise.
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
from mcp.types import TextContent

from scripts import (
    ai_e2e_actor,
    ai_e2e_cli,
    ai_e2e_config,
    ai_e2e_verify,
    container_e2e_config,
    container_e2e_phases,
    container_e2e_transport,
    container_e2e_validation,
    run_container_e2e,
    validate_schema,
)

# --- ai_e2e_actor ---------------------------------------------------------


def test_parse_event_line_and_stream_error_notes() -> None:
    assert ai_e2e_actor._parse_event_line(None) is None
    assert ai_e2e_actor._parse_event_line("   ") is None
    assert ai_e2e_actor._parse_event_line("{bad") is None
    assert ai_e2e_actor._parse_event_line("[1]") is None
    assert ai_e2e_actor._parse_event_line('{"type": "x"}') == {"type": "x"}

    capture = ai_e2e_actor._StreamCapture()
    capture.note_stderr_error(ValueError("boom"))
    capture.note_stderr_error(ValueError("later"))
    assert capture.stderr_error == "actor stderr stream failed: ValueError: boom"


async def test_reap_timeout_and_stream_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    real_wait_for = asyncio.wait_for

    class _Proc:
        pid = 1
        stdout = None
        stderr = None
        returncode = 0

        def wait(self) -> Any:
            fut: asyncio.Future[int] = asyncio.get_running_loop().create_future()
            fut.set_result(0)
            return fut

        def kill(self) -> None:
            return None

    monkeypatch.setattr("scripts.ai_e2e_actor.asyncio.wait_for", AsyncMock(side_effect=TimeoutError("reap timed out")))
    await ai_e2e_actor._reap_killed_process(_Proc())  # type: ignore[arg-type]

    # Cancellation arriving while the post-exit drains are still gathering.
    killed: list[int] = []
    calls = {"n": 0}

    async def _wait_for(aw: Any, timeout: float | None = None) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise asyncio.CancelledError
        return await real_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(ai_e2e_actor, "_kill_process_group", lambda proc: killed.append(proc.pid))
    monkeypatch.setattr("scripts.ai_e2e_actor.asyncio.wait_for", _wait_for)
    with pytest.raises(asyncio.CancelledError):
        await ai_e2e_actor._collect_streams(_Proc(), timeout_s=5.0)  # type: ignore[arg-type]
    assert killed == [1]


# --- ai_e2e_config --------------------------------------------------------


def test_api_base_or_empty_and_run_env_journaling() -> None:
    assert ai_e2e_config.get_api_base_or_empty({"NEXTDNS_API_BASE": "not-a-url"}) == ""
    assert (
        ai_e2e_config.get_api_base_or_empty({"NEXTDNS_API_BASE": "https://api.nextdns.io"}) == "https://api.nextdns.io"
    )

    cfg = ai_e2e_config.HarnessConfig()
    cfg.run_env_writes = None
    ai_e2e_config._journal_set(cfg, "NEXTDNS_PROTECT_PROFILES", "a")
    assert cfg.run_env_writes is None

    cfg.run_env_writes = {}
    ai_e2e_config._journal_set(cfg, "K", "first")
    ai_e2e_config._journal_set(cfg, "K", "second")
    assert cfg.run_env_writes["K"].value == "second" and cfg.run_env_writes["K"].overwritten

    env = {"K": "changed-by-caller"}
    ai_e2e_config._revert_run_overwrite(env, "K", cfg.run_env_writes["K"])
    assert env["K"] == "changed-by-caller"
    env2 = {"K": "second"}
    ai_e2e_config._revert_run_overwrite(env2, "K", cfg.run_env_writes["K"])
    assert "K" not in env2


# --- ai_e2e_verify: every family's unknown-verifier branch -----------------


async def test_unknown_verifier_reaches_every_family() -> None:

    bad_step = SimpleNamespace(verify="not-a-verifier", id="x", section="profiles", expect={})
    results = [
        await family(None, None, "pid1", bad_step, {"spec": {"path": "/x"}})
        for family in (
            ai_e2e_verify._verify_profile_steps,
            ai_e2e_verify._verify_settings_steps,
            ai_e2e_verify._verify_list_steps,
            ai_e2e_verify._verify_rewrite_steps,
            ai_e2e_verify._verify_log_steps,
        )
    ]
    assert all(status == "failed" for status, *_ in results)
    assert all("unknown verifier" in error for _s, error, *_ in results)


# --- validate_schema ------------------------------------------------------


def test_member_cycle_and_candidate_schema_lookups() -> None:
    spec: dict[str, Any] = {"components": {"schemas": {"A": {"allOf": [{"$ref": "#/components/schemas/A"}]}}}}
    schema = {"allOf": [{"$ref": "#/components/schemas/A"}]}
    assert validate_schema._member_cycle(spec, schema, ()) is not None

    assert validate_schema._candidate_schemas("search_tools", spec) == []
    assert validate_schema._candidate_schemas("noSuchTool", spec) == []
    status, errors = validate_schema.validate_tool_response("noSuchTool", {"a": 1}, spec)
    assert status == "SKIPPED" and "No schemas found" in errors[0]


# --- container_e2e_transport ----------------------------------------------


async def test_endpoint_polling_and_rate_limit_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Resp:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    class _Client:
        def __init__(self, results: list[Any]) -> None:
            self._results = results
            self.calls = 0

        async def get(self, url: str) -> Any:
            self.calls += 1
            outcome = self._results.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("scripts.container_e2e_transport.asyncio.sleep", _sleep)

    client = _Client([ConnectionError("refused"), _Resp(400)])
    assert await container_e2e_transport._poll_endpoint(client, "http://x/mcp", max_attempts=3) is True  # type: ignore[arg-type]
    assert sleeps == [1.0]

    client = _Client([_Resp(404), _Resp(500)])
    assert await container_e2e_transport._poll_endpoint(client, "http://x/mcp", max_attempts=2) is False  # type: ignore[arg-type]

    pacing = container_e2e_transport.PaceController(
        container_e2e_config.PacingConfig(rate_limit_backoff=(0.0,), rate_limit_wait_budget_seconds=0.0)
    )
    content = container_e2e_validation.ResponseContent(parsed={"status_code": 429, "upstream_code": "rateLimit"})
    assert await pacing.retry_if_rate_limited("listProfiles", content, 1, 3) is False
    assert pacing._rate_limit_wait_spent == 0.0


async def test_call_with_retries_recovers_from_rate_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    class _Session:
        def __init__(self) -> None:
            self.n = 0

        async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:

            self.n += 1
            if self.n == 1:
                return SimpleNamespace(
                    isError=True, content=[TextContent(type="text", text='{"status_code": 429}', annotations=None)]
                )
            return SimpleNamespace(
                isError=False, content=[TextContent(type="text", text='{"ok": true}', annotations=None)]
            )

    monkeypatch.setattr("scripts.container_e2e_transport.asyncio.sleep", AsyncMock(return_value=None))
    pacing = container_e2e_transport.PaceController(container_e2e_config.PacingConfig(rate_limit_backoff=(0.0,)))
    executor = container_e2e_transport.ToolExecutor({}, tmp_path / "report.jsonl", pacing)
    duration, last_error, _result, content = await executor._call_with_retries(
        _Session(),  # type: ignore[arg-type]
        "listProfiles",
        {},
        max_retries=3,
        retry_delay=0.0,
    )
    assert last_error == "" and content.parsed == {"ok": True} and duration >= 0


# --- container_e2e_validation ---------------------------------------------


def test_response_content_and_schema_lookup_edges() -> None:

    blocks = [
        SimpleNamespace(type="image"),
        SimpleNamespace(type="unknown"),
        TextContent(type="text", text='{"ok": true}', annotations=None),
    ]
    content = container_e2e_validation.parse_response_content(SimpleNamespace(content=blocks))
    assert content.has_image and content.parsed == {"ok": True}

    assert container_e2e_validation.has_chart_content(None, container_e2e_validation.ResponseContent(has_image=True))
    assert not container_e2e_validation.has_chart_content(
        None, container_e2e_validation.ResponseContent(), container_e2e_validation.PREFAB_UI_TOOL
    )

    class _CamelTool:
        input_schema = None
        inputSchema = {"type": "object"}

    assert container_e2e_validation._input_schema(_CamelTool()) == {"type": "object"}
    assert container_e2e_validation._first_profile_id({"data": []}) == ""
    assert container_e2e_validation._first_profile_id("not-a-dict") == ""


# --- container_e2e_phases -------------------------------------------------


class _PhaseRunner:
    def __init__(self, tmp_path: Path) -> None:
        self.artifacts_dir = tmp_path
        self.variant = "slim"
        self.plot_profile = ""
        self.allow_live_writes = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._outcomes: list[Any] = []

    async def execute_call(self, session: Any, tool: str, args: dict[str, Any], **kw: Any) -> tuple[bool, Any]:
        self.calls.append((tool, args))
        outcome = self._outcomes.pop(0) if self._outcomes else (True, {})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome  # type: ignore[no-any-return]

    def record_skip(self, tool: str, reason: str) -> None:
        self.calls.append((tool, {"skip": reason}))


async def test_phase_helpers_verdict_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _PhaseRunner(tmp_path)

    runner._outcomes = [(True, {"data": []})]
    assert await container_e2e_phases._fetch_existing_profile(runner, None) == ""  # type: ignore[arg-type]

    runner._outcomes = []
    await container_e2e_phases.run_plot_sweep(runner, None, "")  # type: ignore[arg-type]
    await container_e2e_phases.run_dashboard_sweep(runner, None, "")  # type: ignore[arg-type]
    assert any("skip" in args for _t, args in runner.calls)

    runner._outcomes = [(True, {"data": {"dnssec": True}}), (False, {"status_code": 500, "error": "boom"})]
    assert await container_e2e_phases._get_security_settings(runner, None, "pid") == {"dnssec": True}  # type: ignore[arg-type]
    ok, detail = await container_e2e_phases._patch_security_key(runner, None, "pid", "dnssec", True)  # type: ignore[arg-type]
    assert ok is False and detail == "HTTP 500: boom"

    runner._outcomes = [(True, {"dnssec": True})]
    assert await container_e2e_phases._verdict_after_patch(runner, None, "pid", "dnssec") == "ACCEPTED"  # type: ignore[arg-type]
    runner._outcomes = [(True, {"other": False})]
    assert "absent" in await container_e2e_phases._verdict_after_patch(runner, None, "pid", "dnssec")  # type: ignore[arg-type]
    runner._outcomes = [(True, {"dnssec": False})]
    assert "unchanged" in await container_e2e_phases._verdict_after_patch(runner, None, "pid", "dnssec")  # type: ignore[arg-type]
    runner._outcomes = [(False, None)]
    assert await container_e2e_phases._verdict_after_patch(runner, None, "pid", "dnssec") == "ERROR-RE-READ"  # type: ignore[arg-type]

    runner._outcomes = [(False, None)]
    assert await container_e2e_phases._verify_one_toggle(runner, None, "pid", "dnssec") == "ERROR-READ"  # type: ignore[arg-type]

    monkeypatch.setattr(container_e2e_phases, "SECURITY_TOGGLE_KEYS", ["dnssec"])
    # _verify_one_toggle: read, patch-fails, restore. Three execute_call outcomes.
    runner._outcomes = [(True, {"data": {"dnssec": False}}), (False, {"status_code": 500, "error": "no"}), (True, {})]
    await container_e2e_phases.verify_security_toggles(runner, None, "pid")  # type: ignore[arg-type]
    verdict_file = tmp_path / "security_toggles_slim.json"
    assert json.loads(verdict_file.read_text(encoding="utf-8")) == {"dnssec": "REJECTED (HTTP 500: no)"}

    (tmp_path / "test_profile_id.txt").write_text("pid1", encoding="utf-8")
    await container_e2e_phases.cleanup_profile(runner, "")  # type: ignore[arg-type]
    await container_e2e_phases.cleanup_profile(runner, "pid1")  # type: ignore[arg-type]
    assert not (tmp_path / "test_profile_id.txt").exists()


# --- run_container_e2e ----------------------------------------------------


def test_runner_spec_missing_and_call_failure_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_container_e2e, "SPEC_PATH", tmp_path / "absent-openapi.yaml")
    config = run_container_e2e.RunnerConfig(
        target=run_container_e2e.ContainerTarget(
            endpoint="http://127.0.0.1:8000/mcp", variant="slim", artifacts_dir=tmp_path
        )
    )
    runner = run_container_e2e.ContainerE2ERunner(config)
    assert runner.spec == {} and runner.expected_tools == []

    monkeypatch.setattr(runner.executor, "_call_failure", lambda result, tool, content: ("FAILED", None))
    assert runner._call_failure({"isError": True}, "listProfiles") == ("FAILED", None)


async def test_runner_exit_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = run_container_e2e.RunnerConfig(
        target=run_container_e2e.ContainerTarget(
            endpoint="http://127.0.0.1:8000/mcp", variant="slim", artifacts_dir=tmp_path
        )
    )
    runner = run_container_e2e.ContainerE2ERunner(config)

    monkeypatch.setattr(runner, "check_health", AsyncMock(return_value=False))
    assert await runner._run_health_only() == 1
    monkeypatch.setattr(runner, "check_health", AsyncMock(return_value=True))
    assert await runner._run_health_only() == 0

    monkeypatch.setattr(runner, "_log_summary", lambda: None)
    runner.stats.failed = 1
    assert runner._finish() == 1
    runner.stats.failed = 0
    runner.stats.skipped = 2
    assert runner._finish() == 1
    runner.stats.skipped = 0
    assert runner._finish() == 0

    monkeypatch.setattr(run_container_e2e, "uncovered_write_operations", lambda: ["someWrite"])
    assert await runner._run_suite_mode() == 1

    runner.mode = object()  # type: ignore[assignment]
    with pytest.raises(ValueError, match="Unsupported run mode"):
        await runner._run_mode()


def test_main_delegates_to_the_async_run(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    class _Runner:
        def __init__(self, config: Any) -> None:
            seen.append(config)

        async def run(self) -> int:
            return 7

    monkeypatch.setattr(run_container_e2e, "ContainerE2ERunner", _Runner)
    assert run_container_e2e.main(["--health-only"]) == 7
    assert seen[0].mode == run_container_e2e.RunMode.HEALTH_ONLY


# --- remaining single-branch gaps -----------------------------------------


def test_cli_dotenv_file_argument(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded: list[tuple[Path, bool]] = []
    monkeypatch.setattr(ai_e2e_cli, "load_dotenv", lambda path, override: loaded.append((Path(path), bool(override))))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    env_file = tmp_path / "custom.env"
    ai_e2e_cli._load_dotenv_file(SimpleNamespace(env_file=str(env_file)))
    assert (env_file, True) in loaded
    assert (tmp_path / ".env", False) in loaded


def test_stderr_capture_note_is_deduplicated() -> None:

    run_mod = importlib.import_module("scripts.ai_e2e_run")
    state = SimpleNamespace(report=SimpleNamespace(notes=[]))
    run_mod._note_stderr_error(state, "first")
    run_mod._note_stderr_error(state, "second")
    assert len(state.report.notes) == 1


async def test_suite_write_phase_and_content_shortcut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = run_container_e2e.RunnerConfig(
        target=run_container_e2e.ContainerTarget(
            endpoint="http://127.0.0.1:8000/mcp", variant="slim", artifacts_dir=tmp_path
        ),
        allow_live_writes=True,
    )
    runner = run_container_e2e.ContainerE2ERunner(config)
    for name in (
        "_run_read_checks",
        "_run_plot_sweep",
        "_run_dashboard_sweep",
        "_run_write_checks",
    ):
        monkeypatch.setattr(runner, name, AsyncMock(return_value=None))
    monkeypatch.setattr(runner, "_preflight", AsyncMock(return_value=True))
    monkeypatch.setattr(runner, "_provision_profile", AsyncMock(return_value="pid1"))
    monkeypatch.setattr(container_e2e_phases, "verify_security_toggles", AsyncMock(return_value=None))
    assert await runner._run_suite(None) == 0  # type: ignore[arg-type]

    content = container_e2e_validation.ResponseContent(parsed={"ok": True})
    monkeypatch.setattr(runner.executor, "_call_failure", lambda result, tool, c: ("FAILED", c))
    assert runner._call_failure({}, "listProfiles", content) == ("FAILED", content)


async def test_rate_limit_loop_exhausts_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    class _Session:
        async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
            return SimpleNamespace(
                isError=True, content=[TextContent(type="text", text='{"status_code": 429}', annotations=None)]
            )

    monkeypatch.setattr("scripts.container_e2e_transport.asyncio.sleep", AsyncMock(return_value=None))
    pacing = container_e2e_transport.PaceController(container_e2e_config.PacingConfig(rate_limit_backoff=(0.0,)))
    executor = container_e2e_transport.ToolExecutor({}, tmp_path / "report.jsonl", pacing)
    _duration, last_error, _result, content = await executor._call_with_retries(
        _Session(),  # type: ignore[arg-type]
        "listProfiles",
        {},
        max_retries=0,
        retry_delay=0.0,
    )
    assert last_error == "" and content.parsed is None and content.text == ""


async def test_toggle_verdicts_cover_accepted_and_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _PhaseRunner(tmp_path)
    monkeypatch.setattr(container_e2e_phases, "SECURITY_TOGGLE_KEYS", ["accepted_key", "rejected_key"])
    # accepted_key: read, patch ok, re-GET ok, restore.
    # rejected_key: read, patch ok, re-GET unchanged, restore.
    runner._outcomes = [
        (True, {"data": {}}),
        (True, {}),
        (True, {"accepted_key": True}),
        (True, {}),
        (True, {"data": {}}),
        (True, {}),
        (True, {"rejected_key": False}),
        (True, {}),
    ]
    await container_e2e_phases.verify_security_toggles(runner, None, "pid")  # type: ignore[arg-type]
    verdicts = json.loads((tmp_path / "security_toggles_slim.json").read_text(encoding="utf-8"))
    assert verdicts == {
        "accepted_key": "ACCEPTED",
        "rejected_key": "REJECTED-SILENT (key unchanged at False after re-GET)",
    }

    runner._outcomes = [(False, "not-a-dict")]
    ok, detail = await container_e2e_phases._patch_security_key(runner, None, "pid", "k", False)  # type: ignore[arg-type]
    assert ok is False and detail == ""
