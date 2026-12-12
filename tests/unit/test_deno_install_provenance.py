"""Deno install provenance in the slim image (issue #537).

The Prefab sandbox shells out to a Deno binary, and ``Dockerfile`` used to
obtain that binary by piping a remote script straight into a shell::

    curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s -- --version v2.3.7

so the binary shipped in the published image was whatever the network handed
back, with nothing comparing it to a known-good release. The same RUN installed
``curl`` and ``unzip`` into the *runtime* stage and left them there, widening
the attack surface of an image whose only runtime needs are Python and Deno.

The current build downloads a versioned release archive and verifies it against
a pinned SHA256 before extracting it, in the builder stage, and the runtime
stage receives only the verified binary through ``COPY --from=builder``.

No CI job tells the two builds apart: the pre-fix Dockerfile also ends with a
working ``deno 2.3.7``, so ``E2E Container (slim)`` is green either way, and the
pre-fix image still carries ``/usr/bin/curl``. These tests read ``Dockerfile``
as the build contract it is -- the pinned release, the per-architecture
checksums, the download/verify/extract order, and which stage may carry fetch
tooling -- so reinstating the unverified install fails the suite instead of
shipping. ``Dockerfile.alpine`` is covered through its version-keyed APK
revision; unlike the slim build, it receives the musl binary from the signed
Alpine package repository rather than downloading a GitHub release archive.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import TypedDict

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "Dockerfile"

#: ``.dvmrc`` selects the release; ``.deno-release.json`` carries the metadata
#: under that exact version. The build resolver prevents stale checksums from
#: being paired with a new release.
DENO_VERSION_FILE = REPO_ROOT / ".dvmrc"
DENO_RELEASE_FILE = REPO_ROOT / ".deno-release.json"
DENO_METADATA_SCRIPT = REPO_ROOT / "scripts" / "deno_release_metadata.py"
DENO_BUILD_INPUTS = (".dvmrc", ".deno-release.json", "scripts/deno_release_metadata.py")

#: Tooling needed to fetch and unpack Deno; the shipped stage must not install it.
RUNTIME_FORBIDDEN_PACKAGES = ("curl", "unzip")

_SHA256 = re.compile(r"\A[0-9a-f]{64}\Z")
#: A pipe into a shell, optionally behind ``VAR=value`` assignments as the old
#: Deno installer used. ``| sha256sum`` is not a shell and must not match. The
#: possessive quantifiers (Python 3.11+) commit the matcher to each assignment,
#: which is what keeps CodeQL's py/redos from flagging the repeated group.
_PIPE_TO_SHELL = re.compile(r"\|\s*+(?:[A-Za-z_][A-Za-z0-9_]*=\S+)*+\s*+(?:sh|bash|dash|ksh|zsh)\b")
#: The versioned release asset path, e.g. ``releases/download/v${DENO_VERSION}/``.
_RELEASE_ASSET = re.compile(r"github\.com/\S*releases/download/v")


def dockerfile_stages(text: str) -> list[list[str]]:
    """Every stage of a Dockerfile as a list of complete instructions.

    A ``FROM`` opens a stage; a trailing backslash continues the current
    instruction, so one ``RUN`` chain is read as one string rather than the
    physical lines that carry it. Comment-only lines are dropped.
    """
    stages: list[list[str]] = []
    current: list[str] = []
    pending = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        pending = f"{pending} {stripped}".strip()
        if pending.endswith("\\"):
            pending = pending[:-1].strip()
            continue
        if pending.upper().startswith("FROM"):
            current = [pending]
            stages.append(current)
        elif current:
            current.append(pending)
        pending = ""
    return stages


def copied_paths(dockerfile: Path) -> set[str]:
    """Every build-context path named as a ``COPY`` or ``ADD`` source."""
    paths: set[str] = set()
    for stage in dockerfile_stages(dockerfile.read_text(encoding="utf-8")):
        for instruction in stage:
            parts = instruction.split()
            if not parts or not parts[0].upper() in {"COPY", "ADD"} or len(parts) < 3:
                continue
            paths.update(source.removeprefix("./").strip().rstrip("/") for source in parts[1:-1])
    return paths


def run_steps(instruction: str) -> list[str]:
    """The ``&&``-separated commands of a ``RUN`` instruction, in build order."""
    return [step.strip() for step in instruction.split("&&") if step.strip()]


def deno_install_runs(stages: list[list[str]]) -> list[str]:
    """Every ``RUN`` that fetches or installs Deno, in any stage."""
    return [
        instruction
        for stage in stages
        for instruction in stage
        if instruction.upper().startswith("RUN") and "deno" in instruction.lower()
    ]


def _first_index(steps: list[str], predicate) -> int:
    """Index of the first step matching ``predicate``, or -1 when none does."""
    for index, step in enumerate(steps):
        if predicate(step):
            return index
    return -1


class _ReleaseMetadata(TypedDict):
    alpine_revision: str
    sha256: dict[str, str]


def _deno_version_file_contents() -> str:
    """The one Deno release selected by Docker and CI."""
    version = DENO_VERSION_FILE.read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version), f".dvmrc is not an exact Deno version: {version!r}"
    return version


def release_metadata() -> dict[str, dict[str, _ReleaseMetadata]]:
    """The version-keyed release inputs consumed by both image builds."""
    value = json.loads(DENO_RELEASE_FILE.read_text(encoding="utf-8"))
    assert isinstance(value, dict), ".deno-release.json must be an object"
    releases = value.get("releases")
    assert isinstance(releases, dict), ".deno-release.json must contain a releases object"
    return {"releases": releases}


def pinning_violations(stages: list[list[str]]) -> list[str]:
    """The release and each architecture's checksum must resolve from one file."""
    dockerfile_text = "\n".join(instruction for stage in stages for instruction in stage)
    copied = copied_paths(DOCKERFILE)
    violations = [f"{path} is not copied into the image build" for path in DENO_BUILD_INPUTS if path not in copied]
    if "deno_release_metadata.py" not in dockerfile_text:
        violations.append("the Docker build does not resolve Deno metadata from .deno-release.json")
    if 'deno_release_metadata.py .deno-release.json .dvmrc "$DENO_ARCH"' not in dockerfile_text:
        violations.append("the Docker build does not select the checksum for the build architecture")
    return violations


