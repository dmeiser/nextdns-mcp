from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def _read_workflow(name: str) -> str:
    path = _ROOT / ".github" / "workflows" / name
    assert path.is_file(), f"missing {path}"
    return path.read_text(encoding="utf-8")


def test_cleanup_evidence_is_fixture_scoped_and_red_before_it_arms() -> None:
    workflow = _read_workflow("auto-merge-cleanup-evidence.yml")
    assert "branches:" in workflow
    assert "auto-merge-cleanup-fixture/**" in workflow
    assert "tests/unit/test_auto_merge_cleanup_fixture.py" in workflow
    assert "auto-merge-cleanup-fixture" in workflow
    assert "no-release" in workflow
    assert "latestGateRun" in workflow
    assert "latestGateRun?.conclusion === 'failure'" in workflow
    assert "Refusing to arm a fixture whose unit-test gate did not fail" in workflow
    assert "needs: [validate-fixture, prepare-gate-fixture]" in workflow
    assert "needs: [validate-fixture, dependabot-gate-cleanup]" in workflow
    assert "needs: [validate-fixture, prepare-invalidation-fixture]" in workflow
    assert "needs: [validate-fixture, dependabot-invalidation-cleanup]" in workflow
    assert "if: always() && needs['validate-fixture'].result == 'success'" in workflow
    assert "    permissions:\n      contents: read\n      pull-requests: read\n      actions: read" in workflow
    assert workflow.count("./.github/workflows/disarm-stale-auto-merge.yml") == 2
    assert workflow.count("${{ needs['validate-fixture'].outputs.pull_request_number }}") >= 2


def test_cleanup_reusable_accepts_an_explicit_pr_number() -> None:
    workflow = _read_workflow("disarm-stale-auto-merge.yml")
    assert "workflow_call:" in workflow
    assert "pull_request_number:" in workflow
    assert "CLEANUP_PR_NUMBER" in workflow
    assert "CLEANUP_HEAD_REF" in workflow
    assert "CLEANUP_BRANCH" in workflow
    assert "Resolved pull request" in workflow
