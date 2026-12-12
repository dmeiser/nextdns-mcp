"""Base-image reproducibility for the release channel (issues #607, ADR-0007).

Both Dockerfiles used to resolve mutable `python:3.15-slim` /
`python:3.15-alpine` tags and then run build-time distro upgrades
(`apt-get upgrade -y` / `apk upgrade --no-cache`) in the builder and runtime
stages. Two rebuilds of the same revision therefore produced different
images: the base layer moved under the tag, and each upgrade pulled whatever
the distro mirrors served that day. Issue #607 fixed that by pinning every
`FROM` to a digest and dropping the upgrades entirely — which also turned the
nightly into a byte-identical rebuild of a frozen base.

ADR-0007 splits the two contracts the single fix had merged. The release
channel (version tags and manual rebuilds, i.e. every build that runs the
Dockerfile defaults) MUST be reproducible: every `FROM` resolves to an
explicit digest, and no `RUN` upgrades the distro in place. The rolling
channel (the scheduled nightly) is never meant to be reproducible: it passes
`FLOATING_CHANNEL=true`, which floats the base, upgrades the OS packages and
floats Deno — but only behind that gate, so a release build cannot drift by
accident. These tests read the Dockerfiles as the build contract they are:
the pinning checks hold for every stage, and an upgrade or floating install
is sanctioned solely inside a `FLOATING_CHANNEL`-gated `RUN`.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILES = (REPO_ROOT / "Dockerfile", REPO_ROOT / "Dockerfile.alpine")

_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}\Z")
_FROM = re.compile(r"\AFROM\s+(?P<image>\S+)(?:\s+AS\s+\w+)?\Z", re.IGNORECASE)
_ARG = re.compile(r"\AARG\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>\S+)\Z")
_ARGUMENT = re.compile(r"\$\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)\}|\$(?P<bare>[A-Za-z_][A-Za-z0-9_]*)")
_UPGRADE = re.compile(r"\b(?:apt-get|apk)\s+upgrade\b", re.IGNORECASE)
#: The rolling channel's unconstrained Alpine install: ``deno`` standing alone,
#: never the pinned ``deno=${…}`` form.
_FLOATING_DENO = re.compile(r"\bapk\s+add\s+--no-cache\s+deno(?![=\$])")


def _instructions(text: str) -> list[str]:
    """Complete instructions, with ``\\`` continuations folded into one string."""
    instructions = []
    pending = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        pending = f"{pending} {stripped}".strip()
        if pending.endswith("\\"):
            pending = pending[:-1].strip()
            continue
        instructions.append(pending)
        pending = ""
    return instructions


def global_build_arguments(text: str) -> dict[str, str]:
    """Defaults declared in the Dockerfile's global ``ARG`` scope."""
    return {
        match.group("name"): match.group("value")
        for instruction in _instructions(text)
        if (match := _ARG.match(instruction)) is not None
    }


def resolve_image(image: str, arguments: dict[str, str]) -> str:
    """Resolve a global build argument used as a stage image reference."""

    def replace(match: re.Match[str]) -> str:
        name = match.group("braced") or match.group("bare")
        return arguments.get(name, match.group(0))

    return _ARGUMENT.sub(replace, image)


def from_images(text: str) -> list[str]:
    """The resolved image reference of every ``FROM``, in file order."""
    arguments = global_build_arguments(text)
    return [
        resolve_image(match.group("image"), arguments)
        for instruction in _instructions(text)
        if (match := _FROM.match(instruction)) is not None
    ]


def python_base_images(text: str) -> list[str]:
    """The Python base image resolved by each Python builder/runtime stage."""
    return [image for image in from_images(text) if image.startswith("python:")]


def run_instructions(text: str) -> list[str]:
    """The ``RUN`` instructions of a Dockerfile, in build order."""
    return [i for i in _instructions(text) if i.upper().startswith("RUN")]


def pinning_violations(text: str) -> list[str]:
    """Every ``FROM`` must name an explicit ``@sha256:`` digest."""
    return [f"FROM {image} is not digest-pinned" for image in from_images(text) if not _DIGEST.search(image)]


def upgrade_violations(text: str) -> list[str]:
    """A build-time upgrade is sanctioned only inside the rolling gate (ADR-0007).

    The rolling channel passes ``FLOATING_CHANNEL=true`` and upgrades the distro
    in place by design; an upgrade in a ``RUN`` that does not reference the gate
    leaks mirror state into the release path, which is the drift issue #607 fixed.
    """
    violations = []
    for instruction in run_instructions(text):
        if not _UPGRADE.search(instruction):
            continue
        if "FLOATING_CHANNEL" not in instruction:
            violations.append(f"ungated build-time upgrade: {instruction[:72]}...")
    return violations


def reproducibility_violations(text: str) -> list[str]:
    """Every way ``text`` makes a rebuild non-reproducible."""
    return [*pinning_violations(text), *upgrade_violations(text)]


