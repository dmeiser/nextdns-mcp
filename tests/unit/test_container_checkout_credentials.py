"""PR-supplied container builds must not receive Git credentials."""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_e2e_checkout_does_not_persist_credentials_for_pr_container_build() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "e2e-container.yml").read_text(encoding="utf-8"))
    checkout_steps = [
        step
        for job in workflow["jobs"].values()
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]

    assert checkout_steps, "the E2E workflow lost the checkout used by its container build"
    for step in checkout_steps:
        assert step.get("with", {}).get("persist-credentials") is False, (
            "checkout must not write the workflow token into a tree consumed by Docker"
        )
