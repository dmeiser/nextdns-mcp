#!/usr/bin/env python3
"""Shared release-label policy CLI for the release workflows (issue #1059).

Single owner of the release-label decision used by ``version-guard.yml`` and
``auto-release.yml``: one ``bump-*`` label selects a release, ``no-release``
alone bypasses it, and every other combination (missing, multiple bumps, or
``no-release`` combined with a bump) is invalid. Each caller renders its own
fail or skip message from the returned error codes.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from typing import Any

BUMP_LABELS: dict[str, str] = {
    "bump-patch": "patch",
    "bump-minor": "minor",
    "bump-major": "major",
}
NO_RELEASE_LABEL = "no-release"

ERROR_NO_RELEASE_WITH_BUMP = "no_release_with_bump"
ERROR_MULTIPLE_BUMPS = "multiple_bumps"
ERROR_MISSING_RELEASE_LABEL = "missing_release_label"


@dataclass(frozen=True)
class PolicyDecision:
    """The release-label verdict for one pull request's labels."""

    valid: bool
    bump: str | None
    no_release: bool
    errors: tuple[str, ...]


def _bump_error(bump_count: int, no_release: bool) -> str | None:
    """The exclusivity violation for a label set's bump count, if any."""
    if bump_count > 1:
        return ERROR_MULTIPLE_BUMPS
    if bump_count == 0 and not no_release:
        return ERROR_MISSING_RELEASE_LABEL
    return None


def _policy_errors(bump_count: int, no_release: bool) -> tuple[str, ...]:
    """Return every violated rule, in the guard's reporting priority order."""
    bump_error = _bump_error(bump_count, no_release)
    errors: tuple[str, ...]
    if no_release and bump_count > 0:
        errors = (ERROR_NO_RELEASE_WITH_BUMP,)
    else:
        errors = ()
    if bump_error is not None:
        errors += (bump_error,)
    return errors


def evaluate(labels: list[str]) -> PolicyDecision:
    """Evaluate the release-label policy against a PR's label names."""
    names = set(labels)
    bumps = sorted(BUMP_LABELS[name] for name in names & BUMP_LABELS.keys())
    no_release = NO_RELEASE_LABEL in names
    errors = _policy_errors(len(bumps), no_release)
    return PolicyDecision(
        valid=not errors,
        bump=bumps[0] if len(bumps) == 1 and not errors else None,
        no_release=no_release,
        errors=errors,
    )


def _parse_labels(raw: str) -> list[str]:
    """Parse a JSON array of label names, rejecting non-string entries."""
    parsed: Any = json.loads(raw)
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError("expected a JSON array of label strings")
    return parsed


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``evaluate --labels-json <json>`` prints the decision."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    evaluate_parser = subparsers.add_parser("evaluate")
    evaluate_parser.add_argument("--labels-json", required=True, help="JSON array of PR label names")
    args = parser.parse_args(argv)
    try:
        labels = _parse_labels(args.labels_json)
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"::error::invalid --labels-json: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(asdict(evaluate(labels))))
    return 0


if __name__ == "__main__":  # pragma: no cover  # script entry point; main() is tested in-process
    sys.exit(main())