def verification_violations(stages: list[list[str]]) -> list[str]:
    """The archive must be downloaded from a versioned asset and checksummed
    between the download and the extraction."""
    runs = deno_install_runs(stages)
    if not runs:
        return ["no RUN installs the Deno runtime"]
    violations: list[str] = []
    for instruction in runs:
        lowered = instruction.lower()
        steps = run_steps(instruction)
        if not _RELEASE_ASSET.search(lowered):
            violations.append("Deno is not downloaded from a versioned GitHub release asset")
        download = _first_index(steps, lambda step: step.lower().startswith("curl") and " -o " in f"{step} ")
        verify = _first_index(steps, lambda step: "sha256sum -c" in step.lower())
        extract = _first_index(steps, lambda step: step.lower().startswith("unzip"))
        if verify == -1:
            violations.append("the Deno archive is used without a `sha256sum -c` verification step")
            continue
        if download != -1 and verify < download:
            violations.append("the Deno archive is verified before it is downloaded")
        if extract != -1 and extract < verify:
            violations.append("the Deno archive is extracted before it is verified")
    return violations


def remote_script_violations(stages: list[list[str]]) -> list[str]:
    """No stage may pipe a fetched script into a shell."""
    violations: list[str] = []
    for stage in stages:
        for instruction in stage:
            if instruction.upper().startswith("RUN") and _PIPE_TO_SHELL.search(instruction):
                violations.append(f"a fetched script is piped into a shell: {instruction[:72]}...")
    return violations


