# ADR 0007 — Rolling channel is non-reproducible by design; releases MUST be reproducible

Status: accepted

## Context

`Dockerfile` and `Dockerfile.alpine` build both the rolling channel (`:latest`, `:alpine`, `:nightly`, `:nightly-alpine`, short-SHA tags) and the release channel (version tags and manual rebuilds) defined in [ADR 0006](0006-base-image-channels.md).

Applying release-channel package and Deno pins to floating-base nightly builds breaks the rolling pipeline whenever a floating distro base (such as a new Alpine point release) prunes the exact pinned `deno` package revision from its repositories, preventing the pin-drift notifier from running. Conversely, running `apt-get upgrade`, `apk upgrade`, or unpinned Deno downloads in default builds breaks byte-for-byte release reproducibility.

## Decision

**Gate all build-time OS upgrades and floating Deno installs behind `ARG FLOATING_CHANNEL=false` so rolling nightly images float their substrate while default and release builds remain strictly reproducible.**

1. **Rolling channel (`FLOATING_CHANNEL=true` on `schedule` only).**
   - Pass `FLOATING_CHANNEL=true` exclusively on scheduled nightly builds alongside ADR 0006's bare base-tag override.
   - Under `FLOATING_CHANNEL=true`, upgrade distro packages in the runtime stage (`apt-get upgrade` on slim, `apk upgrade` on Alpine) and float Deno (`apk` installs the current signed Alpine `deno` package; slim downloads the latest GitHub release verified against the release asset's SHA-256 digest).

2. **Release channel (`FLOATING_CHANNEL=false` everywhere else).**
   - Default `ARG FLOATING_CHANNEL=false` in both Dockerfiles and pass `false` on all release builds, PR pre-merge builds, and manual `workflow_dispatch` runs.
   - Under `FLOATING_CHANNEL=false`, build strictly from the digest-pinned `FROM` defaults, run zero `apt-get upgrade` or `apk upgrade` commands, install Deno strictly from `.dvmrc` and `.deno-release.json` with recorded checksums, and verify in pre-merge CI that the container's `deno --version` matches `.dvmrc`.
   - Move any coupled distro package pin (such as the Alpine `deno` revision) in the same pull request as a base-image digest bump whenever the new base release drops the prior revision.

3. **Python lockfile invariance.**
   - Install Python dependencies from `uv.lock --frozen` in both channels; never float application or Python library versions inside container builds.
   - Never run OS package upgrades or unpinned Deno installs outside a `FLOATING_CHANNEL=true` guard.

## Consequences

- Scheduled nightly builds survive distro repository package pruning and exercise the latest OS security packages and Deno runtime before release pins advance.
- Release tags and default `docker build` invocations remain deterministic and pinned across base digests, OS packages, Deno binaries, and `uv.lock`.
- Rolling tags can change bytes overnight without a git commit; operators requiring immutable bytes must pull `X.Y.Z` or `X.Y.Z-alpine` release tags.
