"""Unit tests for the container E2E runner script.

Covers tool/operation coverage, call execution and rate-limit handling,
the documented write/read check sequences, and preflight behaviour. Health
endpoint checks live in ``test_run_container_e2e_health.py`` and the
generative-UI checks in ``test_run_container_e2e_generative_ui.py``.
"""

import asyncio
import json
import os
import re
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import TextContent, Tool

from scripts import ai_e2e_common, validate_schema
from scripts.run_container_e2e import (
    SPEC_PATH,
    WRITE_CASES,
    ContainerE2ERunner,
    ContainerTarget,
    PacingConfig,
    RunMode,
    RunnerConfig,
    expected_tools,
    parse_args,
)


def _make_config(
    tmp_path: Path,
    *,
    mode: RunMode = RunMode.SUITE,
    allow_live_writes: bool = False,
    plot_profile: str = "",
    pacing: PacingConfig | None = None,
) -> RunnerConfig:
    """Build a grouped RunnerConfig with pacing off for deterministic tests."""
    return RunnerConfig(
        target=ContainerTarget(endpoint="http://127.0.0.1:8000/mcp", variant="slim", artifacts_dir=tmp_path),
        mode=mode,
        allow_live_writes=allow_live_writes,
        plot_profile=plot_profile,
        pacing=pacing or PacingConfig(rate_limit_backoff=(0.0,), read_delay=0.0, write_delay=0.0, phase_cooldown=0.0),
    )


@pytest.fixture
def runner(tmp_path: Path) -> ContainerE2ERunner:
    """Create a runner instance with a temporary artifacts directory.

    Pacing is off and the rate-limit table is zero-delay: these tests assert
    behaviour, not elapsed time, and a suite of ~127 calls must not spend
    minutes waiting for a wall clock it is not testing.
    """
    return ContainerE2ERunner(_make_config(tmp_path))


def test_expected_tools_match_registered_and_schema_tools():
    """The E2E expectation, the server's published catalog, and the spec name one set (issue #271).

    The list is derived from the document instead of typed out beside it, so what needs
    checking is that the three agree: the document the container is built from, the
    catalog the server publishes from it, and the list the container is graded against.
    """
    from nextdns_mcp.server import published_tool_names
    from scripts.validate_schema import assert_operation_coverage, load_openapi_spec, spec_operations

    spec = load_openapi_spec(str(SPEC_PATH))

    expected = expected_tools(spec)
    assert set(expected) == set(published_tool_names())
    assert_operation_coverage(spec, published_tool_names())
    assert set(spec_operations(spec)) - set(expected) == {"streamLogs"}


