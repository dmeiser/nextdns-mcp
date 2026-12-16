# ADR 0006 — Two base-image channels: floating nightly, pinned releases

Status: accepted; superseded in part by ADR-0007
(`0007-rolling-channel-non-reproducible.md`). The two-channel machinery below
stands; the reproducibility trade binds the release channel only, and the
rolling channel additionally floats OS packages and Deno behind
`FLOATING_CHANNEL=true`. Applies to `Dockerfile`, `Dockerfile.alpine`,
`.github/workflows/docker-publish.yml`, `.github/dependabot.yml`, and the
version-guard workflow's dispatch path.

## Context

Both Dockerfiles pin `python:3.15-slim` / `python:3.15-alpine` by digest in
every `FROM` stage. That was deliberate: WORK-248/WORK-251 removed build-time
`apt-get upgrade` / `apk upgrade`, so a digest pin is what makes a rebuild of a
given revision byte-identical and what ties the shipped runtime to the bytes CI
verified. Dependabot's `docker` ecosystem was expected to bump the pins.

It never did. Its weekly job succeeded on 2026-11-25 (run 45664104106) with
`Skipping tag 3.15-slim due to cooldown period` and
`No update needed for python 3.15-alpine`; in this repository's history it has
only ever opened tag bumps (3.13 → 3.14 → 3.15), never a digest bump. Meanwhile
the scheduled 03:00 UTC run advertised itself as "Nightly build for base image
security updates" but rebuilt the same pinned digest every night: eight
consecutive nightlies (Nov 23 → Nov 30) resolved `65a65fc7…`, visible in runs
45104978067, 45747625416 and 46346097586. On 2026-11-30 Docker Hub resolved
`3.15-slim` to `08a4c22c…` (built Nov 24) while the pin named an image built
Nov 5. The workflow comment was false, ~9 minutes of runner time per night
produced byte-identical images, and the only path for OS package refreshes had
been removed.

The fix must not trade reproducibility for freshness. It has to say which tag
is allowed to float and which tag must name verifiable bytes.

## Decision

**There are two channels. `:latest` and the other rolling tags are unstable and
float; only the version tags are stable and are built from the digest pin. The
nightly exercises new base bytes, then tells a human to move the pin; a release
merge, not the nightly, promotes those bytes to the stable channel.**

1. **Two channels.** `Dockerfile` and `Dockerfile.alpine` hoist their base
   references into global `ARG SLIM_BASE=python:3.15-slim@sha256:…` /
   `ARG ALPINE_BASE=python:3.15-alpine@sha256:…` before the first `FROM`, and
   both stages resolve `${SLIM_BASE}` / `${ALPINE_BASE}`. The rolling tags
   (`:latest`, `:alpine`, `:nightly`, `:nightly-alpine`, short SHA) follow
   `main` and are republished by the scheduled run from the floating base. The
   version tags (`X.Y.Z`, `X.Y`, `X`) are published only by a release merge
   from the digest-pinned base; the pin is the repository's statement that
   *these exact bytes passed CI*.