def runtime_stage_violations(stages: list[list[str]]) -> list[str]:
    """The shipped stage must not install fetch tooling and must receive Deno
    from an earlier, verifying stage rather than building it in place."""
    if not stages:
        return ["the Dockerfile declares no stages"]
    runtime = stages[-1]
    violations: list[str] = []
    for instruction in runtime:
        if not instruction.upper().startswith("RUN"):
            continue
        lowered = instruction.lower()
        if "apt-get install" not in lowered and "apk add" not in lowered:
            continue
        installed = [pkg for pkg in RUNTIME_FORBIDDEN_PACKAGES if re.search(rf"\b{pkg}\b", lowered)]
        if installed:
            violations.append(f"the runtime stage installs {installed}, leaving them in the shipped image")
    if not any(
        instruction.upper().startswith("COPY --FROM=") and "deno" in instruction.lower() for instruction in runtime
    ):
        violations.append("the runtime stage never receives the Deno binary from an earlier stage")
    return violations


def provenance_violations(text: str) -> list[str]:
    """Every way ``text`` fails to install Deno from a verified release archive."""
    stages = dockerfile_stages(text)
    return [
        *pinning_violations(stages),
        *verification_violations(stages),
        *remote_script_violations(stages),
        *runtime_stage_violations(stages),
    ]


#: The runtime-stage block exactly as it stood on ``main`` before issue #537 was
#: fixed, kept here so the guard can be guarded: every check below must reject it.
PRE_FIX_DOCKERFILE = """
FROM python:3.15-slim AS builder
WORKDIR /app
FROM python:3.15-slim
WORKDIR /app
COPY --from=builder /install /install
RUN apt-get update && apt-get install -y --no-install-recommends curl unzip \\
    && curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s -- --version v2.3.7 \\
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home appuser
"""


def test_deno_release_and_checksums_are_pinned() -> None:
    """The image must install a named Deno release whose per-arch hashes are known."""
    violations = pinning_violations(dockerfile_stages(DOCKERFILE.read_text()))

    assert not violations, f"{DOCKERFILE.name} does not pin the Deno release: {violations}"


def test_deno_archive_is_verified_between_download_and_extraction() -> None:
    """A pinned hash is only worth having if the build checks it at the right point."""
    violations = verification_violations(dockerfile_stages(DOCKERFILE.read_text()))

    assert not violations, f"{DOCKERFILE.name} does not verify the Deno archive: {violations}"


def test_no_fetched_script_is_piped_into_a_shell() -> None:
    """``curl ... | sh`` executes whatever the network returns, unverified."""
    violations = remote_script_violations(dockerfile_stages(DOCKERFILE.read_text()))

    assert not violations, f"{DOCKERFILE.name} pipes a remote script into a shell: {violations}"


def test_runtime_stage_ships_no_fetch_tooling_and_receives_the_verified_binary() -> None:
    """``curl``/``unzip`` belong to the build stage; the image gets the binary only."""
    violations = runtime_stage_violations(dockerfile_stages(DOCKERFILE.read_text()))

    assert not violations, f"{DOCKERFILE.name} runtime stage is not minimal: {violations}"


def test_the_sha256_guard_is_the_thing_being_enforced() -> None:
    """Guard the guard: the pre-fix Dockerfile must fail every check above.

    Without this, a check could pass vacuously -- for instance by matching
    nothing at all -- and the unverified install would return unnoticed.
    """
    stages = dockerfile_stages(PRE_FIX_DOCKERFILE)

    assert pinning_violations(stages), "the pre-fix Dockerfile should not satisfy the pinning check"
    assert verification_violations(stages), "the pre-fix Dockerfile should not satisfy the verification check"
    assert remote_script_violations(stages), "the pre-fix Dockerfile should not satisfy the remote-script check"
    assert runtime_stage_violations(stages), "the pre-fix Dockerfile should not satisfy the runtime-stage check"

    assert "https://deno.land/install.sh" in PRE_FIX_DOCKERFILE, "the pre-fix fixture lost the unverified install"


def test_the_pre_fix_dockerfile_is_rejected_wholesale() -> None:
    """The whole contract, replayed against the broken build, reports the defect."""
    violations = provenance_violations(PRE_FIX_DOCKERFILE)

    assert len(violations) >= 5, f"expected the pre-fix build to fail several checks, got: {violations}"


