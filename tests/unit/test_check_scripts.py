"""Unit tests for the standalone CI validator scripts using synthetic fixtures."""

from __future__ import annotations

import ast
import base64
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import check_coverage, check_invariants, check_workflows

# --- check_coverage -------------------------------------------------------


def _summary(
    *,
    num_statements: int = 10,
    covered_lines: int = 10,
    num_branches: int = 4,
    covered_branches: int = 4,
    display: str = "100",
) -> dict[str, Any]:
    return {
        "num_statements": num_statements,
        "covered_lines": covered_lines,
        "num_branches": num_branches,
        "covered_branches": covered_branches,
        "percent_covered_display": display,
    }


def _write_report(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_check_coverage_passes_and_emits_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_file = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    report = _write_report(
        tmp_path / "coverage.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(),
            "files": {"src/a.py": {"summary": _summary()}},
        },
    )
    assert check_coverage.main([str(report)]) == 0
    assert out_file.read_text(encoding="utf-8") == "coverage=100\n"


def test_check_coverage_reports_failures_and_escapes_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out_file = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    report = _write_report(
        tmp_path / "coverage.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(covered_lines=9, covered_branches=3, display="86"),
            "files": {
                "src/ok.py": {"summary": _summary()},
                "src/bad\r\n.py": {"summary": _summary(covered_lines=9, covered_branches=3, display="86")},
            },
        },
    )
    assert check_coverage.check_coverage(report) == 1
    lines = out_file.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "coverage=86"
    assert lines[1].startswith("failed_files=")
    decoded = base64.b64decode(lines[1].split("=", 1)[1]).decode("utf-8")
    assert decoded == "- src/bad\\r\\n.py: 86%"
    assert "src/bad\\r\\n.py" in capsys.readouterr().out


def test_check_coverage_overall_miss_with_clean_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    report = _write_report(
        tmp_path / "coverage.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(covered_lines=9, display="95"),
            "files": {"src/ok.py": {"summary": _summary()}},
        },
    )
    assert check_coverage.check_coverage(report) == 1


def test_check_coverage_rejects_invalid_reports(tmp_path: Path) -> None:
    assert check_coverage.check_coverage(tmp_path / "missing.json") == 1

    non_mapping = _write_report(tmp_path / "non_mapping.json", {"totals": [], "files": {}})
    assert check_coverage.check_coverage(non_mapping) == 1

    empty_files = _write_report(tmp_path / "empty_files.json", {"totals": {}, "files": {}})
    assert check_coverage.check_coverage(empty_files) == 1

    no_branches = _write_report(
        tmp_path / "no_branches.json",
        {"meta": {"branch_coverage": False}, "totals": {}, "files": {"a.py": {"summary": _summary()}}},
    )
    assert check_coverage.check_coverage(no_branches) == 1

    malformed = _write_report(
        tmp_path / "malformed.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(),
            "files": {
                "missing_summary.py": "not-a-dict",
                "bad_types.py": {
                    "summary": {
                        "num_statements": True,
                        "covered_lines": 1,
                        "num_branches": 1,
                        "percent_covered_display": 100,
                    }
                },
            },
        },
    )
    assert check_coverage.check_coverage(malformed) == 1


def test_check_coverage_rejects_bad_meta_and_branch_arcs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    files = {"src/a.py": {"summary": _summary()}}

    for name, meta in (("null_meta.json", None), ("list_meta.json", ["branch_coverage"])):
        report = _write_report(
            tmp_path / name,
            {"meta": meta, "totals": _summary(), "files": files},
        )
        assert check_coverage.check_coverage(report) == 1
        assert "has no branch columns" in capsys.readouterr().err

    non_dict_files = _write_report(tmp_path / "list_files.json", {"totals": {}, "files": []})
    assert check_coverage.check_coverage(non_dict_files) == 1
    assert "no usable totals/files mapping" in capsys.readouterr().err

    totals_no_num = _summary()
    del totals_no_num["num_branches"]
    missing_num_branches = _write_report(
        tmp_path / "missing_num_branches.json",
        {"meta": {"branch_coverage": True}, "totals": totals_no_num, "files": files},
    )
    assert check_coverage.check_coverage(missing_num_branches) == 1
    assert "has no branch columns" in capsys.readouterr().err

    untaken_only = _write_report(
        tmp_path / "untaken_only.json",
        {
            "meta": {"branch_coverage": True},
            "totals": _summary(covered_branches=3, display="97"),
            "files": {"src/a.py": {"summary": _summary()}},
        },
    )
    assert check_coverage.check_coverage(untaken_only) == 1
    out = capsys.readouterr().out
    assert "0 missed statement(s), 1 untaken branch(es)" in out


# --- check_workflows ------------------------------------------------------

# The 40-hex SHA every fixture checkout pins; PINNED_USES accepts it.
PIN = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"

DOCKER_PUBLISH_YAML = """\
name: Build and Push Docker Image

on:
  workflow_run:
    workflows: ["E2E Container"]
    types: [completed]

permissions:
  contents: read

concurrency:
  group: docker-publish-${{ github.event.workflow_run.head_sha }}
  cancel-in-progress: false

jobs:
  gate:
    name: Determine release status
    runs-on: ubuntu-latest
    timeout-minutes: 10
    if: |
      github.event_name == 'workflow_run' &&
      github.event.workflow_run.event == 'push' &&
      github.event.workflow_run.head_repository.full_name == github.repository
    steps:
      - name: Determine
        run: echo "gate"

  docker-publish:
    name: Build and Push Docker Image (${{ matrix.variant }})
    needs: [quality, gate]
    if: >-
      always() && needs.variants.result == 'success' &&
      needs.variants.outputs.publish == 'true' &&
      !contains(github.event.workflow_run.head_commit.message || '', '[skip-docker]') &&
      ((github.event_name == 'workflow_run' &&
      github.event.workflow_run.conclusion == 'success' &&
      github.event.workflow_run.event == 'push' &&
      github.event.workflow_run.head_repository.full_name == github.repository &&
      github.event.workflow_run.head_branch == 'main' &&
      needs.gate.outputs.is_release == 'true') ||
      ((github.event_name == 'workflow_dispatch' || github.event_name == 'schedule') &&
      needs.quality.result == 'success'))
    runs-on: ubuntu-latest
    timeout-minutes: 30
    strategy:
      matrix:
        variant: [slim, alpine]
    steps:
      - name: Checkout code
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Build
        run: docker build -t nextdns-mcp .
"""

WEEKLY_MAINTENANCE_YAML = """\
name: Weekly Maintenance

on:
  schedule:
    - cron: '0 7 * * 0'
  workflow_dispatch:

permissions:
  contents: read
  pull-requests: write

concurrency:
  group: weekly-maintenance
  cancel-in-progress: false

jobs:
  check:
    name: Check for Changes
    runs-on: ubuntu-latest
    timeout-minutes: 20
    outputs:
      current_version: ${{ steps.detect.outputs.current_version }}
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Detect changes
        id: detect
        run: |
          set -euo pipefail
          echo "current_version=$(python3 scripts/version_sync.py get)" >> "$GITHUB_OUTPUT"

  prepare:
    name: Prepare maintenance PR
    needs: check
    runs-on: ubuntu-latest
    timeout-minutes: 30
    permissions:
      contents: write
      pull-requests: write
    outputs:
      pr_number: ${{ steps.open_pr.outputs.pr_number }}
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Upgrade dependencies
        run: uv lock --upgrade
      - name: Audit the upgraded lock
        run: |
          uv export --frozen --all-extras --no-emit-project --no-hashes \\
            --output-file "$RUNNER_TEMP/requirements-audit.txt"
          uvx --from 'pip-audit==2.10.1' pip-audit \\
            --requirement "$RUNNER_TEMP/requirements-audit.txt" --progress-spinner off
      - name: Push release branch
        env:
          BRANCH_NAME: release/v0.0.0
        run: |
          set -euo pipefail
          git push origin "$BRANCH_NAME"
      - name: Open pull request
        id: open_pr
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          BRANCH_NAME: release/v0.0.0
        run: |
          set -euo pipefail
          PR_URL=$(gh pr create --head "$BRANCH_NAME" --base main --title "chore: weekly maintenance")
          echo "pr_number=${PR_URL##* }" >> "$GITHUB_OUTPUT"

  wait-checks:
    name: Wait for PR Checks
    needs: [check, prepare]
    if: needs.prepare.result == 'success'
    runs-on: ubuntu-latest
    timeout-minutes: 100
    permissions:
      pull-requests: read
      checks: read
    outputs:
      checks_passed: ${{ steps.poll.outputs.checks_passed }}
      head_sha: ${{ steps.poll.outputs.head_sha }}
    steps:
      - name: Poll checks
        id: poll
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          PR_NUMBER: ${{ needs.prepare.outputs.pr_number }}
          REPO: ${{ github.repository }}
        run: |
          set -euo pipefail
          POLL_TIMEOUT_SECONDS=5400
          ATTEMPT=0
          HEAD_SHA=$(gh pr view "$PR_NUMBER" --repo "$REPO" --json headRefOid --jq '.headRefOid')
          if [ -z "$HEAD_SHA" ]; then
            echo "No check runs for $HEAD_SHA yet"
            exit 1
          fi
          REQUIRED_CHECKS=(
            "quality"
            "unit-tests"
            "pip-audit (uv.lock)"
            "Analyze (actions)"
            "Analyze (python)"
            "Container build (arm64 slim)"
            "Container build (arm64 alpine)"
            "E2E Container (slim)"
            "E2E Container (alpine)"
            "CodeQL"
            "Verify Release Labels"
            "Verify Version Sync"
            "openapi-lint"
          )
          REQUIRED_CHECKS_JSON=$(printf '%s\\n' "${REQUIRED_CHECKS[@]}" | jq -R -s -c 'split("\\n")')
          while true; do
            ATTEMPT=$((ATTEMPT + 1))
            if CHECK_RUN_PAGES=$(gh api --paginate \\
              "repos/${REPO}/commits/${HEAD_SHA}/check-runs?per_page=100" 2>/dev/null); then
              CHECKS_JSON=$(printf '%s\\n' "$CHECK_RUN_PAGES" | jq -s '[.[].check_runs[] | {name, status}]')
            else
              CHECKS_JSON="[]"
            fi
            MISSING=$(echo "$CHECKS_JSON" | jq -r --argjson required "$REQUIRED_CHECKS_JSON" '
              [$required[] | . as $name
                | select((map(select(.name == $name and .status != "completed")) | length) == 0)
                | .name] | join(" ")')
            NON_SUCCESS=$(echo "$CHECKS_JSON" | jq -r --argjson required "$REQUIRED_CHECKS_JSON" '
              [$required[] | . as $name
                | select((map(select(.name == $name and .status == "completed"
                  and .conclusion != "success")) | length) > 0)
                | .name] | join(" ")')
            if [ -n "$MISSING$NON_SUCCESS" ]; then
              echo "Required check(s) still outstanding at $HEAD_SHA: $MISSING $NON_SUCCESS"
            fi
            if [ "$ATTEMPT" -ge 90 ]; then
              echo "Timed out after ${POLL_TIMEOUT_SECONDS}s waiting for required checks at $HEAD_SHA"
              echo "checks_passed=false" >> "$GITHUB_OUTPUT"
              exit 1
            fi
            sleep 60
          done
          echo "All required checks passed at $HEAD_SHA"
          echo "checks_passed=true" >> "$GITHUB_OUTPUT"
          echo "head_sha=$HEAD_SHA" >> "$GITHUB_OUTPUT"

  review:
    name: Review Copilot Comments
    needs: [prepare, wait-checks]
    if: needs.wait-checks.outputs.checks_passed == 'true'
    runs-on: ubuntu-latest
    timeout-minutes: 10
    permissions:
      pull-requests: read
    outputs:
      safe_to_merge: ${{ steps.inspect.outputs.safe_to_merge }}
    steps:
      - name: Scan for critical feedback
        id: inspect
        run: echo "safe_to_merge=true"

  merge:
    name: Merge PR
    needs: [prepare, wait-checks, review]
    if: needs.review.outputs.safe_to_merge == 'true'
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      actions: write
      contents: write
      pull-requests: write
    steps:
      - name: Enable auto-merge and wait for completion
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          PR_NUMBER: ${{ needs.prepare.outputs.pr_number }}
          HEAD_SHA: ${{ needs.wait-checks.outputs.head_sha }}
          REPO: ${{ github.repository }}
        run: |
          set -euo pipefail
          if [ -z "$HEAD_SHA" ]; then
            echo "No verified head SHA; refusing to merge." >&2
            exit 1
          fi
          gh pr merge "$PR_NUMBER" --repo "$REPO" --merge --match-head-commit "$HEAD_SHA"
          STATE=$(gh pr view "$PR_NUMBER" --repo "$REPO" --json state --jq '.state')
          echo "merge state: $STATE"
      - name: Dispatch post-merge checks on the merge commit
        env:
          PR_NUMBER: ${{ needs.prepare.outputs.pr_number }}
          REPO: ${{ github.repository }}
        run: |
          set -euo pipefail
          MERGE_SHA=$(gh pr view "$PR_NUMBER" --repo "$REPO" --json mergeCommit --jq '.mergeCommit.oid')
          VALIDATE_REF="post-merge-validate/${MERGE_SHA}"
          gh workflow run e2e-container.yml --repo "$REPO" --ref "$VALIDATE_REF" -f allow_live_writes=true
          gh workflow run unit-tests.yml --repo "$REPO" --ref "$VALIDATE_REF"
          echo "Dispatched post-merge gates on ${VALIDATE_REF}"

  legacy: retired
"""
VERSION_BUMPER_YAML = """\
name: Version Bumper (Auto-Sync)

on:
  pull_request:
    types: [labeled]

concurrency:
  group: version-bumper-${{ github.event.pull_request.number }}
  cancel-in-progress: false

permissions:
  contents: read

env:
  VERSION_BUMP_FILES: __BUMP_FILES__

jobs:
  compute-bump:
    name: Compute the bump patch
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      contents: read
    outputs:
      head_sha: ${{ steps.make_patch.outputs.head_sha }}
      has_changes: ${{ steps.make_patch.outputs.has_changes }}
      next_version: ${{ steps.update_version.outputs.next_version }}
    steps:
      - name: Checkout PR Branch
        uses: __PIN__ # v7.0.1
        with:
          ref: ${{ github.head_ref }}
          persist-credentials: false
      - name: Checkout Main (Baseline)
        uses: __PIN__ # v7.0.1
        with:
          ref: main
          path: main-ref
          persist-credentials: false
      - name: Calculate and Update Version
        id: update_version
        run: |
          set -euo pipefail
          NEXT_V=$(python3 main-ref/scripts/version_sync.py bump --root . --baseline main-ref)
          echo "next_version=$NEXT_V" >> "$GITHUB_OUTPUT"
      - name: Refresh Lockfile
        run: uv lock
      - name: Build Bump Patch
        id: make_patch
        run: |
          set -euo pipefail
          echo "head_sha=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"
          read -r -a BUMP_FILES <<< "$VERSION_BUMP_FILES"
          git add -- "${BUMP_FILES[@]}"
          git diff --cached --binary > "$RUNNER_TEMP/version-bump.patch"
          echo "has_changes=true" >> "$GITHUB_OUTPUT"

  apply-bump:
    name: Apply the bump and push
    needs: compute-bump
    if: needs.compute-bump.outputs.has_changes == 'true'
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      contents: write
    steps:
      - name: Checkout PR Branch
        uses: __PIN__ # v7.0.1
        with:
          ref: ${{ github.head_ref }}
          persist-credentials: false
      - name: Checkout Main (Baseline)
        uses: __PIN__ # v7.0.1
        with:
          ref: main
          path: main-ref
          persist-credentials: false
      - name: Apply Patch
        env:
          EXPECTED_HEAD_SHA: ${{ needs.compute-bump.outputs.head_sha }}
          NEXT_VERSION: ${{ needs.compute-bump.outputs.next_version }}
        run: |
          set -euo pipefail
          HEAD_SHA=$(git rev-parse HEAD)
          if [[ ! "$EXPECTED_HEAD_SHA" =~ ^[0-9a-f]{40}$ ]]; then
            echo "Refusing malformed head_sha output." >&2
            exit 1
          fi
          if [ "$HEAD_SHA" != "$EXPECTED_HEAD_SHA" ]; then
            echo "PR head moved since the patch was generated." >&2
            exit 1
          fi
          git apply --index --binary "$RUNNER_TEMP/version-bump.patch"
          read -r -a BUMP_FILES <<< "$VERSION_BUMP_FILES"
          ALLOW_ARGS=()
          for file in "${BUMP_FILES[@]}"; do ALLOW_ARGS+=(-e "$file"); done
          STAGED=$(git diff --cached --no-renames --name-only)
          STATUS=0
          UNEXPECTED=$(printf '%s\\n' "$STAGED" | grep -vxF "${ALLOW_ARGS[@]}" | grep -v '^$') || STATUS=$?
          if [ "$STATUS" -gt 1 ]; then
            echo "Allowlist check could not run." >&2
            exit 1
          fi
          if [ -n "$UNEXPECTED" ]; then
            echo "Patch touches files outside the version-bump allowlist." >&2
            exit 1
          fi
          MODE_CHANGES=$(git diff --cached --summary)
          if [ -n "$MODE_CHANGES" ]; then
            echo "Patch contains file mode changes." >&2
            exit 1
          fi
          BAD_TYPES=$(git ls-files -s -- "${BUMP_FILES[@]}" | awk '$1 != "100644" { print $1, $4 }')
          if [ -n "$BAD_TYPES" ]; then
            echo "Staged bump files must be regular files." >&2
            exit 1
          fi
          VERSION_FILES=("${BUMP_FILES[@]:0:${#BUMP_FILES[@]}-1}")
          git checkout HEAD -- "${VERSION_FILES[@]}"
          python3 -I -S main-ref/scripts/version_sync.py bump --root . --baseline main-ref
          git add -- "${VERSION_FILES[@]}"
          BAD_TYPES=$(git ls-files -s -- "${BUMP_FILES[@]}" | awk '$1 != "100644" { print $1, $4 }')
          if [ -n "$BAD_TYPES" ]; then
            echo "Staged bump files must be regular files." >&2
            exit 1
          fi
          git show :pyproject.toml > "$RUNNER_TEMP/staged-pyproject.toml"
          git show :uv.lock > "$RUNNER_TEMP/staged-uv.lock"
          cat > "$RUNNER_TEMP/lockcheck.py" <<'LOCKCHECK'
          import re, sys, tomllib

          def canonical(name):
              return re.sub(r"[-_.]+", "-", str(name).lower())

          with open(sys.argv[2], "rb") as handle:
              doc = tomllib.load(handle)

          entries = [e for e in doc["package"] if canonical(e["name"]) == "nextdns-mcp"]
          if len(entries) != 1:
              sys.exit("expected exactly one nextdns-mcp entry in the staged lockfile")
          LOCKCHECK
          python3 -I -S "$RUNNER_TEMP/lockcheck.py" "$RUNNER_TEMP/staged-pyproject.toml" "$RUNNER_TEMP/staged-uv.lock"
      - name: Commit Bump
        run: |
          set -euo pipefail
          git commit -m "chore: bump version"
      - name: Push Bump
        env:
          HEAD_REF: ${{ github.head_ref }}
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
        run: |
          set -euo pipefail
          AUTH_HEADER=$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w 0)
          GIT_CONFIG_COUNT=1 \\
          GIT_CONFIG_KEY_0='http.https://github.com/.extraheader' \\
          GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $AUTH_HEADER" \\
          git push origin "$HEAD_REF"
"""

