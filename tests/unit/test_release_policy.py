"""Unit tests for the shared release-label policy (issue #1059)."""

import json
from pathlib import Path

import pytest

from scripts.release_policy import (
    ERROR_MISSING_RELEASE_LABEL,
    ERROR_MULTIPLE_BUMPS,
    ERROR_NO_RELEASE_WITH_BUMP,
    PolicyDecision,
    evaluate,
    main,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
VERSION_GUARD = REPO_ROOT / ".github" / "workflows" / "version-guard.yml"
AUTO_RELEASE = REPO_ROOT / ".github" / "workflows" / "auto-release.yml"


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["bump-patch"], PolicyDecision(True, "patch", False, ())),
        (["bump-minor"], PolicyDecision(True, "minor", False, ())),
        (["bump-major"], PolicyDecision(True, "major", False, ())),
        (["no-release"], PolicyDecision(True, None, True, ())),
        (["dependencies", "bump-patch"], PolicyDecision(True, "patch", False, ())),
        (
            [],
            PolicyDecision(False, None, False, (ERROR_MISSING_RELEASE_LABEL,)),
        ),
        (
            ["dependencies"],
            PolicyDecision(False, None, False, (ERROR_MISSING_RELEASE_LABEL,)),
        ),
        (
            ["bump-patch", "bump-minor"],
            PolicyDecision(False, None, False, (ERROR_MULTIPLE_BUMPS,)),
        ),
        (
            ["bump-patch", "bump-major"],
            PolicyDecision(False, None, False, (ERROR_MULTIPLE_BUMPS,)),
        ),
        (
            ["no-release", "bump-patch"],
            PolicyDecision(False, None, True, (ERROR_NO_RELEASE_WITH_BUMP,)),
        ),
        (
            ["no-release", "bump-patch", "bump-minor"],
            PolicyDecision(
                False,
                None,
                True,
                (ERROR_NO_RELEASE_WITH_BUMP, ERROR_MULTIPLE_BUMPS),
            ),
        ),
    ],
)
def test_evaluate_decision_table(labels: list[str], expected: PolicyDecision):
    """A single bump releases, ``no-release`` alone skips, the rest are invalid."""
    assert evaluate(labels) == expected


def test_evaluate_duplicate_labels_do_not_count_twice():
    """A label listed twice is still one bump, not a multiple-bump error."""
    assert evaluate(["bump-patch", "bump-patch"]) == PolicyDecision(True, "patch", False, ())


def test_cli_evaluate_emits_the_decision_as_json(capsys):
    """The CLI prints the decision the workflows consume, always exit 0."""
    assert main(["evaluate", "--labels-json", '["bump-minor"]']) == 0
    assert json.loads(capsys.readouterr().out) == {
        "valid": True,
        "bump": "minor",
        "no_release": False,
        "errors": [],
    }


@pytest.mark.parametrize("raw", ['{"labels": []}', '["bump-patch", 1]', "not json"])
def test_cli_rejects_malformed_label_json(capsys, raw: str):
    """Bad input exits non-zero without a decision, rather than guessing."""
    assert main(["evaluate", "--labels-json", raw]) == 2
    assert capsys.readouterr().out == ""


def test_both_workflows_route_label_decisions_through_the_shared_policy():
    """The guard and auto-release call the one helper; neither re-implements it."""
    version_guard = VERSION_GUARD.read_text()
    auto_release = AUTO_RELEASE.read_text()
    assert "workflow-ref/scripts/release_policy.py" in version_guard
    assert "workflow-ref/scripts/release_policy.py" in auto_release
    assert "HAS_BUMP_PATCH" not in version_guard
    assert 'map(select(. == "bump-patch"' not in auto_release