def test_a_piped_shell_under_another_name_is_still_rejected() -> None:
    """Renaming the shell is not a way back past the guard."""
    swapped_shell = PRE_FIX_DOCKERFILE.replace("sh -s", "bash -s")

    assert remote_script_violations(dockerfile_stages(swapped_shell)), (
        "piping the fetched script into bash should be reported the same as sh"
    )


def test_release_metadata_is_keyed_to_the_selected_deno_version() -> None:
    """A new ``.dvmrc`` version cannot inherit an unrelated checksum or APK revision."""
    version = _deno_version_file_contents()
    release = release_metadata()["releases"].get(version)
    assert isinstance(release, dict), f".deno-release.json has no metadata for .dvmrc version {version!r}"

    alpine_revision = release.get("alpine_revision")
    assert isinstance(alpine_revision, str) and re.fullmatch(r"r[0-9]+", alpine_revision), (
        f"invalid Alpine revision for Deno {version}: {alpine_revision!r}"
    )

    hashes = release.get("sha256")
    assert isinstance(hashes, dict)
    assert set(hashes) == {"x86_64", "aarch64"}, f"each published architecture needs its own checksum: {hashes}"
    assert all(isinstance(value, str) and _SHA256.fullmatch(value) for value in hashes.values()), (
        f"release checksums are not 64-digit hex SHA256 values: {hashes}"
    )
    assert len(set(hashes.values())) == 2, f"the architectures must pin distinct digests: {hashes}"