AUTO_RELEASE_YAML = """\
name: Auto Release

on:
  workflow_run:
    workflows: ["E2E Container"]
    types: [completed]
    branches: [main, "post-merge-validate/*"]

concurrency:
  group: auto-release-${{ github.event.workflow_run.head_sha }}
  cancel-in-progress: false

permissions:
  contents: write
  pull-requests: read
  actions: read

jobs:
  release:
    name: Create release
    if: >-
      (github.event.workflow_run.conclusion == 'success' &&
      github.event.workflow_run.head_branch == 'main' &&
      github.event.workflow_run.event == 'push') ||
      (github.event.workflow_run.event == 'workflow_dispatch' &&
      startsWith(github.event.workflow_run.head_branch, 'post-merge-validate/'))
    runs-on: ubuntu-latest
    timeout-minutes: 20
    steps:
      - name: Verify the release gate
        run: |
          set -euo pipefail
          echo "refusing to release unless the gate passes"
          git diff --quiet "compare/${HEAD_SHA}...main" || echo "gate ok"
      - name: Checkout workflow revision (release helpers)
        uses: __PIN__ # v7.0.1
        with:
          ref: ${{ github.workflow_sha }}
          path: workflow-ref
          sparse-checkout: scripts
          persist-credentials: false
      - name: Find merged PR and validate release labels
        if: github.event.workflow_run.conclusion == 'success'
        id: pr
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          HEAD_SHA: ${{ github.event.workflow_run.head_sha }}
          REPO: ${{ github.repository }}
        run: |
          set -euo pipefail
          merged=$(gh api "repos/$REPO/commits/$HEAD_SHA/pulls" \\
            --jq '[.[] | select(.merged_at != null)] | .[0] | .number')
          if [ -z "$merged" ] || [ "$merged" = "null" ]; then
            echo "No merged PR found for $HEAD_SHA; skipping release."
            echo "proceed=false" >> "$GITHUB_OUTPUT"
            exit 0
          fi
          pr_json=$(gh api "repos/$REPO/pulls/$merged")
          head_repo=$(printf '%s' "$pr_json" | jq -r '.head.repo.full_name // ""')
          echo "pr_number=$merged" >> "$GITHUB_OUTPUT"
          if [ "$head_repo" != "$REPO" ]; then
            echo "Head repository '${head_repo:-unavailable}' is not $REPO; skipping release."
            echo "proceed=false" >> "$GITHUB_OUTPUT"
            exit 0
          fi
          labels=$(printf '%s' "$pr_json" | jq -c '[.labels[].name]')
          if ! policy=$(python3 workflow-ref/scripts/release_policy.py evaluate --labels-json "$labels"); then
            echo "::error::could not evaluate the release-label policy; refusing to release." >&2
            exit 1
          fi
          if ! printf '%s' "$policy" | jq -e 'type == "object" and (.valid | type == "boolean") and \
(.errors | type == "array") and ((.bump | type) == "string" or .bump == null)' > /dev/null; then
            echo "::error::release_policy.py returned an unreadable decision; refusing to release." >&2
            exit 1
          fi
          proceed=$(printf '%s' "$policy" | jq -r 'if .valid and .bump != null then "true" else "false" end')
          echo "proceed=$proceed" >> "$GITHUB_OUTPUT"
      - name: Checkout release tree
        if: steps.pr.outputs.proceed == 'true'
        uses: __PIN__ # v7.0.1
        with:
          ref: ${{ github.event.workflow_run.head_sha }}
          path: release-tree
          persist-credentials: false
      - name: Extract Project Version
        if: steps.pr.outputs.proceed == 'true'
        run: |
          set -euo pipefail
          TAG="v$(python3 workflow-ref/scripts/version_sync.py get --root release-tree)"
          echo "tag=$TAG" >> "$GITHUB_OUTPUT"
      - name: Generate Release Notes and Create Release
        if: steps.pr.outputs.proceed == 'true'
        uses: actions/github-script@60a0d83039c74a4aee543508d2ffcb1c3799cdea # v7.0.1
        with:
          script: |
            const existing = await github.rest.repos.getReleaseByTag({ tag });
            if (existing) {
              core.info("release already exists");
            } else {
              await github.rest.repos.createRelease({
                tag,
                target_commitish: headSha,
              });
            }
      - name: Delete post-merge validation ref
        if: always()
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          REPO: ${{ github.repository }}
          VALIDATE_REF: post-merge-validate/${{ github.event.workflow_run.head_sha }}
        run: |
          set -euo pipefail
          if ! out=$(gh api --method DELETE "repos/${REPO}/git/refs/heads/${VALIDATE_REF}" 2>&1); then
            case "$out" in
              *"Reference does not exist"*|*"Not Found"*) : ;;
              *) echo "::warning::Failed to delete ${VALIDATE_REF}: ${out}" ;;
            esac
          fi
"""

VERSION_GUARD_YAML = """\
name: Version Guard

on:
  pull_request:
    types: [opened, synchronize, reopened, labeled]
  merge_group:

concurrency:
  group: version-guard-${{ github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

permissions:
  contents: read
  pull-requests: read

jobs:
  check-labels:
    name: Verify Release Labels
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      contents: read
      pull-requests: read
    steps:
      - name: Pass through in merge queue
        if: github.event_name == 'merge_group'
        run: echo "labels were validated on the PR before queueing"
      - name: Checkout main (baseline) for the label policy
        if: github.event_name != 'merge_group'
        uses: __PIN__ # v7.0.1
        with:
          ref: main
          path: main
          sparse-checkout: scripts
          persist-credentials: false
      - name: Validate Labels
        if: github.event_name != 'merge_group'
        env:
          PR_LABELS: ${{ toJson(github.event.pull_request.labels.*.name) }}
        run: |
          set -euo pipefail
          LABELS="$PR_LABELS"
          SCRIPT="main/scripts/release_policy.py"
          policy=$(python3 "$SCRIPT" evaluate --labels-json "$LABELS" 2>&1) || policy_status=$?
          if [ "${policy_status:-0}" -ne 0 ]; then
            echo "::error::release_policy.py failed" >&2
            exit 1
          fi
          if printf '%s' "$policy" | jq -e '(.errors | index("no_release_with_bump")) != null' > /dev/null; then
            echo "::error::no-release label cannot ship with a bump label" >&2
            exit 1
          fi
          echo "label policy accepted"

  check-sync:
    name: Verify Version Sync
    needs: check-labels
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Verify version sync
        run: python3 scripts/version_sync.py check
"""
E2E_CONTAINER_YAML = """\
name: E2E Container

on:
  workflow_dispatch:
    inputs:
      allow_live_writes:
        description: 'Run the live-write suite'
        type: boolean
        default: 'false'

concurrency:
  group: nextdns-live-api
  cancel-in-progress: false
  queue: max

permissions:
  contents: read

jobs:
  e2e:
    name: E2E Container (${{ matrix.variant }})
    runs-on: ubuntu-latest
    timeout-minutes: 120
    strategy:
      fail-fast: false
      max-parallel: 1
      matrix:
        variant: [slim, alpine]
    permissions:
      contents: read
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Build the image
        run: docker build -t nextdns-mcp:e2e .
      - name: Start MCP Server Container (${{ matrix.variant }})
        env:
          NEXTDNS_API_KEY: ${{ secrets.NEXTDNS_API_KEY }}
          NEXTDNS_PLOT_PROFILE: ${{ secrets.NEXTDNS_PLOT_PROFILE }}
        run: |
          PROTECTED_ENV=()
          if [ -n "${NEXTDNS_PLOT_PROFILE}" ]; then
            PROTECTED_ENV=(NEXTDNS_PROTECTED_PROFILES="${NEXTDNS_PLOT_PROFILE}")
          fi
          bash scripts/start_container.sh \\
            "nextdns-mcp:${{ matrix.variant }}" \\
            nextdns-container-e2e 8000 \\
            "NEXTDNS_API_KEY=${NEXTDNS_API_KEY}" \\
            NEXTDNS_READABLE_PROFILES="ALL" \\
            NEXTDNS_WRITABLE_PROFILES="ALL" \\
            NEXTDNS_TOOL_SEARCH="off" \\
            MCP_TRANSPORT="http" \\
            MCP_HOST="0.0.0.0" \\
            MCP_PORT="8000" \\
            ${PROTECTED_ENV[@]+"${PROTECTED_ENV[@]}"}
      - name: Start container with an invalid credential for the /health check (${{ matrix.variant }})
        run: |
          bash scripts/start_container.sh \\
            "nextdns-mcp:${{ matrix.variant }}" \\
            nextdns-container-e2e-health 8001 \\
            "NEXTDNS_API_KEY=e2e-invalid-key-not-a-real-credential" \\
            NEXTDNS_READABLE_PROFILES="ALL" \\
            MCP_TRANSPORT="http" \\
            MCP_HOST="0.0.0.0" \\
            MCP_PORT="8000"
      - name: Validate /health readiness probe with an invalid credential (${{ matrix.variant }})
        run: |
          uv run python scripts/run_container_e2e.py \\
            --health-url http://127.0.0.1:8001/health \\
            --health-only \\
            --api-key "e2e-invalid-key-not-a-real-credential"
      - name: Start container with generative UI enabled (${{ matrix.variant }})
        run: |
          bash scripts/start_container.sh \\
            "nextdns-mcp:${{ matrix.variant }}" \\
            nextdns-container-e2e-prefab 8002 \\
            "NEXTDNS_API_KEY=e2e-invalid-key-not-a-real-credential" \\
            NEXTDNS_GENERATIVE_UI="on" \\
            NEXTDNS_TOOL_SEARCH="off" \\
            MCP_TRANSPORT="http" \\
            MCP_HOST="0.0.0.0" \\
            MCP_PORT="8000"
      - name: Run E2E validation against container (${{ matrix.variant }})
        env:
          NEXTDNS_API_KEY: ${{ secrets.NEXTDNS_API_KEY }}
        run: |
          echo "running the live suite under the repo-wide queue"
"""

UNIT_TESTS_YAML = """\
name: Unit Tests

on:
  push:
    branches: [main]
  pull_request:

concurrency:
  group: unit-tests-${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

permissions:
  contents: read

jobs:
  quality:
    name: quality
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Lint
        run: uv run ruff check src tests scripts

  unit-tests:
    name: unit-tests
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Test
        run: uv run pytest tests/unit

  legacy: retired
"""

CODEQL_YAML = """\
name: CodeQL

on:
  push:
    branches: [main]
  pull_request:

concurrency:
  group: codeql-${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

permissions:
  actions: read
  contents: read
  security-events: write

jobs:
  analyze:
    name: Analyze (${{ matrix.language }})
    runs-on: ubuntu-latest
    timeout-minutes: 30
    strategy:
      fail-fast: false
      matrix:
        include:
          - language: actions
            build-mode: none
          - language: python
            build-mode: none
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Analyze
        run: echo "analyzing ${{ matrix.language }}"
"""

PREMERGE_CONTAINER_BUILD_YAML = """\
name: Pre-merge Container Build

on:
  pull_request:

concurrency:
  group: premerge-container-build-${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  container-build:
    name: Container build (${{ matrix.arch }} ${{ matrix.variant }})
    runs-on: ubuntu-latest
    timeout-minutes: 60
    strategy:
      fail-fast: false
      matrix:
        arch: [arm64]
        variant: [slim, alpine]
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Build and smoke-test the image
        run: docker build -t nextdns-mcp:premerge .
"""

OPENAPI_LINT_YAML = """\
name: OpenAPI Lint

on:
  push:
    branches: [main]
  pull_request:

permissions:
  contents: read

jobs:
  openapi-lint:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Lint OpenAPI spec
        run: npm run lint:openapi
"""

DEPENDENCY_AUDIT_YAML = """\
name: Dependency Audit

on:
  push:
    branches: [main]
  schedule:
    - cron: '0 6 * * 1'

concurrency:
  group: dependency-audit-${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

permissions:
  contents: read

jobs:
  pip-audit:
    name: pip-audit (uv.lock)
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Export locked dependencies
        run: |
          uv export --frozen --all-extras --no-emit-project --no-hashes \\
            --output-file "$RUNNER_TEMP/requirements-audit.txt"
      - name: Run pip-audit
        run: |
          uvx --from 'pip-audit==2.10.1' pip-audit \\
            --requirement "$RUNNER_TEMP/requirements-audit.txt" --progress-spinner off
"""

# A ``.yaml``-extension workflow: the fleet scans must see both extensions, so
# this one stays clean in the pristine fixture and every scan mutation of it
# proves the extension is not blind.
DOCS_SYNC_YAML = """\
name: Nightly Docs Sync

on:
  schedule:
    - cron: '0 5 * * *'

concurrency:
  group: nightly-docs-${{ github.ref }}
  cancel-in-progress: false

permissions:
  contents: read

jobs:
  sync:
    name: Nightly Docs Sync
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - name: Checkout
        uses: __PIN__ # v7.0.1
        with:
          persist-credentials: false
      - name: Sync
        run: echo "syncing docs"
"""

DOCKERFILE_SLIM = """\
FROM python:3.15-slim AS builder
ENV BUILDER_ONLY=1
RUN mkdir -p /deno && touch /deno/deno
FROM python:3.15-slim
ENV PYTHONPATH=/install:/app/src \\
    PATH=/usr/local/bin:$PATH \\
    FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto \\
    PREFAB_BUNDLED_RENDERER=1
COPY --from=builder /deno/deno /usr/local/bin/deno
COPY src/ /app/src/
RUN useradd --create-home --shell /usr/sbin/nologin appuser
USER appuser
LABEL org.opencontainers.image.version="0.0.0"
"""

DOCKERFILE_ALPINE = """\
FROM python:3.15-alpine
ENV PYTHONPATH=/install:/app/src \\
    PATH=/usr/local/bin:$PATH \\
    FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto \\
    PREFAB_BUNDLED_RENDERER=1
RUN --mount=type=bind,source=.dvmrc,target=/tmp/deno-build/.dvmrc \\
    apk add --no-cache deno
COPY src/ /app/src/
RUN adduser -D -s /sbin/nologin appuser
USER appuser
LABEL org.opencontainers.image.version="0.0.0"
"""

GITIGNORE = """\
.env
artifacts/
base-record/
.worktrees/
!.npmrc
"""

DOCKERIGNORE = """\
.worktrees/
base-record/
__pycache__/
"""

PYPROJECT_TOML = """\
[project]
name = "nextdns-mcp"
version = "0.0.0"

[tool.ruff]
line-length = 120
extend-exclude = [".worktrees"]
"""

ENV_EXAMPLE = """\
# NextDNS MCP Server Configuration
# NEXTDNS_API_KEY=your-api-key-here
# Optional: REST base URL
# NEXTDNS_API_BASE=https://api.nextdns.io
"""


def _write_workflow_repo(root: Path) -> Path:
    """Write the full synthetic repository the workflow checker validates.

    Every workflow, ignore file, image definition, and the example env are
    built here from plain strings, so no test ever reads the live repository.
    The pinned condition fragments are hardcoded literals: drift in the
    checker's constants must fail this fixture, not ride along with it.
    """
    workflows = root / ".github" / "workflows"
    workflows.mkdir(parents=True)
    bump_files = " ".join([vf.path for vf in check_workflows.version_sync.VERSION_FILES] + ["uv.lock"])
    texts = {
        "docker-publish.yml": DOCKER_PUBLISH_YAML,
        "weekly-maintenance.yml": WEEKLY_MAINTENANCE_YAML,
        "version-bumper.yml": VERSION_BUMPER_YAML.replace("__BUMP_FILES__", bump_files),
        "auto-release.yml": AUTO_RELEASE_YAML,
        "version-guard.yml": VERSION_GUARD_YAML,
        "e2e-container.yml": E2E_CONTAINER_YAML,
        "unit-tests.yml": UNIT_TESTS_YAML,
        "codeql.yml": CODEQL_YAML,
        "premerge-container-build.yml": PREMERGE_CONTAINER_BUILD_YAML,
        "openapi-lint.yml": OPENAPI_LINT_YAML,
        "dependency-audit.yml": DEPENDENCY_AUDIT_YAML,
        "docs-sync.yaml": DOCS_SYNC_YAML,
    }
    for name, text in texts.items():
        (workflows / name).write_text(text.replace("__PIN__", PIN), encoding="utf-8")
    # Workflow-less .github files: an empty document and a scalar document
    # each exercise a different fail-closed path of the scanner.
    (root / ".github" / "empty.yaml").write_text("", encoding="utf-8")
    (root / ".github" / "scalar.yaml").write_text("just a scalar note\n", encoding="utf-8")
    (root / "Dockerfile").write_text(DOCKERFILE_SLIM, encoding="utf-8")
    (root / "Dockerfile.alpine").write_text(DOCKERFILE_ALPINE, encoding="utf-8")
    (root / ".gitignore").write_text(GITIGNORE, encoding="utf-8")
    (root / ".dockerignore").write_text(DOCKERIGNORE, encoding="utf-8")
    (root / "pyproject.toml").write_text(PYPROJECT_TOML, encoding="utf-8")
    (root / ".env.example").write_text(ENV_EXAMPLE, encoding="utf-8")
    return root


def _all_errors(root: Path) -> list[str]:
    """Both scans of the fixture repository, exactly as main() runs them."""
    return check_workflows.check_workflows(root / ".github") + check_workflows.check_repo(root)


def _run_mutations(repo: Path, mutations: tuple[tuple[str, str, str, str], ...]) -> None:
    """For each ``(path, old, new, expected_fragment)``: apply the edit, require
    the checker to report the fragment, and restore the pristine file.

    Each mutation is judged on its own against the pristine fixture, so one
    mutation cannot hide behind another mutation's errors.
    """
    for rel, old, new, fragment in mutations:
        path = repo / rel
        original = path.read_text(encoding="utf-8")
        assert old in original, f"mutation anchor {old!r} is missing from {rel}"
        path.write_text(original.replace(old, new, 1), encoding="utf-8")
        try:
            errors = _all_errors(repo)
            matching = [err for err in errors if fragment in err]
            assert matching, f"mutation {rel!r} did not report {fragment!r}: {errors!r}"
        finally:
            path.write_text(original, encoding="utf-8")


WF = ".github/workflows/"

# The weekly prepare audit step, verbatim, so a mutation can delete it whole.
AUDIT_STEP = """\
      - name: Audit the upgraded lock
        run: |
          uv export --frozen --all-extras --no-emit-project --no-hashes \\
            --output-file "$RUNNER_TEMP/requirements-audit.txt"
          uvx --from 'pip-audit==2.10.1' pip-audit \\
            --requirement "$RUNNER_TEMP/requirements-audit.txt" --progress-spinner off
"""