def test_expected_tools_are_derived_at_runner_construction_not_import(tmp_path: Path, monkeypatch):
    """The expected catalog is computed from the spec the runner actually loads."""
    spec_file = tmp_path / "one-read.yaml"
    spec_file.write_text(
        "paths:\n  /profiles/{profile_id}/logs:\n    get:\n      operationId: getLogs\n"
        "      responses:\n        '200':\n          content:\n            application/json:\n"
        "              schema:\n                type: object\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("scripts.run_container_e2e.SPEC_PATH", spec_file)
    monkeypatch.setattr("scripts.run_container_e2e.expected_tools", lambda _spec: ["getLogs"])
    runner = ContainerE2ERunner(_make_config(tmp_path))
    assert runner.expected_tools == ["getLogs"]


def test_operation_coverage_fails_when_the_container_lacks_an_operation():
    """A stale image is drift, and it has to fail loudly rather than skip quietly."""
    from scripts.validate_schema import assert_operation_coverage, load_openapi_spec

    spec = load_openapi_spec(str(SPEC_PATH))
    stale = [tool for tool in expected_tools(spec) if tool != "getLogsSettings"]

    with pytest.raises(ValueError, match="spec operations published as no tool.*getLogsSettings"):
        assert_operation_coverage(spec, stale)


def test_operation_coverage_fails_on_a_tool_the_spec_does_not_describe():
    """The grouped tool names are exactly what this surface no longer has.

    A container that still advertises `manageLists` would pass a check written against
    the old surface; here it fails, because no operation in the document is called that.
    """
    from scripts.validate_schema import assert_operation_coverage, load_openapi_spec

    spec = load_openapi_spec(str(SPEC_PATH))

    with pytest.raises(ValueError, match="published tools that name no operation.*manageLists"):
        assert_operation_coverage(spec, [*expected_tools(spec), "manageLists"])


def test_read_arguments_come_from_the_served_schema(runner: ContainerE2ERunner):
    """The read sweep asks the server what a call needs, and refuses to guess the rest.

    A required argument with no value to send is reported as unfilled rather than
    invented: the run then says which endpoint it could not call, instead of sending
    something the endpoint never asked for and reporting on the answer to that.
    """
    runner.tool_schemas = {
        "getLogs": {"required": ["profile_id", "from"]},
        "getAnalyticsDestinations": {"required": ["profile_id", "from", "type"]},
        "listProfiles": {"required": []},
        "getAnOperationNobodyPlannedFor": {"required": ["widget"]},
    }

    assert runner._read_arguments("getLogs", "abc123") == ({"profile_id": "abc123", "from": "-1d"}, [])
    assert runner._read_arguments("getAnalyticsDestinations", "abc123") == (
        {"profile_id": "abc123", "from": "-1d", "type": "countries"},
        [],
    )
    assert runner._read_arguments("listProfiles", "abc123") == ({}, [])

    arguments, unfilled = runner._read_arguments("getAnOperationNobodyPlannedFor", "abc123")
    assert arguments == {}
    assert unfilled == ["widget"]


def test_record_result(runner: ContainerE2ERunner, tmp_path: Path):
    """Test that record_result appends valid JSON lines."""
    runner.record_result(
        tool="listProfiles",
        status="OK",
        schema_status="VALID",
        schema_error="",
        args="",
        duration=0.5,
    )

    report_lines = runner.report_file.read_text(encoding="utf-8").strip().split("\n")
    assert len(report_lines) == 1
    data = json.loads(report_lines[0])
    assert data["tool"] == "listProfiles"
    assert data["status"] == "OK"
    assert data["schema_validation"] == "VALID"
    assert data["args"] == ""
    assert data["duration"] == "0.50s"


def test_record_skip(runner: ContainerE2ERunner):
    """Test that record_skip appends skip lines and updates skipped count."""
    runner.record_skip(tool="plotAnalytics", reason="No profile")
    assert runner.skipped_count == 1

    report_lines = runner.report_file.read_text(encoding="utf-8").strip().split("\n")
    assert len(report_lines) == 1
    data = json.loads(report_lines[0])
    assert data["tool"] == "plotAnalytics"
    assert data["status"] == "SKIPPED"
    assert data["reason"] == "No profile"


@pytest.mark.asyncio
async def test_execute_call_success(runner: ContainerE2ERunner):
    """Test successful tool call with JSON response."""
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.is_error = False
    mock_result.content = [TextContent(type="text", text='{"data":[{"id":"p123","name":"Test"}]}')]
    session.call_tool.return_value = mock_result

    ok, res = await runner.execute_call(session, "listProfiles", {})

    assert ok is True
    assert res == {"data": [{"id": "p123", "name": "Test"}]}
    assert runner.executed_count == 1
    assert runner.failed_count == 0


@pytest.mark.asyncio
async def test_execute_call_decodes_a_tool_result_once(runner: ContainerE2ERunner, monkeypatch):
    """One tools/call answer is parsed once, not once per retry/failure/success path.

    The call path read the same result in the 429 retry probe, the failure
    classifier, and the success recorder, so every one of the suite's ~127 calls
    paid for the same decode three times. This counts the decodes: the suite's
    behaviour is unchanged, the work per call is not.
    """
    real_loads = json.loads
    decoded: list[str] = []

    def _counting_loads(text, *args, **kwargs):
        decoded.append(str(text)[:40])
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr("scripts.container_e2e_validation.json.loads", _counting_loads)

    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.is_error = False
    mock_result.content = [TextContent(type="text", text='{"data":[{"id":"p123","name":"Test"}]}')]
    session.call_tool.return_value = mock_result

    ok, res = await runner.execute_call(session, "listProfiles", {})

    assert ok is True
    assert res == {"data": [{"id": "p123", "name": "Test"}]}
    assert decoded == ['{"data":[{"id":"p123","name":"Test"}]}']


@pytest.mark.asyncio
async def test_execute_call_error_in_json(runner: ContainerE2ERunner):
    """Test tool call returning an error field in JSON payload."""
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.is_error = False
    mock_result.content = [TextContent(type="text", text='{"error":"Profile not found"}')]
    session.call_tool.return_value = mock_result

    ok, _ = await runner.execute_call(session, "getProfile", {"profile_id": "bad"})

    assert ok is False
    assert runner.failed_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error_value", ["", None, 0, [], {}])
async def test_execute_call_error_key_marks_call_failed_even_when_value_is_falsy(
    runner: ContainerE2ERunner, error_value
):
    """The presence of the "error" key decides the verdict, not the value's truthiness.

    This harness exists to spot failures, so a payload carrying an error key with
    a falsy value must still be recorded as FAILED and counted, never as OK.
    """
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.is_error = False
    mock_result.content = [TextContent(type="text", text=json.dumps({"data": "ignored", "error": error_value}))]
    session.call_tool.return_value = mock_result

    ok, _ = await runner.execute_call(session, "getProfile", {"profile_id": "bad"})

    assert ok is False
    assert runner.failed_count == 1
    assert runner.executed_count == 0

    record = json.loads(runner.report_file.read_text(encoding="utf-8").strip())
    assert record["status"] == "FAILED"
    assert "error" in record


@pytest.mark.asyncio
async def test_execute_call_retry_on_exception(runner: ContainerE2ERunner):
    """Test tool call retry on transient exception."""
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.is_error = False
    mock_result.content = [TextContent(type="text", text='{"data":{"id":"p123"}}')]

    session.call_tool.side_effect = [RuntimeError("temporary error"), mock_result]

    ok, _ = await runner.execute_call(session, "getProfile", {"profile_id": "p123"}, max_retries=2, retry_delay=0.01)

    assert ok is True
    assert runner.executed_count == 1
    assert session.call_tool.call_count == 2


@pytest.mark.asyncio
async def test_execute_call_does_not_retry_a_non_idempotent_create_on_exception(runner: ContainerE2ERunner):
    """``retry_on_error=False`` makes a raised exception final for that call.

    A raised exception is indeterminate: the upstream may already have executed
    the create before the transport died, so a blind repeat leaves a second
    profile whose id nothing tracks. The default-retry path above proves
    retryable calls still retry; this proves the opt-out is honored.
    """
    session = AsyncMock()
    session.call_tool.side_effect = RuntimeError("connection reset")

    ok, _ = await runner.execute_call(
        session, "createProfile", {"name": "E2E"}, max_retries=3, retry_delay=0.01, retry_on_error=False
    )

    assert ok is False
    assert session.call_tool.call_count == 1
    assert runner.failed_count == 1


@pytest.mark.asyncio
async def test_create_profile_is_not_retried_after_an_indeterminate_exception(runner: ContainerE2ERunner):
    """#973: createProfile must never be blindly repeated after an exception."""
    from scripts.container_e2e_phases import _create_profile

    session = AsyncMock()
    session.call_tool.side_effect = RuntimeError("connection reset mid-create")

    created = await _create_profile(runner, session)

    assert created == ""
    assert runner._created_profile_id == ""
    assert session.call_tool.call_count == 1


def _tool_result(payload: dict) -> MagicMock:
    """Build a mock MCP tool result carrying a JSON payload, as the server returns it."""
    result = MagicMock()
    result.is_error = False
    result.content = [TextContent(type="text", text=json.dumps(payload))]
    return result


RATE_LIMITED_PAYLOAD = {
    "error": "HTTP error in POST /profiles: Client error '429 Too Many Requests' for url 'https://api.nextdns.io/profiles'",
    "code": "http_error",
    "status_code": 429,
    "upstream_code": "rateLimit",
    "upstream_codes": ["rateLimit"],
}


@pytest.mark.asyncio
async def test_execute_call_retries_a_rate_limit_payload(tmp_path: Path):
    """A 429 arrives as a result, not an exception: it must be waited out, not recorded FAILED."""
    runner = ContainerE2ERunner(_make_config(tmp_path))
    session = AsyncMock()
    session.call_tool.side_effect = [_tool_result(RATE_LIMITED_PAYLOAD), _tool_result({"data": {"id": "p123"}})]

    ok, res = await runner.execute_call(session, "createProfile", {"name": "E2E"}, max_retries=2)

    assert ok is True
    assert res == {"data": {"id": "p123"}}
    assert session.call_tool.call_count == 2
    assert runner.failed_count == 0
    assert runner.executed_count == 1


@pytest.mark.asyncio
async def test_execute_call_fails_honestly_when_the_rate_limit_outlasts_the_attempts(tmp_path: Path):
    """Every attempt 429: the run fails with the upstream message instead of looping forever."""
    runner = ContainerE2ERunner(_make_config(tmp_path))
    session = AsyncMock()
    session.call_tool.return_value = _tool_result(RATE_LIMITED_PAYLOAD)

    ok, _ = await runner.execute_call(session, "createProfile", {"name": "E2E"}, max_retries=3)

    assert ok is False
    assert session.call_tool.call_count == 3
    assert runner.failed_count == 1
    record = json.loads(runner.report_file.read_text(encoding="utf-8").strip())
    assert record["status"] == "FAILED"
    assert "429 Too Many Requests" in record["error"]


def test_rate_limit_payload_is_recognised_by_status_or_upstream_code(runner: ContainerE2ERunner):
    """Either signal marks the payload: the status alone, or the upstream code alone."""
    assert runner._is_rate_limited(RATE_LIMITED_PAYLOAD) is True
    assert runner._is_rate_limited({"status_code": 429}) is True
    assert runner._is_rate_limited({"upstream_code": "rateLimit"}) is True
    assert runner._is_rate_limited({"status_code": 400, "upstream_code": "invalid"}) is False
    assert runner._is_rate_limited(None) is False


def test_rate_limit_delay_honours_an_advertised_retry_after(runner: ContainerE2ERunner):
    """An advertised retry_after wins over the table; the table holds its last entry."""
    assert runner._rate_limit_delay({"retry_after": 7}, attempt=1) == 7.0
    assert runner._rate_limit_delay({"retry_after": 0}, attempt=1) == 0.0
    assert runner._rate_limit_delay({}, attempt=99) == 0.0


def test_rate_limit_delay_walks_the_backoff_table_and_holds_its_last_entry(tmp_path: Path):
    """Attempt 1 gets the first delay, and attempts past the table get the last one."""
    runner = ContainerE2ERunner(
        _make_config(tmp_path, pacing=PacingConfig(rate_limit_backoff=(5.0, 10.0), read_delay=0.0))
    )
    assert runner._rate_limit_delay({}, attempt=1) == 5.0
    assert runner._rate_limit_delay({}, attempt=2) == 10.0
    assert runner._rate_limit_delay({}, attempt=9) == 10.0


def test_rate_limit_delay_honours_an_upstream_rate_limit_reset(runner: ContainerE2ERunner):
    """A future ``X-RateLimit-Reset`` epoch wins when it is later than ``retry_after``.

    NextDNS advertises both dialects at once, and the reset window is the one
    the account is actually throttled for, so the delay is the longer wait.
    """
    import time

    future = time.time() + 45.0
    delay = runner._rate_limit_delay({"retry_after": 15, "rate_limit_reset": str(future)}, attempt=1)
    assert 43.0 <= delay <= 45.0


def test_rate_limit_delay_ignores_a_past_or_unparseable_rate_limit_reset(runner: ContainerE2ERunner):
    """A reset that already passed or is not a number falls back to the table."""
    import time

    assert runner._rate_limit_delay({"rate_limit_reset": str(time.time() - 10)}, attempt=1) == 0.0
    assert runner._rate_limit_delay({"rate_limit_reset": "not-a-number"}, attempt=1) == 0.0
    assert runner._rate_limit_delay({"rate_limit_reset": True}, attempt=1) == 0.0
    assert runner._rate_limit_delay({"rate_limit_reset": 10**400}, attempt=1) == 0.0
    assert runner._rate_limit_delay({"retry_after": True}, attempt=1) == 0.0


def test_rate_limit_delay_caps_an_extreme_advertised_retry_after(runner: ContainerE2ERunner):
    """An absurd Retry-After is a stall, not a hint: the delay is capped.

    While a retry sleeps the queued ``nextdns-live-api`` group holds behind
    this run, so an uncapped advertised delay (hours or days) would freeze
    every suite queued behind it, not just this one.
    """
    from scripts.run_container_e2e import MAX_ADVERTISED_RETRY_AFTER_SECONDS

    assert MAX_ADVERTISED_RETRY_AFTER_SECONDS == 600.0
    assert runner._rate_limit_delay({"retry_after": 3600}, attempt=1) == MAX_ADVERTISED_RETRY_AFTER_SECONDS
    assert runner._rate_limit_delay({"retry_after": 600}, attempt=1) == 600.0
    assert runner._rate_limit_delay({"retry_after": 600.001}, attempt=1) == MAX_ADVERTISED_RETRY_AFTER_SECONDS


def test_rate_limit_delay_is_clamped_to_the_suite_wide_wait_budget(tmp_path: Path):
    """429 waits share one suite budget, not a fresh ladder per tool call."""
    r = ContainerE2ERunner(
        _make_config(
            tmp_path,
            pacing=PacingConfig(
                rate_limit_backoff=(90.0,),
                rate_limit_wait_budget_seconds=30.0,
                read_delay=0.0,
            ),
        )
    )
    assert r._rate_limit_delay({}, attempt=1) == 30.0
    r.pacing._rate_limit_wait_spent = 30.0
    assert r._rate_limit_delay({}, attempt=1) == 0.0


@pytest.mark.asyncio
async def test_retry_stops_when_the_suite_wait_budget_is_exhausted(tmp_path: Path, monkeypatch):
    """A throttled call fails fast once the suite-wide 429 budget is spent."""
    from mcp.types import TextContent

    sleep_calls: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    r = ContainerE2ERunner(
        _make_config(
            tmp_path,
            pacing=PacingConfig(
                rate_limit_backoff=(30.0,),
                rate_limit_wait_budget_seconds=30.0,
                read_delay=0.0,
            ),
        )
    )
    session = AsyncMock()

    class _Result:
        def __init__(self, payload: dict) -> None:
            self.is_error = False
            self.content = [TextContent(type="text", text=json.dumps(payload))]

    limited = {"error": "rate limited", "status_code": 429, "upstream_code": "rateLimit"}
    session.call_tool.side_effect = [_Result(limited), _Result(limited)]
    ok, _ = await r.execute_call(session, "updatePrivacySettings", {"profile_id": "p1"}, max_retries=2)
    assert ok is False
    assert sleep_calls == [30.0]


@pytest.mark.parametrize(
    "payload",
    [
        {"retry_after": float("inf")},
        {"retry_after": float("nan")},
        {"rate_limit_reset": "inf"},
        {"rate_limit_reset": float("nan")},
    ],
)
def test_non_finite_advertised_limits_fall_back_to_the_backoff_table(runner: ContainerE2ERunner, payload: dict):
    """A bogus header is rejected, not clamped into a maximum-length stall.

    The producer (``src/nextdns_mcp/errors/rate_limit.py``) already rejects
    non-finite values with ``math.isfinite``; the reader has to mirror that or
    an ``inf`` becomes a 600-second hold on the repo-wide queue. The fixture's
    table is ``(0.0,)``, so any non-zero answer here means the payload won.
    """
    assert runner._rate_limit_delay(payload, attempt=1) == 0.0


@pytest.mark.asyncio
async def test_teardown_delete_gets_a_fresh_429_wait_budget(tmp_path: Path, monkeypatch):
    """A suite that spent the 429 budget must not leave deleteProfile with no wait."""
    from scripts import container_e2e_phases as phases

    sleep_calls: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    r = ContainerE2ERunner(
        _make_config(
            tmp_path,
            pacing=PacingConfig(
                rate_limit_backoff=(30.0,),
                rate_limit_wait_budget_seconds=30.0,
                read_delay=0.0,
            ),
        )
    )
    r.pacing._rate_limit_wait_spent = 30.0  # the suite already spent the whole budget

    session = AsyncMock()
    session.call_tool.side_effect = [_tool_result(RATE_LIMITED_PAYLOAD), _tool_result({"id": "p1"})]

    @asynccontextmanager
    async def _fake_open_session():
        yield session

    monkeypatch.setattr(r, "_open_session", _fake_open_session)
    await phases.cleanup_profile(r, "p1")

    assert session.call_tool.call_count == 2
    assert 30.0 in sleep_calls


@pytest.mark.asyncio
async def test_teardown_delete_gets_more_attempts_than_a_normal_call(tmp_path: Path, monkeypatch):
    """Teardown outlasts a throttle window by one attempt more than a suite call."""
    from scripts import container_e2e_phases as phases
    from scripts.run_container_e2e import DEFAULT_MAX_RETRIES

    async def _no_sleep(_secs: float) -> None:
        return

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    r = ContainerE2ERunner(
        _make_config(
            tmp_path,
            pacing=PacingConfig(
                rate_limit_backoff=(0.0,),
                rate_limit_wait_budget_seconds=1e9,
                read_delay=0.0,
            ),
        )
    )
    session = AsyncMock()
    session.call_tool.return_value = _tool_result(RATE_LIMITED_PAYLOAD)

    @asynccontextmanager
    async def _fake_open_session():
        yield session

    monkeypatch.setattr(r, "_open_session", _fake_open_session)
    await phases.cleanup_profile(r, "p1")

    assert session.call_tool.call_count == DEFAULT_MAX_RETRIES + 1


def test_generative_ui_tool_names_come_from_the_server_catalog():
    """The script's generative-UI names are the server's, not a second copy."""
    from nextdns_mcp import server as mcp_server
    from scripts import run_container_e2e as e2e

    assert e2e.GENERATIVE_UI_TOOLS == mcp_server.generative_ui_tool_names()
    assert e2e.GENERATIVE_UI_CONTENT_TOOLS == mcp_server.generative_ui_content_tool_names()
    assert e2e.GENERATIVE_UI_DATA_TOOLS == mcp_server.generative_ui_data_tool_names()
    assert e2e.PREFAB_UI_TOOL in mcp_server.generative_ui_content_tool_names()


@pytest.mark.asyncio
async def test_execute_call_plot_prefab_content(runner: ContainerE2ERunner):
    """Test plotAnalytics returns interactive Prefab UI content."""
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.is_error = False
    mock_result.content = [TextContent(type="text", text="NextDNS Analytics: status")]
    mock_result.structured_content = {"$prefab": {"version": "0.3"}, "view": {}}
    session.call_tool.return_value = mock_result

    ok, _ = await runner.execute_call(session, "plotAnalytics", {"metric": "status"})

    assert ok is True
    assert runner.executed_count == 1


@pytest.mark.asyncio
async def test_check_endpoint_readiness_success(runner: ContainerE2ERunner):
    """Test endpoint readiness check succeeding."""
    mock_resp = MagicMock()
    mock_resp.status_code = 400

    with patch("httpx.AsyncClient.get", return_value=mock_resp):
        ready = await runner.check_endpoint_readiness(max_attempts=1)
        assert ready is True


@pytest.mark.asyncio
async def test_check_endpoint_readiness_failure(runner: ContainerE2ERunner):
    """Test endpoint readiness check failing."""
    with patch("httpx.AsyncClient.get", side_effect=RuntimeError("connection refused")):
        ready = await runner.check_endpoint_readiness(max_attempts=1)
        assert ready is False


@pytest.mark.asyncio
async def test_run_preflight_fails_on_missing_tools(runner: ContainerE2ERunner):
    """Test that runner fails preflight when tools are missing."""
    mock_tools_res = MagicMock()
    mock_tools_res.tools = [Tool(name="dohLookup", description="", input_schema={})]

    mock_session = AsyncMock()
    mock_session.list_tools.return_value = mock_tools_res

    mock_read = AsyncMock()
    mock_write = AsyncMock()

    with (
        patch.object(runner, "check_endpoint_readiness", return_value=True),
        patch.object(runner, "check_health", return_value=True),
        patch("scripts.container_e2e_transport.streamable_http_client") as mock_client,
        patch("scripts.container_e2e_transport.ClientSession") as mock_session_cls,
    ):
        mock_client.return_value.__aenter__.return_value = (mock_read, mock_write)
        mock_session_cls.return_value.__aenter__.return_value = mock_session

        exit_code = await runner.run()
        assert exit_code == 1


@pytest.mark.asyncio
async def test_run_success_read_only(runner: ContainerE2ERunner):
    """Test a complete read-only run with mocked session.

    The plot sweep needs a data-bearing profile to target; without one the
    nine plotAnalytics calls record skips, and skips fail the run (a call
    that never executed certifies nothing), so this run gets one.
    """
    runner.plot_profile = "analytics-profile"
    tools_list = [Tool(name=t, description="", input_schema={}) for t in runner.expected_tools]
    mock_tools_res = MagicMock()
    mock_tools_res.tools = tools_list

    mock_session = AsyncMock()
    mock_session.list_tools.return_value = mock_tools_res

    answers = {
        "getProfile": '{"id":"test-profile-id","name":"E2E"}',
        "downloadLogs": json.dumps(
            {
                "file_path": "/tmp/nextdns_logs_x/download.csv",
                "content_type": "text/csv",
                "size": 12,
                "row_count": 1,
                "preview": {"text": "a.com,blocked\n", "line_count": 1, "bytes": 14, "truncated": False},
            }
        ),
    }

    def _call_tool(name, arguments):
        mock_res = MagicMock()
        mock_res.is_error = False
        if name in answers:
            mock_res.content = [TextContent(type="text", text=answers[name])]
            return mock_res
        if name == "dohLookup":
            mock_res.content = [
                TextContent(
                    type="text",
                    text='{"data":{"Status":0},"_metadata":{"profile_id":"test-profile-id",'
                    '"query_domain":"example.com","query_type":"A",'
                    '"doh_endpoint":"https://dns.nextdns.io/test-profile-id/dns-query?name=example.com&type=A",'
                    '"status_description":"NOERROR"}}',
                )
            ]
        elif name == "plotAnalytics" or name in validate_schema.CONTENT_TOOLS:
            mock_res.content = [TextContent(type="text", text="NextDNS Analytics: status")]
            mock_res.structured_content = {"$prefab": {"version": "0.3"}, "view": {}}
        else:
            mock_res.content = [TextContent(type="text", text='{"data":[{"id":"test-profile-id"}]}')]
        return mock_res

    mock_session.call_tool.side_effect = _call_tool

    mock_read = AsyncMock()
    mock_write = AsyncMock()

    with (
        patch.object(runner, "check_endpoint_readiness", return_value=True),
        patch.object(runner, "check_health", return_value=True),
        patch("scripts.container_e2e_transport.streamable_http_client") as mock_client,
        patch("scripts.container_e2e_transport.ClientSession") as mock_session_cls,
    ):
        mock_client.return_value.__aenter__.return_value = (mock_read, mock_write)
        mock_session_cls.return_value.__aenter__.return_value = mock_session

        exit_code = await runner.run()
        assert exit_code == 0
        assert runner.failed_count == 0
        assert runner.executed_count > 0


# Hardcoded independently of WRITE_CASES so a bad table edit cannot agree with its own oracle.
WRITE_ORACLE: list[tuple[str, str | None, str | None]] = [
    ("updateProfile", None, None),
    ("updateSettings", None, None),
    ("updateLogsSettings", None, None),
    ("updateBlockPageSettings", None, None),
    ("updatePerformanceSettings", None, None),
    ("updatePrivacySettings", None, None),
    ("updateSecuritySettings", None, None),
    ("updateParentalControlSettings", None, None),
    ("addToDenylist", "id", r"e2e-\d+-deny\.example\.com"),
    ("updateDenylistEntry", "entry_id", r"e2e-\d+-deny\.example\.com"),
    ("removeFromDenylist", "entry_id", r"e2e-\d+-deny\.example\.com"),
    ("addToAllowlist", "id", r"e2e-\d+-allow\.example\.com"),
    ("updateAllowlistEntry", "entry_id", r"e2e-\d+-allow\.example\.com"),
    ("removeFromAllowlist", "entry_id", r"e2e-\d+-allow\.example\.com"),
    ("addSecurityTLD", "id", "zip"),
    ("removeSecurityTLD", "entry_id", "zip"),
    ("addPrivacyNative", "id", "apple"),
    ("removePrivacyNative", "entry_id", "apple"),
    ("addToParentalControlCategories", "id", "gambling"),
    ("updateParentalControlCategoryEntry", "id", "gambling"),
    ("removeFromParentalControlCategories", "id", "gambling"),
    ("addToParentalControlServices", "id", "tiktok"),
    ("updateParentalControlServiceEntry", "id", "tiktok"),
    ("removeFromParentalControlServices", "id", "tiktok"),
    ("addPrivacyBlocklist", "id", "nextdns-recommended"),
    ("removePrivacyBlocklist", "entry_id", "nextdns-recommended"),
    ("replaceDenylist", None, None),
    ("replaceDenylist", None, None),
    ("replaceAllowlist", None, None),
    ("replaceAllowlist", None, None),
    ("replaceSecurityTLDs", None, None),
    ("replaceSecurityTLDs", None, None),
    ("replacePrivacyNatives", None, None),
    ("replacePrivacyNatives", None, None),
    ("replacePrivacyBlocklists", None, None),
    ("replacePrivacyBlocklists", None, None),
    ("replaceParentalControlCategories", None, None),
    ("replaceParentalControlCategories", None, None),
    ("replaceParentalControlServices", None, None),
    ("replaceParentalControlServices", None, None),
]

# The rewrite id is dynamic, and clearLogs must run last.
WRITE_TAIL = ["addRewrite", "deleteRewrite", "clearLogs"]


def test_write_cases_are_the_documented_sequence():
    """WRITE_CASES is the single source of truth for the write phase; the oracle says so."""
    assert [name for name, _ in WRITE_CASES] == [name for name, _, _ in WRITE_ORACLE]


class TestE2EWorkflowSecretHandling:
    """Guards on .github/workflows/e2e-container.yml (SEC-5 and SEC-7).

    The live run must not put the real credential on a command line (it is
    readable through /proc/<pid>/cmdline; the script reads the environment
    already), and the live container must run with the data-bearing plot
    profile on the write denylist, the way the actor harness protects it.
    """

    WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "e2e-container.yml"

    def _steps(self) -> dict:
        import yaml

        doc = yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))
        return {step.get("name", ""): step for step in doc["jobs"]["e2e"]["steps"]}

    def test_the_live_run_never_puts_the_real_key_on_the_command_line(self):
        step = next(s for name, s in self._steps().items() if name.startswith("Run E2E validation"))
        assert '--api-key "${NEXTDNS_API_KEY}"' not in step["run"]
        assert "NEXTDNS_API_KEY" in step["env"]

    def test_the_health_run_may_still_pass_its_fake_key(self):
        """The health-only probe uses a fake literal credential, not the secret."""
        step = next(s for name, s in self._steps().items() if name.startswith("Validate /health"))
        assert "--api-key" in step["run"]
        assert "NEXTDNS_API_KEY" not in step.get("env", {})

    def test_the_live_container_denies_writes_to_the_plot_profile(self):
        step = next(s for name, s in self._steps().items() if name.startswith("Start MCP Server Container"))
        assert "NEXTDNS_PLOT_PROFILE" in step["env"]
        assert 'NEXTDNS_PROTECTED_PROFILES="${NEXTDNS_PLOT_PROFILE}"' in step["run"]
        assert 'if [ -n "${NEXTDNS_PLOT_PROFILE}" ]' in step["run"]