#: The drifted build exactly as it stood on ``main`` before issue #607 was
#: fixed, kept so the guard can be guarded: every check below must reject it.
PRE_FIX_DOCKERFILE = """
FROM python:3.15-slim AS builder
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
FROM python:3.15-slim
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
"""

PRE_FIX_DOCKERFILE_ALPINE = """
FROM python:3.15-alpine AS builder
RUN apk upgrade --no-cache && apk add --no-cache build-base linux-headers
FROM python:3.15-alpine
RUN apk upgrade --no-cache
"""

#: The nightly's build-arg override must be unable to remove the pin from the
#: release path: a global ARG default without a digest fails the guard.
UNPINNED_ARG_DOCKERFILE = """
ARG SLIM_BASE=python:3.15-slim
FROM ${SLIM_BASE} AS builder
FROM ${SLIM_BASE}
"""


def test_every_stage_of_every_dockerfile_is_digest_pinned() -> None:
    """A mutable tag means the base layer moves under an unchanged revision."""
    for dockerfile in DOCKERFILES:
        violations = pinning_violations(dockerfile.read_text())

        assert not violations, f"{dockerfile.name} has unpinned stages: {violations}"


def test_both_stages_resolve_one_global_pinned_base_arg() -> None:
    """One hoisted ARG per variant keeps the release build on the pin."""
    for dockerfile, arg_name in zip(DOCKERFILES, ("SLIM_BASE", "ALPINE_BASE")):
        text = dockerfile.read_text()
        args = global_build_arguments(text)

        assert arg_name in args, f"{dockerfile.name} lost its global {arg_name}"
        assert _DIGEST.search(args[arg_name]), f"{arg_name} default is not digest-pinned: {args[arg_name]}"
        # The uv stage main added resolves its own pinned ARG; this branch's
        # contract is that both python stages come from one hoisted ARG.
        python_stages = [image for image in from_images(text) if image.startswith("python:")]
        assert python_stages == [args[arg_name], args[arg_name]], (
            f"{dockerfile.name} resolves both python stages from {arg_name}: {from_images(text)}"
        )


def test_an_unpinned_global_arg_is_still_a_violation() -> None:
    """Resolving ARGs must not turn the pinning guard into a no-op."""
    assert pinning_violations(UNPINNED_ARG_DOCKERFILE), "a floating ARG default must fail the pinning check"


def test_no_stage_runs_an_ungated_build_time_upgrade() -> None:
    """`upgrade` outside the FLOATING_CHANNEL gate leaks the mirrors into a release."""
    for dockerfile in DOCKERFILES:
        violations = upgrade_violations(dockerfile.read_text())

        assert not violations, f"{dockerfile.name} upgrades the distro outside the rolling gate: {violations}"


def test_the_release_path_is_the_default_and_the_gate_encloses_every_drift() -> None:
    """ADR-0007: FLOATING_CHANNEL=false is the release contract; drift stays gated."""
    for dockerfile in DOCKERFILES:
        text = dockerfile.read_text()

        assert "ARG FLOATING_CHANNEL=false" in text, (
            f"{dockerfile.name} must default to the reproducible release channel"
        )
        for instruction in run_instructions(text):
            if _UPGRADE.search(instruction) or _FLOATING_DENO.search(instruction):
                assert "FLOATING_CHANNEL" in instruction, (
                    f"{dockerfile.name} drifts outside the rolling gate: {instruction[:72]}..."
                )


def test_builder_and_runtime_stages_share_one_base_digest() -> None:
    """Both stages must resolve the same base, or the runtime tracks a different
    image than the one the dependencies were built against."""
    for dockerfile in DOCKERFILES:
        bases = python_base_images(dockerfile.read_text())

        assert len(bases) == 2, f"{dockerfile.name} should resolve python twice, got: {bases}"
        assert len(set(bases)) == 1, f"{dockerfile.name} stages disagree on the base: {bases}"


def test_the_drifted_build_is_rejected_wholesale() -> None:
    """The whole contract, replayed against the pre-fix builds, reports the defect."""
    for text in (PRE_FIX_DOCKERFILE, PRE_FIX_DOCKERFILE_ALPINE):
        violations = reproducibility_violations(text)

        assert len(violations) >= 3, f"expected the drifted build to fail several checks, got: {violations}"


def test_the_guard_is_not_vacuous() -> None:
    """Guard the guard: each check alone must reject the drifted build."""
    assert pinning_violations(PRE_FIX_DOCKERFILE), "unpinned tags should fail the pinning check"
    assert pinning_violations(PRE_FIX_DOCKERFILE_ALPINE), "unpinned tags should fail the pinning check"
    assert upgrade_violations(PRE_FIX_DOCKERFILE), "apt-get upgrade should fail the upgrade check"
    assert upgrade_violations(PRE_FIX_DOCKERFILE_ALPINE), "apk upgrade should fail the upgrade check"