def test_check_workflows_passes_on_valid_fixture(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The full synthetic repository passes both scans and main() says so."""
    root = _write_workflow_repo(tmp_path)
    assert check_workflows.main(["--root", str(root / ".github")]) == 0
    assert "Workflow security invariants passed." in capsys.readouterr().out


def test_check_workflows_main_reports_failures(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A violated invariant reddens main() and lands on stderr, not stdout."""
    root = _write_workflow_repo(tmp_path)
    (root / ".github" / "workflows" / "unit-tests.yml").write_text(
        "jobs:\n  build:\n    permissions: write-all\n    steps:\n      - uses: actions/checkout@v4\n",
        encoding="utf-8",
    )
    assert check_workflows.main(["--root", str(root / ".github")]) == 1
    err = capsys.readouterr().err
    assert "unpinned uses" in err
    assert "write-all permissions" in err


def _valid_docker_publish_yaml() -> str:
    return (
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  gate:\n"
        f"    if: >-\n      {check_workflows.EXPECTED_GATE_CONDITION}\n"
        "    steps:\n"
        "      - uses: actions/checkout@0123456789abcdef0123456789abcdef01234567\n"
        "  docker-publish:\n"
        "    needs: [quality, gate]\n"
        f"    if: {check_workflows.EXPECTED_PUBLISH_CONDITION}\n"
        "    steps:\n"
        "      - uses: ./local-action\n"
    )


def test_check_workflows_catches_all_security_violations(tmp_path: Path) -> None:
    root = tmp_path / ".github"
    wf = root / "workflows"
    wf.mkdir(parents=True)
    assert check_workflows.main(["--root", str(root)]) == 1

    (wf / "ci.yml").write_text(
        "jobs:\n  build:\n    permissions: write-all\n    steps:\n      - uses: actions/checkout@v4\n",
        encoding="utf-8",
    )
    (wf / "docker-publish.yml").write_text(
        "jobs:\n"
        "  gate:\n"
        "    if: github.event_name == 'push'\n"
        "  docker-publish:\n"
        "    needs: quality\n"
        "    if: always()\n",
        encoding="utf-8",
    )
    errors = check_workflows.check_workflows(root)
    assert any("unpinned uses" in err for err in errors)
    assert any("write-all permissions" in err for err in errors)
    assert any("missing top-level permissions block" in err for err in errors)
    assert any("permissions.contents" in err for err in errors)
    assert any("gate if changed" in err for err in errors)
    assert any("job needs must include quality and gate" in err for err in errors)
    assert any("job if changed" in err for err in errors)


def test_check_workflows_gate_publish_and_needs_variants(tmp_path: Path) -> None:
    base = _valid_docker_publish_yaml()

    def errors_for(name: str, content: str) -> list[str]:
        root = tmp_path / name
        wf = root / "workflows"
        wf.mkdir(parents=True)
        (wf / "docker-publish.yml").write_text(content, encoding="utf-8")
        return check_workflows.check_workflows(root)

    write_perms = errors_for("write_perms", base.replace("contents: read", "contents: write"))
    assert any("permissions.contents: 'write'" in err for err in write_perms)

    gate_block = f"    if: >-\n      {check_workflows.EXPECTED_GATE_CONDITION}\n"
    missing_gate_if = errors_for("missing_gate_if", base.replace(gate_block, ""))
    assert any("missing gate if" in err for err in missing_gate_if)

    publish_if_line = f"    if: {check_workflows.EXPECTED_PUBLISH_CONDITION}\n"
    missing_publish_if = errors_for("missing_publish_if", base.replace(publish_if_line, ""))
    assert any("job if changed" in err and "missing if" in err for err in missing_publish_if)

    empty_needs = errors_for("empty_needs", base.replace("needs: [quality, gate]", "needs: []"))
    assert any("empty needs" in err for err in empty_needs)

    non_scalar_needs = errors_for(
        "non_scalar_needs", base.replace("needs: [quality, gate]", "needs: [quality, {a: 1}]")
    )
    assert any("job needs must include quality and gate: 'quality'" in err for err in non_scalar_needs)

    mixed_needs = errors_for("mixed_needs", base.replace("needs: [quality, gate]", "needs: [quality, {a: 1}, gate]"))
    assert not any("job needs must include" in err for err in mixed_needs)


def test_check_workflows_weekly_prepare_mutations(tmp_path: Path) -> None:
    """The prepare gate's upgrade, audit pin, and export-flag contracts."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (WF + "weekly-maintenance.yml", "uv lock --upgrade", "uv lock", "prepare must still upgrade dependencies"),
            (WF + "weekly-maintenance.yml", AUDIT_STEP, "", "prepare must run pip-audit against the upgraded lock"),
            (
                WF + "weekly-maintenance.yml",
                "uv export --frozen",
                "uv sync --frozen",
                "must read the locked graph (uv export)",
            ),
            (WF + "dependency-audit.yml", "'pip-audit==2.10.1'", "'pip-audit'", "no longer pins pip-audit"),
            (
                WF + "weekly-maintenance.yml",
                "'pip-audit==2.10.1'",
                "'pip-audit==9.9.9'",
                "scanner pin must match dependency-audit.yml",
            ),
            (WF + "dependency-audit.yml", " --no-hashes", "", "changed its export flags; update --no-hashes"),
            (WF + "weekly-maintenance.yml", " --frozen", "", "must match dependency-audit.yml on --frozen"),
        ),
    )


def test_check_workflows_weekly_gate_and_merge_mutations(tmp_path: Path) -> None:
    """The weekly gate's head export, jq shape, poll fragments, and merge binding."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "weekly-maintenance.yml",
                "head_sha: ${{ steps.poll.outputs.head_sha }}",
                "head_sha: ${{ steps.poll.outputs.other }}",
                "must export the verified head as outputs.head_sha",
            ),
            (
                WF + "weekly-maintenance.yml",
                "MISSING=$(echo",
                "OUTSTANDING=$(echo",
                "the MISSING jq program is missing",
            ),
            (WF + "weekly-maintenance.yml", 'CHECKS_JSON="[]"', 'CHECKS_JSON=""', "wait-checks poll is missing"),
            (
                WF + "weekly-maintenance.yml",
                "          sleep 60",
                '          false || echo "[]"\n          sleep 60',
                "must not contain",
            ),
            (
                WF + "weekly-maintenance.yml",
                "HEAD_SHA: ${{ needs.wait-checks.outputs.head_sha }}",
                "HEAD_SHA: ${{ github.sha }}",
                "merge must bind HEAD_SHA",
            ),
            (
                WF + "weekly-maintenance.yml",
                "HEAD_SHA: ${{ needs.wait-checks.outputs.head_sha }}\n          REPO: ${{ github.repository }}",
                "HEAD_SHA: ${{ needs.wait-checks.outputs.head_sha }}\n          REPO: ${{ github.repository_owner }}",
                "merge must set REPO",
            ),
            (WF + "weekly-maintenance.yml", ' --match-head-commit "$HEAD_SHA"', "", "merge must keep"),
            (
                WF + "weekly-maintenance.yml",
                'gh workflow run e2e-container.yml --repo "$REPO" --ref "$VALIDATE_REF" -f allow_live_writes=true',
                'gh workflow run e2e-container.yml --repo "$REPO" --ref main',
                "must not target --ref main",
            ),
            (
                WF + "weekly-maintenance.yml",
                "  merge:\n    name: Merge PR",
                "  merged:\n    name: Merge PR",
                "merge job is missing or is not a mapping",
            ),
            (
                WF + "weekly-maintenance.yml",
                "  legacy: retired",
                "  legacy: retired\n  release:\n    runs-on: ubuntu-latest\n"
                "    steps:\n      - name: publish\n        run: gh release create v1",
                "must not add a release job",
            ),
            (
                WF + "weekly-maintenance.yml",
                "  legacy: retired",
                "  legacy: retired\n  stray:\n    runs-on: ubuntu-latest\n"
                "    steps:\n      - name: poke\n        run: gh release view v1",
                "calls gh without --repo and has no checkout",
            ),
            (
                WF + "weekly-maintenance.yml",
                'HEAD_SHA=$(gh pr view "$PR_NUMBER" --repo "$REPO" --json headRefOid --jq \'.headRefOid\')',
                'HEAD_SHA="deadbeef"',
                "wait-checks must query the pull request",
            ),
            (
                WF + "weekly-maintenance.yml",
                'gh pr merge "$PR_NUMBER" --repo "$REPO" --merge',
                'gh pr merge "$PR_NUMBER" --merge',
                "merge calls gh pr without repository context",
            ),
            (WF + "weekly-maintenance.yml", '            "openapi-lint"\n', "", "required gate misses produced checks"),
            (
                WF + "weekly-maintenance.yml",
                '            "CodeQL"\n',
                '            "CodeQL"\n            "ghost-check"\n',
                "required gate names checks no workflow produces",
            ),
            (
                WF + "weekly-maintenance.yml",
                "REQUIRED_CHECKS=(",
                "REQUIRED_NAMES=(",
                "must declare the REQUIRED_CHECKS array",
            ),
            (
                WF + "weekly-maintenance.yml",
                "        id: poll\n",
                "        id: polling\n",
                "wait-checks must define exactly one poll step (found 0)",
            ),
            (
                WF + "weekly-maintenance.yml",
                "    needs: [prepare, wait-checks, review]",
                "    needs: [prepare, wait-checks]",
                "merge must wait on wait-checks and review",
            ),
            (
                WF + "weekly-maintenance.yml",
                "    if: needs.review.outputs.safe_to_merge == 'true'",
                "    if: needs.wait-checks.outputs.checks_passed == 'true'",
                "merge must run only when the review gate clears",
            ),
            (
                WF + "weekly-maintenance.yml",
                "  legacy: retired",
                "  legacy: retired\n  rogue:\n    runs-on: ubuntu-latest\n"
                "    steps:\n      - name: publish\n        run: gh api --method POST repos/o/r/releases\n",
                "must not create releases",
            ),
            (
                WF + "weekly-maintenance.yml",
                "  legacy: retired",
                "  legacy: retired\n  rogue:\n    runs-on: ubuntu-latest\n"
                "    steps:\n      - name: script\n"
                "        uses: actions/github-script@3a2844b7e9c422d3c10d287c895573f7108da1b3\n"
                "        with:\n          script: github.rest.repos.listReleases({})\n",
                "must not run actions/github-script",
            ),
            (
                WF + "weekly-maintenance.yml",
                "  legacy: retired",
                "  legacy: retired\n  rogue:\n    runs-on: ubuntu-latest\n"
                '    steps:\n      - name: publish\n        run: node -e "github.rest.repos.createRelease({})"\n',
                "must not create releases",
            ),
        ),
    )


def test_check_workflows_version_bumper_mutations(tmp_path: Path) -> None:
    """The bumper's allowlist source, re-lock leg, single write leg, and the
    exact workflow-level permission shape."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "version-bumper.yml",
                "Dockerfile.alpine uv.lock",
                "Dockerfile.alpine",
                "VERSION_BUMP_FILES must equal",
            ),
            (
                WF + "version-bumper.yml",
                'git add -- "${BUMP_FILES[@]}"',
                "git add .",
                "compute-bump must stage from VERSION_BUMP_FILES",
            ),
            (
                WF + "version-bumper.yml",
                "permissions:\n  contents: read\n\nenv:",
                "permissions:\n  contents: write\n\nenv:",
                "workflow-level permissions must be exactly contents: read",
            ),
            (
                WF + "version-bumper.yml",
                "permissions:\n  contents: read\n\nenv:",
                "permissions:\n  contents: read\n  id-token: write\n\nenv:",
                "workflow-level permissions must be exactly contents: read",
            ),
            (
                WF + "version-bumper.yml",
                "    permissions:\n      contents: read\n    outputs:",
                "    permissions:\n      contents: read\n      id-token: write\n    outputs:",
                "permissions must be exactly contents: read",
            ),
            (WF + "version-bumper.yml", "run: uv lock", "run: uv sync", "lost the leg that re-locks"),
            (
                WF + "version-bumper.yml",
                "    permissions:\n      contents: write",
                "    permissions:\n      contents: read",
                "exactly one leg may hold contents: write (found 0)",
            ),
            (
                WF + "version-bumper.yml",
                "    outputs:\n      head_sha:",
                "    permissions:\n      contents: write\n    outputs:\n      head_sha:",
                "exactly one leg may hold contents: write (found 2)",
            ),
        ),
    )


def test_check_workflows_auto_release_mutations(tmp_path: Path) -> None:
    """The trigger branches, the pinned release condition, the gate, and the
    ref cleanup. The condition is compared whole, so every clause edit — a
    swapped event, an added dispatch, a weakened scope — reddens the same
    pinned-shape error."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "auto-release.yml",
                'branches: [main, "post-merge-validate/*"]',
                "branches: [main]",
                "must watch main and post-merge-validate/* branches",
            ),
            (WF + "auto-release.yml", "  workflow_run:\n", "  workflow_dispatch:\n", "must trigger on workflow_run"),
            (
                WF + "auto-release.yml",
                "github.event.workflow_run.event == 'push') ||",
                "github.event.workflow_run.event == 'pull_request') ||",
                "release condition must stay the pinned",
            ),
            (
                WF + "auto-release.yml",
                "github.event.workflow_run.event == 'push') ||",
                "github.event.workflow_run.event == 'push' && "
                "github.event.workflow_run.event == 'workflow_dispatch') ||",
                "release condition must stay the pinned",
            ),
            (
                WF + "auto-release.yml",
                "github.event.workflow_run.event == 'workflow_dispatch' &&",
                "github.event.workflow_run.event == 'schedule' &&",
                "release condition must stay the pinned",
            ),
            (
                WF + "auto-release.yml",
                "startsWith(github.event.workflow_run.head_branch, 'post-merge-validate/')",
                "startsWith(github.event.workflow_run.head_branch, 'refs/heads/')",
                "release condition must stay the pinned",
            ),
            (
                WF + "auto-release.yml",
                "      - name: Verify the release gate\n"
                "        run: |\n"
                "          set -euo pipefail\n"
                '          echo "refusing to release unless the gate passes"\n'
                '          git diff --quiet "compare/${HEAD_SHA}...main" || echo "gate ok"\n',
                "      - name: Verify the release gate\n",
                "the release gate must",
            ),
            (
                WF + "auto-release.yml",
                "Delete post-merge validation ref",
                "Delete stale ref",
                "must clean up the post-merge validation ref",
            ),
            (
                WF + "auto-release.yml",
                "                target_commitish: headSha,\n",
                "                target_commitish: 'main',\n",
                "must target the tested head",
            ),
        ),
    )


def test_check_workflows_auto_release_contract_mutations(tmp_path: Path) -> None:
    """The #1059 release-job contracts: every checkout owns a distinct,
    non-escaping subdirectory (a root checkout deletes the helper checkouts a
    later step still needs), the label step consults the one shared policy CLI
    with the ineligible-head short-circuit ahead of it and the decision shape
    validated before proceed is derived, both guard blocks terminate verbatim
    and the derivation publishes its result, the helpers are checked out
    before the steps that consume them, the version step assigns the tag
    verbatim from the helper's output and publishes it, and every downstream
    step gates on the label step's proceed."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (WF + "auto-release.yml", "path: workflow-ref", "path: .", "a checkout targets the workspace root"),
            (WF + "auto-release.yml", "path: release-tree", "path: workflow-ref", "checkouts share a directory"),
            (WF + "auto-release.yml", "path: release-tree", "path: ./workflow-ref", "checkouts share a directory"),
            (
                WF + "auto-release.yml",
                "path: release-tree",
                "path: ../outside",
                "a checkout target escapes the workspace root",
            ),
            (
                WF + "auto-release.yml",
                "path: release-tree",
                "path: /etc",
                "a checkout target escapes the workspace root",
            ),
            (
                WF + "auto-release.yml",
                "- name: Find merged PR and validate release labels",
                "- name: Find merged PR",
                "the release job lost its label-policy step",
            ),
            (
                WF + "auto-release.yml",
                "workflow-ref/scripts/release_policy.py",
                "workflow-ref/scripts/other_policy.py",
                "must evaluate labels through the shared policy CLI",
            ),
            (
                WF + "auto-release.yml",
                """labels=$(printf '%s' "$pr_json" | jq -c '[.labels[].name]')""",
                """labels=$(printf '%s' "$pr_json" | jq -c '[.labels[].name] | map(select(. == "bump-patch"))')""",
                "inline bump evaluation is banned",
            ),
            (
                WF + "auto-release.yml",
                '.head.repo.full_name // ""',
                ".head.repo.full_name",
                "must compare the head repository's full name",
            ),
            (
                WF + "auto-release.yml",
                '.head.repo.full_name // ""',
                ".head.repo.fork // .head.repo.full_name",
                "the fork flag reads back as",
            ),
            (
                WF + "auto-release.yml",
                'if [ "$head_repo" != "$REPO" ]; then',
                'if [ "$head_repo" = "$REPO" ]; then',
                "must short-circuit ineligible head repositories before the policy helper",
            ),
            (
                WF + "auto-release.yml",
                'if [ "$head_repo" != "$REPO" ]; then\n'
                "            echo \"Head repository '${head_repo:-unavailable}' is not $REPO; skipping release.\"\n"
                '            echo "proceed=false" >> "$GITHUB_OUTPUT"\n'
                "            exit 0\n"
                "          fi\n"
                """          labels=$(printf '%s' "$pr_json" | jq -c '[.labels[].name]')\n"""
                "          if ! policy=$(python3 workflow-ref/scripts/release_policy.py "
                'evaluate --labels-json "$labels"); then\n'
                '            echo "::error::could not evaluate the release-label policy; refusing to release." >&2\n'
                "            exit 1\n"
                "          fi\n",
                """          labels=$(printf '%s' "$pr_json" | jq -c '[.labels[].name]')\n"""
                "          if ! policy=$(python3 workflow-ref/scripts/release_policy.py "
                'evaluate --labels-json "$labels"); then\n'
                '            echo "::error::could not evaluate the release-label policy; refusing to release." >&2\n'
                "            exit 1\n"
                "          fi\n"
                '          if [ "$head_repo" != "$REPO" ]; then\n'
                "            echo \"Head repository '${head_repo:-unavailable}' is not $REPO; skipping release.\"\n"
                '            echo "proceed=false" >> "$GITHUB_OUTPUT"\n'
                "            exit 0\n"
                "          fi\n",
                "must short-circuit ineligible head repositories before the policy helper",
            ),
            (
                WF + "auto-release.yml",
                "proceed=$(printf",
                "verdict=$(printf",
                "must validate the decision's shape before deriving proceed",
            ),
            (
                WF + "auto-release.yml",
                """jq -e 'type == "object" and (.valid | type == "boolean") and (.errors | type == "array") and \
((.bump | type) == "string" or .bump == null)'""",
                "jq -r '.valid'",
                "must validate the decision's shape before deriving proceed",
            ),
            (
                WF + "auto-release.yml",
                "- name: Extract Project Version",
                "- name: Extract Version",
                "the release job lost its version-extraction step",
            ),
            (
                WF + "auto-release.yml",
                "workflow-ref/scripts/version_sync.py get",
                "workflow-ref/scripts/version_helper.py get",
                "must extract the tag through the workflow revision's helper",
            ),
            (WF + "auto-release.yml", "--root release-tree", "--root .", "must read the release tree's version"),
            (
                WF + "auto-release.yml",
                "            echo \"Head repository '${head_repo:-unavailable}' is not $REPO; skipping release.\"\n"
                '            echo "proceed=false" >> "$GITHUB_OUTPUT"\n'
                "            exit 0\n"
                "          fi\n",
                "            echo \"Head repository '${head_repo:-unavailable}' is not $REPO; skipping release.\"\n"
                '            echo "proceed=false" >> "$GITHUB_OUTPUT"\n'
                "          fi\n",
                "the fork short-circuit must terminate with exit 0 inside its guard block",
            ),
            (
                WF + "auto-release.yml",
                '            echo "::error::release_policy.py returned an unreadable decision; refusing to release." '
                ">&2\n"
                "            exit 1\n"
                "          fi\n",
                '            echo "::error::release_policy.py returned an unreadable decision; refusing to release." '
                ">&2\n"
                "          fi\n",
                "the unreadable-decision branch must terminate with exit 1 inside its guard block",
            ),
            (
                WF + "auto-release.yml",
                'if .valid and .bump != null then "true" else "false" end',
                'if .valid and .bump then "true" else "false" end',
                "the proceed derivation must use the pinned .valid-and-.bump-null jq predicate",
            ),
            (
                WF + "auto-release.yml",
                "        id: pr\n",
                "",
                "the label step must keep id: pr so its proceed output is addressable",
            ),
            (
                WF + "auto-release.yml",
                '          echo "proceed=$proceed" >> "$GITHUB_OUTPUT"\n',
                "",
                "the label step must publish the derived proceed to $GITHUB_OUTPUT",
            ),
            (
                WF + "auto-release.yml",
                '          TAG="v$(python3 workflow-ref/scripts/version_sync.py get --root release-tree)"\n',
                "          python3 workflow-ref/scripts/version_sync.py get --root release-tree > /dev/null\n"
                '          TAG="v0.0.0"\n',
                "the version step must assign the tag verbatim from the helper's output, never hardcode it",
            ),
            (
                WF + "auto-release.yml",
                '          echo "tag=$TAG" >> "$GITHUB_OUTPUT"\n',
                "",
                "the version step must publish its tag as the tag= output",
            ),
            (
                WF + "auto-release.yml",
                "      - name: Checkout release tree\n"
                "        if: steps.pr.outputs.proceed == 'true'\n"
                f"        uses: {PIN} # v7.0.1\n"
                "        with:\n"
                "          ref: ${{ github.event.workflow_run.head_sha }}\n"
                "          path: release-tree\n"
                "          persist-credentials: false\n"
                "      - name: Extract Project Version\n"
                "        if: steps.pr.outputs.proceed == 'true'\n"
                "        run: |\n"
                "          set -euo pipefail\n"
                '          TAG="v$(python3 workflow-ref/scripts/version_sync.py get --root release-tree)"\n'
                '          echo "tag=$TAG" >> "$GITHUB_OUTPUT"\n',
                "      - name: Extract Project Version\n"
                "        if: steps.pr.outputs.proceed == 'true'\n"
                "        run: |\n"
                "          set -euo pipefail\n"
                '          TAG="v$(python3 workflow-ref/scripts/version_sync.py get --root release-tree)"\n'
                '          echo "tag=$TAG" >> "$GITHUB_OUTPUT"\n'
                "      - name: Checkout release tree\n"
                "        if: steps.pr.outputs.proceed == 'true'\n"
                f"        uses: {PIN} # v7.0.1\n"
                "        with:\n"
                "          ref: ${{ github.event.workflow_run.head_sha }}\n"
                "          path: release-tree\n"
                "          persist-credentials: false\n",
                "Checkout release tree must run before Extract Project Version",
            ),
            (
                WF + "auto-release.yml",
                "      - name: Checkout workflow revision (release helpers)\n"
                f"        uses: {PIN} # v7.0.1\n"
                "        with:\n"
                "          ref: ${{ github.workflow_sha }}\n"
                "          path: workflow-ref\n"
                "          sparse-checkout: scripts\n"
                "          persist-credentials: false\n",
                "",
                "Checkout workflow revision (release helpers) must run before "
                "Find merged PR and validate release labels",
            ),
            (
                WF + "auto-release.yml",
                "      - name: Generate Release Notes and Create Release\n"
                "        if: steps.pr.outputs.proceed == 'true'\n",
                "      - name: Generate Release Notes and Create Release\n",
                "Generate Release Notes and Create Release must gate on steps.pr.outputs.proceed == 'true'",
            ),
            (
                WF + "auto-release.yml",
                "- name: Generate Release Notes and Create Release",
                "- name: Generate Notes and Create Release",
                "auto-release must create the release",
            ),
        ),
    )


def test_auto_release_checkout_contract_probe() -> None:
    """A release job without checkouts cannot place its helpers at all, and a
    checkout without a path defaults to the workspace root it would then
    wipe; both fail closed before any label policy is judged."""
    path = Path("auto-release.yml")

    errors: list[str] = []
    check_workflows._check_auto_release_checkouts({}, path, errors)
    assert any("the release job lost its checkouts" in err for err in errors)

    errors = []
    check_workflows._check_auto_release_checkouts(
        {"steps": [{"name": "co", "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"}]},
        path,
        errors,
    )
    assert any("a checkout targets the workspace root" in err for err in errors)


def test_check_workflows_e2e_queue_mutations(tmp_path: Path) -> None:
    """The E2E queue, job shape, and the no-borrowed-group rule."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "e2e-container.yml",
                "group: nextdns-live-api",
                "group: e2e-queue-renamed",
                "must hold the nextdns-live-api concurrency group",
            ),
            (WF + "e2e-container.yml", "  queue: max\n", "", "queue must be max"),
            (
                WF + "e2e-container.yml",
                "cancel-in-progress: false",
                "cancel-in-progress: true",
                "must never cancel a suite in progress",
            ),
            (
                WF + "e2e-container.yml",
                "  e2e:\n    name: E2E Container (${{ matrix.variant }})\n",
                "  e2e:\n    name: E2E Container (${{ matrix.variant }})\n"
                "    concurrency:\n      group: e2e-job-lock\n",
                "must rely on the workflow-level queue",
            ),
            (WF + "e2e-container.yml", "max-parallel: 1", "max-parallel: 2", "must serialize the image variants"),
            (
                WF + "e2e-container.yml",
                "  e2e:\n    name: E2E Container (${{ matrix.variant }})\n",
                "  e2e:\n    name: E2E Container (${{ matrix.variant }})\n    environment: production\n",
                "must not gate on an environment reviewer",
            ),
            (
                WF + "e2e-container.yml",
                "timeout-minutes: 120",
                "timeout-minutes: 60",
                "must bound a hung suite at 120 minutes",
            ),
            (
                WF + "e2e-container.yml",
                "      - name: Build the image\n        run:",
                "      - name: Build the image\n        timeout-minutes: 5\n        run:",
                "a step timeout would SIGTERM",
            ),
            (
                WF + "e2e-container.yml",
                'echo "running the live suite under the repo-wide queue"',
                'echo "acquiring live_api_lock"; echo "running the live suite"',
                "runs under the queue without a lease",
            ),
            (
                WF + "e2e-container.yml",
                "    permissions:\n      contents: read",
                "    permissions:\n      contents: write",
                "must not hold any write permission",
            ),
            (
                WF + "e2e-container.yml",
                "    permissions:\n      contents: read",
                "    permissions:\n      contents: read\n      actions: write",
                "must not hold any write permission",
            ),
            (
                WF + "unit-tests.yml",
                "group: unit-tests-${{ github.workflow }}-${{ github.ref }}",
                "group: nextdns-live-api",
                "must not share the E2E concurrency group",
            ),
            (
                WF + "unit-tests.yml",
                "group: unit-tests-${{ github.workflow }}-${{ github.ref }}",
                "group: NextDNS-Live-API",
                "must not share the E2E concurrency group",
            ),
            (
                WF + "docs-sync.yaml",
                "group: nightly-docs-${{ github.ref }}",
                "group: nextdns-live-api",
                "must not share the E2E concurrency group",
            ),
            (
                WF + "unit-tests.yml",
                "  quality:\n    name: quality\n",
                "  quality:\n    name: quality\n    concurrency:\n      group: nextdns-live-api\n",
                "job 'quality' must not share the E2E concurrency group",
            ),
            (
                WF + "unit-tests.yml",
                "cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
                "cancel-in-progress: false",
                "must cancel superseded PR runs",
            ),
        ),
    )


