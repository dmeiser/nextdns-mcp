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
    assert "uses: ./.github/actions/validate-auto-merge-cleanup-fixture" in workflow
    assert "expected_base_ref: main" in workflow
    assert "required_check_name: unit-tests" in workflow
    assert "poll_timeout_seconds: '1200'" in workflow
    assert "listWorkflowRunsForRepo" not in workflow
    assert "latestGateRun" not in workflow
    assert "needs: [validate-fixture, prepare-gate-fixture]" in workflow
    assert "needs: [validate-fixture, dependabot-gate-cleanup]" in workflow
    assert "needs: [validate-fixture, prepare-invalidation-fixture]" in workflow
    assert "needs: [validate-fixture, dependabot-gate-cleanup, dependabot-invalidation-cleanup]" in workflow
    assert workflow.count("if: always() && needs['validate-fixture'].result == 'success'") == 3
    assert "metadata:" not in workflow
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
    assert workflow.count("${{ needs['validate-fixture'].outputs.pull_request_number }}") >= 4
    assert workflow.count("${{ needs['validate-fixture'].outputs.validated_base_ref }}") == 2
    assert workflow.count("${{ needs['validate-fixture'].outputs.required_check_name }}") == 2


def test_cleanup_fixture_validate_uses_the_trusted_shared_validator() -> None:
    workflow = yaml.safe_load(_read_workflow("auto-merge-cleanup-evidence.yml"))
    validate = workflow["jobs"]["validate-fixture"]
    assert validate["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "actions": "read",
        "checks": "read",
    }
    checkout, action = validate["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"ref": "main", "persist-credentials": False}
    assert action["uses"] == "./.github/actions/validate-auto-merge-cleanup-fixture"
    assert action["with"]["expected_base_ref"] == "main"
    assert action["with"]["required_check_name"] == "unit-tests"
    assert action["with"]["poll_timeout_seconds"] == "1200"
    for output in (
        "pull_request_number",
        "validated_head_sha",
        "validated_pr_author",
        "validated_base_ref",
        "validated_base_sha",
        "required_check_name",
    ):
        assert validate["outputs"][output] == f"${{{{ steps.validate.outputs.{output} }}}}"


def test_cleanup_fixture_validator_binds_required_checks_to_their_source() -> None:
    action = yaml.safe_load(
        (_ROOT / ".github/actions/validate-auto-merge-cleanup-fixture/action.yml").read_text(encoding="utf-8")
    )
    script = str(action["runs"]["steps"][0]["with"]["script"])
    assert "GET /repos/{owner}/{repo}/rules/branches/{branch}" in script
    assert "check.integration_id" in script
    assert "pullRequest.merge_commit_sha" in script
    assert "GitHub evaluates the PR test merge commit first" in script
    assert "currentCheckRunOnCommit" in script
    assert "current.status !== 'completed'" in script
    assert "expectedIntegrations.has(check.app?.id)" in script
    assert "expectedIntegrations.size > 0" in script


def test_cleanup_fixture_preparer_revalidates_before_each_write() -> None:
    action = yaml.safe_load(
        (_ROOT / ".github/actions/prepare-auto-merge-cleanup-fixture/action.yml").read_text(encoding="utf-8")
    )
    steps = action["runs"]["steps"]
    validate_before_approval, approve, validate_before_arm, arm = steps
    validator = "./.github/actions/validate-auto-merge-cleanup-fixture"
    assert validate_before_approval["uses"] == validator
    assert validate_before_arm["uses"] == validator
    assert validate_before_approval["with"]["poll_timeout_seconds"] == "180"
    assert validate_before_arm["with"]["poll_timeout_seconds"] == "0"
    assert (
        approve["env"]["VALIDATED_PR_NODE_ID"] == "${{ steps.validate-before-approval.outputs.pull_request_node_id }}"
    )
    assert approve["env"]["VALIDATED_HEAD_SHA"] == "${{ steps.validate-before-approval.outputs.validated_head_sha }}"
    assert "commitOID: validatedHeadSha" in approve["with"]["script"]
    assert arm["env"]["VALIDATED_PR_NODE_ID"] == "${{ steps.validate-before-arm.outputs.pull_request_node_id }}"
    assert arm["env"]["VALIDATED_HEAD_SHA"] == "${{ steps.validate-before-arm.outputs.validated_head_sha }}"
    assert "expectedHeadOid: validatedHeadSha" in arm["with"]["script"]


def test_cleanup_reusable_resolves_only_a_pr_head_ref_without_an_explicit_number() -> None:
    workflow = _read_workflow("disarm-stale-auto-merge.yml")
    assert "workflow_call:" in workflow
    assert "pull_request_number:" in workflow
    assert "CLEANUP_PR_NUMBER" in workflow
    assert "CLEANUP_HEAD_REF" in workflow
    assert "CLEANUP_BRANCH" not in workflow
    assert "Resolved pull request" in workflow
