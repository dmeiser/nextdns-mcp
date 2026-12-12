#!/usr/bin/env python3
"""MCP-native, API-verified E2E harness for the NextDNS MCP server.

SPDX-License-Identifier: MIT

A configurable MCP-native actor drives the in-tree server. The harness checks
its call evidence, independently verifies state through the NextDNS REST API,
and owns test-profile cleanup and JSONL reporting. It supports targeted steps,
progressive disclosure, and opencode Code Mode.

``scripts/README.md`` owns configuration, usage, targeted-run selection, and
the step-verdict contract.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import sys
import tempfile
import time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Allow direct script execution without installing the in-tree package.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

if TYPE_CHECKING:
    from scripts import ai_e2e_common as common
else:
    import ai_e2e_common as common

api_base = common.api_base
SECTIONS = common.SECTIONS
SETTINGS_CATEGORIES = common.SETTINGS_CATEGORIES
AGGREGATE_METRICS = common.AGGREGATE_METRICS
SERIES_METRICS = common.SERIES_METRICS
PLOT_METRICS = common.PLOT_METRICS
LIST_ENTRIES = common.LIST_ENTRIES
_LIST_SPECS = common._LIST_SPECS
CheckResult = common.CheckResult
Report = common.Report
check_from_call = common.check_from_call
_extract_tool_error = common._extract_tool_error
_structured = common._structured
_is_error_body = common._is_error_body
_error_body_text = common._error_body_text
_is_skip = common._is_skip
_is_not_supported = common._is_not_supported
_skip_reason = common._skip_reason
_not_supported_reason = common._not_supported_reason
_is_raised_error = common._is_raised_error
_raised_error_text = common._raised_error_text
_resp_status = common._resp_status
_verify_settings_assert = common._verify_settings_assert
_list_values = common._list_values
_list_added = common._list_added
_list_contains = common._list_contains
_list_absent = common._list_absent
_rewrites_absent = common._rewrites_absent
_entry_active = common._entry_active
_unwrap_id = common._unwrap_id
_content_texts = common._content_texts
ABSENT = common.ABSENT
PRESENT = common.PRESENT
INDETERMINATE = common.INDETERMINATE
ENTRY_FOUND = common.ENTRY_FOUND
ENTRY_MISSING = common.ENTRY_MISSING
_entry_ids = common._entry_ids
_rewrites_contains = common._rewrites_contains
_analytics_has_data = common._analytics_has_data
_random_tag = common._random_tag
make_profile_name = common.make_profile_name


if TYPE_CHECKING:
    from scripts.ai_e2e_actor import (
        ActorRun,
        ToolCall,
        _collect_streams,
        _flatten_text,
        _kill_process_group,
        _suppress,
        _tool_event_name,
        parse_actor_events,
        run_actor,
    )
else:
    from ai_e2e_actor import (
        ActorRun,
        ToolCall,
        _collect_streams,
        _flatten_text,
        _kill_process_group,
        _suppress,
        _tool_event_name,
        parse_actor_events,
        run_actor,
    )
if TYPE_CHECKING:
    from scripts.ai_e2e_checklist import (
        _ANALYTICS_TOOLS,
        _LIST_TOOLS,
        _PARENT_READ,
        _SETTINGS_OPS,
        ANY_PROFILE,
        CALL_LOG_NAME,
        PLOT_PROFILE,
        PROFILE_CREATE_STEP,
        PROFILE_DELETE_STEP,
        Step,
        StepRangeError,
        _answered,
        _call_label,
        _endpoint,
        _entry_bounds,
        _expect,
        _expect_label,
        _expect_local,
        _expected_call_ok,
        _identifiers_from_answers,
        _read_new_calls,
        _server_calls_text,
        _spec_endpoints,
        _step_position,
        _step_prompt,
        _walk_identifiers,
        _wanted_calls,
        needs_harness_setup,
        needs_harness_teardown,
        render_step_catalog,
        select_steps,
    )
else:
    from ai_e2e_checklist import (
        _ANALYTICS_TOOLS,
        _LIST_TOOLS,
        _PARENT_READ,
        _SETTINGS_OPS,
        ANY_PROFILE,
        CALL_LOG_NAME,
        PLOT_PROFILE,
        PROFILE_CREATE_STEP,
        PROFILE_DELETE_STEP,
        Step,
        StepRangeError,
        _answered,
        _call_label,
        _endpoint,
        _entry_bounds,
        _expect,
        _expect_label,
        _expect_local,
        _expected_call_ok,
        _identifiers_from_answers,
        _read_new_calls,
        _server_calls_text,
        _spec_endpoints,
        _step_position,
        _step_prompt,
        _walk_identifiers,
        _wanted_calls,
        needs_harness_setup,
        needs_harness_teardown,
        render_step_catalog,
        select_steps,
    )
if TYPE_CHECKING:
    from scripts.ai_e2e_config import (
        _BUILTIN_TOOLS,
        _ENV_REF,
        _MAX_PROFILE_PAGES,
        DEFAULT_HARNESS_COMMAND,
        DEFAULT_SERVER,
        ENV_REF_API_KEY,
        PLACEHOLDER_CONFIG_FILE,
        PLACEHOLDER_MODEL,
        PLACEHOLDER_PROMPT,
        PLACEHOLDER_SERVER_COMMAND,
        PLACEHOLDER_SERVER_ENV,
        PLACEHOLDER_WORKDIR,
        HarnessAbortError,
        HarnessConfig,
        _as_argv,
        _expand_env_refs,
        _known_tools,
        _profile_list_cursor,
        _profile_protection_probe,
        _protect_server_profile,
        _redacted_server_env,
        _validated_profile_page,
        allowed_tools,
        render_argv,
        step_range,
        write_mcp_config,
    )
else:
    from ai_e2e_config import (
        _BUILTIN_TOOLS,
        _ENV_REF,
        _MAX_PROFILE_PAGES,
        DEFAULT_HARNESS_COMMAND,
        DEFAULT_SERVER,
        ENV_REF_API_KEY,
        PLACEHOLDER_CONFIG_FILE,
        PLACEHOLDER_MODEL,
        PLACEHOLDER_PROMPT,
        PLACEHOLDER_SERVER_COMMAND,
        PLACEHOLDER_SERVER_ENV,
        PLACEHOLDER_WORKDIR,
        HarnessAbortError,
        HarnessConfig,
        _as_argv,
        _expand_env_refs,
        _known_tools,
        _profile_list_cursor,
        _profile_protection_probe,
        _protect_server_profile,
        _redacted_server_env,
        _validated_profile_page,
        allowed_tools,
        render_argv,
        step_range,
        write_mcp_config,
    )
if TYPE_CHECKING:
    from scripts.ai_e2e_feedback import (
        _CODE_MODE_TOOL_PATH_MARKERS,
        _LAZY_REGISTRATION_MARKERS,
        _PROVIDER_OUTAGE_MARKERS,
        _PROVIDER_STREAM_MARKERS,
        PROVIDER_OUTAGE_STEPS,
        TRANSIENT_ATTEMPTS,
        _actor_read_the_instrument,
        _client_reported_errors,
        _extract_error_events,
        _feedback_block,
        _provider_outage,
        _summarize_calls,
        _transient_actor_failure,
    )
else:
    from ai_e2e_feedback import (
        _CODE_MODE_TOOL_PATH_MARKERS,
        _LAZY_REGISTRATION_MARKERS,
        _PROVIDER_OUTAGE_MARKERS,
        _PROVIDER_STREAM_MARKERS,
        PROVIDER_OUTAGE_STEPS,
        TRANSIENT_ATTEMPTS,
        _actor_read_the_instrument,
        _client_reported_errors,
        _extract_error_events,
        _feedback_block,
        _provider_outage,
        _summarize_calls,
        _transient_actor_failure,
    )
if TYPE_CHECKING:
    from scripts.ai_e2e_measure import (
        MeasureClient,
        _all_profile_ids,
        _created_ids_from_records,
        _deletable_by_this_run,
        _ensure_plot_profile,
        _harness_delete_profile,
        _harness_provision_profile,
        _mcp_call,
        _never_delete_ids,
        _profile_gone,
        _profile_lifecycle_call,
        _progress,
        _proven_created_id,
        _self_heal_profile,
        _sweep_stray_profiles,
    )
else:
    from ai_e2e_measure import (
        MeasureClient,
        _all_profile_ids,
        _created_ids_from_records,
        _deletable_by_this_run,
        _ensure_plot_profile,
        _harness_delete_profile,
        _harness_provision_profile,
        _mcp_call,
        _never_delete_ids,
        _profile_gone,
        _profile_lifecycle_call,
        _progress,
        _proven_created_id,
        _self_heal_profile,
        _sweep_stray_profiles,
    )
if TYPE_CHECKING:
    from scripts.ai_e2e_reporting import (
        _EXPECTED_CALL_MODES,
        _SCHEMA_REJECTION,
        _UPSTREAM_STATUS,
        _failure_modes,
        render_text_report,
        summarize_reports,
        write_report,
        write_skip_report,
    )
else:
    from ai_e2e_reporting import (
        _EXPECTED_CALL_MODES,
        _SCHEMA_REJECTION,
        _UPSTREAM_STATUS,
        _failure_modes,
        render_text_report,
        summarize_reports,
        write_report,
        write_skip_report,
    )
if TYPE_CHECKING:
    from scripts.ai_e2e_task import (
        TaskTargets,
    )
else:
    from ai_e2e_task import (
        TaskTargets,
    )

__all__ = [
    "ANY_PROFILE",
    "CALL_LOG_NAME",
    "DEFAULT_HARNESS_COMMAND",
    "DEFAULT_SERVER",
    "ENV_REF_API_KEY",
    "PLACEHOLDER_CONFIG_FILE",
    "PLACEHOLDER_MODEL",
    "PLACEHOLDER_PROMPT",
    "PLACEHOLDER_SERVER_COMMAND",
    "PLACEHOLDER_SERVER_ENV",
    "PLACEHOLDER_WORKDIR",
    "PLOT_PROFILE",
    "PROFILE_CREATE_STEP",
    "PROFILE_DELETE_STEP",
    "PROVIDER_OUTAGE_STEPS",
    "TRANSIENT_ATTEMPTS",
    "_ANALYTICS_TOOLS",
    "_BUILTIN_TOOLS",
    "_CODE_MODE_TOOL_PATH_MARKERS",
    "_ENV_REF",
    "_EXPECTED_CALL_MODES",
    "_LAZY_REGISTRATION_MARKERS",
    "_LIST_TOOLS",
    "_MAX_PROFILE_PAGES",
    "_PARENT_READ",
    "_PROVIDER_OUTAGE_MARKERS",
    "_PROVIDER_STREAM_MARKERS",
    "_SCHEMA_REJECTION",
    "_SETTINGS_OPS",
    "_UPSTREAM_STATUS",
    "ActorRun",
    "HarnessAbortError",
    "HarnessConfig",
    "MeasureClient",
    "Step",
    "StepRangeError",
    "TaskTargets",
    "ToolCall",
    "_actor_read_the_instrument",
    "_all_profile_ids",
    "_answered",
    "_as_argv",
    "_call_label",
    "_client_reported_errors",
    "_collect_streams",
    "_created_ids_from_records",
    "_deletable_by_this_run",
    "_endpoint",
    "_ensure_plot_profile",
    "_entry_bounds",
    "_expand_env_refs",
    "_expect",
    "_expect_label",
    "_expect_local",
    "_expected_call_ok",
    "_extract_error_events",
    "_failure_modes",
    "_feedback_block",
    "_flatten_text",
    "_harness_delete_profile",
    "_harness_provision_profile",
    "_identifiers_from_answers",
    "_kill_process_group",
    "_known_tools",
    "_mcp_call",
    "_never_delete_ids",
    "_profile_gone",
    "_profile_lifecycle_call",
    "_profile_list_cursor",
    "_profile_protection_probe",
    "_progress",
    "_protect_server_profile",
    "_proven_created_id",
    "_provider_outage",
    "_read_new_calls",
    "_redacted_server_env",
    "_self_heal_profile",
    "_server_calls_text",
    "_spec_endpoints",
    "_step_position",
    "_step_prompt",
    "_summarize_calls",
    "_suppress",
    "_sweep_stray_profiles",
    "_tool_event_name",
    "_transient_actor_failure",
    "_validated_profile_page",
    "_walk_identifiers",
    "_wanted_calls",
    "allowed_tools",
    "needs_harness_setup",
    "needs_harness_teardown",
    "parse_actor_events",
    "render_argv",
    "render_step_catalog",
    "render_text_report",
    "run_actor",
    "select_steps",
    "step_range",
    "summarize_reports",
    "write_mcp_config",
    "write_report",
    "write_skip_report",
]


def build_steps(targets: TaskTargets) -> list[Step]:
    """Thin delegator: the step catalog lives in ``ai_e2e_steps``."""
    return _steps.build_steps(targets)


async def _verify_step(
    m: MeasureClient, targets: TaskTargets, pid: str, step: Step, run: ActorRun
) -> tuple[str, str, str, dict[str, Any]]:
    """Thin delegator: the REST verifiers live in ``ai_e2e_verify``."""
    return await _verify.verify_step(m, targets, pid, step, run)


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
    """Run the harness; in-process runs serialize on the scratch-dir globals."""
    async with _RUN_HARNESS_LOCK:
        return await _run_harness_scoped(api_key, config)


async def _run_harness_scoped(api_key: str, config: HarnessConfig) -> Report:
    """Thin delegator: the run orchestration lives in ``ai_e2e_run``."""
    return await _run.run_harness_scoped(api_key, config)


def main(argv: list[str] | None = None) -> int:
    """Thin delegator: the CLI lives in ``ai_e2e_cli``."""
    return _cli.main(argv)


# These siblings import this module's primitives, so they must load after them.
# Under direct script execution, alias __main__ under the module's real name
# first; otherwise the siblings load a second copy with independent constants,
# caches, and monkeypatch targets.
if __name__ == "__main__":
    sys.modules.setdefault("ai_e2e_harness", sys.modules[__name__])
if TYPE_CHECKING:
    from scripts import ai_e2e_cli as _cli
else:
    import ai_e2e_cli as _cli
if TYPE_CHECKING:
    from scripts import ai_e2e_run as _run
else:
    import ai_e2e_run as _run
if TYPE_CHECKING:
    from scripts import ai_e2e_steps as _steps
else:
    import ai_e2e_steps as _steps
if TYPE_CHECKING:
    from scripts import ai_e2e_verify as _verify
else:
    import ai_e2e_verify as _verify

if __name__ == "__main__":
    raise SystemExit(main())
