# ADR 0006 — Two base-image channels: floating nightly, pinned releases

Status: accepted. Applies to `Dockerfile`, `Dockerfile.alpine`,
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
2. **The scheduled run floats the base and keeps today's tag set.**
   `docker-publish.yml` overrides the ARG through `build-args` on `schedule`
   only, with `python:3.15-slim` / `python:3.15-alpine`; the tag expressions in
   the metadata step are untouched. An unstable channel is allowed to sit on
   an unpinned base — that is what makes it unstable.
3. **The same job notifies the stable channel.** It resolves the floating
   tags' digests from Docker Hub and compares them with the pinned defaults.
   When they differ it opens one `deps(docker)` PR that bumps the pins, labelled
   `dependencies` + `no-release` through the Issues API — the pulls API accepts
   no labels, so an unlabeled pin PR would fail its own label check. A leftover
   `deps/docker-base-pin` branch with no open PR is force-updated rather than
   left alone, and the required checks are re-dispatched on every nightly that
   finds a pin PR already open, so a dispatch that failed once is retried. That
   label keeps the existing rule intact:
   merging the pin PR publishes no image and no version bump. The next release
   merge builds the version tags from a base the nightly has already exercised.
   Because a PR opened with `GITHUB_TOKEN` runs no `pull_request` workflows
   (PR #900 is the precedent), the job dispatches Unit Tests, E2E Container
   (`allow_live_writes=true`) and Version Guard itself on the pin branch, and
   Version Guard accepts a `ref` input so its two checks can run there. A
   dispatch must run on the same ref its input names — otherwise the green run
   is attached to some other commit and the pin PR stays unchecked — and it
   fails with a named cause when the ref has no open pull request. No
   release gate is widened and no new secret is required.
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
  the nightly job. A transient failure (including a 30-second fetch timeout)
  logs a warning, leaves the previous pin in place, and leaves the nightly
  green; the next nightly tries again. A Dockerfile whose pin the job cannot
  parse is the opposite case and fails the run.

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
  overrides, the pin-drift notifier and its check dispatches, removal of the
  `docker` Dependabot entry.
