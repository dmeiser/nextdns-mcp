"""The CLI entry point of the AI E2E harness.

The responsibilities of ``main`` (``scripts/ai_e2e_harness.py``) live here as
focused functions: the argument parser, the print-steps/selection stage, the
environment/config resolution and the live-run reporting. The harness module
keeps the thin delegator; this module turns argv into a report.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from scripts import ai_e2e_common as common
from scripts import ai_e2e_run as _run
from scripts.ai_e2e_checklist import StepRangeError, render_step_catalog, select_steps
from scripts.ai_e2e_common import _random_tag
from scripts.ai_e2e_config import (
    _REPO_ROOT,
    HarnessAbortError,
    HarnessConfig,
    _as_argv,
    step_range,
)
from scripts.ai_e2e_measure import _progress
from scripts.ai_e2e_reporting import render_text_report, summarize_reports, write_report, write_skip_report
from scripts.ai_e2e_steps import build_steps
from scripts.ai_e2e_task import TaskTargets


def build_parser() -> argparse.ArgumentParser:
    """The harness's full argument parser."""
    parser = argparse.ArgumentParser(description="MCP-native, API-verified E2E harness for the NextDNS MCP server.")
    parser.add_argument(
        "--config",
        help="JSON config describing the run (command/model/prompt/workdir/timeout_s/server)",
    )
    parser.add_argument(
        "--harness-cmd",
        help="actor harness command line, e.g. 'opencode run --standalone ... --model ollama-cloud/x'",
    )
    parser.add_argument("--model", help="model for the {model} placeholder in the harness command")
    parser.add_argument("--profile-name", help="test profile name (supports {date}/{timestamp} placeholders)")
    parser.add_argument(
        "--report", default="artifacts/ai_e2e_report.jsonl", help="path for the JSONL report, or '-' for stdout"
    )
    parser.add_argument("--quiet", action="store_true", help="do not print the text report")
    parser.add_argument("--env-file", help="path to a .env file to load (defaults to ./.env and <repo>/.env)")
    parser.add_argument("--actor-log", help="path for the actor raw event stream (default: <report>.actor.jsonl)")
    parser.add_argument(
        "--tool-search",
        choices=("off", "bm25"),
        help="override FastMCP progressive tool disclosure on the MCP server "
        "(sets NEXTDNS_TOOL_SEARCH; default bm25: tools/list exposes only "
        "search_tools + call_tool, off advertises the full catalog)",
    )
    parser.add_argument(
        "--budget", type=float, help="overall run budget in seconds (default 7200; slow models need more)"
    )
    parser.add_argument("--step-timeout", type=float, help="per-step actor timeout in seconds (default 300)")
    parser.add_argument(
        "--steps",
        help="targeted selection: comma-separated step ids, 1-based positions or "
        "A-B inclusive ranges (see --print-steps), e.g. "
        "'20-21,lists.privacy_natives.replace-36,profiles.delete'",
    )
    parser.add_argument(
        "--start-step",
        help="first step of an inclusive targeted range: a step id "
        "(e.g. lists.allowlist.add) or a 1-based position (see --print-steps)",
    )
    parser.add_argument(
        "--end-step",
        help="last step of an inclusive targeted range: a step id or a 1-based position (see --print-steps)",
    )
    parser.add_argument(
        "--print-steps",
        action="store_true",
        help="print the step catalog (the ids and positions --steps takes) and exit",
    )
    parser.add_argument(
        "--summarize",
        nargs="+",
        metavar="REPORT",
        help="group the failures in one or more JSONL reports by what went wrong, and exit: "
        "which single server-side change fixes the most steps",
    )
    parser.add_argument("--verbose", action="store_true", help="print the actor stderr on failure")
    parser.add_argument(
        "--codemode",
        choices=("on", "off"),
        default="off",
        help=(
            "opencode Code Mode (default: off). 'on' restores opencode's own default, where the "
            "model's only native tool is `execute` and this server's tools are JavaScript bindings "
            "inside it; 'off' registers them natively as nextdns_<tool>, so no client-side JS "
            "evaluation sits between the model and the contract."
        ),
    )
    return parser


def _join_selection(selection: str, span: str) -> str:
    return ",".join(part for part in (selection, span) if part)


def _selection_from_args(args: Any, step_count: int) -> str:
    selection = args.steps or ""
    span = step_range(args.start_step, args.end_step, step_count)
    return _join_selection(selection, span)


def _chosen_ids(chosen: list[Any]) -> str:
    if len(chosen) <= 12:
        return ", ".join(step.id for _, step in chosen)
    return f"{chosen[0][1].id} .. {chosen[-1][1].id}"


def _report_selection(cli_steps: list[Any], selection: str) -> int | None:
    """The selection stage of a targeted run. Returns 2 on a bad selection, else None."""
    try:
        chosen = select_steps(cli_steps, selection)
    except StepRangeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print(render_step_catalog(cli_steps))
        return 2
    _progress(f"targeted selection: {len(chosen)} of {len(cli_steps)} steps ({_chosen_ids(chosen)})")
    return None


def _print_steps_or_select(args: Any, cli_steps: list[Any]) -> int | None:
    """The print-steps / selection stage. Returns an exit code, or None to continue."""
    if args.print_steps:
        print(render_step_catalog(cli_steps))
        return 0
    selection = _selection_from_args(args, len(cli_steps))
    if selection:
        return _report_selection(cli_steps, selection)
    return None


