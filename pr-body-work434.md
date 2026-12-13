## What this solves

Weekly maintenance releases now go through the same post-merge gate as every other release: GitHub Releases are created only after `E2E Container` and `unit-tests` pass on the exact merged commit SHA, targeting that SHA through a single idempotent implementation.

Closes #986

## What was wrong

- `.github/workflows/weekly-maintenance.yml:406-439` defined a `release` job that ran immediately after its own `merge` job, without waiting for post-merge `E2E Container` or `Unit Tests`, and created the tag with `gh release create ... --target main` against floating `main` rather than the commit it had merged.
- Idempotent release creation was implemented twice: Octokit (`getReleaseByTag` / `createRelease`) in `.github/workflows/auto-release.yml:118-158` and `gh release view` / `gh release create` in `.github/workflows/weekly-maintenance.yml:429-439`.
- `.github/workflows/weekly-maintenance.yml:388` merges with `secrets.GITHUB_TOKEN`, which does not emit a `push` event on `main`. Removing the immediate release job alone would leave weekly maintenance merges without post-merge `Unit Tests`, `E2E Container`, or `Auto Release` runs.
- Dispatching `Unit Tests` and `E2E Container` separately with `--ref main` binds them to a moving branch: if `main` advances before or between the two dispatches, the checks can run on different commits, and neither `Auto Release` nor the `unit-tests` check-run would be tied to the weekly merge commit.

## What changed

- **`.github/workflows/weekly-maintenance.yml`**: Removed the `release` job so `Auto Release` is the sole release creator. After confirming the PR is `MERGED`, the `merge` job (granted `actions: write`) resolves the merge commit SHA (`gh pr view --repo`, since the job has no checkout), creates an immutable per-merge branch `post-merge-validate/<merge_sha>` at that exact commit (reused idempotently on retry), and dispatches `e2e-container.yml` (`allow_live_writes=true`) first, then `unit-tests.yml`, both with `--ref post-merge-validate/<merge_sha>`. A cleanup trap (`ERR`, `INT`, `TERM`) deletes the ref when a failure or cancellation leaves the release-gating E2E run undispatched; once E2E is in flight the ref is left for `Auto Release` to delete, so cleanup never races a queued run.
- **`.github/workflows/auto-release.yml`**: Listens for `E2E Container` completions on `[main, "post-merge-validate/*"]`. `main` releases keep the existing `push`-only success gate (no `workflow_dispatch` on `main`, so a dry-run dispatch with live writes disabled can never publish). A `workflow_dispatch` on a `post-merge-validate/` branch additionally verifies via the compare API that `head_sha` is reachable from `main`, and a failed post-merge validation now fails the job (red, alertable) instead of exiting green. Release notes are generated with `target_commitish: headSha` so they match the published tag instead of `main`'s tip. An `always()` cleanup step deletes the `post-merge-validate/` ref, tolerating a ref that is already gone.
- **`.github/workflows/revert-watchdog.yml`**: also watches failed `workflow_dispatch` runs on `post-merge-validate/*` (a `GITHUB_TOKEN` weekly merge emits no push, so the push-only watchdog would never see a broken weekly merge), with a per-SHA job-level concurrency group so E2E and Unit Tests failing together propose one revert, not two racing pushes.
- **`merge` job repository arguments**: the job has no checkout, so `gh pr merge` / `gh pr view` now pass `--repo "$REPO"`; without it repo discovery fails and the merge-wait loop can never reach the new dispatch step. This is the minimum the dispatch step needs from the auto-merge hardening owned by #968 / PR #1093 (which also adds `--match-head-commit`); the two overlap on those lines and will need a trivial conflict resolution if both land.
- **`tests/unit/test_release_workflow.py`**: 13 regression tests covering sole release ownership, the push-only `main` gate versus the `workflow_dispatch` validation-ref path (with main-ancestry check and fail-closed gate), idempotent SHA-targeted creation, and stubbed execution of the dispatch script: `main` moving between dispatches, invalid SHA, retry with an existing ref, ref cleanup when the gate dispatch fails, ref retention when only the second dispatch fails after E2E, and SIGTERM cleanup.

## How it was verified

- `uv run pytest tests/unit/test_release_workflow.py -v` — 13 passed.
- `uv run pytest tests/unit -x -q --ignore=tests/unit/test_generative_host_smoke.py` — 2670 passed.
- `uv run ruff check src tests scripts` and `uv run ruff format --check src tests scripts` — all checks passed (172 files formatted).
- `uv run mypy src scripts tests` — no issues found in 170 source files.
- `actionlint .github/workflows/auto-release.yml .github/workflows/weekly-maintenance.yml` — no errors; only the two pre-existing SC2016 info notices.
- Live-write blast radius note: `e2e-container.yml:194` already sets `ALLOW_LIVE_WRITES` to `'true'` for `push` events on `main` (`workflow_dispatch` only falls back to the input), so dispatching with `allow_live_writes=true` reproduces exactly what a normal weekly merge push would have exercised; it is not a dry-run-vs-live change.

