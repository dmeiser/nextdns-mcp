"""The approval marker consumed by cleanup must stay bound to the gate body."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_MARKER = re.compile(
    r"const\s+GATE_APPROVAL_MARKER\s*=\s*'(?P<marker>[^']+)';|"
    r"^\s*'(?P<body>[^']*[Aa]uto-approved[^']*)',?$",
    flags=re.MULTILINE,
)


def _markers(relative_path: str) -> set[str]:
    return {
        match.group("marker") or match.group("body")
        for match in _MARKER.finditer((REPO_ROOT / relative_path).read_text(encoding="utf-8"))
    }


def test_cleanup_and_approval_markers_match_the_gate_body_prefix() -> None:
    gate_markers = _markers(".github/workflows/dependabot-auto-merge.yml")
    cleanup_markers = _markers(".github/workflows/disarm-stale-auto-merge.yml")
    fixture_markers = _markers(".github/actions/prepare-auto-merge-cleanup-fixture/action.yml")

    assert len(gate_markers) == 1, "the gate must provide one approval marker for cleanup to recognize"
    assert cleanup_markers == gate_markers, (
        "stale cleanup would silently stop withdrawing an approval after marker drift"
    )
    assert fixture_markers == gate_markers, "the evidence fixture must exercise the cleanup marker used in production"
