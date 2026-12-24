#!/usr/bin/env python3
"""Run E2E validation against a NextDNS MCP server container over MCP.

SPDX-License-Identifier: MIT

Orchestration state machine and CLI for the container E2E suite. The work is
split across focused sibling modules, whose public names are re-exported here
so existing imports keep working:

* ``container_e2e_config`` — grouped run configuration, ``RunMode``, pacing, logging;
* ``container_e2e_validation`` — /health, catalog/spec, response, Prefab, schema checks;
* ``container_e2e_transport`` — MCP sessions, readiness, retries/pacing, call reporting;
* ``container_e2e_phases`` — preflight, profile lifecycle, suite sweeps, generative UI.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))  # pragma: no cover  # repo root is on sys.path under pytest
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))  # pragma: no cover  # src/ is on sys.path under pytest

import httpx
from mcp import ClientSession

from nextdns_mcp.private_fs import open_private_file
from scripts.container_e2e_config import (
    ADAPTIVE_PACE_CAP_SECONDS,
    ADAPTIVE_PACE_MULTIPLIER,
    DEFAULT_MAX_RETRIES,
    MAX_ADVERTISED_RETRY_AFTER_SECONDS,
    PHASE_COOLDOWN_SECONDS,
    PROJECT_ROOT,
    RATE_LIMIT_BACKOFF,
    RATE_LIMIT_STATUS,
    RATE_LIMIT_UPSTREAM_CODE,
    RATE_LIMIT_WAIT_BUDGET_SECONDS,
    READ_PACE_SECONDS,
    WRITE_PACE_SECONDS,
    ContainerTarget,
    PacingConfig,
    RunMode,
    RunnerConfig,
    log_error,
    log_info,
    log_success,
    log_warn,
)
from scripts.container_e2e_phases import (
    SECURITY_TOGGLE_KEYS,
    cleanup_profile,
    preflight,
    preflight_generative_ui,
    provision_profile,
    read_arguments,
    run_dashboard_sweep,
    run_generative_ui_check,
    run_plot_sweep,
    run_read_checks,
    run_write_checks,
    substitute,
    verify_security_toggles,
)
from scripts.container_e2e_transport import (
    CallStats,
    PaceController,
    ToolExecutor,
    check_endpoint_readiness,
    open_session,
    readiness_client,
)
from scripts.container_e2e_validation import (
    DENO_SANDBOX_ERROR,
    GENERATIVE_UI_CONTENT_TOOLS,
    GENERATIVE_UI_DATA_TOOLS,
    GENERATIVE_UI_TOOLS,
    PREFAB_UI_TOOL,
    PREFAB_VIEW_CODE,
    READ_ARGUMENT_DEFAULTS,
    SEARCH_COMPONENTS_QUERY,
    SEARCH_COMPONENTS_TOOL,
    SPEC_PATH,
    UNEXERCISED_WRITE_OPERATIONS,
    WRITE_CASES,
    WRITE_TAIL_OPERATIONS,
    ResponseContent,
    _generative_ui_failure,
    _load_spec_once,
    _missing_generative_ui_tools,
    _search_components_failure,
    _spec_write_operations,
    assert_operation_coverage,
    check_health_endpoint,
    expected_tools,
    is_rate_limited,
    parse_response_content,
    uncovered_write_operations,
)

__all__ = [
    "ADAPTIVE_PACE_CAP_SECONDS",
    "ADAPTIVE_PACE_MULTIPLIER",
    "DEFAULT_MAX_RETRIES",
    "DENO_SANDBOX_ERROR",
    "GENERATIVE_UI_CONTENT_TOOLS",
    "GENERATIVE_UI_DATA_TOOLS",
    "GENERATIVE_UI_TOOLS",
    "MAX_ADVERTISED_RETRY_AFTER_SECONDS",
    "PHASE_COOLDOWN_SECONDS",
    "PREFAB_UI_TOOL",
    "PREFAB_VIEW_CODE",
    "PROJECT_ROOT",
    "RATE_LIMIT_BACKOFF",
    "RATE_LIMIT_STATUS",
    "RATE_LIMIT_UPSTREAM_CODE",
    "RATE_LIMIT_WAIT_BUDGET_SECONDS",
    "READ_ARGUMENT_DEFAULTS",
    "READ_PACE_SECONDS",
    "SEARCH_COMPONENTS_QUERY",
    "SEARCH_COMPONENTS_TOOL",
    "SECURITY_TOGGLE_KEYS",
    "SPEC_PATH",
    "UNEXERCISED_WRITE_OPERATIONS",
    "WRITE_CASES",
    "WRITE_PACE_SECONDS",
    "WRITE_TAIL_OPERATIONS",
    "ContainerE2ERunner",
    "ContainerTarget",
    "PacingConfig",
    "RunMode",
    "RunnerConfig",
    "_generative_ui_failure",
    "_load_spec_once",
    "_missing_generative_ui_tools",
    "_search_components_failure",
    "_spec_write_operations",
    "check_health_endpoint",
    "expected_tools",
    "main",
    "parse_args",
    "uncovered_write_operations",
]


class ContainerE2ERunner:
    """Orchestration state machine for one configured mode of the container E2E."""

    def __init__(self, config: RunnerConfig) -> None:
        self.config = config
        self.mode = RunMode(config.mode)
        self.endpoint = config.target.endpoint
        self.variant = config.target.variant
        self.allow_live_writes = config.allow_live_writes
        self.plot_profile = config.plot_profile
        self.artifacts_dir = config.target.artifacts_dir
        self.health_url = config.target.resolved_health_url
        self.api_key = config.target.api_key
        self.expect_health_ok = config.target.expect_health_ok
        self.report_file = self.artifacts_dir / f"tools_report_{self.variant}.jsonl"

        self.pacing = PaceController(config.pacing)
        self.stats = CallStats()
        self._created_profile_id = ""
        self.tool_schemas: dict[str, dict[str, Any]] = {}

        self.spec: dict[str, Any] = {}
        self.expected_tools: list[str] = []
        if SPEC_PATH.exists():
            self.spec = _load_spec_once(SPEC_PATH)
            self.expected_tools = expected_tools(self.spec)
            assert_operation_coverage(self.spec, self.expected_tools)
        else:
            log_warn(f"OpenAPI spec not found at {SPEC_PATH}; schema validation disabled")
        self.executor = ToolExecutor(self.spec, self.report_file, self.pacing, self.stats)

    @property
    def executed_count(self) -> int:
        """Successful tool calls recorded so far."""
        return self.stats.executed

    @property
    def failed_count(self) -> int:
        """Failed tool calls recorded so far."""
        return self.stats.failed

    @property
    def skipped_count(self) -> int:
        """Skipped tool calls recorded so far."""
        return self.stats.skipped

    @property
    def schema_errors(self) -> int:
        """Schema-invalid payloads recorded so far."""
        return self.stats.schema_errors

    @property
    def _pace_seconds(self) -> float:
        """Current inter-call delay (delegates to the pacing controller)."""
        return self.pacing.pace_seconds

    def record_result(
        self,
        tool: str,
        status: str,
        schema_status: str = "SKIPPED",
        schema_error: str = "",
        args: str = "",
        duration: float = 0.0,
        error_msg: str = "",
    ) -> None:
        """Write call result to the JSONL report."""
        self.executor.record_result(tool, status, schema_status, schema_error, args, duration, error_msg)

    def record_skip(self, tool: str, reason: str) -> None:
        """Record a skipped tool call."""
        self.executor.record_skip(tool, reason)

    def _call_failure(
        self, result: Any, tool_name: str, content: ResponseContent | None = None
    ) -> tuple[str, Any] | None:
        """Classify a returned result; None when it is a plain success."""
        if content is None:
            content = parse_response_content(result)
        return self.executor._call_failure(result, tool_name, content)

    @staticmethod
    def _is_rate_limited(payload: Any) -> bool:
        """True when a tool payload reports an upstream 429 rather than a real failure."""
        return is_rate_limited(payload)

    def _rate_limit_delay(self, payload: dict[str, Any], attempt: int) -> float:
        """Seconds to wait before retrying a rate-limited call."""
        return self.pacing.rate_limit_delay(payload, attempt)

    def _bump_pace(self) -> None:
        """Double inter-call pacing (capped) after observing an upstream 429."""
        self.pacing.bump_pace()

    async def _enter_write_phase(self) -> None:
        """Pause briefly after reads/dashboards and adopt the slower write pace."""
        await self.pacing.enter_write_phase()

    async def execute_call(
        self,
        session: ClientSession,
        tool_name: str,
        args: dict[str, Any],
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_delay: float = 5.0,
        retry_on_error: bool = True,
    ) -> tuple[bool, Any]:
        """Execute a single tool call with retries and schema validation."""
        return await self.executor.execute_call(session, tool_name, args, max_retries, retry_delay, retry_on_error)

    async def check_endpoint_readiness(self, max_attempts: int = 30, client: httpx.AsyncClient | None = None) -> bool:
        """Wait for MCP HTTP endpoint to become responsive."""
        return await check_endpoint_readiness(self.endpoint, max_attempts, client)

    async def check_health(self, client: httpx.AsyncClient | None = None) -> bool:
        """Validate the served /health readiness endpoint; True when it conforms."""
        passed, detail = await check_health_endpoint(
            self.health_url, self.api_key, self.expect_health_ok, client=client
        )
        if passed:
            log_success(detail)
        else:
            log_error(detail)
        return passed

    async def _preflight(self, session: ClientSession) -> bool:
        """Require the served tool catalog to match the shipped spec exactly."""
        return await preflight(self, session)

    async def _provision_profile(self, session: ClientSession) -> str:
        """Create (live writes) or fetch (read-only) the test profile."""
        return await provision_profile(self, session)

    def _read_arguments(self, tool_name: str, profile_id: str) -> tuple[dict[str, Any], list[str]]:
        """Build the smallest call satisfying a read's published schema."""
        return read_arguments(self.tool_schemas, tool_name, profile_id)

    async def _run_read_checks(self, session: ClientSession, profile_id: str, plot_profile_id: str) -> None:
        """Call every read the shipped document describes."""
        await run_read_checks(self, session, profile_id, plot_profile_id)

    async def _run_plot_sweep(self, session: ClientSession, plot_profile_id: str) -> None:
        """Exercise plotAnalytics across all chart metrics."""
        await run_plot_sweep(self, session, plot_profile_id)

    async def _run_dashboard_sweep(self, session: ClientSession, plot_profile_id: str) -> None:
        """Exercise overviewDashboard across all sections."""
        await run_dashboard_sweep(self, session, plot_profile_id)

    @staticmethod
    def _substitute(template: dict[str, Any], profile_id: str, ts: int) -> dict[str, Any]:
        """Fill ``{profile}`` and ``{ts}`` in one write case's arguments, at any depth."""
        return substitute(template, profile_id, ts)

    async def _run_write_checks(self, session: ClientSession, profile_id: str) -> None:
        """Exercise every write case and leave the profile as found."""
        await run_write_checks(self, session, profile_id)

    async def _cleanup(self, created_profile_id: str) -> None:
        """Delete the test profile if this run created it."""
        await cleanup_profile(self, created_profile_id)

    async def _run_health_only(self) -> int:
        """Validate /health alone; returns the process exit code."""
        if not await self.check_health():
            return 1
        log_success("/health readiness probe validated over HTTP")
        return 0

    async def _preflight_generative_ui(self) -> bool:
        """Wait for the endpoint, validate /health, and require the generative-UI pair."""
        return await preflight_generative_ui(self)

    async def _run_generative_ui_check(self, session: ClientSession) -> None:
        """Call the generative-UI pair in the built image and assert each half."""
        await run_generative_ui_check(self, session)

    async def _run_generative_ui_only(self) -> int:
        """Run the credential-free generative-UI check; returns the process exit code."""
        if not await self._preflight_generative_ui():
            return 1
        async with self._open_session() as session:
            await self._run_generative_ui_check(session)
        return self._finish()

    @asynccontextmanager
    async def _open_session(self) -> AsyncGenerator[ClientSession]:
        """Open an initialized MCP session against the served container."""
        async with open_session(self.endpoint) as session:
            yield session

    async def _preflight_runtime(self) -> bool:
        """Wait for the endpoint, then validate /health on one HTTP client; False when either fails.

        Both probes are awaited: a synchronous request here would block the run
        that is waiting for the container to boot, and one client carries the
        whole wait instead of a fresh pool per attempt.
        """
        async with readiness_client() as client:
            if not await self.check_endpoint_readiness(client=client):
                return False
            return await self.check_health(client=client)

    async def _run_suite(self, session: ClientSession) -> int:
        """Run the suite on an open session; returns the exit code."""
        if not await self._preflight(session):
            return 1

        profile_id = await self._provision_profile(session)
        if not profile_id:
            return 1

        plot_profile_id = self.plot_profile or profile_id

        await self._run_read_checks(session, profile_id, plot_profile_id)
        await self._run_plot_sweep(session, plot_profile_id)
        await self._run_dashboard_sweep(session, plot_profile_id)

        if self.allow_live_writes:
            await self._run_write_checks(session, profile_id)
            await verify_security_toggles(self, session, profile_id)
        else:
            log_info("Skipping write operations (allow_live_writes=False)")
        return 0

    def _finish(self) -> int:
        """Print the summary; fail when any call, skip, or schema check failed."""
        self._log_summary()

        if self.failed_count > 0 or self.schema_errors > 0:
            log_error("E2E test failed")
            return 1
        if self.skipped_count > 0:
            # A skipped call verifies nothing; treating it as neither pass nor
            # fail would let the suite succeed with whole operations unexecuted.
            log_error(f"E2E test failed: {self.skipped_count} call(s) skipped")
            return 1

        log_success("All executed E2E calls completed successfully")
        return 0

    async def _run_suite_mode(self) -> int:
        """Run the full suite, gating on write-operation coverage first."""
        # An unclassified write would otherwise be absent from "Executed calls"
        # without failing the suite; reject it before touching the account.
        uncovered = uncovered_write_operations()
        if uncovered:
            log_error(f"ARCH-3 gate: published write operations with no coverage decision: {', '.join(uncovered)}")
            return 1

        if not await self._preflight_runtime():
            return 1

        try:
            async with self._open_session() as session:
                code = await self._run_suite(session)
            if code:
                return code
        finally:
            # Read the create-site tracker, not a value that only a normal
            # return produced: an exception after provisioning must still
            # delete the profile (#973).
            await self._cleanup(self._created_profile_id)

        return self._finish()

    async def _run_mode(self) -> int:
        """Dispatch to the runner for the configured ``RunMode``."""
        match self.mode:
            case RunMode.HEALTH_ONLY:
                return await self._run_health_only()
            case RunMode.GENERATIVE_UI_ONLY:
                return await self._run_generative_ui_only()
            case RunMode.SUITE:
                return await self._run_suite_mode()
            case _:
                raise ValueError(f"Unsupported run mode: {self.mode!r}")

    async def run(self) -> int:
        """Initialize the run artifacts and execute the configured mode."""
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        with open_private_file(self.report_file, "w"):
            pass

        log_info("================================")
        log_info(f"NextDNS MCP Container E2E Test ({self.variant})")
        log_info(f"Endpoint: {self.endpoint}")
        log_info(f"Allow live writes: {self.allow_live_writes}")
        log_info(f"Artifacts report: {self.report_file}")
        log_info("================================")
        return await self._run_mode()

    def _log_summary(self) -> None:
        """Log the execution summary."""
        log_info("")
        log_info("================================")
        log_info(f"Execution Summary ({self.variant})")
        log_info("================================")
        log_info(f"Expected NextDNS tools: {len(self.expected_tools)}")
        log_success(f"Executed calls: {self.executed_count}")
        log_warn(f"Skipped: {self.skipped_count}")
        if self.failed_count > 0:
            log_error(f"Failed: {self.failed_count}")
        else:
            log_success(f"Failed: {self.failed_count}")
        if self.schema_errors > 0:
            log_warn(f"Schema validation errors: {self.schema_errors}")
        log_info(f"Report: {self.report_file}")