def test_metadata_resolver_reports_a_clear_invalid_version_failure(tmp_path: Path, capsys) -> None:
    """A version file typo must fail before Docker reaches the release URL."""
    version_file = tmp_path / ".dvmrc"
    version_file.write_text("v2.7.4\n", encoding="utf-8")

    result = subprocess.run(
        ["python3", str(DENO_METADATA_SCRIPT), str(DENO_RELEASE_FILE), str(version_file), "version"],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode != 0
    assert "invalid Deno version" in result.stderr
    assert repr("v2.7.4") in result.stderr


def test_metadata_resolver_names_an_undecodable_version_file(tmp_path: Path) -> None:
    """A non-UTF-8 ``.dvmrc`` must fail with its path instead of a traceback."""
    version_file = tmp_path / ".dvmrc"
    version_file.write_bytes("2.7.4\n".encode("utf-16"))

    result = subprocess.run(
        ["python3", str(DENO_METADATA_SCRIPT), str(DENO_RELEASE_FILE), str(version_file), "version"],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert "cannot read Deno version file" in result.stderr
    assert str(version_file) in result.stderr


def test_metadata_resolver_names_an_undecodable_release_file(tmp_path: Path) -> None:
    """A non-UTF-8 release metadata file must fail with its path instead of a traceback."""
    version_file = tmp_path / ".dvmrc"
    version_file.write_text("2.7.4\n", encoding="utf-8")
    release_file = tmp_path / ".deno-release.json"
    release_file.write_bytes(json.dumps({"releases": {}}).encode("utf-16"))

    result = subprocess.run(
        ["python3", str(DENO_METADATA_SCRIPT), str(release_file), str(version_file), "x86_64"],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert "cannot read Deno release metadata" in result.stderr
    assert str(release_file) in result.stderr


def test_metadata_resolver_requires_metadata_for_each_version(tmp_path: Path) -> None:
    """Bumping ``.dvmrc`` cannot silently reuse the previous release's hashes."""
    version_file = tmp_path / ".dvmrc"
    version_file.write_text("9.9.9\n", encoding="utf-8")
    result = subprocess.run(
        ["python3", str(DENO_METADATA_SCRIPT), str(DENO_RELEASE_FILE), str(version_file), "x86_64"],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode != 0
    assert "missing Deno release metadata for version 9.9.9" in result.stderr


def test_metadata_resolver_outputs_the_version_keyed_values(capsys) -> None:
    """The image build consumes the exact metadata under the selected release."""
    import subprocess

    for field in ("x86_64", "aarch64", "alpine_revision"):
        result = subprocess.run(
            ["python3", str(DENO_METADATA_SCRIPT), str(DENO_RELEASE_FILE), str(DENO_VERSION_FILE), field],
            capture_output=True,
            check=False,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        expected = release_metadata()["releases"][_deno_version_file_contents()]
        expected_value = expected["alpine_revision"] if field == "alpine_revision" else expected["sha256"][field]
        assert result.stdout.strip() == expected_value


def test_premerge_ci_builds_each_architecture_pinned_asset() -> None:
    """Each architecture not already built by E2E must be smoke-checked before merge."""
    import yaml

    workflow_path = REPO_ROOT / ".github" / "workflows" / "premerge-container-build.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    job = workflow["jobs"]["container-build"]

    assert "push" not in (workflow[True] or {}), (
        "post-merge push must not couple this architecture check to Auto Release and Revert Watchdog"
    )
    assert job["strategy"]["matrix"] == {"arch": ["arm64"], "variant": ["slim", "alpine"]}
    qemu_step = next(step for step in job["steps"] if step.get("uses", "").startswith("docker/setup-qemu-action@"))
    assert qemu_step["if"] == "matrix.arch == 'arm64'"

    build_step = next(step for step in job["steps"] if step.get("run"))
    build_script = str(build_step.get("run", ""))
    build_env = build_step.get("env", {})
    checkout_step = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout_step["with"]["persist-credentials"] is False, (
        "a PR-supplied Docker build must not leave the workflow token in the checkout"
    )
    assert build_env["ARCH"] == "${{ matrix.arch }}"
    assert build_env["VARIANT"] == "${{ matrix.variant }}"
    assert "amd64) PLATFORM=linux/amd64" in build_script
    assert "arm64) PLATFORM=linux/arm64" in build_script
    assert not any(
        str(step.get("uses", "")).startswith("./.github/actions/setup-python-uv") for step in job["steps"]
    ), "the premerge build does not use uv, so it must not download or cache a managed Python environment"
    assert '--platform "$PLATFORM"' in build_script
    assert "--entrypoint deno" in build_script
    assert "timeout 180 docker run" in build_script
    assert "docker image inspect --format '{{.Os}}/{{.Architecture}}' \"$IMAGE_TAG\"" in build_script
    assert 'if [ "$IMAGE_PLATFORM" != "$PLATFORM" ]; then' in build_script
    assert (
        'EXPECTED_DENO_VERSION="$(python3 scripts/deno_release_metadata.py .deno-release.json .dvmrc version)"'
        in build_script
    )
    assert "sed -nE 's/^deno ([0-9]+\\.[0-9]+\\.[0-9]+).*/\\1/p' /tmp/deno-version.txt" in build_script
    assert 'if [ "$IMAGE_DENO_VERSION" != "$EXPECTED_DENO_VERSION" ]; then' in build_script
    assert "/deno/deno" not in build_script
    assert '--cache-from "type=gha"' in build_script
    assert '--cache-from "type=gha,scope=${CACHE_SCOPE}-${CACHE_MODE}"' in build_script
    assert build_env["CACHE_MODE"] == "${{ github.event_name == 'merge_group' && 'min' || 'max' }}"
    assert (
        '--cache-to "type=gha,mode=${CACHE_MODE},ignore-error=true,scope=${CACHE_SCOPE}-${CACHE_MODE}"' in build_script
    )
    assert build_script.index("EXPECTED_DENO_VERSION=") < build_script.index("docker buildx build")


def test_all_release_path_deno_runtimes_use_the_same_release() -> None:
    """Neither the release image nor CI may select a Deno release different from
    ``.dvmrc``. The rolling channel is the one sanctioned exception: it passes
    ``FLOATING_CHANNEL=true`` and installs the newest release by design
    (ADR-0007), which is why every assertion here pins the *pinned* branch — the
    exact resolver call, its order against the package install, and the
    ``deno=${…}`` constraint — rather than the Dockerfile's floating branch."""
    version = _deno_version_file_contents()
    sources: dict[str, str] = {".dvmrc": version}

    slim_text = DOCKERFILE.read_text(encoding="utf-8")
    assert copied_paths(DOCKERFILE) >= set(DENO_BUILD_INPUTS), f"{DOCKERFILE.name} omits release metadata inputs"
    assert 'DENO_VERSION="$(python3 deno_release_metadata.py .deno-release.json .dvmrc version)"' in slim_text
    assert slim_text.index("DENO_VERSION=") < slim_text.index("apt-get update")
    assert 'DENO_SHA256="$(python3 deno_release_metadata.py .deno-release.json .dvmrc "$DENO_ARCH")"' in slim_text
    sources["Dockerfile"] = version

    alpine_text = (REPO_ROOT / "Dockerfile.alpine").read_text(encoding="utf-8")
    assert copied_paths(REPO_ROOT / "Dockerfile.alpine") >= set(DENO_BUILD_INPUTS), "Dockerfile.alpine omits inputs"
    assert (
        'DENO_APK_REVISION="$(python3 deno_release_metadata.py .deno-release.json .dvmrc alpine_revision)"'
        in alpine_text
    )
    assert 'apk add --no-cache "deno=${DENO_VERSION}-${DENO_APK_REVISION}"' in alpine_text
    sources["Dockerfile.alpine"] = version

    for path in (DOCKERFILE, REPO_ROOT / "Dockerfile.alpine"):
        text = path.read_text(encoding="utf-8")
        assert re.search(r"COPY pyproject\.toml uv\.lock \./", text), (
            f"{path.name} places the Deno release file in the dependency-install layer"
        )
        dependency_install = text.index("uv pip install")
        deno_copy = text.index("COPY .dvmrc")
        assert deno_copy > dependency_install, f"{path.name} copies .dvmrc before the dependency install"
        assert "deno_release_metadata.py" in text, f"{path.name} does not use the shared metadata resolver"

    for workflow in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        if "denoland/setup-deno@" not in text:
            continue
        assert re.search(r"deno-version-file:\s*['\"]?\.dvmrc", text), (
            f"{workflow.name} installs Deno without the shared version file"
        )
        assert not re.search(r"deno-version:\s*['\"]?[0-9]", text), f"{workflow.name} hard-codes a Deno release"

    assert set(sources.values()) == {version}


def test_the_rolling_channel_floats_deno_but_never_unverified() -> None:
    """ADR-0007 floats the release, not the verification.

    The rolling branch of the slim install resolves the newest GitHub release
    and the asset's sha256 digest from the GitHub API, downloads that archive,
    and checks the hash before extraction — the same download/verify/extract
    order the pinned branch keeps. The alpine rolling branch takes the newest
    package from the signed Alpine repository without a version constraint.
    """
    slim_text = DOCKERFILE.read_text(encoding="utf-8")
    install_run = next(
        instruction
        for instruction in (
            step for stage in dockerfile_stages(slim_text) for step in stage if step.upper().startswith("RUN")
        )
        if "FLOATING_CHANNEL" in instruction and "deno" in instruction.lower()
    )
    floating_branch = install_run.split("else", 1)[1]
    assert "api.github.com/repos/denoland/deno/releases/latest" in floating_branch
    assert "releases/download/v${DENO_VERSION}/" in floating_branch
    assert "digest" in floating_branch, "the rolling build verifies against the API's asset digest, not nothing"
    steps = run_steps(floating_branch)
    download = _first_index(steps, lambda step: step.lower().startswith("curl") and " -o " in f"{step} ")
    verify = _first_index(steps, lambda step: "sha256sum -c" in step.lower())
    extract = _first_index(steps, lambda step: step.lower().startswith("unzip"))
    assert -1 < download < verify < extract, (
        f"the floating archive must be verified between download and extraction: {steps}"
    )

    alpine_text = (REPO_ROOT / "Dockerfile.alpine").read_text(encoding="utf-8")
    alpine_run = next(
        instruction
        for instruction in (
            step for stage in dockerfile_stages(alpine_text) for step in stage if step.upper().startswith("RUN")
        )
        if "FLOATING_CHANNEL" in instruction and "deno" in instruction.lower()
    )
    assert re.search(r"\bapk\s+add\s+--no-cache\s+deno\s*;", alpine_run), (
        "the alpine rolling branch installs Deno without a version constraint"
    )