2. **The scheduled run floats the base and keeps today's tag set.** The
   override is applied on `schedule` only, exactly as the decision scopes it; a
   manual rebuild (`workflow_dispatch`, any ref) builds the Dockerfile's pinned
   defaults, the same bytes a release merge ships. Publication on
   `workflow_dispatch` is restricted to `refs/heads/main`; a dispatch on any
   other ref builds in a separate `contents: read` job that holds no write
   credential and pushes no tags, so it cannot repoint the rolling channel.
   Widening that condition is a change to the decision, not a
   pipeline detail. The tag expressions in the metadata step keep the floating
   base in the rolling channel — an unstable channel is allowed to sit on an
   unpinned base, which is what makes it unstable.
   The override is not a second copy of the tag: the step reads the ARG default
   out of the variant's Dockerfile, strips the digest, and passes BuildKit the
   bare floating reference. It stays bare on purpose. The check that the float
   works is the scheduled build log's `load metadata for
   docker.io/library/python:3.15-slim` line carrying no `@sha256`; passing
   `tag@digest` would put a digest on exactly that line, and a reviewer verifying
   the nightly would see a pinned base. (The `FROM` line is not an oracle:
   BuildKit prints the resolved digest there even for a floating reference, as
   run 45104978067 shows on a pre-pin build.) The same step resolves the tag
   against the registry — a manifest request that asks for an index, read from
   `Docker-Content-Digest`, the same read the notifier makes — and that is the
   *proposed* digest. What a leg actually records is what BuildKit named: the
   build's own provenance (`buildx.build.provenance/<platform>`, one blob per
   platform once the build targets more than one) lists every image the build
   pulled with the digest it resolved and the platform it resolved it for, and
   the leg records that digest only after every platform in the matrix names the
   same one. A pre-build read that disagrees with BuildKit fails the leg: two
   registry reads can agree with each other while the float moved underneath the
   build in between, and a pin PR must never name bytes the nightly did not build
   against. The recorded digest must be the multi-arch index's: a single-platform
   manifest is refused, because both legs (linux/amd64, linux/arm64) have to build
   from it — and what BuildKit names per platform is the index digest, not the
   platform member's, which the index's own manifest list confirms (the members
   of `python:3.15-slim` are other digests). Each leg writes its record as a
   small artifact, because matrix job outputs are last-leg-wins; the notifier
   treats that record as the thing the nightly actually published. One host rule, written the same way in
   both sides: a reference names another registry only when it carries a path
   separator, and then the host is its first segment. Without a separator the
   whole string is a Docker Hub repository name — `my.image:3.15` is
   `docker.io/library/my.image`, which is what Docker itself would pull — and
   `docker.io/<name>:<tag>` is Hub's canonical spelling of the image already
   being built; a host outside Docker Hub fails the build step and the notifier
   alike rather than publishing bytes nothing resolves. Both sides also fold
   Hub's `library/` namespace away, so `docker.io/library/python`, `library/python`
   and `python` are one reference and one build record; without that the same
   base would key two records depending on how a Dockerfile spells it, and the
   drift report would go quiet. The build step and the notifier must agree on
   that canonicalization, because the two sides disagreeing about a host is
   the one way this pipeline can be wrong about a base.
3. **The same job notifies the stable channel.** It resolves the floating
   tags' digests from Docker Hub and compares them with the pinned defaults.
   When they differ it opens one `deps(docker)` PR that bumps the pins, labelled
   `dependencies` + `no-release` through the Issues API — the pulls API accepts
   no labels, so an unlabeled pin PR would fail its own label check. A leftover
   `deps/docker-base-pin` branch with no open PR is force-updated rather than
   left alone. While a pin PR is open it stays current rather than frozen: the
   labels are re-applied (idempotent, so a PR that lost one is repaired), the
   body is rewritten to the current diff, and the required checks are
   re-dispatched so a dispatch that failed once is retried — unless that
   workflow already passed on the commit the branch points at, because a fresh
   dispatch creates a fresh check run and branch protection judges the latest
   one, so re-running a green check lets one bad night turn a required check red
   for hours. The branch is only rewritten when the tree actually changed, so a
   night with nothing new does not churn the PR's timeline, dismiss approvals,
   or re-run the live E2E suite against bytes it already carries; a pin whose tag
   the registry would not serve tonight keeps the bump the branch already
   reported rather than being dropped from the tree, the body and the diff. That
   carry moves one line — the matched ARG assignment, applied to main's current
   file — since the branch was cut from an older main and lifting its whole file
   would undo main-side edits inside the pin PR; a bump whose tag no longer
   matches the one being compared is not carried at all. If the float moves back
   onto the pinned digest, the open PR cites superseded bytes and is closed
   rather than left mergeable, and the branch is deleted with it: the carry path
   reads whatever that ref holds, so a branch left at the superseded digest would
   be offered again as a kept pin. That label keeps the existing rule
   intact:
   merging the pin PR publishes no image and no version bump. The next release
   merge builds the version tags from a base the nightly has already exercised.
   A PR opened with `GITHUB_TOKEN` starts no `pull_request` workflow on its own
   (PR #900 is the precedent): the suites are created and held at
   `action_required`, and each one runs only once someone with write access
   approves it. So the job dispatches Unit Tests, E2E Container
   (`allow_live_writes=true`) and Version Guard itself on the pin branch.
   Rehearsal #918 (opened by `github-actions[bot]` through this same data-API
   path) shows both halves: the three dispatches put all five ruleset-required
   contexts green on the head, and approving the held suites there produced the
   rest — `Analyze (actions)`, `Analyze (python)` and the `CodeQL` check all
   green at `eb19dc8` — while an unapproved held suite keeps the merge box
   blocked. The body the job writes names that hold and says the required checks
   are filed as separate dispatches, because the body exists before any of them
   finish. Version Guard accepts a `ref` input so its two checks can run there. A
   dispatch must run on the same ref its input names — otherwise the green run
   is attached to some other commit and the pin PR stays unchecked — the
   resolved PR's head must equal the commit the run reports on, an ambiguous
   head (two open PRs on one branch) is refused rather than guessed, and it
   fails with a named cause when the ref has no open pull request. A run judges
   its PR by one label set. `Verify Release Labels` uses the event payload while
   that payload carries labels, because `labeled` and `unlabeled` are trigger
   types and an edit made while a job sat queued must not rewrite the verdict of
   the run that was created for the old state; it reaches for
   `GET /repos/{owner}/{repo}/pulls/{number}` — the endpoint `pull-requests: read`
   already covers, whose response carries the labels — only when the payload is
   empty, which is the creation-to-labelling window rather than a label choice
   (`POST /pulls` documents no labels field, so labelling is a second call,
   rehearsal #918's opening run failed on that snapshot, and rehearsal #921's did
   the same one job later). It then publishes the set it accepted, and
   `Verify Version Sync` decides its bypass from that same set. Round 16 showed
   what two reads at two moments cost: a payload of `no-release` + `bump-patch`
   against a live answer of `bump-patch` let one run validate a bump label and
   skip the version check that label owes. A PR that stays unlabelled still fails
   the label check, and a merge-queue entry resolves its pull request from the
   queue ref because that payload carries no `pull_request` object. No release
   gate is widened and no new secret is required.
4. **The `docker` ecosystem leaves `.github/dependabot.yml`.** `uv` stays. A
   weekly updater with a seven-day cooldown cannot serve a nightly refresh
   cadence, and once (3) exists it only duplicates the PR.

## Consequences

**Gained**

- `:latest` reaches new base bytes the next night; version tags reach them only
  after a pin PR has been reviewed, merged and shipped through a release.
- The digest pin stays: a release build still resolves exactly the bytes CI
  verified, and both stages of each variant always use the same base.
- The nightly no longer burns runner time republishing a frozen base, and the
  workflow's claim about refreshing it becomes true.

**Accepted costs**

- New base bytes reach the stable channel only after a human merges the pin
  PR and a release follows. That delay is the point of the stable channel.
- A pin PR opened by `GITHUB_TOKEN` needs deliberate workflow dispatches to
  satisfy `main`'s required checks; those dispatch paths are part of the
  contract and must keep using the same checks as the `pull_request` path.
- Digest resolution depends on Docker Hub's manifest API being reachable from
  the nightly job. Registry weather (no response, a timeout, a rate limit, a
  5xx) is a no-op for the affected pin: it logs a warning, leaves the previous
  pin in place, and leaves the nightly green; the next nightly tries again, and
  a pin that did resolve is still reported even when its sibling did not. A
  response that will not fix itself — a 4xx other than a rate limit, or a
  manifest with no usable digest — fails the run, because a notifier that only
  ever annotates is indistinguishable from one that is not needed. A manifest
  served as a single-platform manifest, not an index, is in that second group:
  it cannot be what a two-leg build pins.
- Drift is reported for a pin only when the notifier's read equals the digest
  the build legs recorded resolving for the tag they built from. A leg that read
  nothing (registry weather), and a tag re-pushed between the build and the
  comparison, therefore produce no pin
  for that variant instead of a PR that advertises bytes the rolling channel
  never served; a run that recorded nothing at all fails the job, since that
  means the build-to-notifier link broke rather than the float standing still.

## Non-overrides

Do not drop the digest pins to make the nightly "work", pin `:latest`, remove
its float, re-add `docker` to `dependabot.yml`, or widen the release gate.
A future change wanting a different shape must supersede this ADR in writing
with a new issue that answers the evidence above.

## History

- 2026-11-30: issue #903 filed from a verification of Docker Hub digests,
  eight nights of Actions logs, Dependabot run 45664104106, and the
  scheduled-run history of workflow 206036365. Amendment after intake fixed
  the channel model stated here: `:latest` floats; version tags are pinned.
- WORK-387: global base ARGs in both Dockerfiles, schedule-only build-arg
  overrides resolved from the Dockerfile's own ARG, the pin-drift notifier and
  its check dispatches, removal of the `docker` Dependabot entry. Review rounds
  9–10 added the carry and branch lifecycle rules, version-guard's split between
  API weather and a permanent API failure, and the digest record the pin must
  match. Round 11 restored the decision's own scope after review found the
  implementation had widened it: the float is `schedule`-only and the value
  handed to BuildKit is the bare reference, because the `load metadata` line is
  the specified oracle that the base floats.