def _env_mode(parser: argparse.ArgumentParser) -> RunMode:
    """Resolve HEALTH_ONLY / GENERATIVE_UI_ONLY, rejecting conflicting selections."""
    health_only = os.environ.get("HEALTH_ONLY", "false").lower() == "true"
    generative_ui_only = os.environ.get("GENERATIVE_UI_ONLY", "false").lower() == "true"
    if health_only and generative_ui_only:
        parser.error("HEALTH_ONLY=true and GENERATIVE_UI_ONLY=true are mutually exclusive")
    if health_only:
        return RunMode.HEALTH_ONLY
    if generative_ui_only:
        return RunMode.GENERATIVE_UI_ONLY
    return RunMode.SUITE


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(description="NextDNS MCP Container E2E Validation")
    parser.add_argument(
        "--endpoint",
        default=os.environ.get("MCP_ENDPOINT", "http://127.0.0.1:8000/mcp"),
        help="MCP server streamable HTTP endpoint URL (default: http://127.0.0.1:8000/mcp)",
    )
    parser.add_argument(
        "--variant",
        default=os.environ.get("VARIANT", "slim"),
        choices=["slim", "alpine"],
        help="Container image variant being tested: slim or alpine (default: slim)",
    )
    parser.add_argument(
        "--allow-live-writes",
        action="store_true",
        default=os.environ.get("ALLOW_LIVE_WRITES", "false").lower() == "true",
        help="Enable profile creation, update, and write calls (default: false)",
    )
    parser.add_argument(
        "--plot-profile",
        default=os.environ.get("NEXTDNS_PLOT_PROFILE", ""),
        help="Profile ID with analytics history for plotting tests (default: from env)",
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=PROJECT_ROOT / "artifacts",
        help="Directory to write tools_report_<variant>.jsonl (default: artifacts/)",
    )
    parser.add_argument(
        "--health-url",
        default=os.environ.get("HEALTH_URL", ""),
        help="/health URL to validate (default: derived from --endpoint)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("NEXTDNS_API_KEY", ""),
        help="Credential the server was configured with; only used to assert it is absent from /health responses",
    )
    parser.add_argument(
        "--expect-health",
        choices=["ok", "not-ok"],
        default=os.environ.get("EXPECT_HEALTH", "ok"),
        help="Assert /health returns 200 (ok) or 503 with the minimal error body (not-ok) (default: ok)",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--health-only",
        action="store_const",
        dest="mode",
        const=RunMode.HEALTH_ONLY,
        help="Validate only the /health endpoint and skip the MCP tool suite",
    )
    mode_group.add_argument(
        "--generative-ui-only",
        action="store_const",
        dest="mode",
        const=RunMode.GENERATIVE_UI_ONLY,
        help=(
            "Run only the enabled-container generative-UI check: tools/list plus a real call to each generative-UI tool"
        ),
    )
    parser.set_defaults(mode=_env_mode(parser))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = RunnerConfig(
        target=ContainerTarget(
            endpoint=args.endpoint,
            variant=args.variant,
            artifacts_dir=args.artifacts_dir,
            health_url=args.health_url,
            api_key=args.api_key,
            expect_health_ok=args.expect_health == "ok",
        ),
        mode=args.mode,
        allow_live_writes=args.allow_live_writes,
        plot_profile=args.plot_profile,
    )
    return asyncio.run(ContainerE2ERunner(config).run())


if __name__ == "__main__":  # pragma: no cover  # script entry point; main() is tested in-process
    sys.exit(main())
