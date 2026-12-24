#!/usr/bin/env python3
"""Enforce 100% statement and branch coverage from a coverage.py JSON report."""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

# Every summary field this gate reads, with its type, validated up front so a
# drifted schema fails once with a named error instead of a partial traceback.
REQUIRED_KEYS: tuple[tuple[str, type[Any], str], ...] = (
    ("num_statements", int, "integer"),
    ("covered_lines", int, "integer"),
    ("num_branches", int, "integer"),
    ("covered_branches", int, "integer"),
    ("percent_covered_display", str, "string"),
)


def _safe(name: str) -> str:
    """Escape CR/LF so filenames cannot inject lines into logs or summaries."""
    return name.replace("\r", "\\r").replace("\n", "\\n")


def _misses(summary: dict[str, Any]) -> tuple[int, int]:
    """Return ``(missed_statements, untaken_branches)`` from exact counts."""
    return (
        int(summary["num_statements"]) - int(summary["covered_lines"]),
        int(summary["num_branches"]) - int(summary["covered_branches"]),
    )


def _emit(line: str) -> None:
    """Append one step output line when ``GITHUB_OUTPUT`` is set."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"{line}\n")


def _validate_summaries(summaries: dict[str, dict[str, Any]], malformed: dict[str, list[str]]) -> None:
    for name, summary in summaries.items():
        problems: list[str] = []
        for key, kind, label in REQUIRED_KEYS:
            if key not in summary:
                problems.append(f"{key} is missing")
            elif isinstance(summary[key], bool) or not isinstance(summary[key], kind):
                problems.append(f"{key} is not a {label}")
        if problems:
            malformed[name] = problems


def _load_report(report_path: Path) -> tuple[dict[str, Any], dict[str, Any]] | None:
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        totals, files = report["totals"], report["files"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"❌ Could not read {report_path}: {exc}", file=sys.stderr)
        return None
    if not isinstance(totals, dict) or not isinstance(files, dict):
        print(f"❌ {report_path} has no usable totals/files mapping", file=sys.stderr)
        return None
    if not files:
        print(f"❌ {report_path} lists no measured files", file=sys.stderr)
        return None
    meta = report.get("meta")
    if not isinstance(meta, dict) or not meta.get("branch_coverage") or "num_branches" not in totals:
        print(
            "❌ Coverage report has no branch columns: set [tool.coverage.run] branch = true in pyproject.toml",
            file=sys.stderr,
        )
        return None
    return totals, files


def _collect_summaries(
    totals: dict[str, Any], files: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    summaries: dict[str, dict[str, Any]] = {"TOTAL": totals}
    malformed: dict[str, list[str]] = {}
    for name, entry in files.items():
        summary = entry.get("summary") if isinstance(entry, dict) else None
        if not isinstance(summary, dict):
            malformed[name] = ["summary is missing or is not a mapping"]
            continue
        summaries[name] = summary
    _validate_summaries(summaries, malformed)
    return summaries, malformed


def check_coverage(report_path: Path) -> int:
    """Validate exact 100% statement and branch coverage in ``report_path``."""
    loaded = _load_report(report_path)
    if loaded is None:
        return 1
    totals, files = loaded
    summaries, malformed = _collect_summaries(totals, files)
    if malformed:
        detail = "; ".join(f"{name}: {', '.join(problems)}" for name, problems in sorted(malformed.items()))
        print(f"❌ {report_path} summaries are malformed: {detail}", file=sys.stderr)
        return 1

    coverage = str(totals["percent_covered_display"])
    _emit(f"coverage={coverage}")
    print(f"Overall Coverage: {coverage}%")

    overall_missed, overall_untaken = _misses(totals)
    if overall_missed or overall_untaken:
        print(
            f"❌ Overall coverage {coverage}% is below 100%: "
            f"{overall_missed} missed statement(s), {overall_untaken} untaken branch(es)"
        )
    else:
        print(f"✅ Overall coverage: {coverage}% (100% of statements and branches required)")

    print("Checking per-file coverage...")
    failed_lines: list[str] = []
    for name in sorted(files):
        summary = summaries[name]
        file_missed, file_untaken = _misses(summary)
        file_coverage = summary["percent_covered_display"]
        if file_missed or file_untaken:
            print(
                f"❌ File {_safe(name)} has coverage {file_coverage}% "
                f"({file_missed} missed statement(s), {file_untaken} untaken branch(es), below 100% threshold)"
            )
            failed_lines.append(f"- {_safe(name)}: {file_coverage}%")
        else:
            print(f"✅ File {_safe(name)}: {file_coverage}%")

    if failed_lines or overall_missed or overall_untaken:
        if failed_lines:
            print("")
            print("❌ The following files have coverage below 100%:")
            for line in failed_lines:
                print(line)
            # Base64 keeps filenames with spaces, newlines, and shell metacharacters on one safe output line.
            payload = "\n".join(failed_lines)
            _emit("failed_files=" + base64.b64encode(payload.encode("utf-8")).decode("ascii"))
        return 1

    print("")
    print("✅ All files have 100% statement and branch coverage")
    print("✅ All unit tests passed!")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "coverage_json",
        nargs="?",
        type=Path,
        default=Path("coverage.json"),
        help="Path to coverage.py JSON report (default: coverage.json)",
    )
    args = parser.parse_args(argv)
    return check_coverage(args.coverage_json)


if __name__ == "__main__":  # pragma: no cover
    # Script entry point; main() is tested in-process.
    raise SystemExit(main())
