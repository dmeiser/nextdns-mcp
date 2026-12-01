"""Least-privilege contract for the Docker publish workflow."""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_packages_write_is_scoped_to_the_publish_job() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8"))

    assert workflow.get("permissions") == {"contents": "read"}, "only registry-pushing work may exceed contents:read"

    for job_id, job in workflow["jobs"].items():
        permissions = job.get("permissions", {})
        if job_id == "docker-publish":
            assert permissions.get("packages") == "write", "only docker-publish may push registry packages"
        else:
            assert "packages" not in permissions, f"{job_id} must not receive registry-write access"

    gate = workflow["jobs"]["gate"]
    assert gate.get("permissions") == {"contents": "read", "pull-requests": "read"}, (
        "the release gate needs pull-request metadata to classify a workflow_run commit"
    )
