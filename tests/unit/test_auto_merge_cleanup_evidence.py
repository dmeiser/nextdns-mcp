from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def _read_workflow(name: str) -> str:
    path = _ROOT / ".github" / "workflows" / name
    assert path.is_file(), f"missing {path}"
    return path.read_text(encoding="utf-8")


def test_cleanup_evidence_is_dispatched_against_a_pinned_red_fixture() -> None:
    workflow = _read_workflow("auto-merge-cleanup-evidence.yml")
    assert "workflow_dispatch:" in workflow
    assert "fixture_branch:" in workflow
    assert "fixture_sha:" in workflow
    assert "auto-merge-cleanup-fixture/" in workflow
    assert "auto-merge-cleanup-fixture" in workflow
    assert "no-release" in workflow
    assert "github.ref == 'refs/heads/main'" in workflow
    assert (
        "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0\n        with:\n          ref: main"
        in workflow
    )
    assert "github.rest.actions.listWorkflowRuns({" in workflow
    assert "run.name === 'Unit Tests'" in workflow
    assert "latestGateRun" in workflow
    assert "latestGateRun?.conclusion === 'failure'" in workflow
    assert "Refusing to arm a fixture whose unit-test gate did not fail" in workflow
    assert "needs: [validate-fixture, prepare-gate-fixture]" in workflow
    assert "needs: [validate-fixture, dependabot-gate-cleanup]" in workflow
    assert "needs: [validate-fixture, prepare-invalidation-fixture]" in workflow
    assert "needs: [validate-fixture, dependabot-invalidation-cleanup]" in workflow
    assert "if: always() && needs['validate-fixture'].result == 'success'" in workflow
    assert (
        "    permissions:\n      contents: read\n      pull-requests: read\n      actions: read\n    outputs:"
        in workflow
    )
    assert "permissions:\n  contents: write\n  pull-requests: write\n  actions: read\n\nconcurrency:" in workflow
    assert workflow.count("    permissions:\n      contents: write\n      pull-requests: write\n    steps:") == 3
    assert (
        workflow.count(
            "    permissions:\n      contents: write\n      pull-requests: write\n    uses: "
            "./.github/workflows/disarm-stale-auto-merge.yml"
        )
        == 2
    )
    assert workflow.count("./.github/workflows/disarm-stale-auto-merge.yml") == 2
    assert workflow.count("${{ needs['validate-fixture'].outputs.pull_request_number }}") >= 2


def test_cleanup_reusable_resolves_only_a_pr_head_ref_without_an_explicit_number() -> None:
    workflow = _read_workflow("disarm-stale-auto-merge.yml")
    assert "workflow_call:" in workflow
    assert "pull_request_number:" in workflow
    assert "CLEANUP_PR_NUMBER" in workflow
    assert "CLEANUP_HEAD_REF" in workflow
    assert "CLEANUP_BRANCH" not in workflow
    assert "Resolved pull request" in workflow
