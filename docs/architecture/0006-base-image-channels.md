# ADR 0006 — Two base-image channels: floating nightly, pinned releases

Status: accepted

## Context

`Dockerfile` and `Dockerfile.alpine` serve two opposite operational needs: rolling tags (`:latest`, `:alpine`, `:nightly`, `:nightly-alpine`, and short-SHA tags) must pick up fresh upstream base images promptly, whereas release version tags (`X.Y.Z`, `X.Y`, `X`, and their `-alpine` counterparts) must rebuild deterministically from exact CI-verified bytes.

Pinning every build unconditionally turns scheduled nightly runs into no-op rebuilds of frozen digests while Dependabot's `docker` ecosystem only proposes major/minor tag moves rather than digest refreshes. Conversely, dropping digest pins from `FROM` destroys release reproducibility. Package-upgrade and Deno floating behavior within the rolling channel is specified in [ADR 0007](0007-rolling-channel-non-reproducible.md).

## Decision

**Separate container publication into a floating rolling channel and a digest-pinned release channel, verify multi-arch BuildKit provenance on scheduled floats, and advance release pins only through automated `no-release` pull requests.**

1. **Global digest-pinned `ARG` defaults in both Dockerfiles.**
   - Hoist base references into global `ARG SLIM_BASE=python:3.15-slim@sha256:...` (`Dockerfile`) and `ARG ALPINE_BASE=python:3.15-alpine@sha256:...` (`Dockerfile.alpine`) ahead of the first `FROM`, and resolve every stage from `${SLIM_BASE}` / `${ALPINE_BASE}`.
   - Build all release version tags and all manual `workflow_dispatch` runs from those pinned Dockerfile defaults. Restrict `workflow_dispatch` tag publication to `refs/heads/main`; dispatches on any other ref must run in a `contents: read` build-only job with zero push credentials.

2. **Scheduled rolling float and multi-arch BuildKit provenance check.**
   - Override the base `ARG` on `schedule` triggers only by reading the Dockerfile `ARG` default, stripping `@sha256:...`, and passing BuildKit the bare floating tag (`python:3.15-slim` / `python:3.15-alpine`) so the build log's `load metadata` line proves an unpinned pull.
   - Canonicalize Docker Hub image references identically across build and drift steps (`scripts/docker_base.py`): treat references without a path separator as `docker.io/library/<name>`, fold `library/`, and reject non-Docker-Hub hosts or single-platform manifests.
   - Verify BuildKit's per-platform provenance (`buildx.build.provenance/<platform>`) across `linux/amd64` and `linux/arm64`: fail the build leg if platforms resolved differing index digests or disagreed with the pre-build registry index read. Write each leg's verified multi-arch index digest as an artifact.

3. **Automated pin-drift pull request and required-check dispatch.**
   - Compare verified nightly index digests against `main`'s Dockerfile `ARG` pins. When a pin differs, create or update one `deps/docker-base-pin` branch and `deps(docker)` pull request targeting `main`, applying `dependencies` and `no-release` via the Issues API; carry single-line `ARG` updates cleanly when only one variant resolves, and close the PR and delete the branch if upstream floats back onto `main`'s digest.
   - Because `GITHUB_TOKEN`-created PRs hold `pull_request` workflows, explicitly dispatch `Unit Tests`, `E2E Container` (`allow_live_writes=true`), and `Version Guard` (verifying `inputs.ref == github.ref_name`, unique open PR head SHA match, and single-snapshot label evaluation across `Verify Release Labels` and `Verify Version Sync`), skipping re-dispatch on commits where a check is already green.
   - Keep the `docker` ecosystem out of `.github/dependabot.yml` (`uv` remains). Never drop `FROM` digest pins, pin `:latest`, or publish version tags from floating builds.

## Consequences

- Rolling tags pick up upstream base-image updates on the next nightly schedule, while release version tags ship only digest-pinned bytes previously exercised by nightly builds and reviewed on a PR.
- Multi-arch provenance matching prevents TOCTOU drift between registry reads and BuildKit pulls across `amd64` and `arm64`.
- Transient Docker Hub registry outages or rate limits leave the existing pin intact until the next nightly run, while permanent 4xx or non-index manifest errors fail loudly.
