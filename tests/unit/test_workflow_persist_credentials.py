"""Static assertion: non-pushing workflow checkouts set persist-credentials: false.

Security oracle for WORK-476. No token is read, printed, or needed; this is a
static assertion over the workflow YAML.
"""

from __future__ import annotations

import glob
import os
import re

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PUSH_RE = re.compile(
    r"\bgit\s+push\b|\bgh\s+pr\s+create\b|create-pull-request|stefanzweifel/git-auto-commit",
    re.IGNORECASE,
)


def _checkout_lines(path: str) -> list[int]:
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().split("\n")
    return [i + 1 for i, line in enumerate(lines) if re.search(r"uses:\s*actions/checkout", line)]


def test_non_pushing_checkouts_disable_credential_persistence():
    violations = []
    total = 0
    workflow_dir = os.path.join(REPO_ROOT, ".github", "workflows")
    for path in sorted(glob.glob(os.path.join(workflow_dir, "*.yml"))):
        rel = os.path.relpath(path, REPO_ROOT)
        with open(path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
        lines = _checkout_lines(path)
        k = 0
        for job_name, job in (doc.get("jobs") or {}).items():
            steps = job.get("steps") or []
            pushing = any(
                PUSH_RE.search(str(step.get("run", ""))) or PUSH_RE.search(str(step.get("uses", ""))) for step in steps
            )
            for step in steps:
                if not str(step.get("uses", "")).startswith("actions/checkout"):
                    continue
                total += 1
                line = lines[k] if k < len(lines) else 0
                k += 1
                persist = (step.get("with") or {}).get("persist-credentials")
                if persist is False:
                    continue
                if pushing:
                    continue
                violations.append((rel, line, job_name, persist))

    assert total > 0, "no checkout steps found"
    assert not violations, "non-pushing checkouts missing persist-credentials: false:\n" + "\n".join(
        f"  {path}:{line} job={job} persist-credentials={persist!r}" for path, line, job, persist in violations
    )