def _load_dotenv_file(args: Any) -> None:
    """Load the .env file if present (or the one given explicitly)."""
    for candidate in (_REPO_ROOT / ".env", Path.cwd() / ".env"):
        if candidate.exists():
            load_dotenv(candidate, override=False)
    if args.env_file:
        load_dotenv(args.env_file, override=True)


_ARG_OVERRIDES = (
    ("harness_cmd", "command", "argv"),
    ("model", "model", None),
    ("profile_name", "profile_name", None),
    ("budget", "timeout_s", "number"),
    ("step_timeout", "step_timeout_s", "number"),
)


def _overrides_config(value: Any, kind: str | None) -> bool:
    """Omitted flags and empty string flags keep the config's values; numbers allow 0."""
    return value is not None and (kind == "number" or value != "")


def _apply_cli_overrides(config: Any, args: Any) -> None:
    """Apply the CLI arguments that override a field of the loaded config."""
    for arg_name, config_attr, kind in _ARG_OVERRIDES:
        value = getattr(args, arg_name)
        if _overrides_config(value, kind):
            setattr(config, config_attr, _as_argv(value) if kind == "argv" else value)
    if args.tool_search:
        # The flag reaches the child server through its own env, never by
        # mutating this process's environment: an in-process run that used
        # --tool-search left the value behind for every later run.
        config.server["env"]["NEXTDNS_TOOL_SEARCH"] = args.tool_search


def _config_from_args(args: Any) -> tuple[Any, int | None]:
    """Build the HarnessConfig from the CLI args; (config, None) or (None, code)."""
    try:
        config = HarnessConfig.load(args.config)
    except (ValueError, HarnessAbortError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None, 2
    _apply_cli_overrides(config, args)
    for arg_name in ("steps", "start_step", "end_step"):
        value = getattr(args, arg_name)
        if _overrides_config(value, None):
            setattr(config, arg_name, value)
    config.verbose = bool(args.verbose)
    config.codemode = args.codemode == "on"
    return config, None


def _finalize(args: Any, report: Any) -> int:
    """Write the report, print it, and return the exit code."""
    write_report(report, args.report, args.actor_log)
    _print_report_path(args)
    _print_text_report(args, report)
    if args.verbose and report.actor_stderr:
        print("--- actor stderr ---")
        print(report.actor_stderr)
        print("--- end stderr ---")
    return _verdict_exit_code(report)


def _print_report_path(args: Any) -> None:
    if args.report != "-":
        print(f"Report written to {args.report}")


def _print_text_report(args: Any, report: Any) -> None:
    if not args.quiet:
        print(render_text_report(report))


def _verdict_exit_code(report: Any) -> int:
    # A skipped step certifies nothing: it is neither a pass nor a failure,
    # and treating it as neither keeps "the suite is green" meaning every
    # published behaviour actually ran. (Targeted --steps runs select their
    # own subset; steps INSIDE the selection that skip still fail the exit.)
    summary = report.summary()
    if summary["failed"]:
        return 1
    if summary["skipped"]:
        print(f"{summary['skipped']} step(s) skipped; steps that did not run do not certify the tool they stand for")
        return 1
    return 0


def _early_exit(args: Any) -> int | None:
    """The stages that answer before any live run: report summarization."""
    if args.summarize:
        print(summarize_reports(list(args.summarize)))
        return 0
    return None


def _build_cli_steps(args: Any) -> list[Any]:
    return build_steps(
        TaskTargets(profile_name=common._resolve_profile_name(args.profile_name or None), tag=_random_tag())
    )


def _report_skip(args: Any) -> int:
    """No credential anywhere: say so, write the skip report, and call the run done."""
    print("SKIP: no NextDNS API key resolved — no live E2E performed.")
    print("The harness requires a real NextDNS API key to run the actor against the live server.")
    if args.report != "-":
        write_skip_report(args.report, "NEXTDNS_API_KEY not set")
        print(f"Report written to {args.report}")
    return 0


def _run_and_finalize(args: Any, cli_steps: list[Any], api_key: str, config: Any) -> int:
    selection = config.step_selection(len(cli_steps))
    if selection != _selection_from_args(args, len(cli_steps)) and (
        error_code := _report_selection(cli_steps, selection)
    ):
        return error_code

    try:
        report = asyncio.run(_run.run_harness(api_key, config))
    except (ValueError, HarnessAbortError) as exc:
        # The fail-closed regime: a bad base and a probe abort both surface
        # here as a clean error and exit 2, not a traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 2

    return _finalize(args, report)


def main(argv: list[str] | None = None) -> int:
    """Turn argv into a report: parse, resolve, load, run, report."""
    args = build_parser().parse_args(argv)

    early = _early_exit(args)
    if early is not None:
        return early

    cli_steps = _build_cli_steps(args)
    exit_code = _print_steps_or_select(args, cli_steps)
    if exit_code is not None:
        return exit_code

    _load_dotenv_file(args)

    # Resolve the credential the way the child will: after the config is
    # loaded, from its effective environment. Gating on the ambient variable
    # alone skipped runs whose only credential is a key file or a key the
    # config file declares, even though the probe, the actor child and the
    # measuring client all resolve those correctly.
    config, error_code = _config_from_args(args)
    if error_code is not None:
        return error_code
    api_key = config.effective_env().get("NEXTDNS_API_KEY", "")
    if not api_key:
        return _report_skip(args)

    return _run_and_finalize(args, cli_steps, api_key, config)