## Risk

- If the weekly maintenance run fails or is cancelled before the E2E dispatch, the trap removes the validation ref; after E2E is in flight, `Auto Release` removes it whether the run passed or failed.
- The compare API requires `head_sha` to be reachable from `main`, so a manually created `post-merge-validate/` ref cannot release an unmerged commit.
- **Docker images: behavior is unchanged by this PR.** `docker-publish.yml` triggers on the `Unit Tests` `workflow_run` and its gate requires a `push` event on `main`, so a `GITHUB_TOKEN`-merged weekly maintenance PR publishes no image — pre-existing and untouched. An earlier revision of this PR widened that trigger to validation refs; the Maintainer audit showed the widened path could repoint image tags after `Unit Tests` succeeded even when `E2E Container` failed for the same SHA, and gating it on the matching E2E run is not implemented here, so the change was reverted rather than shipped half-gated. Fixing weekly image publication means requiring successful E2E *and* Unit Tests on the SHA before the validation-path build — separate work.
- This PR carries only the `--repo` arguments the new dispatch step depends on (see *What changed*); the rest of the auto-merge hardening (`--match-head-commit`, check binding) stays with #968 / PR #1093.
- Rollback: revert these commits to restore the previous workflow triggers.


<!-- qa-evidence:start -->
## Verification — PASS at `0ac5a6e9`

Commands and their output, not a reading of the diff. Re-run in full at this head (the diff changed since the previous verification).

**Workflow regression tests**
- `uv run pytest tests/unit/test_release_workflow.py -v` — 12 passed at this head.
- The same file run in a tree holding the pre-change workflows from `main` — 12 failed, so the assertions discriminate fixed from still-broken.

**Release ownership**
- `grep -rn "gh release create\|createRelease\|generateReleaseNotes" .github/ scripts/` — a single creator remains (`auto-release.yml`); before the change `weekly-maintenance.yml:436` also created releases.

**Dispatch step (extracted and executed against a stubbed `gh`, 10 scenarios)**
- Empty, `null`, 7-character and 40-non-hex merge SHAs → exit 1, no dispatch, no ref created.
- A ref already pointing at a **different** SHA → exit 1, refused; a ref already at the **same** SHA (retry) → both checks dispatched.
- E2E dispatch failure → exit 1 and the validation ref is deleted by the `ERR` trap; Unit Tests dispatch failure after E2E → exit 1 and the ref is kept for Auto Release.
- Success path → ref `post-merge-validate/<merge-sha>` created at the merge SHA, then `gh workflow run e2e-container.yml --ref post-merge-validate/<merge-sha> -f allow_live_writes=true` and `gh workflow run unit-tests.yml --ref post-merge-validate/<merge-sha>`. No `--ref main` remains anywhere in the workflow.

**Release gate (`auto-release.yml` `jobs.release.if`, 8 contexts)**
- `push` + success + `main` → runs. `push` + failure, `push` on a validation ref, `pull_request` → does not run.
- `workflow_dispatch` + `post-merge-validate/*` → runs; the same event on `main` or any other branch → does not run.

**Release precondition step (extracted, executed against a stubbed `gh`, 8 scenarios)**
- E2E `failure` → exit 1 before any API call. Commit not reachable from `main` (compare `diverged`) → exit 1. Compare 404 → exit 1. Unit Tests `failure` → exit 1. Unit Tests `success` → exit 0. No Unit Tests run appears → exit 1 after ten polls. Persistent query errors → exit 1 at the deadline.
- Live compare semantics confirmed: a commit on `main` → `identical`/`ahead` (allowed); this unmerged branch head → `diverged` (refused).

**Image publication (`docker-publish.yml`, 10 build-job and 5 gate contexts)**
- `is_release == 'true'` now gates both trigger shapes: `push`/`main`/`is_release=false` → skipped, `workflow_dispatch` on a validation ref/`is_release=false` → skipped, forks and non-validation dispatches → skipped.

**Hygiene**
- `actionlint` on the four changed workflows: no errors; the same two pre-existing `SC2016` info notices as before the change.
- `git merge-tree` and `git diff --check` against `main` (`331c3c5b`): clean.
- `git/matching-refs/heads/post-merge-validate`: zero refs — nothing leaked.
- CI at this head: 16/16 checks green, including `unit-tests` (run 49142056942) and `E2E Container (slim)`/`(alpine)` (run 49142056936).

**Not covered by a live run.** Workflow YAML takes effect only once merged, so the dispatch path has not executed in production; it is covered by the executed step harness above. Known residual risks: the `workflow_run.branches` wildcard is relied on (documented semantics, unexercised live), a persistent API error in the Unit Tests poll only surfaces at the 30-minute deadline, and a dispatched E2E run that never completes would leave the validation ref behind.
<!-- qa-evidence:end -->

