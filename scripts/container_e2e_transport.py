"""MCP transport, adaptive pacing, retries, and call reporting for container E2E.

SPDX-License-Identifier: MIT

Owns the MCP streamable-HTTP session, endpoint readiness probing, inter-call
pacing and 429 backoff, and execution of individual tool calls with JSONL
result recording and schema validation.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from nextdns_mcp.private_fs import open_private_file
from scripts.container_e2e_config import (
    ADAPTIVE_PACE_CAP_SECONDS,
    ADAPTIVE_PACE_MULTIPLIER,
    DEFAULT_MAX_RETRIES,
    MAX_ADVERTISED_RETRY_AFTER_SECONDS,
    PacingConfig,
    log_error,
    log_info,
    log_success,
    log_warn,
)
from scripts.container_e2e_validation import (
    ResponseContent,
    _view_rule_failure,
    is_rate_limited,
    parse_response_content,
    payload_error,
    validate_against_schema,
)

__all__ = [
    "CallStats",
    "PaceController",
    "ToolExecutor",
    "check_endpoint_readiness",
    "open_session",
    "readiness_client",
]


@asynccontextmanager
async def open_session(endpoint: str) -> AsyncIterator[ClientSession]:
    """Open an initialized MCP session against the served container."""
    async with (
        streamable_http_client(endpoint) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        log_success("Connected to MCP container and session initialized")
        yield session


_READINESS_TIMEOUT_SECONDS = 2.0


@asynccontextmanager
async def readiness_client() -> AsyncIterator[httpx.AsyncClient]:
    """One HTTP client for the endpoint wait and the ``/health`` probe that follows it.

    The wait polls once a second for up to 30 attempts, and each attempt used to
    open its own connection pool only to make one request on it. The pool is
    shared instead; each request still carries its own timeout.
    """
    async with httpx.AsyncClient(timeout=_READINESS_TIMEOUT_SECONDS) as client:
        yield client


async def _poll_endpoint(client: httpx.AsyncClient, endpoint: str, max_attempts: int) -> bool:
    """Poll the MCP endpoint once a second until it answers or the attempts run out."""
    for attempt in range(1, max_attempts + 1):
        try:
            resp = await client.get(endpoint)
            if resp.status_code in (200, 400, 405):
                log_success(f"MCP endpoint ready (HTTP {resp.status_code} on attempt {attempt})")
                return True
        except Exception:
            pass

        if attempt < max_attempts:
            await asyncio.sleep(1.0)

    log_error(f"MCP endpoint at {endpoint} did not become ready after {max_attempts}s")
    return False


async def check_endpoint_readiness(
    endpoint: str, max_attempts: int = 30, client: httpx.AsyncClient | None = None
) -> bool:
    """Wait for MCP HTTP endpoint to become responsive.

    ``client`` lets a caller that already opened one (the preflight, which probes
    ``/health`` next) reuse it rather than pay for a second pool.
    """
    log_info("Checking MCP endpoint readiness...")
    if client is not None:
        return await _poll_endpoint(client, endpoint, max_attempts)
    async with readiness_client() as own_client:
        return await _poll_endpoint(own_client, endpoint, max_attempts)


def _advertised_retry_delay(payload: dict[str, Any]) -> float | None:
    """Return the capped Retry-After delay, or None when not advertised.

    Non-finite and boolean values are rejected (not clamped): the producer
    ``src/nextdns_mcp/errors/rate_limit.py`` already rejects them with
    ``math.isfinite``, so a bogus header falls back to the backoff table
    instead of becoming a maximum-length stall.
    """
    advertised = payload.get("retry_after")
    if isinstance(advertised, bool) or not isinstance(advertised, (int, float)):
        return None
    if not math.isfinite(advertised):
        return None
    if advertised <= 0:
        return None
    return float(advertised)


def _reset_epoch(reset: Any) -> float | None:
    """Parse a rate-limit reset epoch, rejecting booleans and non-finite values."""
    if reset is None or isinstance(reset, bool):
        return None
    try:
        value = float(reset)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _rate_limit_reset_delay(payload: dict[str, Any]) -> float | None:
    """Return the seconds until a future ``rate_limit_reset`` epoch, or None.

    Rejects non-finite epochs for the same reason as
    ``_advertised_retry_delay``: an ``inf`` epoch would hold the repo-wide
    queue for the whole advertised cap. Boolean values are rejected rather
    than coerced to epochs.
    """
    reset_ts = _reset_epoch(payload.get("rate_limit_reset"))
    if reset_ts is None:
        return None
    delay = reset_ts - time.time()
    if delay <= 0:
        return None
    return delay


class PaceController:
    """Adaptive inter-call pacing and bounded upstream 429 backoff."""

    def __init__(self, config: PacingConfig) -> None:
        self.config = config
        self.pace_seconds = config.read_delay
        self._has_executed_call = False
        self._rate_limit_wait_spent = 0.0

    async def pace_call(self) -> None:
        """Space sequential tool calls after the first to avoid burst rate limits."""
        if self._has_executed_call and self.pace_seconds > 0:
            await asyncio.sleep(self.pace_seconds)
        self._has_executed_call = True

    def bump_pace(self) -> None:
        """Double inter-call pacing (capped) after observing an upstream 429."""
        if self.pace_seconds > 0:
            self.pace_seconds = min(self.pace_seconds * ADAPTIVE_PACE_MULTIPLIER, ADAPTIVE_PACE_CAP_SECONDS)

    async def enter_write_phase(self) -> None:
        """Pause briefly after reads/dashboards and adopt the slower write pace."""
        self.pace_seconds = max(self.pace_seconds, self.config.write_delay)
        if self.config.phase_cooldown > 0:
            log_info(f"Cooling down {self.config.phase_cooldown:.1f}s before write operations...")
            await asyncio.sleep(self.config.phase_cooldown)

    def reset_rate_limit_wait_budget(self) -> None:
        """Restore the full 429 wait budget for a call that must outlast the throttle.

        The suite-wide ceiling exists so one throttled run cannot hold the
        repo-wide concurrency group indefinitely, but teardown deletion is
        exactly the call that has to survive a throttle window: a leaked test
        profile is debris in the operator's account. A suite that spent the
        budget reached that ceiling in the same throttled scenario that makes
        the delete hard, so the spent counter must not leave the delete with
        no wait at all.
        """
        self._rate_limit_wait_spent = 0.0

    def rate_limit_delay(self, payload: dict[str, Any], attempt: int) -> float:
        """Seconds to wait before retrying a rate-limited call.

        A payload that advertises its own ``retry_after`` (in seconds) or a
        future ``rate_limit_reset`` epoch is obeyed up to
        ``MAX_ADVERTISED_RETRY_AFTER_SECONDS`` - the run occupies the
        repo-wide concurrency group while it sleeps, so an extreme value is
        a stall, not a hint; otherwise the bounded ``rate_limit_backoff``
        table is walked, holding its last entry once attempts outrun the
        table. Either way the wait is clamped to the suite-wide
        ``rate_limit_wait_budget_seconds``.
        """
        advertised_delay = _advertised_retry_delay(payload)
        reset_delay = _rate_limit_reset_delay(payload)
        candidates = [d for d in (advertised_delay, reset_delay) if d is not None and d > 0]
        if candidates:
            delay = min(max(candidates), MAX_ADVERTISED_RETRY_AFTER_SECONDS)
        else:
            backoff = self.config.rate_limit_backoff
            delay = backoff[min(attempt - 1, len(backoff) - 1)]
        remaining = self.config.rate_limit_wait_budget_seconds - self._rate_limit_wait_spent
        return max(0.0, min(delay, remaining))

    async def retry_if_rate_limited(
        self, tool_name: str, content: ResponseContent, attempt: int, max_retries: int
    ) -> bool:
        """True when this result was an upstream 429 that the caller should retry.

        Waits the advertised or tabulated delay (clamped to the suite-wide
        429 wait budget) before returning True. On the last attempt, or once
        the budget is exhausted, it returns False and leaves the payload in
        place, so ``_call_failure`` records the honest upstream message.
        """
        if not is_rate_limited(content.parsed) or attempt >= max_retries:
            return False
        self.bump_pace()
        delay = self.rate_limit_delay(content.parsed, attempt)
        if delay <= 0 and self._rate_limit_wait_spent >= self.config.rate_limit_wait_budget_seconds:
            log_warn(f"  {tool_name}: upstream 429 on attempt {attempt}/{max_retries}; suite 429 wait budget exhausted")
            return False
        self._rate_limit_wait_spent += delay
        log_warn(f"  {tool_name}: upstream 429 on attempt {attempt}/{max_retries}; waiting {delay:.0f}s...")
        await asyncio.sleep(delay)
        return True


@dataclass
class CallStats:
    """Outcome counters for one container E2E run."""

    executed: int = 0
    failed: int = 0
    skipped: int = 0
    schema_errors: int = 0


class ToolExecutor:
    """Executes MCP tool calls with pacing, retries, schema checks, and reporting."""

    def __init__(
        self,
        spec: dict[str, Any],
        report_file: Path,
        pacing: PaceController,
        stats: CallStats | None = None,
    ) -> None:
        self.spec = spec
        self.report_file = report_file
        self.pacing = pacing
        self.stats = stats if stats is not None else CallStats()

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
        """Write call result to jsonl report."""
        record: dict[str, Any] = {
            "tool": tool,
            "status": status,
            "schema_validation": schema_status,
            "schema_error": schema_error,
            "args": args,
            "duration": f"{duration:.2f}s",
            "timestamp": datetime.now(UTC).isoformat(),
        }
        if error_msg:
            record["error"] = error_msg

        with open_private_file(self.report_file, "a") as f:
            f.write(json.dumps(record) + "\n")

    def record_skip(self, tool: str, reason: str) -> None:
        """Record a skipped tool call."""
        record = {
            "tool": tool,
            "status": "SKIPPED",
            "reason": reason,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        with open_private_file(self.report_file, "a") as f:
            f.write(json.dumps(record) + "\n")
        self.stats.skipped += 1

    def validate(self, tool_name: str, parsed_json: Any) -> tuple[str, str]:
        """Validate a parsed payload and count an INVALID verdict."""
        status, error = validate_against_schema(self.spec, tool_name, parsed_json)
        if status == "INVALID":
            log_warn(f"  Schema validation failed: {error}")
            self.stats.schema_errors += 1
        return status, error

    async def _call_with_retries(
        self,
        session: ClientSession,
        tool_name: str,
        args: dict[str, Any],
        max_retries: int,
        retry_delay: float,
        retry_on_error: bool = True,
    ) -> tuple[float, str, Any, ResponseContent]:
        """Call the tool, retrying transient exceptions and upstream 429 results.

        ``retry_on_error=False`` suppresses exception retries for non-idempotent
        calls: an exception is indeterminate, so a blind repeat of
        ``createProfile`` can duplicate the profile upstream (#973). A 429
        payload stays retryable either way: it is a definite non-execution.

        Returns:
            A (duration, last_error, result, content) tuple; ``result`` is None
            when every attempt failed. ``content`` is the single decode of the
            last returned result, carried into the failure/success path.
        """
        start_time = time.time()
        attempt = 1
        last_error = ""
        result = None
        content = ResponseContent()

        while attempt <= max_retries:
            try:
                result = await session.call_tool(tool_name, arguments=args)
                last_error = ""
            except Exception as e:
                last_error = str(e)
                if self._can_retry_exception(retry_on_error, attempt, max_retries):
                    log_warn(f"  Error on attempt {attempt}/{max_retries}: {e}; retrying in {retry_delay}s...")
                    await asyncio.sleep(retry_delay)
                    attempt += 1
                    continue
                break
            content = parse_response_content(result)
            if not await self.pacing.retry_if_rate_limited(tool_name, content, attempt, max_retries):
                break
            attempt += 1

        return time.time() - start_time, last_error, result, content

    @staticmethod
    def _can_retry_exception(retry_on_error: bool, attempt: int, max_retries: int) -> bool:
        """True when a raised call may be retried; non-idempotent calls opt out (#973)."""
        return retry_on_error and attempt < max_retries

    def _call_failure(
        self, result: Any, tool_name: str, content: ResponseContent
    ) -> tuple[str, ResponseContent] | None:
        """Classify a returned result; None when it is a plain success.

        Returns (last_error, content) for an errored result: last_error is
        empty when the server flagged is_error without naming a reason. A
        plotAnalytics answer carrying its image only in the text is a success,
        so it yields None.
        """
        is_error = getattr(result, "is_error", False)

        error_msg = payload_error(content.parsed)
        if error_msg is not None:
            is_error = True
        last_error = error_msg or ""

        view_failure = _view_rule_failure(tool_name, is_error, result, content)
        if view_failure:
            last_error = view_failure
            is_error = True

        if not is_error:
            return None
        return last_error, content

    def _fail_call(self, tool_name: str, args_str: str, duration: float, last_error: str) -> tuple[bool, None]:
        """Record a call that never got a result back from the server."""
        log_error(f"{tool_name}: FAILED (call failed: {last_error})")
        self.record_result(tool_name, "FAILED", args=args_str, duration=duration, error_msg=last_error or "No response")
        self.stats.failed += 1
        return False, None

    def _fail_payload(
        self, tool_name: str, args_str: str, duration: float, failure: tuple[str, ResponseContent]
    ) -> tuple[bool, Any]:
        """Record a result that _call_failure classified as errored."""
        last_error, content = failure
        log_error(f"{tool_name}: FAILED ({last_error or 'server returned error'})")
        self.record_result(
            tool_name, "FAILED", args=args_str, duration=duration, error_msg=last_error or content.text[:200]
        )
        self.stats.failed += 1
        return False, content.parsed

    def _succeeded(self, tool_name: str, args_str: str, duration: float, content: ResponseContent) -> tuple[bool, Any]:
        """Validate a successful call's payload against the spec and record it."""
        schema_status, schema_error = self.validate(tool_name, content.parsed)
        log_success(f"{tool_name}: OK")
        self.record_result(
            tool_name,
            "OK",
            schema_status=schema_status,
            schema_error=schema_error,
            args=args_str,
            duration=duration,
        )
        self.stats.executed += 1
        return True, content.parsed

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
        args_str = " ".join(f"{k}={v}" for k, v in args.items())
        log_info(f"Executing: {tool_name} {args_str}")

        await self.pacing.pace_call()
        duration, last_error, result, content = await self._call_with_retries(
            session, tool_name, args, max_retries, retry_delay, retry_on_error
        )

        if last_error or result is None:
            return self._fail_call(tool_name, args_str, duration, last_error)

        failure = self._call_failure(result, tool_name, content)
        if failure is not None:
            return self._fail_payload(tool_name, args_str, duration, failure)

        return self._succeeded(tool_name, args_str, duration, content)
