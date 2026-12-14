# ADR 0007 — Rolling channel is non-reproducible by design; releases MUST be reproducible

Status: accepted. Supersedes the freshness/reproducibility trade of
`docs/architecture/0006-base-image-channels.md` for the rolling channel. The
two-channel machinery of ADR-0006 (floating bases on `schedule` only,
pin-drift notifier, the bare-tag oracle) stands unchanged.

## Context

The repository's original container policy — the owner's, from the Alpine
variant (PR #99) and the "update docker image at build time" commit (`d4e7fc1`)
— was that nightly builds consume the latest of everything: the floating base
tag, the distro's current packages, and the current Deno. The checklist-driven
SEC-7 chain (issue #607, WORK-251/PR #674, WORK-334/PR #835) reversed that in
the name of reproducibility: digest-pinned bases, no build-time upgrades, and
a `.dvmrc`/`.deno-release.json`-pinned Deno — applied uniformly to both
channels.

Two failures followed:

1. The nightly degenerated into a byte-identical rebuild of a frozen base
   (recorded in ADR-0006: eight consecutive no-op nightlies). ADR-0006
   repaired that partially by floating the *base* on `schedule` only.
2. The rolling channel stayed coupled to release pins it cannot control. When
   Alpine 3.25 reached `python:3.15-alpine` in December 2026, its repositories
   no longer served `deno-2.7.4-r2` — the exact version the release channel
   pins — and the nightly, building against the floating base, failed three
   consecutive nights (runs 48463230768, 48704627351, 48924083321). The
   pin-drift notifier, which exists to turn float movement into a reviewed pin
   PR, only runs after a successful build, so the drift that broke the build
   could not even be reported. A human had to move the coupled base+deno pins
   by hand to restore the pipeline.

The conflict is structural: one Dockerfile served two channels with opposite
reproducibility requirements, and the release channel's pins leaked into the
rolling build.

## Decision

**The rolling channel (`:latest`, `:alpine`, `:nightly`, `:nightly-alpine`,
short-sha tags) is never meant to be reproducible. The release channel
(version tags, and every build that runs the Dockerfile defaults, including
manual rebuilds) MUST be reproducible.** One global build argument per
Dockerfile separates them: `ARG FLOATING_CHANNEL=false`.

1. **Rolling channel: the scheduled run passes `FLOATING_CHANNEL=true`.**
   The base reference floats (ADR-0006's override, unchanged), the runtime
   stage upgrades the distro's packages in place (`apk upgrade` on Alpine,
   `apt-get upgrade` on slim), and Deno floats: the Alpine variant installs
   the newest `deno` package from the signed Alpine repositories, and the slim
   variant installs the newest GitHub release, verified against the sha256
   digest the GitHub API serves for that release asset. That digest proves
   transport integrity; it is not the human-reviewed, out-of-band pin the
   release channel uses.
2. **Release channel: the default `false`, everywhere else.** Version tags and
   manual rebuilds keep the ADR-0006/WORK-251 contract untouched:
   digest-pinned base in every `FROM`, no build-time upgrades, and the
   `.dvmrc`/`.deno-release.json` Deno with its recorded checksums. Rebuilding
   a release revision stays byte-identical, and the premerge check that the
   shipped Deno equals `.dvmrc` keeps covering every PR build.
3. **The gate is the only way drift enters.** An upgrade or floating install
   must live inside a `FLOATING_CHANNEL`-gated `RUN`; the contract tests
   reject an ungated one. The workflow passes the gate explicitly on every
   trigger, and `schedule` remains the only trigger whose value is `true`
   (issue #903's scope, unchanged). Python dependencies do not float in
   either channel: both install from `uv.lock --frozen`. The rolling channel
   floats the substrate — base OS, system packages, Deno runtime; floating
   application dependencies is a separate decision with test-behavior
   implications.

## Consequences

- The December 2026 failure class is gone: a new Alpine release can no longer
  strand the nightly on a pruned package version, because the nightly no
  longer constrains the package version.
- The rolling image can change on any night with no commit changing. That is
  the requirement, not a defect to file.
- Release pins (base digests and the Deno pair) advance deliberately through
  reviewed PRs. The pin-drift notifier keeps reporting base drift for the
  release channel, and a green nightly is once again the precondition for
  that report.
- A manual `workflow_dispatch` rebuild builds release bytes: digest pin, no
  upgrades, pinned Deno. Only dispatches from `refs/heads/main` publish tags; a
  dispatch on another ref is build-only, in a `contents: read` job that holds
  no write credential and pushes nothing.
- Verifying the rolling build means reading the build log, not rebuilding it:
  reproducibility was never a property of this channel.
