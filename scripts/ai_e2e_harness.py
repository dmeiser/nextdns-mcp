#!/usr/bin/env python3
"""MCP-native, API-verified E2E harness for the NextDNS MCP server.

SPDX-License-Identifier: MIT

A configurable MCP-native actor drives the in-tree server. The harness checks
its call evidence, independently verifies state through the NextDNS REST API,
and owns test-profile cleanup and JSONL reporting. It supports targeted steps,
progressive disclosure, and opencode Code Mode.

``scripts/README.md`` owns configuration, usage, targeted-run selection, and
the step-verdict contract.

This module is the run's entry point and the re-export surface the harness
suite is driven and tested through. The work lives in the ``ai_e2e_*``
siblings, which import the shared leaf modules (``ai_e2e_common``,
``ai_e2e_checklist``, ``ai_e2e_config``, ``ai_e2e_measure``, ...) directly and
never import this module, so the import graph is a DAG with this file at its
top.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

# Direct script execution (``python scripts/ai_e2e_harness.py``) puts
# ``scripts/`` on ``sys.path`` but not the repository root, and the in-tree
# package is not installed. Adding both here — and only in this entry point —
# is what lets every sibling import its peers as ``scripts.ai_e2e_*``.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))  # pragma: no cover  # repo root is on sys.path under pytest
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))  # pragma: no cover  # src/ is on sys.path under pytest

from scripts import ai_e2e_cli as _cli
from scripts import ai_e2e_common as common
from scripts import ai_e2e_run as _run
from scripts import ai_e2e_steps as _steps
from scripts import ai_e2e_verify as _verify
from scripts.ai_e2e_actor import (
    ActorRun,
    ToolCall,
    _collect_streams,
    _tool_event_name,
    parse_actor_events,
    run_actor,
)
from scripts.ai_e2e_checklist import (
    _PARENT_READ,
    ANY_PROFILE,
    CALL_LOG_NAME,
    PLOT_PROFILE,
    Step,
    StepRangeError,
    _answered,
    _call_label,
    _endpoint,
    _expect,
    _expect_label,
    _expect_local,
    _expected_call_ok,
    _identifiers_from_answers,
    _read_new_calls,
    _step_prompt,
    _wanted_calls,
    needs_harness_setup,
    needs_harness_teardown,
    render_step_catalog,
    select_steps,
)
from scripts.ai_e2e_config import (
    _MAX_PROFILE_PAGES,
    DEFAULT_HARNESS_COMMAND,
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
    _protect_server_profile,
    _protect_server_profiles,
    _redacted_server_env,
    allowed_tools,
    render_argv,
    step_range,
    write_mcp_config,
)
from scripts.ai_e2e_feedback import (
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
from scripts.ai_e2e_measure import (
    MeasureClient,
    _all_profile_ids,
    _created_ids_from_records,
    _deletable_by_this_run,
    _ensure_plot_profile,
    _find_profile_or_rename,
    _harness_delete_profile,
    _harness_provision_profile,
    _never_delete_ids,
    _profile_gone,
    _profile_lifecycle_call,
    _progress,
    _proven_created_id,
    _self_heal_profile,
    _sweep_stray_profiles,
)
from scripts.ai_e2e_reporting import (
    _failure_modes,
    render_text_report,
    summarize_reports,
    write_report,
    write_skip_report,
)
from scripts.ai_e2e_task import TaskTargets

api_base = common.api_base
SECTIONS = common.SECTIONS
SETTINGS_CATEGORIES = common.SETTINGS_CATEGORIES
AGGREGATE_METRICS = common.AGGREGATE_METRICS
SERIES_METRICS = common.SERIES_METRICS
PLOT_METRICS = common.PLOT_METRICS
LIST_ENTRIES = common.LIST_ENTRIES
_LIST_SPECS = common._LIST_SPECS
_SETTINGS_OPS = common._SETTINGS_OPS
_LIST_TOOLS = common._LIST_TOOLS
_ANALYTICS_TOOLS = common._ANALYTICS_TOOLS
_join_selection = common._join_selection
_selection_ids_text = common._selection_ids_text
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
ABSENT = common.ABSENT
PRESENT = common.PRESENT
INDETERMINATE = common.INDETERMINATE
ENTRY_MISSING = common.ENTRY_MISSING
_entry_ids = common._entry_ids
_rewrites_contains = common._rewrites_contains
_analytics_has_data = common._analytics_has_data
_random_tag = common._random_tag
make_profile_name = common.make_profile_name

__all__ = [
    "ANY_PROFILE",
    "CALL_LOG_NAME",
    "DEFAULT_HARNESS_COMMAND",
    "ENV_REF_API_KEY",
    "PLACEHOLDER_CONFIG_FILE",
    "PLACEHOLDER_MODEL",
    "PLACEHOLDER_PROMPT",
    "PLACEHOLDER_SERVER_COMMAND",
    "PLACEHOLDER_SERVER_ENV",
    "PLACEHOLDER_WORKDIR",
    "PLOT_PROFILE",
    "PROVIDER_OUTAGE_STEPS",
    "TRANSIENT_ATTEMPTS",
    "_ANALYTICS_TOOLS",
    "_LIST_TOOLS",
    "_MAX_PROFILE_PAGES",
    "_PARENT_READ",
    "_SETTINGS_OPS",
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
    "_expand_env_refs",
    "_expect",
    "_expect_label",
    "_expect_local",
    "_expected_call_ok",
    "_extract_error_events",
    "_failure_modes",
    "_feedback_block",
    "_find_profile_or_rename",
    "_harness_delete_profile",
    "_harness_provision_profile",
    "_identifiers_from_answers",
    "_never_delete_ids",
    "_profile_gone",
    "_profile_lifecycle_call",
    "_progress",
    "_protect_server_profile",
    "_protect_server_profiles",
    "_proven_created_id",
    "_provider_outage",
    "_read_new_calls",
    "_redacted_server_env",
    "_self_heal_profile",
    "_step_prompt",
    "_summarize_calls",
    "_sweep_stray_profiles",
    "_tool_event_name",
    "_transient_actor_failure",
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
    client: MeasureClient, targets: TaskTargets, pid: str, step: Step
) -> tuple[str, str, str, dict[str, Any]]:
    """Thin delegator: the REST verifiers live in ``ai_e2e_verify``."""
    return await _verify.verify_step(client, targets, pid, step)


async def run_harness(api_key: str, config: HarnessConfig) -> Report:
    """Thin delegator: the run orchestration lives in ``ai_e2e_run``.

    In-process runs serialize there on the scratch-dir globals.
    """
    return await _run.run_harness(api_key, config)


def main(argv: list[str] | None = None) -> int:
    """Thin delegator: the CLI lives in ``ai_e2e_cli``."""
    return _cli.main(argv)


if __name__ == "__main__":  # pragma: no cover  # script entry point; main() is tested in-process
    raise SystemExit(main())
