from pathlib import Path

import yaml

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
    assert "expectedBaseRef = 'main'" in workflow
    assert "requiredCheckName = 'unit-tests'" in workflow
    assert "GET /repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks" in workflow
    assert "GET /repos/{owner}/{repo}/rulesets" in workflow
    assert "GET /repos/{owner}/{repo}/commits/{ref}/check-runs" in workflow
    assert "requiredCheckIsFailing" in workflow
    assert "listWorkflowRunsForRepo" not in workflow
    assert "latestGateRun" not in workflow
    assert "needs: [validate-fixture, prepare-gate-fixture]" in workflow
    assert "needs: [validate-fixture, dependabot-gate-cleanup]" in workflow
    assert "needs: [validate-fixture, prepare-invalidation-fixture]" in workflow
    assert "needs: [validate-fixture, dependabot-invalidation-cleanup]" in workflow
    assert "if: always() && needs['validate-fixture'].result == 'success'" in workflow
    assert (
        "    permissions:\n      contents: read\n      pull-requests: read\n      actions: read\n      checks: read\n    outputs:"
        in workflow
    )
    assert (
        "permissions:\n  contents: write\n  pull-requests: write\n  actions: read\n  checks: read\n\nconcurrency:"
        in workflow
    )
    assert (
        workflow.count(
            "    permissions:\n      contents: write\n      pull-requests: write\n      checks: read\n    steps:"
        )
        == 2
    )
    assert workflow.count("    permissions:\n      contents: write\n      pull-requests: write\n    steps:") == 1
    assert (
        workflow.count(
            "    permissions:\n      contents: write\n      pull-requests: write\n    uses: "
            "./.github/workflows/disarm-stale-auto-merge.yml"
        )
        == 2
    )
    assert workflow.count("./.github/workflows/disarm-stale-auto-merge.yml") == 2
    assert workflow.count("${{ needs['validate-fixture'].outputs.pull_request_number }}") >= 2
    assert workflow.count("${{ needs['validate-fixture'].outputs.validated_head_sha }}") == 2
    assert workflow.count("${{ needs['validate-fixture'].outputs.validated_base_sha }}") == 2
    assert workflow.count("${{ needs['validate-fixture'].outputs.validated_pr_author }}") == 2
    assert workflow.count("${{ needs['validate-fixture'].outputs.required_check_name }}") == 2


def test_cleanup_fixture_validate_binds_operator_identity_and_head() -> None:
    workflow = yaml.safe_load(_read_workflow("auto-merge-cleanup-evidence.yml"))
    validate = workflow["jobs"]["validate-fixture"]
    assert validate["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "read", "checks": "read"}
    script = next(
        step for step in validate["steps"] if step.get("name") == "Require a labeled, red, throwaway pull request"
    )["with"]["script"]
    assert "pullRequest.user?.login !== context.actor" in script
    assert "pullRequest.head.sha !== headSha" in script
    assert "pullRequest.base?.ref !== expectedBaseRef" in script
    assert "pullRequest.base?.repo?.full_name" in script
    assert "rulesetApplies" in script
    assert validate["outputs"]["validated_head_sha"] == "${{ steps.validate.outputs.validated_head_sha }}"
    assert validate["outputs"]["validated_pr_author"] == "${{ steps.validate.outputs.validated_pr_author }}"
    assert validate["outputs"]["validated_base_ref"] == "${{ steps.validate.outputs.validated_base_ref }}"
    assert validate["outputs"]["validated_base_sha"] == "${{ steps.validate.outputs.validated_base_sha }}"
    assert validate["outputs"]["required_check_name"] == "${{ steps.validate.outputs.required_check_name }}"


def test_cleanup_fixture_preparer_uses_validated_identity_and_exact_sha() -> None:
    action = yaml.safe_load(
        (_ROOT / ".github/actions/prepare-auto-merge-cleanup-fixture/action.yml").read_text(encoding="utf-8")
    )
    script = action["runs"]["steps"][0]["with"]["script"]
    assert "expectedHeadSha" in script
    assert "pullRequest.head?.sha === expectedHeadSha" in script
    assert "pullRequest.user?.login === expectedPrAuthor" in script
    assert "pullRequest.base?.ref === expectedBaseRef" in script
    assert "pullRequest.base?.sha === expectedBaseSha" in script
    assert "activeRequiredChecks" in script
    assert "requiredCheckIsFailing" in script
    assert "commitOID: expectedHeadSha" in script
    assert "expectedHeadOid: expectedHeadSha" in script
    assert "no longer failing before the auto-merge arm" in script


def test_cleanup_reusable_resolves_only_a_pr_head_ref_without_an_explicit_number() -> None:
    workflow = _read_workflow("disarm-stale-auto-merge.yml")
    assert "workflow_call:" in workflow
    assert "pull_request_number:" in workflow
    assert "CLEANUP_PR_NUMBER" in workflow
    assert "CLEANUP_HEAD_REF" in workflow
    assert "CLEANUP_BRANCH" not in workflow
    assert "Resolved pull request" in workflow