def test_check_workflows_e2e_step_contract_mutations(tmp_path: Path) -> None:
    """The E2E job's secret handling (SEC-5/SEC-7) and shared start delegation
    (WORK-508): the real credential reaches the runner only through the step
    env — never on a command line in any quoting or = form, never inherited
    through a workflow-, job-, or step-level env mapping, and never referenced
    in the /health probe's script — the /health probe's fake key stays off the
    secret and on its command line, the live container denies writes to the
    plot profile with its guard ahead of the start helper and the helper
    invocation forwarding the protected env array, and every start delegates
    to the shared helper with its own image, name/port, and env assignments —
    never a private docker run block or readiness wait."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "e2e-container.yml",
                'echo "running the live suite under the repo-wide queue"',
                'echo "running the live suite under the repo-wide queue"\n'
                '          uv run python scripts/run_container_e2e.py --api-key "${NEXTDNS_API_KEY}"',
                "the live suite must not put the real credential on the command line",
            ),
            (
                WF + "e2e-container.yml",
                "      - name: Run E2E validation against container (${{ matrix.variant }})\n"
                "        env:\n"
                "          NEXTDNS_API_KEY: ${{ secrets.NEXTDNS_API_KEY }}\n"
                "        run: |\n",
                "      - name: Run E2E validation against container (${{ matrix.variant }})\n        run: |\n",
                "the live suite must receive NEXTDNS_API_KEY through its step env",
            ),
            (
                WF + "e2e-container.yml",
                '--api-key "e2e-invalid-key-not-a-real-credential"',
                "--fake-flag",
                "the /health probe must run with its fake literal credential",
            ),
            (
                WF + "e2e-container.yml",
                "      - name: Validate /health readiness probe with an invalid credential (${{ matrix.variant }})\n"
                "        run: |\n",
                "      - name: Validate /health readiness probe with an invalid credential (${{ matrix.variant }})\n"
                "        env:\n"
                "          NEXTDNS_API_KEY: ${{ secrets.NEXTDNS_API_KEY }}\n"
                "        run: |\n",
                "the /health probe must not inherit the real secret through any env mapping",
            ),
            (
                WF + "e2e-container.yml",
                "      - name: Start MCP Server Container (${{ matrix.variant }})\n"
                "        env:\n"
                "          NEXTDNS_API_KEY: ${{ secrets.NEXTDNS_API_KEY }}\n"
                "          NEXTDNS_PLOT_PROFILE: ${{ secrets.NEXTDNS_PLOT_PROFILE }}\n",
                "      - name: Start MCP Server Container (${{ matrix.variant }})\n"
                "        env:\n"
                "          NEXTDNS_API_KEY: ${{ secrets.NEXTDNS_API_KEY }}\n",
                "the live container must receive NEXTDNS_PLOT_PROFILE through its step env",
            ),
            (
                WF + "e2e-container.yml",
                'PROTECTED_ENV=(NEXTDNS_PROTECTED_PROFILES="${NEXTDNS_PLOT_PROFILE}")',
                'PROTECTED_ENV=(NEXTDNS_PROTECTED_PROFILES="${NEXTDNS_PLOT_PROFILE:-}")',
                "must deny writes to the plot profile",
            ),
            (
                WF + "e2e-container.yml",
                'if [ -n "${NEXTDNS_PLOT_PROFILE}" ]; then',
                'if [ "${NEXTDNS_PLOT_PROFILE}" ]; then',
                "must deny writes to the plot profile",
            ),
            (
                WF + "e2e-container.yml",
                "      - name: Run E2E validation against container (${{ matrix.variant }})\n"
                "        env:\n"
                "          NEXTDNS_API_KEY: ${{ secrets.NEXTDNS_API_KEY }}\n"
                "        run: |\n"
                '          echo "running the live suite under the repo-wide queue"\n',
                "",
                "the E2E job lost its live-suite, /health-probe, or live-container step",
            ),
            (
                WF + "e2e-container.yml",
                "      - name: Start container with generative UI enabled (${{ matrix.variant }})\n",
                "      - name: Start generative UI container (${{ matrix.variant }})\n",
                "the E2E job lost its 'Start container with generative UI enabled' start step",
            ),
            (
                WF + "e2e-container.yml",
                "          bash scripts/start_container.sh \\\n",
                "          docker run -d \\\n",
                "must use the shared start helper",
            ),
            (
                WF + "e2e-container.yml",
                '"nextdns-mcp:${{ matrix.variant }}"',
                "nextdns-mcp:slim",
                "lost the matrix image",
            ),
            (
                WF + "e2e-container.yml",
                "nextdns-container-e2e 8000",
                "nextdns-container-e2e 8003",
                "lost its container name/port",
            ),
            (
                WF + "e2e-container.yml",
                'NEXTDNS_WRITABLE_PROFILES="ALL" \\',
                'WRITABLE_PROFILES="ALL" \\',
                "lost env assignment",
            ),
            (
                WF + "e2e-container.yml",
                '            MCP_PORT="8000" \\\n            ${PROTECTED_ENV[@]+"${PROTECTED_ENV[@]}"}\n',
                '            MCP_PORT="8000"\n          wait_for_container_ready 8000\n',
                "must delegate wait_for_container_ready to the shared start helper",
            ),
            (
                WF + "e2e-container.yml",
                '          echo "running the live suite under the repo-wide queue"\n',
                '          echo "running the live suite under the repo-wide queue"\n'
                "          uv run python scripts/run_container_e2e.py --api-key=${NEXTDNS_API_KEY}\n",
                "the live suite must not put the real credential on the command line",
            ),
            (
                WF + "e2e-container.yml",
                '          echo "running the live suite under the repo-wide queue"\n',
                '          echo "running the live suite under the repo-wide queue"\n'
                '          uv run python scripts/run_container_e2e.py --api-key "${{ secrets.NEXTDNS_API_KEY }}"\n',
                "the live suite must not put the real credential on the command line",
            ),
            (
                WF + "e2e-container.yml",
                "          uv run python scripts/run_container_e2e.py \\\n",
                '          export NEXTDNS_API_KEY="${{ secrets.NEXTDNS_API_KEY }}"\n'
                "          uv run python scripts/run_container_e2e.py \\\n",
                "the /health probe must not reference the real secret in its run body",
            ),
            (
                WF + "e2e-container.yml",
                '            --api-key "e2e-invalid-key-not-a-real-credential"',
                '            --api-key "${{ secrets.NEXTDNS_API_KEY }}"',
                "the /health probe must not reference the real secret in its run body",
            ),
            (
                WF + "e2e-container.yml",
                "    permissions:\n      contents: read\n",
                "    permissions:\n      contents: read\n"
                "    env:\n      NEXTDNS_API_KEY: ${{ secrets.NEXTDNS_API_KEY }}\n",
                "the /health probe must not inherit the real secret through any env mapping",
            ),
            (
                WF + "e2e-container.yml",
                "permissions:\n  contents: read\n",
                "permissions:\n  contents: read\n\nenv:\n  PROBE_KEY: ${{ secrets.NEXTDNS_API_KEY }}\n",
                "the /health probe must not inherit the real secret through any env mapping",
            ),
            (
                WF + "e2e-container.yml",
                '            MCP_PORT="8000" \\\n            ${PROTECTED_ENV[@]+"${PROTECTED_ENV[@]}"}',
                '            MCP_PORT="8000"',
                "the live container's start helper must forward the protected env array",
            ),
            (
                WF + "e2e-container.yml",
                '          if [ -n "${NEXTDNS_PLOT_PROFILE}" ]; then\n'
                '            PROTECTED_ENV=(NEXTDNS_PROTECTED_PROFILES="${NEXTDNS_PLOT_PROFILE}")\n'
                "          fi\n"
                "          bash scripts/start_container.sh \\\n",
                "          bash scripts/start_container.sh \\\n"
                '          if [ -n "${NEXTDNS_PLOT_PROFILE}" ]; then\n'
                '            PROTECTED_ENV=(NEXTDNS_PROTECTED_PROFILES="${NEXTDNS_PLOT_PROFILE}")\n'
                "          fi\n",
                "the plot-profile guard must precede the live container's start helper invocation",
            ),
        ),
    )


def test_e2e_job_permission_inheritance_probe() -> None:
    """A job without its own permissions mapping is judged on the resolved
    shape: the workflow-level mapping counts, and any write scope fails —
    a job-level mapping overrides the workflow-level one."""
    path = Path("e2e-container.yml")
    base = {"timeout-minutes": 120, "strategy": {"max-parallel": 1}, "steps": []}

    errors: list[str] = []
    check_workflows._check_e2e_job(base, path, errors, {"contents": "write"})
    assert any("must not hold any write permission" in err for err in errors)

    errors = []
    check_workflows._check_e2e_job({**base, "permissions": {"actions": "write"}}, path, errors, {})
    assert any("must not hold any write permission" in err for err in errors)

    errors = []
    check_workflows._check_e2e_job(
        {**base, "permissions": {"contents": "read"}}, path, errors, {"pull-requests": "write"}
    )
    assert errors == []


def test_e2e_concurrency_non_mapping_permissions_probe(tmp_path: Path) -> None:
    """A non-mapping workflow permissions block cannot stand in for the job's
    resolved permissions: the scan falls back to {} and the job is still
    judged on its own mapping."""
    wf = tmp_path / "workflows"
    wf.mkdir()
    (wf / "e2e-container.yml").write_text(
        E2E_CONTAINER_YAML.replace("__PIN__", PIN).replace(
            "permissions:\n  contents: read", "permissions: contents-read", 1
        ),
        encoding="utf-8",
    )
    errors: list[str] = []
    check_workflows._check_e2e_concurrency(wf, errors)
    assert errors == []


def test_check_workflows_checkout_and_publish_mutations(tmp_path: Path) -> None:
    """The credential rule fires per checkout, and needs must name quality and gate."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "unit-tests.yml",
                "        with:\n          persist-credentials: false\n      - name: Lint",
                "        with: {}\n      - name: Lint",
                "checkout must set persist-credentials: false",
            ),
            (
                WF + "e2e-container.yml",
                f"uses: {PIN}",
                "uses: docker/setup-buildx-action@f87e5991a6d7451dcb8d9637bfbc97413f497069",
                "the E2E workflow lost its container-build checkout",
            ),
            (
                WF + "docker-publish.yml",
                "    needs: [quality, gate]\n",
                "",
                "job needs must include quality and gate: 'missing needs'",
            ),
            (
                WF + "unit-tests.yml",
                "        with:\n          persist-credentials: false\n"
                "      - name: Lint\n        run: uv run ruff check src tests scripts",
                "        with: {}\n      - name: Lint\n        run: |\n"
                "          # git push is not used here\n"
                "          uv run ruff check src tests scripts",
                "checkout must set persist-credentials: false",
            ),
        ),
    )


def test_check_workflows_reports_missing_workflows(tmp_path: Path) -> None:
    """A contract workflow that vanishes is reported, not silently skipped."""
    root = _write_workflow_repo(tmp_path)
    (root / ".github" / "workflows" / "weekly-maintenance.yml").unlink()
    errors = check_workflows.check_workflows(root / ".github")
    assert any("missing contract workflows" in err and "weekly-maintenance.yml" in err for err in errors)
    (root / ".github" / "workflows" / "docker-publish.yml").unlink()
    errors = check_workflows.check_workflows(root / ".github")
    assert any("docker-publish workflow is missing" in err for err in errors)


def test_check_workflows_version_guard_and_pr_concurrency_mutations(tmp_path: Path) -> None:
    """The guard's pinned step conditions and the uniform PR-cancel policy:
    a dropped or false ``if`` disables the guard silently, and every PR-check
    workflow carries the same cancel shape — shorthand, bare true, and
    non-mappings all fail closed."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "version-guard.yml",
                "      - name: Validate Labels\n        if: github.event_name != 'merge_group'",
                "      - name: Validate Labels\n        if: false",
                "Validate Labels must run for PR events",
            ),
            (
                WF + "version-guard.yml",
                f"      - name: {check_workflows.BASELINE_CHECKOUT_STEP}\n"
                "        if: github.event_name != 'merge_group'",
                f"      - name: {check_workflows.BASELINE_CHECKOUT_STEP}\n        if: false",
                "the baseline checkout must run for PR events",
            ),
            (
                WF + "unit-tests.yml",
                "concurrency:\n"
                "  group: unit-tests-${{ github.workflow }}-${{ github.ref }}\n"
                "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n",
                "concurrency: unit-tests-${{ github.ref }}\n",
                "concurrency shorthand cannot cancel PR runs alone",
            ),
            (
                WF + "unit-tests.yml",
                "concurrency:\n"
                "  group: unit-tests-${{ github.workflow }}-${{ github.ref }}\n"
                "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n",
                "concurrency: unit-tests-fixed\n",
                "concurrency must be scoped to the branch or PR ref",
            ),
            (
                WF + "unit-tests.yml",
                "  group: unit-tests-${{ github.workflow }}-${{ github.ref }}\n",
                "  group: unit-tests-fixed\n",
                "concurrency must be scoped to the branch or PR ref",
            ),
            (
                WF + "unit-tests.yml",
                "cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
                "cancel-in-progress: true",
                "bare cancel-in-progress: true would cancel non-PR evidence runs too",
            ),
            (
                WF + "unit-tests.yml",
                "concurrency:\n"
                "  group: unit-tests-${{ github.workflow }}-${{ github.ref }}\n"
                "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n",
                "concurrency:\n  - unit-tests\n",
                "concurrency must be a group string or a mapping",
            ),
            (
                WF + "unit-tests.yml",
                "  quality:\n    name: quality\n",
                "  quality:\n    name: quality\n    concurrency:\n      group: unit-tests-quality\n",
                "job 'quality' should run concurrently",
            ),
        ),
    )


def test_check_repo_root_mutations(tmp_path: Path) -> None:
    """The image ENV contract, Deno-layer ordering, the runtime stage's
    unprivileged USER contract, ignore hygiene, ruff excludes, and the env
    example."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                "Dockerfile",
                "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto",
                "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=false",
                "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION must be 'auto'",
            ),
            (
                "Dockerfile.alpine",
                "PREFAB_BUNDLED_RENDERER=1",
                "PREFAB_BUNDLED_RENDERER=0",
                "PREFAB_BUNDLED_RENDERER must be '1'",
            ),
            (
                "Dockerfile",
                "COPY --from=builder /deno/deno /usr/local/bin/deno\n",
                "",
                "the Deno layer must be installed before COPY src/",
            ),
            (
                "Dockerfile.alpine",
                "COPY src/ /app/src/\n",
                "",
                "the Deno layer must be installed before COPY src/",
            ),
            (
                "Dockerfile",
                "COPY src/ /app/src/\nRUN useradd",
                "RUN useradd\nCOPY src/ /app/src/",
                "the Deno layer must be installed before COPY src/",
            ),
            (".gitignore", "artifacts/\n", "", "must ignore artifacts/"),
            (".gitignore", "!.npmrc\n", "!artifacts/\n", "must not re-include artifacts/"),
            (".dockerignore", ".worktrees/\n", "", "must ignore .worktrees/"),
            (
                "pyproject.toml",
                'extend-exclude = [".worktrees"]',
                'extend-exclude = [".venv"]',
                "extend-exclude must contain .worktrees",
            ),
            (
                ".env.example",
                "# NEXTDNS_API_BASE=https://api.nextdns.io\n",
                "",
                "must document # NEXTDNS_API_BASE=https://api.nextdns.io",
            ),
            (
                "Dockerfile",
                "RUN useradd --create-home --shell /usr/sbin/nologin appuser\nUSER appuser\n",
                "RUN useradd --create-home --shell /usr/sbin/nologin appuser\n",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL org.opencontainers.image.version",
                "USER appuser\nUSER root\nLABEL org.opencontainers.image.version",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "COPY --from=builder /deno/deno /usr/local/bin/deno\n"
                "COPY src/ /app/src/\n"
                "RUN useradd --create-home --shell /usr/sbin/nologin appuser\n"
                "USER appuser\n",
                "COPY --from=builder /deno/deno /usr/local/bin/deno\n"
                "USER appuser\n"
                "COPY src/ /app/src/\n"
                "RUN useradd --create-home --shell /usr/sbin/nologin appuser\n",
                "the appuser switch must come after the Deno layer and COPY src/",
            ),
            (
                "Dockerfile",
                "COPY src/ /app/src/\n",
                "",
                "the appuser switch must come after the Deno layer and COPY src/",
            ),
            (
                "Dockerfile.alpine",
                "RUN adduser -D -s /sbin/nologin appuser\nUSER appuser\n",
                "RUN adduser -D -s /sbin/nologin appuser\n",
                "the runtime stage must end as the unprivileged appuser user",
            ),
        ),
    )