class TestE2EWorkflowReadinessWait:
    """All three container starts delegate startup and readiness to one helper.

    The ``docker run`` block and its readiness wait were copy-pasted into
    each start step (WORK-508), varying only by image, name, port, and env;
    both now live in ``scripts/start_container.sh`` so the detach, port
    mapping, and readiness handling cannot drift between copies. The wait
    itself is ``scripts/wait_for_container_ready.sh`` (its 000-status curl
    guard and 30s budget are covered below).
    """

    WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "e2e-container.yml"

    def _steps(self) -> dict:
        import yaml

        doc = yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))
        return {step.get("name", ""): step for step in doc["jobs"]["e2e"]["steps"]}

    def test_each_container_start_calls_the_shared_start_helper(self):
        expected = {
            "Start MCP Server Container": (
                "nextdns-container-e2e 8000",
                [
                    "NEXTDNS_API_KEY=${NEXTDNS_API_KEY}",
                    'NEXTDNS_READABLE_PROFILES="ALL"',
                    'NEXTDNS_WRITABLE_PROFILES="ALL"',
                    'NEXTDNS_TOOL_SEARCH="off"',
                    'MCP_TRANSPORT="http"',
                    'MCP_HOST="0.0.0.0"',
                    'MCP_PORT="8000"',
                ],
            ),
            "Start container with an invalid credential": (
                "nextdns-container-e2e-health 8001",
                [
                    "NEXTDNS_API_KEY=e2e-invalid-key-not-a-real-credential",
                    'NEXTDNS_READABLE_PROFILES="ALL"',
                    'MCP_TRANSPORT="http"',
                    'MCP_HOST="0.0.0.0"',
                    'MCP_PORT="8000"',
                ],
            ),
            "Start container with generative UI enabled": (
                "nextdns-container-e2e-prefab 8002",
                [
                    "NEXTDNS_API_KEY=e2e-invalid-key-not-a-real-credential",
                    'NEXTDNS_GENERATIVE_UI="on"',
                    'NEXTDNS_TOOL_SEARCH="off"',
                    'MCP_TRANSPORT="http"',
                    'MCP_HOST="0.0.0.0"',
                    'MCP_PORT="8000"',
                ],
            ),
        }
        steps = self._steps()
        for prefix, (name_and_port, env_assignments) in expected.items():
            step = next(s for name, s in steps.items() if name.startswith(prefix))
            assert "bash scripts/start_container.sh" in step["run"], f"{prefix} does not use the shared start helper"
            assert '"nextdns-mcp:${{ matrix.variant }}"' in step["run"], f"{prefix} lost the matrix image"
            assert name_and_port in step["run"], f"{prefix} lost its container name/port {name_and_port!r}"
            for assignment in env_assignments:
                assert assignment in step["run"], f"{prefix} lost env assignment {assignment!r}"
            assert "docker run" not in step["run"], f"{prefix} still carries its own docker run block"
            assert "wait_for_container_ready" not in step["run"], f"{prefix} still waits outside the helper"

    @staticmethod
    def _run_wait_script(tmp_path: Path, curl_body: str) -> subprocess.CompletedProcess[str]:
        """Run the readiness script with ``curl``, ``docker`` and ``sleep`` stubbed on PATH."""
        script = Path(__file__).resolve().parents[2] / "scripts" / "wait_for_container_ready.sh"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stubs = {
            "curl": curl_body,
            "docker": "#!/usr/bin/env bash\nexit 0\n",
            "sleep": "#!/usr/bin/env bash\nexit 0\n",
        }
        for name, body in stubs.items():
            stub = bin_dir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
        return subprocess.run(
            ["bash", str(script), "12345", "test-container"],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_empty_curl_status_is_not_ready(self, tmp_path: Path):
        """A curl that fails before emitting %{http_code} must not report ready (WORK-481)."""
        result = self._run_wait_script(tmp_path, "#!/usr/bin/env bash\nexit 7\n")
        assert "Container is ready" not in result.stdout
        assert result.returncode == 1

    def test_a_real_http_status_still_reports_ready(self, tmp_path: Path):
        """A non-empty status other than 000 keeps the existing ready path."""
        result = self._run_wait_script(tmp_path, "#!/usr/bin/env bash\nprintf '200'\nexit 0\n")
        assert "Container is ready (HTTP 200" in result.stdout
        assert result.returncode == 0


class TestStartContainerScript:
    """The shared container-start helper must pass env flags verbatim and wait."""

    SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "start_container.sh"

    def _run_start_script(
        self,
        tmp_path: Path,
        extra_args: list[str],
        *,
        docker_exit: int = 0,
        curl_body: str = "#!/usr/bin/env bash\nprintf '200'\nexit 0\n",
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """Run the helper with stubbed ``docker``/``curl``/``sleep`` recording argv."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stubs = {
            "docker": (f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "$STUB_DIR/docker_args"\nexit {docker_exit}\n'),
            "curl": curl_body,
            "sleep": "#!/usr/bin/env bash\nexit 0\n",
        }
        for name, body in stubs.items():
            stub = bin_dir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_DIR": str(tmp_path),
        }
        result = subprocess.run(
            ["bash", str(self.SCRIPT), "nextdns-mcp:slim", "my-container", "8001", *extra_args],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        docker_args_path = tmp_path / "docker_args"
        docker_args = docker_args_path.read_text(encoding="utf-8").splitlines() if docker_args_path.exists() else []
        return result, docker_args

    def test_docker_run_gets_name_port_mapping_env_and_image(self, tmp_path: Path):
        result, docker_args = self._run_start_script(
            tmp_path,
            ['NEXTDNS_API_KEY=secret with "quotes"', "MCP_PORT=8000"],
        )
        assert result.returncode == 0, result.stderr
        assert docker_args == [
            "run",
            "-d",
            "--name",
            "my-container",
            "-p",
            "8001:8000",
            "-e",
            'NEXTDNS_API_KEY=secret with "quotes"',
            "-e",
            "MCP_PORT=8000",
            "nextdns-mcp:slim",
        ]
        assert "Container is ready (HTTP 200" in result.stdout

    def test_no_env_assignments_still_starts_and_waits(self, tmp_path: Path):
        result, docker_args = self._run_start_script(tmp_path, [])
        assert result.returncode == 0, result.stderr
        assert docker_args == [
            "run",
            "-d",
            "--name",
            "my-container",
            "-p",
            "8001:8000",
            "nextdns-mcp:slim",
        ]
        assert "Container is ready" in result.stdout

    def test_failed_docker_run_skips_readiness_wait(self, tmp_path: Path):
        result, docker_args = self._run_start_script(tmp_path, [], docker_exit=125)
        assert result.returncode == 125
        assert docker_args
        assert "Container is ready" not in result.stdout

    def test_a_container_that_never_answers_fails_the_helper(self, tmp_path: Path):
        """If the readiness wait fails, the helper must exit non-zero, never swallow it."""
        result, docker_args = self._run_start_script(tmp_path, [], curl_body="#!/usr/bin/env bash\nexit 7\n")
        assert result.returncode == 1
        assert docker_args
        assert "Container is ready" not in result.stdout
        assert "Container failed to respond" in result.stdout

    def test_an_assignment_without_a_value_is_rejected_before_docker_runs(self, tmp_path: Path):
        """A bare name would make docker inherit that name from the job env; refuse it."""
        result, docker_args = self._run_start_script(tmp_path, ["NEXTDNS_API_KEY"])
        assert result.returncode == 2
        assert "expected KEY=VALUE" in result.stderr
        assert docker_args == []


class TestE2EWorkflowLiveSerialization:
    """Refs never cancel each other; the live suite serializes via queue.

    A single constant concurrency group with the default ``queue: single``
    held one pending run repo-wide, so ANY ref's arrival — a merge to main,
    another PR's push, another lane's dispatch — superseded a pending run
    belonging to a different ref. Under parallel PR load every pending run
    was cancelled before its jobs started (``conclusion: cancelled,
    jobs: []``), which made the required E2E contexts unattainable for every
    PR head (WORK-381). Keying the group to ``${{ github.ref }}`` confines
    that supersession to the same ref but lets different branches' live
    suites overlap on the shared NextDNS account and 429 each other.
    ``queue: max`` (GA May 2026) allows up to 100 pending runs per group, so
    a repo-wide group with ``cancel-in-progress: false`` queues later
    arrivals instead of cancelling any pending required check (and without
    a GitHub environment, which neither serializes on its own nor completes
    required checks without human reviewer approval).
    """

    WORKFLOWS_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"
    WORKFLOW = WORKFLOWS_DIR / "e2e-container.yml"

    def _doc(self) -> dict:
        import yaml

        return yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))

    def _job(self) -> dict:
        return self._doc()["jobs"]["e2e"]

    def test_the_workflow_queues_live_runs_repo_wide(self):
        concurrency = self._doc().get("concurrency")
        assert concurrency is not None, "the E2E workflow has no concurrency group; supersession is undefined"
        assert concurrency["group"] == "nextdns-live-api"
        assert concurrency["queue"] == "max"

    def test_the_workflow_never_cancels_a_suite_in_progress(self):
        assert self._doc()["concurrency"]["cancel-in-progress"] is False

    def test_the_matrix_job_relies_on_workflow_concurrency(self):
        assert "concurrency" not in self._job()

    def test_the_matrix_still_serializes_the_image_variants(self):
        assert self._job()["strategy"]["max-parallel"] == 1

    def test_the_matrix_job_does_not_gate_on_an_environment_reviewer(self):
        # GitHub environments neither serialize deployments on their own nor
        # let an unattended required check complete past required reviewers.
        assert "environment" not in self._job()

    def test_the_live_suite_runs_under_the_repo_wide_queue_without_a_lease(self):
        steps = self._job()["steps"]
        assert not any("live_api_lock" in str(s.get("run", "")) for s in steps)
        # The job is bounded so one hung suite cannot hold the queue's running
        # slot for GitHub's default, but no step gets its own timeout: a step
        # timeout SIGTERMs the suite past the finally that deletes the test
        # profile, and the runner installs no signal handler.
        assert self._job()["timeout-minutes"] == 120
        assert not any("timeout-minutes" in s for s in steps)
        assert self._job().get("permissions", {}).get("contents") != "write"

    def test_only_e2e_workflow_holds_the_live_api_concurrency_group(self):
        import yaml

        e2e_group = self._doc()["concurrency"]["group"]
        for wf_path in sorted(self.WORKFLOWS_DIR.glob("*.yml")):
            if wf_path == self.WORKFLOW:
                continue
            doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
            wf_group = (doc.get("concurrency") or {}).get("group")
            assert wf_group != e2e_group, f"{wf_path.name} must not share E2E concurrency group {e2e_group}"
            for job_name, job in (doc.get("jobs") or {}).items():
                job_group = (job.get("concurrency") or {}).get("group")
                assert job_group != e2e_group, (
                    f"{wf_path.name} job {job_name} must not share E2E concurrency group {e2e_group}"
                )

    def test_pr_checks_and_unit_tests_have_no_repo_wide_concurrency_lock(self):
        import yaml

        for name in (
            "unit-tests.yml",
            "codeql.yml",
            "openapi-lint.yml",
            "version-guard.yml",
            "dependency-audit.yml",
        ):
            doc = yaml.safe_load((self.WORKFLOWS_DIR / name).read_text(encoding="utf-8"))
            concurrency = doc.get("concurrency")
            if concurrency is not None:
                group = concurrency.get("group", "")
                assert "github.ref" in group, f"{name} concurrency must be scoped to the branch or PR ref"
                cancel = concurrency.get("cancel-in-progress")
                pull_request_only = "${{ github.event_name == 'pull_request' }}"
                allowed_cancel = {
                    "codeql.yml": pull_request_only,
                    "dependency-audit.yml": pull_request_only,
                    "unit-tests.yml": pull_request_only,
                    "openapi-lint.yml": pull_request_only,
                }
                assert cancel is True or cancel == allowed_cancel.get(name), (
                    f"{name} concurrency must cancel superseded PR runs without cancelling non-PR evidence"
                )
            for job_name, job in (doc.get("jobs") or {}).items():
                assert "concurrency" not in job, f"{name} job {job_name} should run concurrently"


def test_settings_write_payloads_are_the_shared_table():
    """The seven settings payloads are SETTINGS_CATEGORIES' `set` payloads verbatim.

    This script used to restate them with its own values and had already drifted
    (logs retention 86400 vs the table's 604800, blockpage enabled True vs the
    table's False). The writer-tool mapping is this script's own (the category is
    the endpoint), but the payload is imported, so the two suites drive the same
    writes from one table.
    """

    by_tool = dict(WRITE_CASES)
    for cat, tool in (
        ("general", "updateSettings"),
        ("logs", "updateLogsSettings"),
        ("blockpage", "updateBlockPageSettings"),
        ("performance", "updatePerformanceSettings"),
        ("privacy", "updatePrivacySettings"),
        ("security", "updateSecuritySettings"),
        ("parental", "updateParentalControlSettings"),
    ):
        expected = {"profile_id": "{profile}", **ai_e2e_common.SETTINGS_CATEGORIES[cat]["set"]}
        assert by_tool[tool] == expected, f"{cat}: the {tool} payload drifted from SETTINGS_CATEGORIES"


def test_settings_write_tools_come_from_the_shared_catalog():
    """Issue #1009: the container suite no longer restates the update operation ids.

    The seven write tools are the update half of ``ai_e2e_common._SETTINGS_OPS``;
    this script keeps only its own category order. The pin fails if a parallel
    tool table reappears.
    """
    from scripts import container_e2e_validation

    assert [tool for tool, _ in container_e2e_validation._settings_write_cases()] == [
        ai_e2e_common._SETTINGS_OPS[cat][1] for cat in container_e2e_validation._SETTINGS_WRITE_ORDER
    ]


def test_plot_sweep_walks_the_server_metric_table(tmp_path: Path):
    """The plot sweep iterates the server's own nine chartable metrics, not a copy."""

    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data": []}')]
    session.call_tool.return_value = mock_call_res

    runner = ContainerE2ERunner(_make_config(tmp_path, allow_live_writes=True, plot_profile="plotpid"))
    asyncio.run(runner._run_plot_sweep(session, "plotpid"))
    metrics = [call.kwargs["arguments"]["metric"] for call in session.call_tool.call_args_list]
    assert metrics == list(ai_e2e_common.PLOT_METRICS)
    assert len(metrics) == 9


def test_plot_sweep_runs_on_supplied_profile_when_instance_state_is_unset(tmp_path: Path):
    """A supplied plot_profile_id is honored even when self.plot_profile is empty."""
    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data": []}')]
    session.call_tool.return_value = mock_call_res

    runner = ContainerE2ERunner(_make_config(tmp_path, allow_live_writes=True))
    asyncio.run(runner._run_plot_sweep(session, "reporter-profile"))
    calls = session.call_tool.call_args_list
    assert len(calls) == 9
    for call in calls:
        assert call.kwargs["arguments"]["profile_id"] == "reporter-profile"


def test_dashboard_sweep_runs_on_supplied_profile_when_instance_state_is_unset(tmp_path: Path):
    """A supplied plot_profile_id is honored even when self.plot_profile is empty."""
    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data": []}')]
    session.call_tool.return_value = mock_call_res

    runner = ContainerE2ERunner(_make_config(tmp_path, allow_live_writes=True))
    asyncio.run(runner._run_dashboard_sweep(session, "reporter-profile"))
    calls = session.call_tool.call_args_list
    assert len(calls) == 12
    for call in calls:
        assert call.kwargs["arguments"]["profile_id"] == "reporter-profile"


def test_load_spec_once_parses_each_path_once(tmp_path: Path, monkeypatch):
    """The shipped document is parsed once per path, not once per consumer.

    The catalog and the runner both used to load it at their own turn (~160 ms
    each); the memo keeps one parse while a monkeypatched SPEC_PATH still gets
    its own fresh parse rather than a stale memo.
    """
    from scripts import container_e2e_validation as validation

    calls = {"n": 0}
    real_load = validation.load_openapi_spec

    def counting_load(path: str):
        calls["n"] += 1
        return real_load(path)

    monkeypatch.setattr(validation, "load_openapi_spec", counting_load)
    spec_a = tmp_path / "a.yaml"
    spec_a.write_text("paths: {}\n", encoding="utf-8")
    spec_b = tmp_path / "b.yaml"
    spec_b.write_text("paths: {}\n", encoding="utf-8")

    first = validation._load_spec_once(spec_a)
    second = validation._load_spec_once(spec_a)
    assert first is second
    other = validation._load_spec_once(spec_b)
    assert other is not first
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_run_write_checks_issues_the_documented_sequence(runner: ContainerE2ERunner):
    """Each entry is added, changed where it has its own endpoint, and removed again.

    The settings writes are one per settings endpoint: the document has no single
    settings call to update, and a runner that invented one would report a pass for an
    endpoint that does not exist.
    """
    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data":{"id":"rewrite-1"}}')]
    session.call_tool.return_value = mock_call_res

    await runner._run_write_checks(session, "profile-123")

    calls = [(call.args[0], call.kwargs["arguments"]) for call in session.call_tool.call_args_list]
    assert [name for name, _ in calls] == [name for name, _, _ in WRITE_ORACLE] + WRITE_TAIL

    for (name, arguments), (_, entry_name, pattern) in zip(calls, WRITE_ORACLE):
        assert arguments["profile_id"] == "profile-123", name
        if entry_name is None:
            continue
        assert pattern is not None
        value = arguments[entry_name]
        assert re.fullmatch(pattern, value), f"{name}: {value!r} does not match {pattern}"

    settings = dict(calls[1:8])
    assert settings["updateSettings"] == {"profile_id": "profile-123", "web3": True}
    assert settings["updateLogsSettings"]["retention"] == 604800
    assert settings["updateBlockPageSettings"] == {"profile_id": "profile-123", "enabled": False}
    assert settings["updatePerformanceSettings"] == {
        "profile_id": "profile-123",
        "ecs": True,
        "cacheBoost": True,
    }

    rewrite_add = next(arguments for name, arguments in calls if name == "addRewrite")
    rewrite_delete = next(arguments for name, arguments in calls if name == "deleteRewrite")
    assert rewrite_delete == {"profile_id": "profile-123", "entry_id": "rewrite-1"}
    assert rewrite_add["name"].startswith("e2e-") and rewrite_add["content"] == "192.0.2.1"


@pytest.mark.asyncio
async def test_every_write_that_adds_an_entry_also_removes_it(runner: ContainerE2ERunner):
    """A live write phase has to leave the profile as it found it.

    Entries left behind change what the next run reads, and a check that alters the
    account cannot be run twice to find out whether it passes. The pairing is checked
    by name and by entry, so an add whose removal was renamed or pointed at a different
    entry fails here.
    """
    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data":{"id":"rewrite-1"}}')]
    session.call_tool.return_value = mock_call_res

    await runner._run_write_checks(session, "profile-123")

    calls = [(call.args[0], call.kwargs["arguments"]) for call in session.call_tool.call_args_list]

    def entry(arguments: dict) -> str:
        return str(arguments.get("entry_id") or arguments.get("id") or "")

    removed = {name: {entry(arguments) for name_, arguments in calls if name_ == name} for name, _ in calls}

    for name, arguments in calls:
        if not name.startswith("add") or name == "addRewrite":
            continue
        partner = "removeFrom" + name[len("addTo") :] if name.startswith("addTo") else "remove" + name[len("add") :]
        assert partner in removed, f"{name} has no endpoint that removes its entry"
        assert entry(arguments) in removed[partner], f"{name} adds {entry(arguments)}, {partner} removes none of them"


@pytest.mark.asyncio
async def test_run_write_checks_skips_the_rewrite_delete_when_the_add_returns_no_id(runner: ContainerE2ERunner):
    """No id back means nothing to delete, and the run says so instead of calling blindly.

    A delete with a made-up entry id would answer 404 and read as an endpoint failure
    when the real gap is that the add gave nothing back.
    """
    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data":{"name":"no id here"}}')]
    session.call_tool.return_value = mock_call_res

    await runner._run_write_checks(session, "profile-123")

    called = [call.args[0] for call in session.call_tool.call_args_list]
    assert "deleteRewrite" not in called
    assert "clearLogs" in called
    skips = runner.report_file.read_text(encoding="utf-8")
    assert "deleteRewrite" in skips and "no id" in skips


@pytest.mark.asyncio
async def test_read_checks_cover_every_read_the_spec_describes(runner: ContainerE2ERunner):
    """The sweep is the document's read list, so a new operation is covered by the next run.

    Without this, an endpoint added to the spec would sit untested until someone
    remembered to add it to a list in this script, which is the maintenance the
    generated surface was adopted to remove.
    """
    from scripts.validate_schema import WITHHELD_OPERATIONS, load_openapi_spec, spec_operations

    spec = load_openapi_spec(str(SPEC_PATH))
    reads = {name for name, method in spec_operations(spec).items() if method == "get"} - set(WITHHELD_OPERATIONS)
    assert reads, "the shipped spec describes no reads"

    runner.tool_schemas = {name: {"required": ["profile_id"]} for name in reads}

    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data":[]}')]
    session.call_tool.return_value = mock_call_res

    await runner._run_read_checks(session, "profile-123", "plot-profile")

    called = [call.args[0] for call in session.call_tool.call_args_list]
    assert set(called) == reads | {"dohLookup"}
    assert runner.failed_count == 0


@pytest.mark.asyncio
async def test_an_unplanned_required_argument_is_recorded_as_a_skip(runner: ContainerE2ERunner):
    """An endpoint whose required argument nobody has a value for is reported, not guessed.

    The schema the container serves is the truth about what an endpoint needs, so a
    required argument this script has no value for is a gap in the run: skipping it by
    name says which endpoint went untested, where inventing a value would quietly
    report on something other than the endpoint.
    """
    from scripts.validate_schema import WITHHELD_OPERATIONS, load_openapi_spec, spec_operations

    spec = load_openapi_spec(str(SPEC_PATH))
    reads = {name for name, method in spec_operations(spec).items() if method == "get"} - set(WITHHELD_OPERATIONS)
    runner.tool_schemas = {name: {"required": ["profile_id"]} for name in reads}
    runner.tool_schemas["getLogs"] = {"required": ["profile_id", "aWindowNobodyNamed"]}

    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data":[]}')]
    session.call_tool.return_value = mock_call_res

    await runner._run_read_checks(session, "profile-123", "")

    called = [call.args[0] for call in session.call_tool.call_args_list]
    assert "getLogs" not in called
    assert "getDenylist" in called
    report = runner.report_file.read_text(encoding="utf-8")
    assert "aWindowNobodyNamed" in report


@pytest.mark.asyncio
async def test_an_operation_the_container_does_not_publish_is_skipped(runner: ContainerE2ERunner):
    """The spec can describe more than a stale container serves; the run says which."""
    from scripts.validate_schema import WITHHELD_OPERATIONS, load_openapi_spec, spec_operations

    spec = load_openapi_spec(str(SPEC_PATH))
    reads = {name for name, method in spec_operations(spec).items() if method == "get"} - set(WITHHELD_OPERATIONS)
    runner.tool_schemas = {name: {"required": ["profile_id"]} for name in reads - {"getLogs"}}

    session = AsyncMock()
    mock_call_res = MagicMock()
    mock_call_res.is_error = False
    mock_call_res.content = [TextContent(type="text", text='{"data":[]}')]
    session.call_tool.return_value = mock_call_res

    await runner._run_read_checks(session, "profile-123", "")

    called = [call.args[0] for call in session.call_tool.call_args_list]
    assert "getLogs" not in called
    assert "not published" in runner.report_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_run_stops_when_preflight_fails(runner: ContainerE2ERunner):
    """A failed preflight returns 1 without provisioning a profile."""
    mock_session = AsyncMock()
    mock_preflight = AsyncMock(return_value=False)

    with (
        patch.object(runner, "check_endpoint_readiness", return_value=True),
        patch.object(runner, "check_health", return_value=True),
        patch("scripts.container_e2e_transport.streamable_http_client") as mock_client,
        patch("scripts.container_e2e_transport.ClientSession") as mock_session_cls,
        patch.object(runner, "_preflight", new=mock_preflight),
        patch.object(runner, "_provision_profile") as mock_provision,
    ):
        mock_client.return_value.__aenter__.return_value = (AsyncMock(), AsyncMock())
        mock_session_cls.return_value.__aenter__.return_value = mock_session

        exit_code = await runner.run()

    assert exit_code == 1
    mock_preflight.assert_called_once()
    mock_provision.assert_not_called()


@pytest.mark.asyncio
async def test_run_stops_when_profile_provisioning_fails(runner: ContainerE2ERunner):
    """Failed provisioning returns 1 without running any check phase."""
    mock_session = AsyncMock()
    mock_preflight = AsyncMock(return_value=True)
    mock_provision = AsyncMock(return_value="")

    with (
        patch.object(runner, "check_endpoint_readiness", return_value=True),
        patch.object(runner, "check_health", return_value=True),
        patch("scripts.container_e2e_transport.streamable_http_client") as mock_client,
        patch("scripts.container_e2e_transport.ClientSession") as mock_session_cls,
        patch.object(runner, "_preflight", new=mock_preflight),
        patch.object(runner, "_provision_profile", new=mock_provision),
        patch.object(runner, "_run_read_checks") as mock_read_checks,
    ):
        mock_client.return_value.__aenter__.return_value = (AsyncMock(), AsyncMock())
        mock_session_cls.return_value.__aenter__.return_value = mock_session

        exit_code = await runner.run()

    assert exit_code == 1
    mock_read_checks.assert_not_called()


@pytest.mark.asyncio
async def test_run_deletes_the_created_profile_when_the_suite_raises(tmp_path: Path):
    """#973 oracle: an exception after provisioning used to reach cleanup with an empty id.

    The created id travelled back only through ``_run_suite``'s return, so a
    raise anywhere mid-suite left the id empty in ``finally`` and the profile
    leaked in the account. The id is now recorded at the create site; this
    drives the whole run and asserts the teardown actually issued the delete.
    """
    runner = ContainerE2ERunner(_make_config(tmp_path, allow_live_writes=True))
    mock_session = AsyncMock()
    mock_session.call_tool.side_effect = [
        _tool_result({"data": {"id": "profile-created-then-raised"}}),
        _tool_result({"data": {"id": "profile-created-then-raised"}}),
    ]

    with (
        patch.object(runner, "check_endpoint_readiness", return_value=True),
        patch.object(runner, "check_health", return_value=True),
        patch("scripts.container_e2e_transport.streamable_http_client") as mock_client,
        patch("scripts.container_e2e_transport.ClientSession") as mock_session_cls,
        patch.object(runner, "_preflight", new=AsyncMock(return_value=True)),
        patch.object(runner, "_run_read_checks", new=AsyncMock(side_effect=RuntimeError("suite died mid-run"))),
    ):
        mock_client.return_value.__aenter__.return_value = (AsyncMock(), AsyncMock())
        mock_session_cls.return_value.__aenter__.return_value = mock_session

        with pytest.raises(RuntimeError):
            await runner.run()

    deletes = [c for c in mock_session.call_tool.call_args_list if c.args[0] == "deleteProfile"]
    assert [c.kwargs["arguments"] for c in deletes] == [{"profile_id": "profile-created-then-raised"}]


def test_parse_args(monkeypatch):
    """Test argument parsing defaults and overrides."""
    monkeypatch.setenv("MCP_ENDPOINT", "http://test:8000/mcp")
    monkeypatch.setenv("ALLOW_LIVE_WRITES", "true")
    monkeypatch.setenv("VARIANT", "alpine")

    with patch("sys.argv", ["run_container_e2e.py"]):
        args = parse_args()
        assert args.endpoint == "http://test:8000/mcp"
        assert args.variant == "alpine"
        assert args.allow_live_writes is True
        assert args.mode is RunMode.SUITE


def test_parse_args_rejects_conflicting_mode_flags(monkeypatch):
    """--health-only and --generative-ui-only are mutually exclusive (exit 2)."""
    for var in ("HEALTH_ONLY", "GENERATIVE_UI_ONLY"):
        monkeypatch.delenv(var, raising=False)

    with (
        patch("sys.argv", ["run_container_e2e.py", "--health-only", "--generative-ui-only"]),
        pytest.raises(SystemExit) as exc_info,
    ):
        parse_args()
    assert exc_info.value.code == 2


def test_parse_args_rejects_conflicting_mode_env_vars(monkeypatch):
    """HEALTH_ONLY=true together with GENERATIVE_UI_ONLY=true is rejected (exit 2)."""
    monkeypatch.setenv("HEALTH_ONLY", "true")
    monkeypatch.setenv("GENERATIVE_UI_ONLY", "true")

    with patch("sys.argv", ["run_container_e2e.py"]), pytest.raises(SystemExit) as exc_info:
        parse_args()
    assert exc_info.value.code == 2


def test_parse_args_explicit_mode_flag_overrides_single_env_var(monkeypatch):
    """An explicit CLI mode flag wins over a single mode env var from the shell."""
    monkeypatch.setenv("HEALTH_ONLY", "true")
    monkeypatch.delenv("GENERATIVE_UI_ONLY", raising=False)

    with patch("sys.argv", ["run_container_e2e.py", "--generative-ui-only"]):
        assert parse_args().mode is RunMode.GENERATIVE_UI_ONLY
    with patch("sys.argv", ["run_container_e2e.py"]):
        assert parse_args().mode is RunMode.HEALTH_ONLY


@pytest.mark.asyncio
async def test_cleanup_profile_opens_through_the_runner_session_entry_point(tmp_path: Path):
    """Teardown must wire its transport through ``runner._open_session()``, not ``open_session``.

    The PM gate names ``ContainerE2ERunner._open_session()`` as the shared entry
    point; a cleanup path that opens the transport itself bypasses it and is
    the bypass WORK-457 was opened to remove. The delete keeps its extra
    retries and artifact handling either way, so this pins only the entry point.
    """
    from scripts import container_e2e_phases

    r = ContainerE2ERunner(_make_config(tmp_path))
    entry_point = MagicMock(name="_open_session")
    entry_point.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    entry_point.return_value.__aexit__ = AsyncMock(return_value=False)
    transport_open = MagicMock(name="open_session")
    transport_open.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
    transport_open.return_value.__aexit__ = AsyncMock(return_value=False)
    profile_file = r.artifacts_dir / "test_profile_id.txt"
    profile_file.write_text("deadbeef\n")

    with (
        patch.object(r, "_open_session", entry_point),
        patch("scripts.container_e2e_phases.open_session", transport_open, create=True),
    ):
        await container_e2e_phases.cleanup_profile(r, "deadbeef")

    entry_point.assert_called_once()
    transport_open.assert_not_called()
    assert not profile_file.exists()