def test_check_repo_missing_files_fail_closed(tmp_path: Path) -> None:
    """A missing image definition or pyproject is an error, never a pass."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original_dockerfile = dockerfile.read_text(encoding="utf-8")
    dockerfile.unlink()
    try:
        errors = check_workflows.check_repo(root)
        assert any("the shipped image definition is missing" in err for err in errors)
    finally:
        dockerfile.write_text(original_dockerfile, encoding="utf-8")

    pyproject = root / "pyproject.toml"
    original_pyproject = pyproject.read_text(encoding="utf-8")
    pyproject.unlink()
    try:
        errors = check_workflows.check_repo(root)
        assert any("pyproject.toml is missing" in err for err in errors)
    finally:
        pyproject.write_text(original_pyproject, encoding="utf-8")


def test_check_repo_runtime_user_spelling_mutations(tmp_path: Path) -> None:
    """The unprivileged-user contract is spelling-proof: however the runtime
    stage's final USER directive is written — indented, tabbed, lowercase, a
    numeric UID, a group suffix, or trailing a comment — a root principal
    reddens the contract, and only the effective final directive counts. A
    malformed argument — a ``#`` glued mid-token or a second word — is an
    invalid principal that overrides an earlier valid switch, never a skip."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\n  USER root\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\nUSER\troot\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\nuser root\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\nUSER 0\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\nUSER 0:0\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\nUSER root:group\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\nUSER root # comment\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\nUSER appuser#comment\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser#comment\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
            (
                "Dockerfile",
                "USER appuser\nLABEL",
                "USER appuser\nUSER appuser extra\nLABEL",
                "the runtime stage must end as the unprivileged appuser user",
            ),
        ),
    )


def test_check_repo_runtime_user_tolerant_spellings_pass(tmp_path: Path) -> None:
    """An annotated switch, a grouped principal, a tabbed appuser, a comment
    after a grouped principal, and a commented-out root switch all satisfy the
    unprivileged-user contract: the principal is what counts, not the spelling,
    and a comment is documentation, never a switch."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    for annotated in (
        "USER appuser # unprivileged runtime\nLABEL",
        "USER appuser # comment\nLABEL",
        "USER appuser:appgroup # comment\nLABEL",
        "USER appuser:appgroup\nLABEL",
        "USER\tappuser\nLABEL",
        "USER appuser\n# USER root\nLABEL",
    ):
        mutated = original.replace("USER appuser\nLABEL", annotated, 1)
        assert mutated != original
        dockerfile.write_text(mutated, encoding="utf-8")
        try:
            errors = check_workflows.check_repo(root)
            assert not any("unprivileged appuser" in err for err in errors), errors
        finally:
            dockerfile.write_text(original, encoding="utf-8")


def test_check_repo_image_environment_spelling_mutations(tmp_path: Path) -> None:
    """The image ENV contract is spelling-proof: a builder stage's ENV cannot
    survive an indented or lowercase FROM, an indented, tabbed, or lowercase
    ENV in the runtime stage is the image's own environment, and a commented-out
    FROM neither resets the map nor starts a stage."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    # A builder-stage ENV that only an indented, lowercase FROM resets: the
    # contract must fail when the runtime stage declares no ENV of its own.
    builder_only = (
        "FROM python:3.15-slim AS builder\n"
        "ENV FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto\n"
        "ENV PREFAB_BUNDLED_RENDERER=1\n"
        "  from python:3.15-slim\n"
        "RUN useradd --create-home --shell /usr/sbin/nologin appuser\n"
        "USER appuser\n"
    )
    dockerfile.write_text(builder_only, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("FASTMCP_HTTP_HOST_ORIGIN_PROTECTION must be 'auto'" in err for err in errors)
        assert any("PREFAB_BUNDLED_RENDERER must be '1'" in err for err in errors)
    finally:
        dockerfile.write_text(original, encoding="utf-8")
    # The runtime stage's indented, lowercase, and tabbed ENV is recognized:
    # the contract passes without restating the pristine block.
    tolerant = original.replace(
        "ENV PYTHONPATH=/install:/app/src \\\n"
        "    PATH=/usr/local/bin:$PATH \\\n"
        "    FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto \\\n"
        "    PREFAB_BUNDLED_RENDERER=1\n",
        "  env FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto\n\tENV\tPREFAB_BUNDLED_RENDERER=1\n",
        1,
    )
    assert tolerant != original
    dockerfile.write_text(tolerant, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert not any("must be 'auto' in the image environment" in err for err in errors)
        assert not any("must be '1' in the image environment" in err for err in errors)
    finally:
        dockerfile.write_text(original, encoding="utf-8")


def test_check_repo_commented_markers_fail_closed(tmp_path: Path) -> None:
    """A commented-out COPY src/ is not a copy: the layer-order contract and the
    runtime-user ordering both fail when the real marker exists only as a
    comment."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    commented = original.replace("COPY src/ /app/src/\n", "# COPY src/ /app/src/\n", 1)
    assert commented != original
    dockerfile.write_text(commented, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("the Deno layer must be installed before COPY src/" in err for err in errors)
        assert any("the appuser switch must come after the Deno layer and COPY src/" in err for err in errors)
    finally:
        dockerfile.write_text(original, encoding="utf-8")


def test_check_repo_layer_order_reads_the_runtime_stage_only(tmp_path: Path) -> None:
    """The layer-order contract reads the runtime stage's own instructions — the
    same boundary ``_check_runtime_user`` uses — because a builder or pre-bake
    stage's ``COPY src/ /app/src/`` is a build step: it can neither stand in for
    the runtime's copy nor mask its absence. An earlier pre-bake stage that
    copies src/ passes as long as the runtime stage itself keeps
    deno < src < user, and a runtime stage that drops its own ``COPY src/``
    fails closed even though the pre-bake stage still carries one."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    prebaked = original.replace(
        "FROM python:3.15-slim\n",
        "FROM python:3.15-slim AS prebake\nCOPY src/ /app/src/\nFROM python:3.15-slim\n",
        1,
    )
    assert prebaked != original
    dockerfile.write_text(prebaked, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert not any("the Deno layer must be installed before COPY src/" in err for err in errors), errors
        assert not any("the appuser switch must come after the Deno layer and COPY src/" in err for err in errors), (
            errors
        )
    finally:
        dockerfile.write_text(original, encoding="utf-8")
    # The runtime stage drops its own COPY src/: the pre-bake stage's copy cannot
    # stand in for it, so the contract fails closed.
    dropped = prebaked.replace("COPY src/ /app/src/\nRUN useradd", "RUN useradd", 1)
    assert dropped != prebaked
    assert "COPY src/ /app/src/" in dropped  # the pre-bake stage still carries one
    dockerfile.write_text(dropped, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("the Deno layer must be installed before COPY src/" in err for err in errors), errors
    finally:
        dockerfile.write_text(original, encoding="utf-8")


def test_check_repo_dockerfile_continued_markers_fail_closed(tmp_path: Path) -> None:
    """Docker joins a backslash continuation into one logical instruction, so a
    layer marker or a ``USER`` principal spelled out on a continued ``RUN`` line
    is an argument of that RUN and never an instruction of its own. Every
    contract that reads the image definition fails closed on such a smuggle: the
    Deno layer, the src copy, and the unprivileged switch are all missing, and an
    image that declares no environment at all misses both required keys."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    smuggled = (
        "FROM python:3.15-slim\n"
        "RUN echo \\\n"
        "    COPY --from=builder /deno/deno\n"
        "RUN echo \\\n"
        "    COPY src/ /app/src/\n"
        "RUN echo \\\n"
        "    USER appuser\n"
    )
    assert smuggled != original
    dockerfile.write_text(smuggled, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("the Deno layer must be installed before COPY src/" in err for err in errors), errors
        assert any("the runtime stage must end as the unprivileged appuser user" in err for err in errors), errors
        assert any("FASTMCP_HTTP_HOST_ORIGIN_PROTECTION must be 'auto'" in err for err in errors), errors
        assert any("PREFAB_BUNDLED_RENDERER must be '1'" in err for err in errors), errors
    finally:
        dockerfile.write_text(original, encoding="utf-8")


def test_check_repo_dockerfile_env_comment_and_eof_continuation(tmp_path: Path) -> None:
    """A comment inside an ``ENV`` continuation is documentation, never an
    assignment: an image whose origin guard and bundled renderer exist only in a
    commented-out continuation misses both. The same comment inside a real
    continuation changes nothing — the assignments around it still land — and a
    trailing continuation at end of file is an incomplete instruction: the
    truncated buffer never lands as an assignment and the file is reported as
    unterminated."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    commented_out = (
        "FROM python:3.15-slim\n"
        "ENV PYTHONPATH=/install \\\n"
        "    # FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto PREFAB_BUNDLED_RENDERER=1\n"
    )
    dockerfile.write_text(commented_out, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("FASTMCP_HTTP_HOST_ORIGIN_PROTECTION must be 'auto'" in err for err in errors), errors
        assert any("PREFAB_BUNDLED_RENDERER must be '1'" in err for err in errors), errors
    finally:
        dockerfile.write_text(original, encoding="utf-8")
    declared = (
        "FROM python:3.15-slim\n"
        "ENV PYTHONPATH=/install \\\n"
        "    # the origin guard is image contract, not operator opt-in\n"
        "    FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto \\\n"
        "    PREFAB_BUNDLED_RENDERER=1\n"
    )
    dockerfile.write_text(declared, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert not any("in the image environment" in err for err in errors), errors
    finally:
        dockerfile.write_text(original, encoding="utf-8")
    dockerfile.write_text("FROM python:3.15-slim\nENV PYTHONPATH=/install \\\n", encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("FASTMCP_HTTP_HOST_ORIGIN_PROTECTION must be 'auto'" in err for err in errors), errors
        assert any("ends with an unterminated backslash continuation" in err for err in errors), errors
    finally:
        dockerfile.write_text(original, encoding="utf-8")


def test_check_repo_dangling_continuation_fails_closed(tmp_path: Path) -> None:
    """A shipped image definition that ends mid-instruction fails closed: a
    trailing backslash at end of file is an unterminated continuation Docker
    itself refuses to build, so check_repo reports the terminator error instead
    of reading the truncated buffer as a completed instruction — a truncated
    ``USER`` switch does not stand in for the real one."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    # ``USER appuser \`` at EOF: the switch is truncated away, so both the
    # terminator and the unprivileged-user contract redden.
    truncated_user = original.replace(
        'USER appuser\nLABEL org.opencontainers.image.version="0.0.0"\n',
        "USER appuser \\\n",
    )
    assert truncated_user != original
    dockerfile.write_text(truncated_user, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("ends with an unterminated backslash continuation" in err for err in errors), errors
        assert any("the runtime stage must end as the unprivileged appuser user" in err for err in errors), errors
    finally:
        dockerfile.write_text(original, encoding="utf-8")
    # ``RUN echo \`` appended at EOF: the last instruction is unterminated even
    # though the USER switch above it is intact — the terminator still reddens.
    dockerfile.write_text(original + "RUN echo \\\n", encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("ends with an unterminated backslash continuation" in err for err in errors), errors
        assert not any("the runtime stage must end" in err for err in errors), errors
    finally:
        dockerfile.write_text(original, encoding="utf-8")


def test_check_repo_bare_backslash_eof_fails_closed(tmp_path: Path) -> None:
    """A bare ``\\`` line appended at EOF collapses the parser's buffer to
    empty, so the dangling flag must be an explicit boolean rather than
    ``bool(buffer)`` — or the unterminated continuation fails open. Every
    instruction above the bare line is complete, yet the file still ends
    mid-continuation: ``_dockerfile_instructions`` reports it, and ``check_repo``
    reddens the terminator without reddening any other image contract."""
    root = _write_workflow_repo(tmp_path)
    dockerfile = root / "Dockerfile"
    original = dockerfile.read_text(encoding="utf-8")
    # A bare backslash line after completed instructions: nothing is truncated
    # away, yet the file still ends mid-continuation.
    text = original + "\\\n"
    instructions, dangling = check_workflows._dockerfile_instructions(text)
    assert dangling is True
    assert instructions == check_workflows._dockerfile_instructions(original)[0]
    dockerfile.write_text(text, encoding="utf-8")
    try:
        errors = check_workflows.check_repo(root)
        assert any("ends with an unterminated backslash continuation" in err for err in errors), errors
        assert not any("the runtime stage must end" in err for err in errors), errors
    finally:
        dockerfile.write_text(original, encoding="utf-8")


def test_check_workflows_commented_guard_terminators_fail_closed(tmp_path: Path) -> None:
    """A commented-out exit is not a termination: the fork short-circuit and the
    unreadable-decision branch must really exit inside their guards, so a guard
    whose exit exists only as a comment reddens both termination contracts."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                ".github/workflows/auto-release.yml",
                "            exit 0\n          fi\n          labels=",
                "            # exit 0\n          fi\n          labels=",
                "the fork short-circuit must terminate with exit 0 inside its guard block",
            ),
            (
                ".github/workflows/auto-release.yml",
                "            exit 1\n          fi\n          proceed=",
                "            # exit 1\n          fi\n          proceed=",
                "the unreadable-decision branch must terminate with exit 1 inside its guard block",
            ),
        ),
    )


def test_check_workflows_commented_guard_header_cannot_anchor(tmp_path: Path) -> None:
    """A commented-out guard header is documentation, not the guard: the fork
    short-circuit's termination is judged inside the block the *real* header
    opens. Commenting the header out and parking an unrelated ``exit 0`` in some
    other block must not satisfy the contract — the search anchors on code text,
    where the commented header is blanked, so the guard is simply missing."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "auto-release.yml",
                '          if [ "$head_repo" != "$REPO" ]; then\n'
                "            echo \"Head repository '${head_repo:-unavailable}' is not $REPO; skipping release.\"\n"
                '            echo "proceed=false" >> "$GITHUB_OUTPUT"\n'
                "            exit 0\n"
                "          fi\n",
                '          # if [ "$head_repo" != "$REPO" ]; then\n'
                "          if true; then\n"
                "            exit 0\n"
                "          fi\n",
                "the fork short-circuit must terminate with exit 0 inside its guard block",
            ),
        ),
    )


def test_check_workflows_guard_terminator_tolerates_comments(tmp_path: Path) -> None:
    """A comment trailing the guard's real exit is documentation, not the
    terminator: the annotated fork short-circuit still satisfies its termination
    contract."""
    root = _write_workflow_repo(tmp_path)
    auto = root / ".github" / "workflows" / "auto-release.yml"
    original = auto.read_text(encoding="utf-8")
    annotated = original.replace(
        "            exit 0\n          fi\n          labels=",
        "            exit 0\n            # the fork short-circuit never falls through\n          fi\n          labels=",
        1,
    )
    assert annotated != original
    auto.write_text(annotated, encoding="utf-8")
    try:
        errors = _all_errors(root)
        assert not any("inside its guard block" in err for err in errors), errors
    finally:
        auto.write_text(original, encoding="utf-8")


def test_check_workflows_multiline_cli_secret_mutations(tmp_path: Path) -> None:
    """SEC-5: a credential wrapped across backslash continuations is still on
    the command line — the flag and the secret reference are one logical line —
    and bash removes ``\\<newline>`` with no whitespace at all, so a flag wrapped
    mid-word or a variable name wrapped between its prefix and its suffix is one
    argument too. A commented-out flag neither leaks the secret nor satisfies the
    probe's fake-key requirement."""
    root = _write_workflow_repo(tmp_path)
    e2e = root / ".github" / "workflows" / "e2e-container.yml"
    original = e2e.read_text(encoding="utf-8")
    live_anchor = '          echo "running the live suite under the repo-wide queue"'
    for leaked in (
        "          uv run python scripts/run_container_e2e.py \\\n"
        "            --api-key \\\n"
        '            "${NEXTDNS_API_KEY}"',
        "          uv run python scripts/run_container_e2e.py \\\n"
        "            --api-key \\\n"
        '            "${{ secrets.NEXTDNS_API_KEY }}"',
        # The wrap sits inside one word: bash splices ``--api-`` and ``key``
        # back into a single argument, so the wrap is not a separator.
        "          uv run python scripts/run_container_e2e.py \\\n"
        "          --api-\\\n"
        '          key "${NEXTDNS_API_KEY}"',
        "          uv run python scripts/run_container_e2e.py \\\n"
        '          --api-key "${NEXTDNS_\\\n'
        '          API_KEY}"',
    ):
        mutated = original.replace(live_anchor, leaked, 1)
        assert mutated != original
        e2e.write_text(mutated, encoding="utf-8")
        try:
            errors = _all_errors(root)
            assert any("must not put the real credential on the command line" in err for err in errors), errors
        finally:
            e2e.write_text(original, encoding="utf-8")
    # The probe's fake key existing only as a comment is not on its command
    # line: the probe must carry the literal for real.
    commented = original.replace(
        '            --api-key "e2e-invalid-key-not-a-real-credential"\n',
        '            # --api-key "e2e-invalid-key-not-a-real-credential"\n',
        1,
    )
    assert commented != original
    e2e.write_text(commented, encoding="utf-8")
    try:
        errors = _all_errors(root)
        assert any("the /health probe must run with its fake literal credential" in err for err in errors), errors
    finally:
        e2e.write_text(original, encoding="utf-8")


def test_check_workflows_token_split_cli_secret_is_one_argument() -> None:
    """SEC-5: bash removes ``\\<newline>`` with zero whitespace, inside a word or
    a quote included, so ``--api-`` + newline + ``key`` and ``$NEXTDNS_`` +
    newline + ``API_KEY`` are each one argument. A space-joined reading of the
    same script sees two fragments and pairs neither, so the pairing is judged on
    the splice as well as on the joined lines."""
    assert check_workflows._passes_secret_on_cli('uv run x --api-\\\nkey "$NEXTDNS_API_KEY"')
    assert check_workflows._passes_secret_on_cli('uv run x --api-key "$NEXTDNS_\\\nAPI_KEY"')
    assert check_workflows._passes_secret_on_cli('uv run x --api-key "${{ secrets.NEXTDNS_\\\nAPI_KEY }}"')
    # The same flag with no secret reference is not a leak, and a comment naming
    # the pairing is not an argument.
    assert not check_workflows._passes_secret_on_cli('uv run x --api-\\\nkey "$OTHER_KEY"')
    assert not check_workflows._passes_secret_on_cli('# --api-\\\nkey "${NEXTDNS_API_KEY}"\necho hi')


def test_check_workflows_health_probe_comment_is_not_an_argument(tmp_path: Path) -> None:
    """The /health probe's fake literal credential is an argument or it is not:
    shlex tokenizes the probe's line with comments dropped, so an inline
    ``# --api-key "..."`` note is documentation and never the pairing, and a
    flag with no value at all is not the probe's credential either. A probe that
    carries the fake key only inside a comment reddens the contract."""
    root = _write_workflow_repo(tmp_path)
    _run_mutations(
        root,
        (
            (
                WF + "e2e-container.yml",
                '            --api-key "e2e-invalid-key-not-a-real-credential"',
                '            --expect-health not-ok # --api-key "e2e-invalid-key-not-a-real-credential"',
                "the /health probe must run with its fake literal credential",
            ),
            (
                WF + "e2e-container.yml",
                '            --api-key "e2e-invalid-key-not-a-real-credential"',
                '            --api-key "$OTHER_HEALTH_KEY" # not the literal',
                "the /health probe must run with its fake literal credential",
            ),
        ),
    )


def test_check_workflows_comment_breaks_continuation_fail_closed(tmp_path: Path) -> None:
    """A comment is not a continuation. Bash would not splice the next command
    onto an open ``\\`` across a comment, and neither does the checker: the open
    line is flushed as it stands and the next command is judged on its own.
    Carrying the wrap across the comment instead handed the *next* command's text
    to the open line, so an unisolated interpreter or a repo-less gh call could
    ride in behind a comment and pass."""
    path = Path("version-bumper.yml")

    errors: list[str] = []
    check_workflows._check_interpreter_isolation(
        "python3 -I -S main-ref/scripts/version_sync.py bump \\\n# comment\npython3 /tmp/evil.py", path, errors
    )
    assert any("isolated mode" in err for err in errors), errors

    errors = []
    check_workflows._check_interpreter_isolation(
        "python3 -I -S main-ref/scripts/version_sync.py bump \\\n# comment\npython3 -I -S /tmp/evil.py", path, errors
    )
    assert any("trusted scripts" in err for err in errors), errors

    # A legitimately wrapped trusted call still passes: the flush only ends the
    # line at a comment, it does not break a real continuation.
    errors = []
    check_workflows._check_interpreter_isolation(
        "python3 -I -S main-ref/scripts/version_sync.py bump \\\n  --root .", path, errors
    )
    assert errors == []

    # The same wrap hides a repo-less gh call behind a comment.
    doc: dict[Any, Any] = {
        "jobs": {"scheduled": {"steps": [{"run": "gh pr view 123 \\\n# comment\n--repo owner/repo"}]}}
    }
    errors = []
    check_workflows._check_gh_repo_context(doc, tmp_path / "weekly-maintenance.yml", errors)
    assert any("calls gh without --repo" in err for err in errors), errors


def test_check_workflows_semantic_helper_probes(tmp_path: Path) -> None:
    """The shape helpers, probed at the boundaries the fixtures never reach."""
    mapping = yaml.compose("a: 1\n")
    assert set(check_workflows._as_map(mapping)) == {"a"}
    assert check_workflows._load_workflow(tmp_path / "missing.yml") == {}
    scalar = tmp_path / "scalar.yml"
    scalar.write_text("just a note\n", encoding="utf-8")
    assert check_workflows._load_workflow(scalar) == {}
    assert check_workflows._read_text(tmp_path / "missing.txt") == ""
    assert check_workflows._steps({}) == []
    job = {"steps": [{"run": "echo hi"}, "not-a-mapping", {"uses": "actions/checkout@abc"}]}
    assert check_workflows._step_scripts(job) == ["echo hi"]
    assert len(check_workflows._checkout_steps(job)) == 1

    errors: list[str] = []
    assert check_workflows._job({}, "merge", tmp_path / "w.yml", errors) == {}
    assert any("merge job is missing" in err for err in errors)
    errors = []
    assert check_workflows._job({"jobs": {"merge": "retired"}}, "merge", tmp_path / "w.yml", errors) == {}
    assert any("is not a mapping" in err for err in errors)

    bare_on = yaml.safe_load("on:\n  schedule:\n    - cron: '0 7 * * 0'\n")
    assert check_workflows._triggers(bare_on).get("schedule") is not None
    assert check_workflows._triggers({"on": {"workflow_dispatch": None}}) == {"workflow_dispatch": None}
    assert check_workflows._triggers({}) == {}
    assert check_workflows._triggers({"on": "schedule"}) == {}

    assert check_workflows._logical_lines("a \\\nb") == ["a \\ b"]
    assert check_workflows._logical_lines("echo one \\\n") == ["echo one \\"]
    assert check_workflows._logical_lines("") == []
    assert check_workflows._logical_lines("# drop me\necho hi") == ["echo hi"]
    # A comment is not a continuation: the open line is flushed as it stands and
    # the next command is judged on its own, never spliced onto the wrapped one.
    assert check_workflows._logical_lines("uv x \\\n# mid\nb") == ["uv x", "b"]

    assert check_workflows._splice_continuations("uv x \\\n  --api-key k") == "uv x   --api-key k"
    assert check_workflows._splice_continuations("uv x \\\r\n  b") == "uv x   b"
    assert check_workflows._splice_continuations("echo hi") == "echo hi"

    empty_ext = tmp_path / "ext-dir"
    empty_ext.mkdir()
    assert check_workflows._workflow_files(empty_ext) == []
    both_ext = tmp_path / "both-ext"
    both_ext.mkdir()
    (both_ext / "a.yml").write_text("jobs: {}\n", encoding="utf-8")
    (both_ext / "b.yaml").write_text("jobs: {}\n", encoding="utf-8")
    (both_ext / "c.txt").write_text("note\n", encoding="utf-8")
    assert [p.name for p in check_workflows._workflow_files(both_ext)] == ["a.yml", "b.yaml"]

    assert check_workflows._concurrency_group({"concurrency": "grp"}) == "grp"
    assert check_workflows._concurrency_group({"concurrency": {"group": "grp", "cancel-in-progress": True}}) == "grp"
    assert check_workflows._concurrency_group({}) == ""
    assert check_workflows._concurrency_group({"concurrency": [1]}) == ""

    assert check_workflows._needs_values("wait-checks") == {"wait-checks"}
    assert check_workflows._needs_values(["wait-checks", 7, "review"]) == {"wait-checks", "review"}
    assert check_workflows._needs_values(None) == set()
    assert check_workflows._needs_values({"a": 1}) == set()

    assert check_workflows._job_pushes({"steps": [{"run": "git push origin main"}]})
    assert not check_workflows._job_pushes({"steps": [{"run": "# git push is not used here\necho hi"}]})
    assert check_workflows._job_pushes({"steps": [{"uses": "stefanzweifel/git-auto-commit-action@v5"}]})
    assert not check_workflows._job_pushes({})

    assert check_workflows._env_exposes_token({"GH_TOKEN": "t"})
    assert check_workflows._env_exposes_token({"TOKEN": "${{ github.token }}"})
    assert not check_workflows._env_exposes_token({"CI": "true"})
    assert check_workflows._env_exposes_token("not-a-mapping")

    assert check_workflows._creates_release("gh release create v1")
    assert check_workflows._creates_release("gh api --method POST repos/o/r/releases")
    assert check_workflows._creates_release("github.rest.repos.createRelease({})")
    assert not check_workflows._creates_release("gh api repos/o/r/releases/tags/v1")

    errors = []
    assert (
        check_workflows._poll_script({"steps": [{"id": "poll", "run": "echo hi"}]}, tmp_path / "w.yml", errors)
        == "echo hi"
    )
    assert errors == []
    errors = []
    assert check_workflows._poll_script({"steps": []}, tmp_path / "w.yml", errors) == ""
    assert any("exactly one poll step (found 0)" in err for err in errors)
    errors = []
    assert (
        check_workflows._poll_script(
            {"steps": [{"id": "poll", "run": "a"}, {"id": "poll", "run": "b"}]}, tmp_path / "w.yml", errors
        )
        == ""
    )
    assert any("exactly one poll step (found 2)" in err for err in errors)
    errors = []
    assert check_workflows._poll_script({"steps": [{"id": "poll"}]}, tmp_path / "w.yml", errors) == ""
    assert any("must run a script" in err for err in errors)

    assert check_workflows._dependency_audit_reference(tmp_path / "empty-wf") == ""

    empty_wf = tmp_path / "empty-workflows"
    empty_wf.mkdir()
    errors = []
    check_workflows._check_checkout_credentials(empty_wf, errors)
    assert any("no workflow checks out the repository" in err for err in errors)
    assert any("lost its container-build checkout" in err for err in errors)

    assert check_workflows._dockerfile_instructions("") == ([], False)
    assert check_workflows._dockerfile_instructions("# only a comment\n\n   \nFROM x") == (["FROM x"], False)
    assert check_workflows._dockerfile_instructions("FROM x\n  run echo \\\n\tUSER appuser\n") == (
        ["FROM x", "run echo USER appuser"],
        False,
    )
    # A comment inside a continuation is documentation, never an argument.
    assert check_workflows._dockerfile_instructions("ENV A=1 \\\n    # not an assignment\n    B=2\n") == (
        ["ENV A=1 B=2"],
        False,
    )
    # A trailing continuation at end of file is an incomplete instruction: the
    # truncated buffer is dropped, not read as completed, and the flag says so.
    assert check_workflows._dockerfile_instructions("FROM x\nENV A=1 \\\n") == (["FROM x"], True)
    assert check_workflows._dockerfile_instructions("RUN echo \\\n") == ([], True)

    assert check_workflows._runtime_stage_instructions("RUN echo hi") == []
    assert check_workflows._runtime_stage_instructions("FROM x\nRUN echo hi") == ["RUN echo hi"]
    assert check_workflows._runtime_stage_instructions("FROM base\nRUN x\n# FROM other\nRUN y\n") == ["RUN x", "RUN y"]
    assert check_workflows._runtime_stage_instructions("  from base\nRUN x\n") == ["RUN x"]
    assert check_workflows._runtime_stage_instructions("# FROM base\nRUN x\n") == []
    assert check_workflows._runtime_stage_instructions("FROM base\nRUN x \\\n  y\n") == ["RUN x y"]
    assert check_workflows._runtime_user_switch(["USER appuser", "USER root"]) == (1, "root")
    assert check_workflows._runtime_user_switch([]) is None
    # The switch anchors at an instruction's own start: a USER spelled out inside
    # a continued RUN is an argument, never a switch.
    assert check_workflows._runtime_user_switch(["RUN echo USER root", "USER appuser"]) == (1, "appuser")
    assert check_workflows._runtime_user_switch(["USER\troot"]) == (0, "root")
    assert check_workflows._runtime_user_switch(["user root"]) == (0, "root")
    assert check_workflows._runtime_user_switch(["USER 0"]) == (0, "0")
    assert check_workflows._runtime_user_switch(["USER 0:0"]) == (0, "0")
    assert check_workflows._runtime_user_switch(["USER root:group"]) == (0, "root")
    assert check_workflows._runtime_user_switch(["USER root # comment"]) == (0, "root")
    assert check_workflows._runtime_user_switch(["USER appuser # unprivileged"]) == (0, "appuser")
    assert check_workflows._runtime_user_switch(["USER appuser:appgroup"]) == (0, "appuser")
    assert check_workflows._runtime_user_switch(["USER appuser # comment"]) == (0, "appuser")
    assert check_workflows._runtime_user_switch(["USER appuser:appgroup # comment"]) == (0, "appuser")
    # A malformed argument is an invalid principal, never a silent skip: a
    # ``#`` glued mid-token is part of the username to Docker, a second word is
    # a build error, and each overrides an earlier valid switch and fails closed.
    assert check_workflows._runtime_user_switch(["USER appuser#comment"]) == (0, "appuser#comment")
    assert check_workflows._runtime_user_switch(["USER appuser", "USER appuser#comment"]) == (1, "appuser#comment")
    assert check_workflows._runtime_user_switch(["USER appuser", "USER appuser extra"]) == (1, "appuser extra")
    assert check_workflows._runtime_user_switch(["USER appuser", "USER"]) == (1, "")
    assert check_workflows._runtime_user_switch(["COPY src/ /app/src/", "USER appuser"]) == (1, "appuser")
    assert check_workflows._runtime_user_switch(["# USER root", "USER appuser"]) == (1, "appuser")
    assert check_workflows._runtime_user_switch(["# USER root"]) is None
    assert check_workflows._marker_line(["a", "b"], "b") == 1
    assert check_workflows._marker_line(["a"], "z") is None
    marker = check_workflows.SRC_COPY_MARKER
    assert check_workflows._marker_line(["# COPY src/ /app/src/", "COPY src/ /app/src/"], marker) == 1
    assert check_workflows._marker_line(["# COPY src/ /app/src/"], marker) is None
    assert check_workflows._marker_line(["RUN echo COPY src/ /app/src/"], marker) is None
    assert check_workflows._marker_line(["COPY src/ /app/src/ --chown=x"], marker) == 0
    deno_marker = check_workflows.DENO_LAYER_MARKER["Dockerfile"]
    assert check_workflows._marker_line(["COPY --from=builder /deno/deno /usr/local/bin/deno"], deno_marker) == 0
    assert check_workflows._marker_line(["RUN echo hi", "COPY --from=builder /install /install"], deno_marker) is None

    assert check_workflows._guard_terminator("if [ x ]; then\n  exit 0\nfi\n", "if [ x ]") == "exit 0"
    assert check_workflows._guard_terminator("echo hi\n", "if [ x ]") is None
    assert check_workflows._guard_terminator("if [ x ]; then\n  exit 0\n", "if [ x ]") is None
    assert check_workflows._guard_terminator("if [ x ]; then\n  exit 0\n  # trailing\nfi\n", "if [ x ]") == "exit 0"
    assert check_workflows._guard_terminator("if [ x ]; then\n  # exit 0\nfi\n", "if [ x ]") == "if [ x ]; then"
    # A commented-out header cannot anchor the search: an unrelated exit elsewhere
    # never stands in for the guard's own termination.
    assert check_workflows._guard_terminator("# if [ x ]; then\nif y; then\n  exit 0\nfi\n", "if [ x ]") is None

    assert check_workflows._checkout_targets({"steps": [{"uses": "actions/checkout@abc"}]}) == ["."]
    assert check_workflows._checkout_targets(
        {"steps": [{"uses": "actions/checkout@abc", "with": {"path": "./release-tree"}}]}
    ) == ["release-tree"]
    assert check_workflows._escapes_workspace("/etc")
    assert check_workflows._escapes_workspace("..")
    assert check_workflows._escapes_workspace("../outside")
    assert not check_workflows._escapes_workspace("release-tree")

    assert check_workflows._env_mapping({"A": "b"}) == {"A": "b"}
    assert check_workflows._env_mapping("scalar") == {}
    assert check_workflows._step_env({"env": [1]}) == {}
    assert check_workflows._merged_step_env({"env": {"A": "1"}}, {"A": "0"}, {"env": {"B": "2"}}) == {
        "A": "1",
        "B": "2",
    }

    assert check_workflows._code_lines("# comment\nreal") == ["real"]
    assert check_workflows._secret_reference("export NEXTDNS_API_KEY=1")
    assert not check_workflows._secret_reference("export OTHER=1")
    assert check_workflows._passes_secret_on_cli('--api-key "${{ secrets.NEXTDNS_API_KEY }}"')
    assert not check_workflows._passes_secret_on_cli('# --api-key "${NEXTDNS_API_KEY}"\necho hi')
    assert check_workflows._passes_secret_on_cli('uv run x \\\n  --api-key \\\n  "${NEXTDNS_API_KEY}"')
    assert check_workflows._passes_secret_on_cli('uv run x \\\n  --api-key \\\n  "${{ secrets.NEXTDNS_API_KEY }}"')
    assert not check_workflows._passes_secret_on_cli('# --api-key \\\n  "${NEXTDNS_API_KEY}"\necho hi')
    # Bash removes ``\<newline>`` with no whitespace at all, so a flag wrapped
    # mid-word or a variable name wrapped between its prefix and its suffix is
    # one argument: neither wrap hides the pairing.
    assert check_workflows._passes_secret_on_cli('uv run x --api-\\\nkey "$NEXTDNS_API_KEY"')
    assert check_workflows._passes_secret_on_cli('uv run x --api-key "$NEXTDNS_\\\nAPI_KEY"')
    assert check_workflows._passes_secret_on_cli('uv run x --api-key "${{ secrets.NEXTDNS_\\\nAPI_KEY }}"')
    assert not check_workflows._passes_secret_on_cli('uv run x --api-key "$OTHER_KEY"')
    assert check_workflows._references_secret("secrets.NEXTDNS_API_KEY")
    assert not check_workflows._references_secret("echo hi")
    assert check_workflows._health_env_leaks({"NEXTDNS_API_KEY": "literal"})
    assert check_workflows._health_env_leaks({"PROBE_KEY": "${{ secrets.NEXTDNS_API_KEY }}"})
    assert not check_workflows._health_env_leaks({"CI": "true"})
    fake = check_workflows.HEALTH_FAKE_KEY
    assert check_workflows._carries_health_fake_key(f'uv run x --api-key "{fake}"')
    # An inline comment naming the pairing is documentation, never an argument.
    assert not check_workflows._carries_health_fake_key(f'--expect-health not-ok # --api-key "{fake}"')
    assert not check_workflows._carries_health_fake_key("--api-key")
    assert not check_workflows._carries_health_fake_key(f'--api-key "not-the-fake-{fake}"')
    assert not check_workflows._carries_health_fake_key("--api-key 'unbalanced")

    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM base AS builder\n"
        "  env BUILDER_ONLY=1\n"
        "# FROM evil\n"
        "  from runtime\n"
        "\tENV FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto \\\n"
        "    PREFAB_BUNDLED_RENDERER=1\n",
        encoding="utf-8",
    )
    assert check_workflows._image_environment(dockerfile) == {
        "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION": "auto",
        "PREFAB_BUNDLED_RENDERER": "1",
    }
    dockerfile.write_text("FROM base\nENV KEEP=1\n# FROM other\n", encoding="utf-8")
    assert check_workflows._image_environment(dockerfile) == {"KEEP": "1"}
    dockerfile.write_text("FROM base AS builder\nENV KEEP=1\n  from runtime\n", encoding="utf-8")
    assert check_workflows._image_environment(dockerfile) == {}
    # A comment inside an ENV continuation is documentation, not an assignment,
    # and the assignments around it still land in the runtime environment.
    dockerfile.write_text(
        "FROM base\nENV KEEP=1 \\\n    # FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=auto\n    PREFAB_BUNDLED_RENDERER=1\n",
        encoding="utf-8",
    )
    assert check_workflows._image_environment(dockerfile) == {"KEEP": "1", "PREFAB_BUNDLED_RENDERER": "1"}
    # A trailing continuation at end of file is an incomplete instruction: the
    # truncated buffer never lands as an assignment, and check_repo's terminator
    # check reports the file instead of reading it as completed.
    dockerfile.write_text("FROM base\nENV KEEP=1 \\\n", encoding="utf-8")
    assert check_workflows._image_environment(dockerfile) == {}

    assert check_workflows._step_position([{"name": "a"}, {"name": "b"}], "b") == 1
    assert check_workflows._step_position([{"name": "a"}], "b") is None
    assert check_workflows._ordering_holds([{"name": "a"}, {"name": "b"}], "a", "b")
    assert not check_workflows._ordering_holds([{"name": "b"}, {"name": "a"}], "a", "b")
    assert not check_workflows._ordering_holds([{"name": "b"}], "a", "b")


def test_produced_check_run_names_probe(tmp_path: Path) -> None:
    """Nameless jobs fall back to the job id; unexpanded templates are not names;
    exclude prunes product combos and include merges over shared axes or joins
    the product as its own combo."""
    wf = tmp_path / "workflows"
    wf.mkdir()
    (wf / "openapi-lint.yml").write_text(
        "jobs:\n"
        "  plain:\n"
        "    steps: []\n"
        "  legacy: retired\n"
        "  fancy:\n"
        "    name: Fancy (${{ github.event_name }})\n"
        "    steps: []\n"
        "  axed:\n"
        "    name: Axed (${{ matrix.arch }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        arch: [arm64]\n"
        "    steps: []\n"
        "  coded:\n"
        "    name: Coded (${{ matrix.language }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        include:\n"
        "          - language: actions\n"
        "    steps: []\n"
        "  dropped:\n"
        "    name: Dropped (${{ matrix.os }} ${{ matrix.node }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [linux, macos]\n"
        "        node: [18, 20]\n"
        "        exclude:\n"
        "          - os: macos\n"
        "            node: 20\n"
        "    steps: []\n"
        "  merged:\n"
        "    name: Merged (${{ matrix.os }} ${{ matrix.node }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [linux]\n"
        "        include:\n"
        "          - os: linux\n"
        "            node: 20\n"
        "    steps: []\n"
        "  appended:\n"
        "    name: Appended (${{ matrix.os }} ${{ matrix.node }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [linux]\n"
        "        node: [18]\n"
        "        include:\n"
        "          - os: macos\n"
        "            node: 22\n"
        "    steps: []\n"
        "  dynamic:\n"
        "    name: Dynamic (${{ matrix.axis }})\n"
        "    strategy:\n"
        "      matrix: ${{ inputs.axis }}\n"
        "    steps: []\n"
        "  badaxis:\n"
        "    name: Bad (${{ matrix.axis }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        axis: not-a-list\n"
        "        exclude: ${{ inputs.exclusions }}\n"
        "    steps: []\n"
        "  badinclude:\n"
        "    name: Bad (${{ matrix.node }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [linux]\n"
        "        include:\n"
        "          - node\n"
        "    steps: []\n"
        "  nonlistinclude:\n"
        "    name: Nonlist (${{ matrix.os }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [linux]\n"
        "        include: not-a-list\n"
        "    steps: []\n"
        "  badexclude:\n"
        "    name: Bad (${{ matrix.os }} ${{ matrix.node }})\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [linux]\n"
        "        node: [20]\n"
        "        exclude:\n"
        "          - not-a-dict\n"
        "    steps: []\n",
        encoding="utf-8",
    )
    names = check_workflows._produced_check_run_names(wf)
    assert names == {
        "plain",
        "Axed (arm64)",
        "Coded (actions)",
        "Dropped (linux 18)",
        "Dropped (linux 20)",
        "Dropped (macos 18)",
        "Merged (linux 20)",
        "Appended (linux 18)",
        "Appended (macos 22)",
        "Bad (linux 20)",
        "Nonlist (linux)",
    }


def test_wait_check_deadline_probes() -> None:
    """Every non-pass outcome of the poll must red the job, and the poll must
    report its timeout at all: a quiet poll end cannot pass the gate. Each
    branch is judged only between its marker and the next control-flow close."""
    path = Path("weekly.yml")

    errors: list[str] = []
    check_workflows._check_wait_check_deadlines(
        "echo Timed out after 90s\nexit 1\necho 2 check(s) failed:\nexit 1\nfi\n", path, errors
    )
    assert errors == []

    errors = []
    check_workflows._check_wait_check_deadlines("exit 1\necho quiet", path, errors)
    assert any("must report its timeout" in err for err in errors)

    errors = []
    check_workflows._check_wait_check_deadlines(
        "exit 1\nif [ x ]; then\n  echo Timed out after 90s\n  echo quiet\nfi", path, errors
    )
    assert any("must fail the job" in err for err in errors)

    errors = []
    check_workflows._check_wait_check_deadlines(
        "echo Timed out after 90s\nexit 1\necho 2 check(s) failed:\necho quiet\nfi\n", path, errors
    )
    assert any("failed check set must red the job" in err for err in errors)


def test_merge_contract_probes() -> None:
    """The merge binding and post-merge dispatch, probed job by job."""
    path = Path("weekly.yml")
    merge_run = (
        'if [ -z "$HEAD_SHA" ]; then exit 1; fi\n'
        'gh pr merge "$PR_NUMBER" --repo "$REPO" --merge --match-head-commit "$HEAD_SHA"\n'
        'gh pr view "$PR_NUMBER" --repo "$REPO" --json state\n'
    )
    dispatch_run = (
        'MERGE_SHA=$(gh pr view "$PR_NUMBER" --repo "$REPO" --json mergeCommit)\n'
        'VALIDATE_REF="post-merge-validate/${MERGE_SHA}"\n'
        'gh workflow run e2e-container.yml --repo "$REPO" --ref "$VALIDATE_REF" -f allow_live_writes=true\n'
        'gh workflow run unit-tests.yml --repo "$REPO" --ref "$VALIDATE_REF"\n'
    )
    merge_env = {"HEAD_SHA": "${{ needs.wait-checks.outputs.head_sha }}", "REPO": "${{ github.repository }}"}
    good = {
        "permissions": {"actions": "write"},
        "needs": ["prepare", "wait-checks", "review"],
        "if": "needs.review.outputs.safe_to_merge == 'true'",
        "steps": [
            {
                "name": "merge",
                "run": merge_run,
                "env": merge_env,
            },
            {"name": "dispatch", "run": dispatch_run},
        ],
    }
    errors: list[str] = []
    check_workflows._check_merge(good, path, errors)
    assert errors == []

    errors = []
    check_workflows._check_merge({**good, "needs": None}, path, errors)
    assert any("merge must wait on wait-checks and review" in err for err in errors)

    errors = []
    check_workflows._check_merge({**good, "needs": "wait-checks"}, path, errors)
    assert any("merge must wait on wait-checks and review" in err for err in errors)

    errors = []
    check_workflows._check_merge({**good, "if": "needs.wait-checks.outputs.checks_passed == 'true'"}, path, errors)
    assert any("merge must run only when the review gate clears" in err for err in errors)

    errors = []
    check_workflows._check_merge({**good, "permissions": {}}, path, errors)
    assert any("actions: write" in err for err in errors)

    errors = []
    check_workflows._check_merge({"permissions": {"actions": "write"}, "steps": [{"run": dispatch_run}]}, path, errors)
    assert any("must merge the pull request" in err for err in errors)

    errors = []
    bad_env = {
        "permissions": {"actions": "write"},
        "steps": [
            {
                "name": "merge",
                "run": merge_run,
                "env": {"HEAD_SHA": "${{ github.sha }}", "REPO": "${{ github.repository_owner }}"},
            },
            {"name": "dispatch", "run": dispatch_run},
        ],
    }
    check_workflows._check_merge(bad_env, path, errors)
    assert any("bind HEAD_SHA" in err for err in errors)
    assert any("set REPO" in err for err in errors)

    errors = []
    no_fragment = {
        "permissions": {"actions": "write"},
        "steps": [
            {
                "name": "merge",
                "run": merge_run.replace(' --match-head-commit "$HEAD_SHA"', ""),
                "env": merge_env,
            },
            {"name": "dispatch", "run": dispatch_run},
        ],
    }
    check_workflows._check_merge(no_fragment, path, errors)
    assert any("merge must keep" in err for err in errors)

    errors = []
    bad_dispatch = {
        "permissions": {"actions": "write"},
        "steps": [
            {"name": "merge", "run": merge_run, "env": merge_env},
            {
                "name": "dispatch",
                "run": dispatch_run.replace(
                    'e2e-container.yml --repo "$REPO" --ref "$VALIDATE_REF" -f allow_live_writes=true',
                    'e2e-container.yml --repo "$REPO" --ref main',
                ),
            },
        ],
    }
    check_workflows._check_merge(bad_dispatch, path, errors)
    assert any("must dispatch the post-merge gates" in err for err in errors)
    assert any("must not target --ref main" in err for err in errors)


def test_baseline_checkout_probes() -> None:
    """The baseline checkout pins main, narrows to scripts, and runs first."""
    path = Path("version-guard.yml")
    baseline = {
        "name": check_workflows.BASELINE_CHECKOUT_STEP,
        "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "with": {"ref": "main", "path": "main", "sparse-checkout": "scripts"},
    }
    validate = {"name": "Validate Labels", "run": "set -euo pipefail"}

    errors: list[str] = []
    check_workflows._check_baseline_checkout(baseline, [validate, baseline], path, errors)
    assert any("must run before Validate Labels" in err for err in errors)

    errors = []
    check_workflows._check_baseline_checkout(baseline, [baseline, validate], path, errors)
    assert errors == []

    errors = []
    wrong_use = {"uses": "docker/setup-python@abc", "name": check_workflows.BASELINE_CHECKOUT_STEP}
    check_workflows._check_baseline_checkout(wrong_use, [wrong_use, validate], path, errors)
    assert any("must use actions/checkout" in err for err in errors)

    errors = []
    drifting = {
        "name": check_workflows.BASELINE_CHECKOUT_STEP,
        "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "with": {"ref": "${{ github.ref }}", "path": "pr", "sparse-checkout": "src"},
    }
    check_workflows._check_baseline_checkout(drifting, [drifting, validate], path, errors)
    assert any("pin main into main/" in err for err in errors)
    assert any("narrow to the scripts tree" in err for err in errors)
    assert any("must not follow the event ref" in err for err in errors)

    errors = []
    no_with = {
        "name": check_workflows.BASELINE_CHECKOUT_STEP,
        "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
    }
    check_workflows._check_baseline_checkout(no_with, [no_with, validate], path, errors)
    assert any("pin main into main/" in err for err in errors)
    assert any("narrow to the scripts tree" in err for err in errors)


def test_version_guard_validate_labels_probe(tmp_path: Path) -> None:
    """Validate Labels must open with set -euo pipefail, whatever the body."""
    wf = tmp_path / "workflows"
    wf.mkdir()
    path = wf / "version-guard.yml"
    path.write_text(
        "jobs:\n"
        "  check-labels:\n"
        "    permissions:\n"
        "      contents: read\n"
        "      pull-requests: read\n"
        "    steps:\n"
        f"      - name: {check_workflows.BASELINE_CHECKOUT_STEP}\n"
        f"        uses: {PIN}\n"
        "        with:\n"
        "          ref: main\n"
        "          path: main\n"
        "          sparse-checkout: scripts\n"
        "      - name: Validate Labels\n"
        "        run: echo not the policy runner\n",
        encoding="utf-8",
    )
    errors: list[str] = []
    check_workflows._check_version_guard(path, errors)
    assert any("must run under set -euo pipefail" in err for err in errors)


def test_interpreter_and_push_isolation_probes() -> None:
    """The write leg runs isolated interpreters on trusted paths and one push,
    and no env mapping outside the push step spells the write token."""
    path = Path("version-bumper.yml")

    errors: list[str] = []
    check_workflows._check_interpreter_isolation("python3 scripts/version_sync.py bump", path, errors)
    assert any("isolated mode" in err for err in errors)

    errors = []
    check_workflows._check_interpreter_isolation("python3 -I main-ref/scripts/version_sync.py bump", path, errors)
    assert any("isolated mode" in err for err in errors)

    errors = []
    check_workflows._check_interpreter_isolation("python3 -I -S pr-scripts/helper.py", path, errors)
    assert any("trusted scripts" in err for err in errors)

    errors = []
    check_workflows._check_interpreter_isolation("python3 -I -S", path, errors)
    assert any("trusted scripts" in err for err in errors)

    errors = []
    check_workflows._check_interpreter_isolation("foo && python3 helper.py", path, errors)
    assert any("isolated mode" in err for err in errors)

    errors = []
    check_workflows._check_interpreter_isolation("echo 'unbalanced", path, errors)
    assert any("parsable shell commands" in err for err in errors)

    errors = []
    check_workflows._check_interpreter_isolation(
        "# don't run python3\npython3 -I -S main-ref/scripts/version_sync.py bump", path, errors
    )
    assert errors == []

    errors = []
    check_workflows._check_interpreter_isolation("python3.14 -I -S main-ref/scripts/version_sync.py bump", path, errors)
    assert errors == []

    errors = []
    check_workflows._check_interpreter_isolation(
        'python3 -I -S main-ref/scripts/version_sync.py bump\npython3 -I -S "$RUNNER_TEMP/lockcheck.py"', path, errors
    )
    assert errors == []

    errors = []
    check_workflows._check_push_isolation(
        {
            "steps": [
                {"run": "git push origin one", "env": {"GH_TOKEN": "t"}},
                {"run": "git push origin two", "env": {"GH_TOKEN": "t"}},
            ]
        },
        path,
        errors,
        {},
    )
    assert any("isolate the push in its own step" in err for err in errors)

    errors = []
    check_workflows._check_push_isolation({"steps": [{"run": "git commit -m x"}]}, path, errors, {})
    assert any("isolate the push" in err for err in errors)

    errors = []
    check_workflows._check_push_isolation({"steps": [{"run": "git push origin x"}]}, path, errors, {})
    assert any("push step must hold the token" in err for err in errors)

    errors = []
    check_workflows._check_push_isolation(
        {
            "steps": [
                {"name": "push", "run": "git push origin x", "env": {"GH_TOKEN": "t"}},
                {"name": "other", "run": "echo hi", "env": {"GH_TOKEN": "t"}},
            ]
        },
        path,
        errors,
        {},
    )
    assert any("no step besides the push may expose the write token" in err for err in errors)

    errors = []
    check_workflows._check_push_isolation(
        {
            "steps": [
                {"name": "push", "run": "git push origin x", "env": {"GH_TOKEN": "t"}},
                {"name": "other", "run": "echo hi", "env": {"TOKEN": "${{ github.token }}"}},
            ]
        },
        path,
        errors,
        {},
    )
    assert any("no step besides the push may expose the write token" in err for err in errors)

    errors = []
    check_workflows._check_push_isolation(
        {
            "steps": [
                {"name": "push", "run": "git push origin x", "env": {"GH_TOKEN": "t"}},
                {"name": "other", "run": "echo hi", "env": "not-a-mapping"},
            ]
        },
        path,
        errors,
        {},
    )
    assert any("no step besides the push may expose the write token" in err for err in errors)

    errors = []
    check_workflows._check_push_isolation(
        {
            "steps": [{"name": "push", "run": "git push origin x", "env": {"GH_TOKEN": "t"}}],
            "env": {"GITHUB_TOKEN": "t"},
        },
        path,
        errors,
        {},
    )
    assert any("the job's env must not expose the write token" in err for err in errors)

    errors = []
    check_workflows._check_push_isolation(
        {"steps": [{"name": "push", "run": "git push origin x", "env": {"GH_TOKEN": "t"}}]},
        path,
        errors,
        {"GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}"},
    )
    assert any("the workflow's env must not expose the write token" in err for err in errors)

    errors = []
    check_workflows._check_push_isolation(
        {
            "steps": [
                {"name": "other", "run": "echo hi"},
                {"name": "push", "run": "git push origin x", "env": {"GH_TOKEN": "t"}},
            ]
        },
        path,
        errors,
        {},
    )
    assert errors == []


def test_write_leg_contract_probe() -> None:
    """A deliberately broken write leg trips every rule at once."""
    path = Path("version-bumper.yml")
    broken = {
        "steps": [
            {"name": "checkout", "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "with": {}},
            {"name": "apply", "run": "uv lock\npython3 helper.py\ngit apply\ngit commit"},
            {"name": "push", "run": "git push origin x"},
        ],
    }
    errors: list[str] = []
    check_workflows._check_write_leg(broken, "apply-bump", path, errors, {})
    assert any("must bound credential exposure" in err for err in errors)
    assert any("must not persist the write token" in err for err in errors)
    assert any("the write leg must" in err for err in errors)
    assert any("must not run" in err for err in errors)
    assert any("isolated mode" in err for err in errors)
    assert any("regular staged bump files" in err for err in errors)
    assert any("push step must hold the token" in err for err in errors)


def test_pr_code_leg_probe() -> None:
    """The PR-code leg stays read-only, bounded, and credential-free; the
    permission shape is exact, so a write scope riding along on contents:
    read fails too."""
    path = Path("version-bumper.yml")
    job = {
        "permissions": {"contents": "write"},
        "steps": [{"name": "co", "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "with": {}}],
    }
    errors: list[str] = []
    check_workflows._check_pr_code_leg(job, "compute-bump", path, errors)
    assert any("permissions must be exactly contents: read" in err for err in errors)
    assert any("must bound a hung dependency index" in err for err in errors)
    assert any("must not leave a Git authorization" in err for err in errors)

    errors = []
    check_workflows._check_pr_code_leg(
        {
            "permissions": {"contents": "read", "id-token": "write"},
            "timeout-minutes": 15,
            "steps": [
                {
                    "name": "co",
                    "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                    "with": {"persist-credentials": False},
                }
            ],
        },
        "compute-bump",
        path,
        errors,
    )
    assert any("permissions must be exactly contents: read" in err for err in errors)
    assert not any("lost its checkout" in err for err in errors)

    errors = []
    check_workflows._check_pr_code_leg(
        {"permissions": {"contents": "read"}, "timeout-minutes": 15, "steps": []}, "compute-bump", path, errors
    )
    assert any("lost its checkout" in err for err in errors)


def test_bump_inputs_and_concurrency_probes() -> None:
    """The allowlist source and the per-PR serialization, probed directly."""
    path = Path("version-bumper.yml")
    doc = {"env": {"VERSION_BUMP_FILES": "wrong files"}, "jobs": {"compute-bump": {"steps": []}}}
    errors: list[str] = []
    check_workflows._check_bump_inputs(doc, path, errors)
    assert any("VERSION_BUMP_FILES must equal" in err for err in errors)
    assert any("compute-bump must stage from VERSION_BUMP_FILES" in err for err in errors)

    good_files = " ".join([vf.path for vf in check_workflows.version_sync.VERSION_FILES] + ["uv.lock"])
    doc = {
        "env": {"VERSION_BUMP_FILES": good_files},
        "jobs": {"compute-bump": {"steps": [{"run": 'git add -- "${BUMP_FILES[@]}"'}]}},
    }
    errors = []
    check_workflows._check_bump_inputs(doc, path, errors)
    assert errors == []

    errors = []
    check_workflows._check_bump_concurrency(
        {"concurrency": {"group": "wrong", "cancel-in-progress": True}}, path, errors
    )
    assert any("serialise per pull request" in err for err in errors)
    assert any("do not cancel" in err for err in errors)

    errors = []
    check_workflows._check_bump_concurrency(
        {
            "concurrency": {
                "group": "version-bumper-${{ github.event.pull_request.number }}",
                "cancel-in-progress": False,
            }
        },
        path,
        errors,
    )
    assert errors == []


def test_auto_release_step_probes() -> None:
    """Ref cleanup and release creation, probed step by step."""
    path = Path("auto-release.yml")

    errors: list[str] = []
    check_workflows._check_ref_cleanup([], path, errors)
    assert any("must clean up the post-merge validation ref" in err for err in errors)

    errors = []
    check_workflows._check_ref_cleanup(
        [{"name": "Delete post-merge validation ref", "if": "failure()", "run": "x"}], path, errors
    )
    assert any("must run even when the job failed" in err for err in errors)

    errors = []
    check_workflows._check_ref_cleanup(
        [{"name": "Delete post-merge validation ref", "if": "always()", "run": "gh api --method DELETE x"}],
        path,
        errors,
    )
    assert any("tolerate only the not-found case" in err for err in errors)

    errors = []
    check_workflows._check_ref_cleanup(
        [{"name": "Delete post-merge validation ref", "if": "always()", "run": "del || true"}], path, errors
    )
    assert any("log a genuine delete failure" in err for err in errors)

    errors = []
    check_workflows._check_ref_cleanup(
        [
            {
                "name": "Delete post-merge validation ref",
                "if": "always()",
                "run": 'case "$out" in *"Reference does not exist"*|*"Not Found"*) : ;; esac',
            }
        ],
        path,
        errors,
    )
    assert errors == []

    errors = []
    check_workflows._check_release_creation([], path, errors)
    assert any("must create the release" in err for err in errors)

    errors = []
    check_workflows._check_release_creation(
        [{"name": "Generate Release Notes and Create Release", "with": {"script": "createRelease({tag})"}}],
        path,
        errors,
    )
    assert any("getReleaseByTag" in err for err in errors)
    assert any("target the tested head" in err for err in errors)

    errors = []
    check_workflows._check_release_creation(
        [
            {
                "name": "Generate Release Notes and Create Release",
                "with": {"script": "getReleaseByTag\ntarget_commitish: headSha"},
            }
        ],
        path,
        errors,
    )
    assert any("must target the tested head" in err for err in errors)

    errors = []
    check_workflows._check_release_creation(
        [
            {
                "name": "Generate Release Notes and Create Release",
                "with": {"script": "getReleaseByTag\ncreateRelease({target_commitish: 'main'})"},
            }
        ],
        path,
        errors,
    )
    assert any("must target the tested head" in err for err in errors)

    errors = []
    check_workflows._check_release_creation(
        [
            {
                "name": "Generate Release Notes and Create Release",
                "with": {"script": "getReleaseByTag\ncreateRelease({tag, target_commitish: headSha})"},
            }
        ],
        path,
        errors,
    )
    assert errors == []


def test_auto_release_empty_steps_probe(tmp_path: Path) -> None:
    """A release job without steps cannot gate before it releases."""
    wf = tmp_path / "workflows"
    wf.mkdir()
    (wf / "auto-release.yml").write_text(
        "on:\n"
        "  workflow_run:\n"
        '    workflows: ["E2E Container"]\n'
        "    types: [completed]\n"
        '    branches: [main, "post-merge-validate/*"]\n'
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  release:\n"
        "    if: github.event.workflow_run.event == 'push' || github.event.workflow_run.event == 'workflow_dispatch'\n"
        "    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    errors = check_workflows.check_workflows(tmp_path)
    assert any("the release job must gate before it releases" in err for err in errors)


# --- check_invariants -----------------------------------------------------


def _write_valid_repo(root: Path) -> None:
    src = root / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "transport.py").write_text("async def f():\n    return await _api_request('GET', '/x')\n", encoding="utf-8")
    (src / "ok.py").write_text(
        "def f() -> None:\n    return None\n\n\ndef g() -> None:\n    return None\n",
        encoding="utf-8",
    )
    (root / "AGENT.md").write_text("# AGENT\n\nConcise rules.\n", encoding="utf-8")
    adr_dir = root / "docs" / "architecture"
    adr_dir.mkdir(parents=True)
    (adr_dir / "README.md").write_text("# Index\n", encoding="utf-8")
    (adr_dir / "0001-sample.md").write_text(
        "# ADR 0001\n\nStatus: accepted\n\n## Context\n\nA.\n\n## Decision\n\nB.\n\n## Consequences\n\nC.\n",
        encoding="utf-8",
    )


def test_check_invariants_passes_on_valid_fixture_and_empty_root(tmp_path: Path) -> None:
    assert check_invariants.check_invariants(tmp_path / "empty") == []
    _write_valid_repo(tmp_path)
    assert check_invariants.main(["--root", str(tmp_path)]) == 0


def test_check_invariants_reports_all_violation_classes(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "bad.py").write_text(
        "from prefab_ui.sandbox._pyodide import RUNNER_JS\n"
        "def f(x):\n"
        "    assert x\n"
        "    _api_request('GET', '/x')\n"
        "    x._api_request('GET', '/y')\n"
        "    _ = x._ssl_context\n"
        "    x.__class__ = int\n"
        "    return x  # pragma: no cover\n",
        encoding="utf-8",
    )
    (tmp_path / "AGENT.md").write_text("line\n" * 45 + "x" * 5001, encoding="utf-8")
    adr_dir = tmp_path / "docs" / "architecture"
    adr_dir.mkdir(parents=True)
    (adr_dir / "0002-bad.md").write_text(
        "# ADR 0002\n\n## History\n\n> **Amendment** bad\n\nSee foo.py:42.\n",
        encoding="utf-8",
    )
    assert check_invariants.main(["--root", str(tmp_path)]) == 1
    errors = check_invariants.check_invariants(tmp_path)
    assert any("assert statement forbidden" in err for err in errors)
    assert any("direct _api_request call" in err for err in errors)
    assert any("banned private upstream attribute" in err for err in errors)
    assert any("banned private import" in err for err in errors)
    assert any("forbidden __class__ reassignment" in err for err in errors)
    assert any("coverage-suppression comment is banned" in err for err in errors)
    assert any("lines exceeds budget" in err for err in errors)
    assert any("bytes exceeds budget" in err for err in errors)
    assert any("ADR status lines must be exactly" in err for err in errors)
    assert any("ADR headings must be exactly" in err and "## History" in err for err in errors)
    assert any("forbidden amendment banner" in err for err in errors)
    assert any("file.py:NN reference outside inline code" in err for err in errors)


def test_check_invariants_private_pyodide_import_forms_and_calls(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "imports.py").write_text(
        "import prefab_ui.sandbox._pyodide\n"
        "import prefab_ui.sandbox._pyodide.sub\n"
        "import os, prefab_ui.sandbox._pyodide\n"
        "from prefab_ui.sandbox._pyodide import RUNNER_JS\n"
        "from prefab_ui.sandbox._pyodide.sub import X\n"
        "from prefab_ui.sandbox import _pyodide as p\n"
        "from prefab_ui.sandbox import other, _pyodide\n"
        "import os, prefab_ui\n"
        "from prefab_ui.sandbox import other\n"
        "from other.module import thing\n"
        "from . import sibling\n"
        "other_func()\n"
        "obj.other_method()\n",
        encoding="utf-8",
    )
    (src / "pragmas.py").write_text(
        "a = 1  # pragma: no cover\n"
        "b = 2  # pragma: no branch\n"
        "c = 3  # pragma: no cover #\n"
        "d = 4  # pragma: nocover\n"
        "e = 5  # PRAGMA: NO COVER\n",
        encoding="utf-8",
    )
    errors = check_invariants.check_invariants(tmp_path)
    import_errors = [err for err in errors if "banned private import" in err]
    assert len(import_errors) == 7
    assert sum("coverage-suppression comment is banned" in err for err in errors) == 5
    assert not any("direct _api_request call" in err for err in errors)


def test_check_invariants_strict_adr_status_headings_and_inline_code(tmp_path: Path) -> None:
    adr_dir = tmp_path / "docs" / "architecture"
    adr_dir.mkdir(parents=True)
    body = "## Context\n\nA.\n\n## Decision\n\nB.\n\n## Consequences\n\nC.\n"
    (adr_dir / "0001-proposed.md").write_text(
        f"# ADR 1\n\nStatus: proposed\n\nInline `Status: accepted` does not count.\n\n{body}",
        encoding="utf-8",
    )
    (adr_dir / "0002-extra.md").write_text(f"# ADR 2\n\nStatus: accepted\n\n{body}\n## Extra\n", encoding="utf-8")
    (adr_dir / "0003-duplicate.md").write_text(
        f"# ADR 3\n\nStatus: accepted\nStatus: accepted\n\n{body}", encoding="utf-8"
    )
    (adr_dir / "0004-inline.md").write_text(
        f"# ADR 4\n\nStatus: accepted\n\nInline `## History`, `## Status`, and `foo.py:42` are fine.\n\n{body}",
        encoding="utf-8",
    )

    errors = check_invariants.check_invariants(tmp_path)
    assert sum("0001-proposed.md" in err and "ADR status lines" in err for err in errors) == 1
    assert sum("0002-extra.md" in err and "ADR headings" in err for err in errors) == 1
    assert sum("0003-duplicate.md" in err and "ADR status lines" in err for err in errors) == 1
    assert not any("0004-inline.md" in err for err in errors)


def test_check_invariants_phase1_environ_restriction(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    for allowed in ("config.py", "__main__.py", "profile_access.py"):
        (src / allowed).write_text(
            "import os\nx = os.environ.get('A')\ny = os.getenv('B')\n",
            encoding="utf-8",
        )
    (src / "allowed_lookalikes.py").write_text(
        "import os\na = os.name\nb = os.path\nc = other.environ\nd = obj.getenv('X')\n"
        "class Holder:\n    environ = {}\n",
        encoding="utf-8",
    )
    (src / "bad_env.py").write_text(
        "import os\nvals = list(os.environ.items())\nv = os.getenv('KEY')\n",
        encoding="utf-8",
    )
    (src / "bad_getenv.py").write_text(
        "import os\ndef f() -> str:\n    return os.getenv('X', '')\n",
        encoding="utf-8",
    )
    errors = check_invariants.check_invariants(tmp_path)
    env_errors = [err for err in errors if "os.environ/os.getenv forbidden" in err]
    assert len(env_errors) == 3
    assert any("bad_env.py:2:" in err for err in env_errors)
    assert any("bad_env.py:3:" in err for err in env_errors)
    assert any("bad_getenv.py:3:" in err for err in env_errors)
    assert not any("allowed_lookalikes.py" in err for err in env_errors)
    assert not any("config.py" in err for err in env_errors)


def test_check_invariants_phase2_bans_runtime_jsonschema_imports(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "bad_import.py").write_text("import jsonschema\n", encoding="utf-8")
    (src / "bad_from.py").write_text("from jsonschema.validators import Draft202012Validator\n", encoding="utf-8")
    (src / "ok.py").write_text("import json\n", encoding="utf-8")
    errors = check_invariants.check_invariants(tmp_path)
    js_errors = [err for err in errors if "jsonschema" in err]
    assert len(js_errors) == 2
    assert any("bad_import.py:1:" in err for err in js_errors)
    assert any("bad_from.py:1:" in err for err in js_errors)


def test_check_invariants_bans_private_search_hooks_and_fn_reassignment(tmp_path: Path) -> None:
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "hooks.py").write_text(
        "def f(transform, tool):\n"
        "    transform._make_search_tool()\n"
        "    x = transform._make_call_tool\n"
        "    y = transform._search_result_serializer\n"
        "    tool.fn = lambda: None\n"
        "    tool.fn: object = None\n"
        "    tool.fn += 1\n"
        "    z = tool.fn\n"
        "    plain = 1\n"
        "    obj.other = 2\n"
        "    return x, y, z, plain\n",
        encoding="utf-8",
    )
    errors = check_invariants.check_invariants(tmp_path)
    private_attrs = [err for err in errors if "banned private upstream attribute" in err]
    assert len(private_attrs) == 3
    for attr in ("_make_search_tool", "_make_call_tool", "_search_result_serializer"):
        assert any(attr in err for err in private_attrs)
    fn_errors = [err for err in errors if "FunctionTool.fn reassignment" in err]
    assert len(fn_errors) == 3


def test_assignment_target_helper_forms() -> None:
    import ast

    assign = ast.parse("a = b = 1\n").body[0]
    ann = ast.parse("x: int = 1\n").body[0]
    aug = ast.parse("x += 1\n").body[0]
    assert isinstance(assign, ast.Assign)
    assert isinstance(ann, ast.AnnAssign)
    assert isinstance(aug, ast.AugAssign)
    assert len(check_invariants._assignment_targets(assign)) == 2
    assert len(check_invariants._assignment_targets(ann)) == 1
    assert len(check_invariants._assignment_targets(aug)) == 1


def _expression(source: str) -> ast.expr:
    """The single expression statement of ``source``, for helper-level probes."""
    stmt = ast.parse(source).body[0]
    assert isinstance(stmt, ast.Expr)
    return stmt.value


def _call(source: str) -> ast.Call:
    """The single call expression of ``source``, for helper-level probes."""
    value = _expression(source)
    assert isinstance(value, ast.Call)
    return value


def test_check_invariants_logger_call_helper_forms() -> None:
    """Only INFO-or-above log calls on logger-shaped receivers are log calls."""
    assert check_invariants._logger_call_method(_call("logger.info('x')")) == "info"
    assert check_invariants._logger_call_method(_call("app_logger.warning('x')")) == "warning"
    assert check_invariants._logger_call_method(_call("logger.exception('x')")) == "exception"
    assert check_invariants._logger_call_method(_call("logger.warn('x')")) == "warn"
    assert check_invariants._logger_call_method(_call("logger.fatal('x')")) == "fatal"
    # ``debug`` is the ADR 0010 §5 door: never a log call here.
    assert check_invariants._logger_call_method(_call("logger.debug('x', url)")) is None
    # ``log`` counts unless its first level argument is the DEBUG door.
    assert check_invariants._logger_call_method(_call("logger.log(logging.INFO, 'x')")) == "log"
    assert check_invariants._logger_call_method(_call("logger.log(logging.DEBUG, 'x')")) is None
    assert check_invariants._logger_call_method(_call("logger.log(10, 'x')")) is None
    assert check_invariants._logger_call_method(_call("logger.log()")) == "log"
    # The logging module itself and its getLogger() are logger receivers.
    assert check_invariants._logger_call_method(_call("logging.info('x')")) == "info"
    assert check_invariants._logger_call_method(_call("logging.getLogger(__name__).info('x')")) == "info"
    # Attribute receivers: self.logger and *.logger shapes.
    assert check_invariants._logger_call_method(_call("self.logger.warning('x')")) == "warning"
    assert check_invariants._logger_call_method(_call("app.logger.error('x')")) == "error"
    assert check_invariants._logger_call_method(_call("self.app.info('x')")) is None
    assert check_invariants._logger_call_method(_call("make_logger().info('x')")) is None
    assert check_invariants._logger_call_method(_call("obj.factory().info('x')")) is None
    assert check_invariants._logger_call_method(_call("choices[0].info('x')")) is None
    # A non-logger receiver never counts, however the method is spelled.
    assert check_invariants._logger_call_method(_call("task.exception()")) is None
    assert check_invariants._logger_call_method(_call("task.log(20, 'x')")) is None
    # A method outside the INFO-or-above set is not a log call.
    assert check_invariants._logger_call_method(_call("obj.other_method()")) is None
    # A bare-name call is not an attribute call at all.
    assert check_invariants._logger_call_method(_call("_api_request('GET', '/x')")) is None


def test_check_invariants_debug_level_helper_forms() -> None:
    """Only the literal 10 and ``logging.DEBUG`` open the debug door."""
    assert check_invariants._is_debug_level(_expression("10"))
    assert check_invariants._is_debug_level(_expression("logging.DEBUG"))
    assert not check_invariants._is_debug_level(_expression("20"))
    assert not check_invariants._is_debug_level(_expression("logging.INFO"))
    assert not check_invariants._is_debug_level(_expression("level"))


def test_check_invariants_url_masking_helper_forms() -> None:
    """``redacted(...)``/``log_safe_error(...)`` mask; nothing else does."""
    assert check_invariants._is_url_masking_call(_call("redacted(url)"))
    assert check_invariants._is_url_masking_call(_call("client_mod.log_safe_error(e)"))
    assert not check_invariants._is_url_masking_call(_call("helper(url)"))
    assert not check_invariants._is_url_masking_call(_call("client_mod.other(e)"))
    assert not check_invariants._is_url_masking_call(_call("choices[0](url)"))
    # A non-call expression is never a masking call.
    assert not check_invariants._is_url_masking_call(_expression("url"))
    assert not check_invariants._is_url_masking_call(_expression("response.url"))


def test_check_invariants_unredacted_url_helper_forms() -> None:
    """Raw URL identifiers trip the walk unless a masker wraps them."""
    assert check_invariants._carries_unredacted_url(_expression("url"))
    assert check_invariants._carries_unredacted_url(_expression("raw_url"))
    assert check_invariants._carries_unredacted_url(_expression("request_url"))
    assert check_invariants._carries_unredacted_url(_expression("target_url"))
    assert check_invariants._carries_unredacted_url(_expression("download_url"))
    assert check_invariants._carries_unredacted_url(_expression("url_str"))
    assert check_invariants._carries_unredacted_url(_expression("response.url"))
    assert check_invariants._carries_unredacted_url(_expression("f'{url}'"))
    assert check_invariants._carries_unredacted_url(_call("helper(url)"))
    assert check_invariants._carries_unredacted_url(_call("client_mod.other(url)"))
    assert not check_invariants._carries_unredacted_url(_call("redacted(url)"))
    assert not check_invariants._carries_unredacted_url(_call("client_mod.log_safe_error(e)"))
    assert not check_invariants._carries_unredacted_url(_expression("f'{redacted(url)}'"))
    assert not check_invariants._carries_unredacted_url(_expression("logged_path"))
    assert not check_invariants._carries_unredacted_url(_expression("url_path"))
    assert not check_invariants._carries_unredacted_url(_expression("urlish"))
    assert not check_invariants._carries_unredacted_url(_expression("snapshot.api_base"))
    assert not check_invariants._carries_unredacted_url(_expression("1"))


def test_check_invariants_flags_unredacted_url_log_arguments(tmp_path: Path) -> None:
    """Every INFO-or-above log argument carrying a raw URL identifier is flagged.

    Covers every logger-receiver shape (bare/``*_logger`` names, ``self.logger``,
    ``*.logger``, the ``logging`` module, and ``logging.getLogger(...)``), the
    extended method set (``warn``/``fatal``), the ``log()`` level door, and the
    broadened raw-URL names (``url_str`` and any ``*_url``).
    """
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "loggers.py").write_text(
        """\
import logging

import client_mod

logger = logging.getLogger(__name__)
app_logger = logging.getLogger(__name__)


class Holder:
    'Holds a logger attribute for the receiver-shape probes.'

    def report(self, url, url_str, download_url):
        self.logger.error("r", url)
        self.logger.warning("s", url_str)
        self.logger.info("t", download_url)
        self.app.info("u", url)
        return None


def collect(url, raw_url, request_url, target_url, response, snapshot, logged_path, helpers, choices):
    logger.info("a", url)
    app_logger.warning("b", raw_url)
    logger.error("c", url=url)
    logger.critical("d", request_url)
    logger.exception("e", target_url)
    logger.info("f", response.url)
    logger.info("g", helpers(url))
    logger.info("h", client_mod.other(url))
    logger.info("i", choices[0](url))
    logger.info("j", f"{url}")
    logger.info("q", url=url, request_url=request_url)
    logger.info("k", redacted(url))
    logger.info("l", client_mod.log_safe_error(response))
    logger.info("m", f"{redacted(url)}")
    logger.info("n", snapshot.api_base)
    logger.info("o", logged_path)
    logger.debug("p", url)
    logger.warn("v", target_url)
    logger.fatal("w", request_url)
    logger.log(logging.INFO, "x", url)
    logger.log(10, "y", url)
    logger.log(logging.DEBUG, "z", url)
    logging.info("aa", url)
    logging.getLogger(__name__).warning("bb", url)
    holder = Holder()
    holder.report(url, url, url)
    logger.exception()
    return None
""",
        encoding="utf-8",
    )
    errors = check_invariants.check_invariants(tmp_path)
    url_errors = [err for err in errors if "unredacted URL argument" in err]
    # The flagged arguments sit on lines 13-15 (the Holder receiver shapes) and
    # lines 21-31, 38-40, 43-44 (line 31 counts twice: both keyword values);
    # every masked, debug-gated, non-logger-receiver, and non-URL-identifier
    # argument stays clean.
    flagged_lines = sorted(int(err.split(":")[1]) for err in url_errors)
    assert flagged_lines == [13, 14, 15, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 31, 38, 39, 40, 43, 44]
    assert any("logger.info()" in err for err in url_errors)
    assert any("logger.warning()" in err for err in url_errors)
    assert any("logger.error()" in err for err in url_errors)
    assert any("logger.critical()" in err for err in url_errors)
    assert any("logger.exception()" in err for err in url_errors)
    assert any("logger.warn()" in err for err in url_errors)
    assert any("logger.fatal()" in err for err in url_errors)
    assert any("logger.log()" in err for err in url_errors)
    assert not any("debug" in err for err in errors)


def test_check_invariants_ticket_reference_budget(tmp_path: Path) -> None:
    """Ticket references in ``src/`` are counted across every file, budget 10."""
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "at_budget.py").write_text(
        "# issue #1\n# issue #2\n# WORK-3\n# WORK-4\n# PR #5\n"
        "# PR #6\n# issue #7\n# WORK-8\n# PR #9\n# issue #10\nx = 1\n",
        encoding="utf-8",
    )
    assert check_invariants.check_invariants(tmp_path) == []

    (src / "one_over.py").write_text("# issue #11\nx = 2\n", encoding="utf-8")
    errors = check_invariants.check_invariants(tmp_path)
    assert any("11 ticket references, over the budget of 10" in err for err in errors)


def test_check_invariants_ticket_reference_budget_scopes_to_prose(tmp_path: Path) -> None:
    """Only comment tokens and docstrings count; code strings never do.

    Ten references in prose (module, class, and async docstrings plus comment
    tokens) sit exactly at the budget. The code strings below carry two more
    ``issue #`` shapes that would tip it over if counted, plus a hex color, a
    single digit, and a markdown heading that the regex itself must reject.
    """
    src = tmp_path / "src" / "nextdns_mcp"
    src.mkdir(parents=True)
    (src / "prose.py").write_text(
        '"""Module docstring: closes Issue #101."""\n'
        'note = "issue #998 and issue #999"\n'
        "color = '#10b981'\n"
        "tag = '#1'\n"
        "heading = '## Notes'\n"
        "class Thing:\n"
        '    """Class docstring: see PR #45."""\n'
        "    async def go(self):\n"
        '        """Async docstring: (#766) landed."""\n'
        "        return None\n"
        "    def plain(self):\n"
        "        return None\n"
        "# issue #7 and WORK-8\n"
        "# PR #9 (#10)\n"
        "# WORK-12\n"
        "# issue #13\n"
        "def f():\n"
        "    # (#11) in a comment\n"
        "    return None\n",
        encoding="utf-8",
    )
    assert check_invariants.check_invariants(tmp_path) == []

    (src / "one_over_prose.py").write_text("# a bare (#12) reference\nx = 1\n", encoding="utf-8")
    errors = check_invariants.check_invariants(tmp_path)
    assert any("11 ticket references, over the budget of 10" in err for err in errors)
